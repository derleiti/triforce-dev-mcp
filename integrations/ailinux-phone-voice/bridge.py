"""Loopback-only AudioSocket telephone pilot. No private history or tools."""
import asyncio
import collections
import hmac
import json
import logging
import os
from pathlib import Path
import struct
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
VOICE = ROOT / 'integrations/ailinux-discord-voice-mcp'
PROMPTS = Path('/var/lib/triforce-phone/prompts')
PIN_FILE = Path('/var/lib/triforce-phone/pin')
MODEL_DIR = Path.home() / '.cache/ailinux-discord-voice-model-stage/models--Systran--faster-whisper-small/snapshots/536b0662742c02347bc0e980a01041f333bce120'
PORT = 9019
FRAME = 320
MAX_TURNS = 10
MAX_CALL_SECONDS = 480
PUBLIC_CALL_LIMIT = 20
PUBLIC_CALL_WINDOW = 3600
LOG = logging.getLogger('nova-phone')


def packet(kind, payload=b''):
    return struct.pack('!BH', kind, len(payload)) + payload


async def receive(reader):
    kind, length = struct.unpack('!BH', await reader.readexactly(3))
    if length > 8192:
        raise ValueError('Oversize frame')
    return kind, await reader.readexactly(length)


async def child(args, input_data=None, timeout=35):
    proc = await asyncio.create_subprocess_exec(*map(str, args), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(input_data), timeout)
        if proc.returncode != 0:
            if input_data is not None:
                try:
                    detail = json.loads(out).get('error', '')
                except (ValueError, AttributeError):
                    detail = ''
                if isinstance(detail, str) and detail.isidentifier() and len(detail) < 70:
                    LOG.warning('chat subprocess failed: %s', detail)
            else:
                LOG.warning('audio subprocess failed: %s', Path(str(args[0])).name)
            raise RuntimeError('Child failed')
        return out
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def synthesize(text):
    import tempfile
    with tempfile.TemporaryDirectory(prefix='nova-phone-') as tmp:
        mp3 = Path(tmp) / 'speech.mp3'
        await child([os.sys.executable, VOICE / 'tts.py', mp3, text[:380]], timeout=30)
        return await child(['/usr/bin/ffmpeg', '-nostdin', '-v', 'error', '-i', mp3,
                            '-ac', '1', '-ar', '8000', '-f', 's16le', 'pipe:1'], timeout=10)


def require_pin_from_env():
    value = os.environ.get("TRIFORCE_PHONE_REQUIRE_PIN", "1")
    if value not in ("0", "1"):
        raise RuntimeError("Invalid TRIFORCE_PHONE_REQUIRE_PIN; expected 0 or 1")
    return value == "1"


class Bridge:
    def __init__(self, pin, recognize, chat, speak=synthesize, scoped_chat=None):
        self.pin = pin
        self.recognize = recognize
        self.chat = chat
        self.speak = speak
        self.scoped_chat = scoped_chat
        self.active = False
        self.failures = collections.deque()
        self.public_calls = collections.deque()

    async def handle(self, reader, writer):
        now = time.monotonic()
        while self.failures and now - self.failures[0] > 600:
            self.failures.popleft()
        while self.public_calls and now - self.public_calls[0] >= PUBLIC_CALL_WINDOW:
            self.public_calls.popleft()
        limited = (len(self.failures) >= 5 if self.pin is not None
                   else len(self.public_calls) >= PUBLIC_CALL_LIMIT)
        if self.active or limited:
            LOG.info("telephone session rejected: %s", "busy" if self.active else "rate limit")
            writer.close()
            await writer.wait_closed()
            return
        self.active = True
        try:
            await asyncio.wait_for(self.session(reader, writer), MAX_CALL_SECONDS)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError):
            pass
        except Exception as exc:
            LOG.warning('call ended: %s', type(exc).__name__)
        finally:
            self.active = False
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def session(self, reader, writer):
        kind, data = await asyncio.wait_for(receive(reader), 5)
        if kind != 1 or len(data) != 16:
            return
        call_id = str(uuid.UUID(bytes=data))
        if self.pin is None:
            self.public_calls.append(time.monotonic())
        LOG.info("telephone session started: %s", "public" if self.pin is None else "PIN required")
        audio_frames = 0
        dtmf_frames = 0
        digits = asyncio.Queue(maxsize=32)
        audio = asyncio.Queue(maxsize=150)
        ended = asyncio.Event()
        listening = False

        async def collect():
            nonlocal audio_frames, dtmf_frames
            try:
                while True:
                    typ, payload = await receive(reader)
                    if typ in (0, 255):
                        break
                    if typ == 3 and len(payload) == 1:
                        dtmf_frames += 1
                        if self.pin is not None and not digits.full():
                            digits.put_nowait(payload.decode('ascii', errors='ignore'))
                    if typ == 16 and len(payload) % 2 == 0:
                        audio_frames += 1
                    if listening and typ == 16 and len(payload) % 2 == 0 and not audio.full():
                        audio.put_nowait(payload)
            except (asyncio.IncompleteReadError, ConnectionError, ValueError):
                pass
            finally:
                ended.set()
                if not digits.full():
                    digits.put_nowait('')
                if not audio.full():
                    audio.put_nowait(b'')

        pump = asyncio.create_task(collect())
        send_lock = asyncio.Lock()
        silence = packet(16, bytes(FRAME))

        async def keepalive():
            # AudioSocket disconnects after 2 seconds without channel/socket
            # activity. Keep sending paced PCM silence during PIN, STT and
            # model waits, but never mix it with prompt or reply playback.
            try:
                while not ended.is_set():
                    await asyncio.sleep(0.02)
                    if ended.is_set() or send_lock.locked():
                        continue
                    async with send_lock:
                        if not ended.is_set():
                            writer.write(silence)
                            await writer.drain()
            except (ConnectionError, OSError):
                ended.set()
                if not digits.full():
                    digits.put_nowait('')
                if not audio.full():
                    audio.put_nowait(b'')

        heartbeat = asyncio.create_task(keepalive())

        async def play(pcm, allowed=None):
            if not pcm:
                return
            async with send_lock:
                deadline = time.monotonic()
                for i in range(0, len(pcm), FRAME):
                    if ended.is_set() or (allowed is not None and not allowed()):
                        return
                    part = pcm[i:i+FRAME].ljust(FRAME, b'\x00')
                    writer.write(packet(16, part))
                    await writer.drain()
                    deadline += 0.02
                    await asyncio.sleep(max(0, deadline - time.monotonic()))

        async def prompt(name):
            await play((PROMPTS / (name + '.pcm')).read_bytes())

        async def utterance():
            import numpy as np
            nonlocal listening
            listening = True
            while not audio.empty():
                audio.get_nowait()
            chunks = []
            voiced = 0
            quiet = 0
            start = time.monotonic()
            try:
                while not ended.is_set() and time.monotonic() - start < 25:
                    try:
                        data = await asyncio.wait_for(audio.get(), 5)
                    except asyncio.TimeoutError:
                        LOG.info("telephone audio wait timed out")
                        break
                    if not data:
                        break
                    samples = np.frombuffer(data, dtype='<i2').astype('float32')
                    ms = len(samples) / 8
                    rms = float(np.sqrt(np.mean(samples*samples))) if len(samples) else 0
                    if rms > 380:
                        voiced += ms
                        quiet = 0
                        chunks.append(data)
                    elif chunks:
                        quiet += ms
                        chunks.append(data)
                    if voiced > 240 and quiet >= 850:
                        break
                    if sum(map(len, chunks)) >= 192000:
                        break
                return b''.join(chunks) if voiced >= 240 else b''
            finally:
                listening = False

        try:
            if self.pin is None:
                await prompt('public')
            else:
                await prompt('pin')
                entered = ''
                confirmed = False
                deadline = time.monotonic() + 30
                try:
                    for _ in range(10):
                        digit = await asyncio.wait_for(digits.get(), max(0.01, deadline-time.monotonic()))
                        if digit == '#':
                            confirmed = True
                            break
                        if not digit or digit not in '0123456789':
                            break
                        entered += digit
                except asyncio.TimeoutError:
                    pass
                if not confirmed or not hmac.compare_digest(entered, self.pin):
                    self.failures.append(time.monotonic())
                    await prompt('denied')
                    return
                LOG.info('authenticated telephone session')
                await prompt('ready')
            history = []
            last_provider = None
            for _ in range(MAX_TURNS):
                if ended.is_set():
                    break
                pcm = await utterance()
                if not pcm:
                    break
                question = await asyncio.to_thread(self.recognize, pcm)
                if ended.is_set():
                    break
                if not question:
                    await prompt('repeat')
                    continue
                from phone_admin import Approval
                history.append({'role':'user','content':question[:550], 'private':Approval().authorized(call_id)})
                try:
                    LOG.info('voice chat started')
                    allowed = None
                    provider = None
                    if self.scoped_chat:
                        result = await self.scoped_chat(history, call_id)
                        answer = result['text']
                        provider = result.get('provider')
                        error = result.get('upstream_error')
                        if isinstance(error,str) and (error in ('not_configured','revoked','timeout','transport','incomplete','empty_answer','malformed','unavailable') or (error.startswith('http_') and len(error)==8 and error[5:].isdigit())):
                            LOG.warning('phone model unavailable: %s',error)
                        if provider in ('chatgpt','groq','local','nim-ultra','nim-lightning'):
                            LOG.info('telephone answer provider: %s',provider)
                        if provider != last_provider:
                            if provider == 'nim-ultra': answer = 'Nova mit NVIDIA Nemotron Ultra. '+answer
                            elif provider == 'nim-lightning': answer = 'Ich nutze gerade Nemotron Lightning. '+answer
                            elif provider == 'chatgpt': answer = 'Du sprichst jetzt mit Nova ueber dein ChatGPT-Kontingent. '+answer
                            elif provider == 'groq' and (result.get('private') or result.get('nim_fallback') or last_provider in ('nim-ultra','nim-lightning')): answer = 'Ich nutze die bisherige Sprach-KI. '+answer
                        last_provider = provider
                        if result.get('private'):
                            from phone_admin import Approval
                            control = Approval()
                            allowed = lambda: control.authorized(call_id)
                            if not allowed():
                                history.clear()
                                break
                    else:
                        answer = await self.chat(history)
                    LOG.info('voice chat completed')
                    history.append({'role':'assistant','content':answer[:550], 'private':bool(allowed),'provider':provider})
                    pcm_reply = await self.speak(answer)
                    LOG.info('voice synthesis completed')
                    await play(pcm_reply, allowed)
                    if allowed is not None and not allowed():
                        history.clear()
                        break
                    LOG.info('voice turn completed')
                except Exception as exc:
                    LOG.warning('voice turn failed: %s', type(exc).__name__)
                    await prompt('error')
                    break
            async with send_lock:
                if not ended.is_set():
                    ended.set()
                    writer.write(packet(0))
                    await writer.drain()
        finally:
            ended.set()
            heartbeat.cancel()
            pump.cancel()
            await asyncio.gather(heartbeat, pump, return_exceptions=True)
            LOG.info("telephone session ended: PCM frames=%d, DTMF frames=%d", audio_frames, dtmf_frames)


async def main():
    from faster_whisper import WhisperModel
    import numpy as np
    pin = None
    if require_pin_from_env():
        pin = PIN_FILE.read_text().strip()
        if len(pin) != 8 or not pin.isascii() or not pin.isdigit():
            raise RuntimeError('Invalid phone PIN configuration')
    model = WhisperModel(str(MODEL_DIR), device='cpu', compute_type='int8', cpu_threads=4, local_files_only=True)
    def recognize(pcm):
        samples = np.frombuffer(pcm, dtype='<i2').astype('float32') / 32768
        if len(samples) < 2000:
            return ''
        samples = np.interp(np.arange(2*len(samples))/2, np.arange(len(samples)), samples).astype('float32')
        segments, _ = model.transcribe(samples, language='de', beam_size=3, condition_on_previous_text=False, no_speech_threshold=0.65)
        return ' '.join(s.text.strip() for s in segments if s.no_speech_prob < 0.8)[:550].strip()
    async def scoped_chat(history, call_id):
        payload = {'history': history[-8:], 'call_id': call_id}
        out = await child([ROOT/'.venv/bin/python', ROOT/'integrations/ailinux-phone-voice/chat.py'], json.dumps(payload).encode(), 35)
        return json.loads(out)
    bridge = Bridge(pin, recognize, None, scoped_chat=scoped_chat)
    server = await asyncio.start_server(bridge.handle, '127.0.0.1', PORT, limit=16384)
    LOG.info('AudioSocket listening on loopback; STT ready; mode=%s', 'public' if pin is None else 'PIN')
    async with server:
        await server.serve_forever()

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    asyncio.run(main())
