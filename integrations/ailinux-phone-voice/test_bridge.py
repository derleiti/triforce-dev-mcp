import asyncio
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
import bridge

class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prompts = Path(self.tmp.name)
        self.frames = {name: bytes([i])*320 for i,name in enumerate(('pin','ready','repeat','denied','error','reply','public'),1)}
        for name in ('pin','ready','repeat','denied','error','public'):
            (self.prompts/(name+'.pcm')).write_bytes(self.frames[name])
        self.patch = patch.object(bridge,'PROMPTS',self.prompts); self.patch.start()
        self.calls = []
        self.recognized = []
        def recognize(pcm):
            self.recognized.append(len(pcm)); return 'Testfrage'
        async def chat(history):
            self.calls.append(list(history)); return 'Testantwort'
        async def speak(text):
            return self.frames['reply']
        self.bridge = bridge.Bridge('12345678', recognize, chat, speak)
        self.server = await asyncio.start_server(self.bridge.handle,'127.0.0.1',0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.writers = []
    async def asyncTearDown(self):
        for writer in self.writers:
            writer.close(); await writer.wait_closed()
        await asyncio.sleep(.05)
        self.server.close(); await self.server.wait_closed()
        self.patch.stop(); self.tmp.cleanup()
    async def connect(self):
        r,w = await asyncio.open_connection('127.0.0.1',self.port)
        self.writers.append(w); return r,w
    async def expect_frame(self, reader, name, timeout=3):
        async def read_until():
            while True:
                kind, payload = await bridge.receive(reader)
                self.assertEqual(kind,16)
                if payload == self.frames[name]:
                    return
                self.assertEqual(payload,bytes(320))
        await asyncio.wait_for(read_until(),timeout)
    async def send_pin(self, pin):
        r,w = await self.connect(); w.write(bridge.packet(1,uuid.uuid4().bytes)); await w.drain()
        await self.expect_frame(r,'pin')
        w.write(b''.join(bridge.packet(3,d.encode()) for d in pin+'#')); await w.drain()
        await self.expect_frame(r,'ready' if pin=='12345678' else 'denied')
        return r,w
    async def test_keepalive_during_pin_wait(self):
        r,w = await self.connect(); w.write(bridge.packet(1,uuid.uuid4().bytes)); await w.drain()
        await self.expect_frame(r,'pin')
        import time
        deadline=time.monotonic()+2.3
        while time.monotonic()<deadline:
            self.assertEqual(await asyncio.wait_for(bridge.receive(r),.5),(16,bytes(320)))
        w.write(b''.join(bridge.packet(3,d.encode()) for d in '12345678#')); await w.drain()
        await self.expect_frame(r,'ready')
        w.write(bridge.packet(0)); await w.drain()
    async def test_keepalive_during_model_wait(self):
        async def delayed(history):
            self.calls.append(list(history)); await asyncio.sleep(2.3); return 'Testantwort'
        self.bridge.chat=delayed
        r,w=await self.send_pin('12345678'); await asyncio.sleep(.08)
        speech=b'\x00\x10'*160; silence=bytes(320)
        w.write(b''.join(bridge.packet(16,data) for data in [speech]*25+[silence]*46)); await w.drain()
        async def read_until_reply():
            count=0
            while True:
                kind,payload=await asyncio.wait_for(bridge.receive(r),.5)
                self.assertEqual(kind,16)
                if payload==self.frames['reply']:
                    return count
                self.assertEqual(payload,silence); count+=1
        self.assertGreater(await asyncio.wait_for(read_until_reply(),5),50)
        self.assertEqual(len(self.calls),1)
        w.write(bridge.packet(0)); await w.drain()
    async def test_invalid_pin(self):
        r,w=await self.send_pin('00000000'); self.assertEqual(await asyncio.wait_for(r.read(),2),b'')
        self.assertEqual(self.calls,[]); self.assertEqual(len(self.bridge.failures),1)
    async def test_valid_pin_voice_roundtrip(self):
        r,w=await self.send_pin('12345678'); await asyncio.sleep(.08)
        speech=(b'\x00\x10'*160); silence=bytes(320)
        w.write(b''.join(bridge.packet(16,data) for data in [speech]*25+[silence]*46)); await w.drain()
        await self.expect_frame(r,'reply')
        self.assertEqual(len(self.recognized),1); self.assertEqual(self.calls[0][-1]['content'],'Testfrage')
        w.write(bridge.packet(0)); await w.drain()
    async def test_public_voice_roundtrip_without_dtmf(self):
        self.bridge.pin = None
        r,w = await self.connect(); w.write(bridge.packet(1,uuid.uuid4().bytes)); await w.drain()
        await self.expect_frame(r,'public'); await asyncio.sleep(.08)
        speech=b"\x00\x10"*160; silence=bytes(320)
        w.write(b"".join(bridge.packet(16,data) for data in [speech]*25+[silence]*46)); await w.drain()
        await self.expect_frame(r,'reply')
        self.assertEqual(len(self.recognized),1); self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0][-1]['content'],'Testfrage')
        self.assertEqual(len(self.bridge.public_calls),1); self.assertEqual(len(self.bridge.failures),0)
        w.write(bridge.packet(0)); await w.drain()
    async def test_call_survives_provider_error(self):
        self.bridge.pin=None
        async def scoped(history,call_id):
            self.calls.append(list(history))
            if len(self.calls)==1:
                return {'text':'Bitte erneut fragen','provider':'local','private':False,'upstream_error':'http_503'}
            return {'text':'Testantwort','provider':'groq','private':False}
        self.bridge.scoped_chat=scoped
        r,w=await self.connect();w.write(bridge.packet(1,uuid.uuid4().bytes));await w.drain()
        await self.expect_frame(r,'public')
        speech=b"\x00\x10"*160;silence=bytes(320)
        for _ in range(2):
            await asyncio.sleep(.08)
            w.write(b''.join(bridge.packet(16,data) for data in [speech]*25+[silence]*46));await w.drain()
            await self.expect_frame(r,'reply')
        self.assertEqual(len(self.calls),2)
        w.write(bridge.packet(0));await w.drain()
    async def test_public_rate_limit(self):
        import time
        self.bridge.pin=None
        self.bridge.public_calls.extend([time.monotonic()]*bridge.PUBLIC_CALL_LIMIT)
        r,w=await self.connect(); self.assertEqual(await asyncio.wait_for(r.read(),2),b'')
        self.assertEqual(self.calls,[])
    async def test_public_limit_expires(self):
        import time
        self.bridge.pin=None
        self.bridge.public_calls.extend([time.monotonic()-bridge.PUBLIC_CALL_WINDOW-1]*bridge.PUBLIC_CALL_LIMIT)
        r,w=await self.connect(); w.write(bridge.packet(1,uuid.uuid4().bytes)); await w.drain()
        await self.expect_frame(r,'public'); self.assertEqual(len(self.bridge.public_calls),1)
        w.write(bridge.packet(0)); await w.drain()
    async def test_pin_mode_default_and_invalid_setting(self):
        with patch.dict(bridge.os.environ,{},clear=True):
            self.assertTrue(bridge.require_pin_from_env())
        with patch.dict(bridge.os.environ,{"TRIFORCE_PHONE_REQUIRE_PIN":"0"}):
            self.assertFalse(bridge.require_pin_from_env())
        with patch.dict(bridge.os.environ,{"TRIFORCE_PHONE_REQUIRE_PIN":"false"}):
            with self.assertRaises(RuntimeError): bridge.require_pin_from_env()
    async def test_malformed_header(self):
        r,w=await self.connect(); w.write(bridge.packet(16,bytes(320))); await w.drain()
        self.assertEqual(await asyncio.wait_for(r.read(),2),b''); self.assertEqual(self.calls,[])
    async def test_lockout(self):
        import time
        self.bridge.failures.extend([time.monotonic()]*5)
        r,w=await self.connect(); self.assertEqual(await asyncio.wait_for(r.read(),2),b'')
    async def test_busy_rejected(self):
        r,w=await self.connect(); w.write(bridge.packet(1,uuid.uuid4().bytes)); await w.drain()
        await asyncio.wait_for(bridge.receive(r),2)
        r2,w2=await self.connect(); self.assertEqual(await asyncio.wait_for(r2.read(),2),b'')

if __name__ == '__main__': unittest.main()
