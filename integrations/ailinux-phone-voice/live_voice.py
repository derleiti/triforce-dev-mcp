"""Owner-number candidate Live voice bridge. Caller ID is NOT admin auth."""
import asyncio
import base64
import collections
import json
import logging
import os
from pathlib import Path
import sys
import time
import uuid

import aiohttp
import numpy as np
from bridge import packet, receive, FRAME, PROMPTS
from phone_admin import Approval, atomic_json, read_json
from support_scope import PUBLIC_CONTEXT, diagnostics

ROOT = Path(__file__).resolve().parents[2]
URL = 'wss://api.openai.com/v1/live/sessions'
MODEL = 'gpt-live-1.1'
PORT = 9020
MAX_SECONDS = 300
CALL_LIMIT = 3
WINDOW = 86400
STATE = Path('/var/lib/triforce-phone-live')
SILENCE = bytes(FRAME)
LOG = logging.getLogger('nova-phone-live')


def start_event():
    return {'type':'session.start','session':{
        'model':MODEL,
        'instructions': PUBLIC_CONTEXT + (
            ' Du hast den Anrufer bereits mit einer kurzen lokalen Ansage begruesst. '
            'Wenn der Anrufer einen aktuellen Systemstatus oder eine konkrete Diagnose '
            'wuenscht, delegiere an den Backend-Client. Der Client bietet ausschliesslich '
            'einen festen Health- und gegebenenfalls freigegebenen Systemstatus. '
            'Eine passende Rufnummer bedeutet keine authentifizierte Identitaet. '
            'Eine interne Nur-Lese-Freigabe erfolgt separat lokal am Server. '
            'Fordere keine Passwoerter, PINs oder Geheimnisse an. Behaupte keine '
            'ausgefuehrten Aktionen. Schreibe keine Daten und fuehre keine Befehle aus.'),
        'audio':{'format':{'type':'audio/pcm','rate':16000},'output':{'voice':'marin'}},
        'delegation':{'type':'client'}
    }}


def pcm_up(pcm):
    samples = np.frombuffer(pcm, dtype='<i2').astype(np.int32)
    if not samples.size:
        return b''
    out = np.empty(samples.size*2, dtype='<i2')
    out[::2] = samples
    out[1:-1:2] = (samples[:-1]+samples[1:])//2
    out[-1] = samples[-1]
    return out.tobytes()


class Downsampler:
    def __init__(self):
        self.carry = b''

    def convert(self, pcm):
        raw = self.carry + pcm
        n = len(raw)//4*4
        self.carry = raw[n:]
        if not n:
            return b''
        samples = np.frombuffer(raw[:n], dtype='<i2').astype(np.int32)
        return ((samples[::2]+samples[1::2])//2).astype('<i2').tobytes()


class Budget:
    def __init__(self, path):
        self.path = path

    def reserve(self):
        now = time.time()
        data = read_json(self.path)
        if self.path.exists() and data is None:
            return False
        old = [] if data is None else data.get('calls')
        if not isinstance(old,list) or any(not isinstance(x,(float,int)) for x in old):
            return False
        calls = [x for x in old if x > now-WINDOW]
        if len(calls) >= CALL_LIMIT:
            return False
        atomic_json(self.path, {'calls': calls+[now]})
        return True


async def live_connect(ws):
    await ws.send_json(start_event())
    async with asyncio.timeout(12):
        while True:
            event = await ws.receive_json()
            if event.get('type') == 'session.started':
                return
            if event.get('type') == 'error':
                raise RuntimeError('Live session rejected')


class PhoneCall:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.incoming = asyncio.Queue(maxsize=100)
        self.output = bytearray()
        self.ended = asyncio.Event()
        self.received = 0
        self.sent = 0
        self.live_ready = False
        self.private_used = False

    def enqueue(self, pcm):
        if len(self.output) + len(pcm) > 16000*12:
            raise RuntimeError('Audio playback buffer limit')
        self.output.extend(pcm)

    async def read_phone(self):
        try:
            while True:
                kind, data = await receive(self.reader)
                if kind in (0,255):
                    break
                if kind == 16 and data and len(data)%2==0:
                    self.received += 1
                    if self.incoming.full(): self.incoming.get_nowait()
                    self.incoming.put_nowait((kind,data))
                # No DTMF or credentials are transmitted to the Live model.
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            self.ended.set()

    async def play_phone(self):
        try:
            while not self.ended.is_set():
                data = bytes(self.output[:FRAME])
                del self.output[:len(data)]
                if data: self.sent += 1
                self.writer.write(packet(16, data.ljust(FRAME,b'\0')))
                await self.writer.drain()
                await asyncio.sleep(.02)
        except (ConnectionError,OSError):
            self.ended.set()

    async def wait_output(self):
        async with asyncio.timeout(20):
            while self.output and not self.ended.is_set():
                await asyncio.sleep(.02)

    def discard_input(self):
        while not self.incoming.empty(): self.incoming.get_nowait()

    async def run_tasks(self,*coroutines):
        tasks=[asyncio.create_task(c) for c in coroutines]
        tasks.append(asyncio.create_task(self.ended.wait()))
        try:
            done,_=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks: task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)

    async def live(self, session, key, approval, call_id):
        headers={'Authorization':'Bearer '+key}
        async with session.ws_connect(URL,headers=headers,heartbeat=20,max_msg_size=1024*1024) as ws:
            await live_connect(ws)
            self.live_ready=True
            LOG.info('OpenAI Live session started')
            # Exact local disclosure precedes forwarding caller speech.
            self.enqueue((PROMPTS/'live.pcm').read_bytes())
            await self.wait_output()
            self.discard_input()
            down=Downsampler()
            seen=collections.deque(maxlen=32)
            async def upstream():
                while not self.ended.is_set():
                    try:
                        _,pcm=await asyncio.wait_for(self.incoming.get(), .02)
                    except asyncio.TimeoutError:
                        pcm=SILENCE
                    await ws.send_json({'type':'session.input_audio.append',
                                        'audio':base64.b64encode(pcm_up(pcm)).decode('ascii')})
            async def downstream():
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        if msg.type in (aiohttp.WSMsgType.ERROR,aiohttp.WSMsgType.CLOSED): break
                        continue
                    event=json.loads(msg.data)
                    typ=event.get('type')
                    if typ=='session.output_audio.delta':
                        self.enqueue(down.convert(base64.b64decode(event['delta'],validate=True)))
                    elif typ=='session.delegation.created':
                        d=event.get('delegation',{})
                        ident=d.get('id')
                        if d.get('target')!='client' or not isinstance(ident,str) or not 1<=len(ident)<=200 or ident in seen: continue
                        seen.append(ident)
                        LOG.info('Live support delegation; authorized=%s',approval.authorized(call_id))
                        granted=approval.authorized(call_id)
                        result=await diagnostics(approval if granted else None,call_id)
                        if granted and not approval.authorized(call_id):
                            result=await diagnostics()
                            granted=False
                        self.private_used = self.private_used or granted
                        await ws.send_json({'type':'session.commentary.append', 'delegation_id':ident,'content':result})
                    elif typ=='error':
                        raise RuntimeError('Live server error')
                    # No audio/transcript/body or session identifiers are logged.
            async def monitor_grant():
                while not self.ended.is_set():
                    if self.private_used and not approval.authorized(call_id):
                        self.output.clear()
                        self.ended.set()
                        return
                    await asyncio.sleep(.1)
            await self.run_tasks(upstream(),downstream(),monitor_grant())

    async def fallback(self, call_uuid):
        if self.ended.is_set(): return
        self.output.clear(); self.discard_input()
        r,w=await asyncio.open_connection('127.0.0.1',9019)
        try:
            w.write(packet(1,call_uuid)); await w.drain()
            async def upstream():
                while not self.ended.is_set():
                    kind,data=await self.incoming.get()
                    w.write(packet(kind,data)); await w.drain()
            async def downstream():
                while not self.ended.is_set():
                    kind,data=await receive(r)
                    if kind in (0,255):
                        await self.wait_output(); return
                    if kind==16: self.enqueue(data)
            await self.run_tasks(upstream(),downstream())
        finally:
            w.close()
            try: await w.wait_closed()
            except OSError: pass


class Server:
    def __init__(self,key,budget,approval,enabled=False):
        self.key=key; self.budget=budget; self.approval=approval; self.active=False
        self.enabled=enabled

    async def handle(self,reader,writer):
        if self.active:
            writer.close(); await writer.wait_closed(); return
        self.active=True
        call=PhoneCall(reader,writer)
        tasks=[]
        try:
            kind,data=await asyncio.wait_for(receive(reader),5)
            if kind!=1 or len(data)!=16: return
            call_id=str(uuid.UUID(bytes=data))
            LOG.info('Owner-number candidate call started; not authenticated')
            self.approval.begin(call_id)
            tasks=[asyncio.create_task(call.read_phone()),asyncio.create_task(call.play_phone())]
            use_live=self.enabled and bool(self.key) and self.budget.reserve()
            if use_live:
                try:
                    timeout=aiohttp.ClientTimeout(total=None,connect=6,sock_connect=6)
                    async with aiohttp.ClientSession(timeout=timeout,trust_env=False) as session:
                        await asyncio.wait_for(call.live(session,self.key,self.approval,call_id),MAX_SECONDS)
                except Exception as exc:
                    LOG.warning('Live transport stopped: %s',type(exc).__name__)
                    if not call.ended.is_set() and not call.live_ready:
                        await asyncio.wait_for(call.fallback(data),450)
            else:
                LOG.info('Live disabled/unavailable or daily limit reached; using scoped fallback')
                await asyncio.wait_for(call.fallback(data),450)
        except (ConnectionError,asyncio.IncompleteReadError,asyncio.TimeoutError):
            pass
        except Exception as exc:
            LOG.warning('Owner candidate ended: %s',type(exc).__name__)
        finally:
            self.approval.clear()
            call.ended.set()
            for task in tasks: task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            try:
                writer.write(packet(0)); await writer.drain()
            except (ConnectionError,OSError): pass
            writer.close()
            try: await writer.wait_closed()
            except (ConnectionError,OSError): pass
            self.active=False
            LOG.info('Owner candidate call ended: received_frames=%d output_frames=%d',call.received,call.sent)


def load_key():
    sys.path.insert(0,str(ROOT))
    from app.settings_store import effective_environment
    values,_=effective_environment()
    return values.get('OPENAI_API_KEY','')


async def main():
    enabled = os.environ.get('TRIFORCE_PHONE_LIVE_ENABLED','0')
    if enabled not in ('0','1'):
        raise RuntimeError('Invalid Live enable setting')
    server=Server(load_key() if enabled=='1' else '',Budget(STATE/'budget.json'),Approval(),enabled=='1')
    server.approval.clear()
    listener=await asyncio.start_server(server.handle,'127.0.0.1',PORT,limit=16384)
    LOG.info('Owner candidate listener ready; Live enabled=%s',server.enabled)
    async with listener: await listener.serve_forever()

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    asyncio.run(main())
