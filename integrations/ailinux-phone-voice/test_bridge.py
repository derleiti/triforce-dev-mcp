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
        for name in ('pin','ready','repeat','denied','error'):
            (self.prompts/(name+'.pcm')).write_bytes(bytes(320))
        self.patch = patch.object(bridge,'PROMPTS',self.prompts); self.patch.start()
        self.calls = []
        self.recognized = []
        def recognize(pcm):
            self.recognized.append(len(pcm)); return 'Testfrage'
        async def chat(history):
            self.calls.append(list(history)); return 'Testantwort'
        async def speak(text):
            return bytes(320)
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
    async def send_pin(self, pin):
        r,w = await self.connect(); w.write(bridge.packet(1,uuid.uuid4().bytes)); await w.drain()
        self.assertEqual((await asyncio.wait_for(bridge.receive(r),2))[0],16)
        w.write(b''.join(bridge.packet(3,d.encode()) for d in pin+'#')); await w.drain()
        self.assertEqual((await asyncio.wait_for(bridge.receive(r),2))[0],16)
        return r,w
    async def test_invalid_pin(self):
        r,w=await self.send_pin('00000000'); self.assertEqual(await asyncio.wait_for(r.read(),2),b'')
        self.assertEqual(self.calls,[]); self.assertEqual(len(self.bridge.failures),1)
    async def test_valid_pin_voice_roundtrip(self):
        r,w=await self.send_pin('12345678'); await asyncio.sleep(.08)
        speech=(b'\x00\x10'*160); silence=bytes(320)
        w.write(b''.join(bridge.packet(16,data) for data in [speech]*25+[silence]*46)); await w.drain()
        self.assertEqual((await asyncio.wait_for(bridge.receive(r),3))[0],16)
        self.assertEqual(len(self.recognized),1); self.assertEqual(self.calls[0][-1]['content'],'Testfrage')
        w.write(bridge.packet(0)); await w.drain()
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
