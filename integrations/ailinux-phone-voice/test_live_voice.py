import asyncio
import base64
import os
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch, AsyncMock
import numpy as np
import live_voice as live
from phone_admin import Approval, atomic_json
from support_scope import diagnostics, unit_state

class AuthorizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.path=Path(self.tmp.name)
        self.approval=Approval(self.path); self.call='call-one'
    async def asyncTearDown(self): self.tmp.cleanup()
    async def test_caller_match_not_authorization(self):
        req=self.approval.begin(self.call)
        self.assertFalse(self.approval.authorized(self.call))
        self.assertFalse(self.approval.approve('guessed'))
        self.assertTrue(self.approval.approve(req['challenge']))
        self.assertTrue(self.approval.authorized(self.call))
        self.assertFalse(self.approval.authorized('another-call'))
        self.approval.revoke(); self.assertFalse(self.approval.authorized(self.call))
    async def test_old_grant_cannot_unlock_new_call(self):
        req=self.approval.begin(self.call); self.assertTrue(self.approval.approve(req['challenge']))
        self.approval.begin('new'); atomic_json(self.approval.grant,req)
        self.assertFalse(self.approval.authorized('new'))
        self.assertFalse(self.approval.approve(req['challenge']))
    async def test_expired_or_insecure_grant_rejected(self):
        req=self.approval.begin(self.call); self.approval.approve(req['challenge'])
        self.approval.grant.chmod(0o644); self.assertFalse(self.approval.authorized(self.call))
        req['expires']=time.time()-1
        atomic_json(self.approval.request,req); atomic_json(self.approval.grant,req)
        self.assertFalse(self.approval.authorized(self.call)); self.assertFalse(self.approval.approve(req['challenge']))
    async def test_private_status_requires_approval(self):
        req=self.approval.begin(self.call)
        with patch('support_scope.health',return_value='erreichbar'),patch('support_scope.unit_state',new_callable=AsyncMock) as units:
            units.return_value='active'
            public=await diagnostics(self.approval,self.call)
            units.assert_not_awaited(); self.assertNotIn('Systemplatte',public)
            self.approval.approve(req['challenge'])
            private=await diagnostics(self.approval,self.call)
            self.assertIn('Systemplatte',private); self.assertEqual(units.await_count,5)
            self.approval.revoke(); await diagnostics(self.approval,self.call)
            self.assertEqual(units.await_count,5)
        with self.assertRaises(ValueError): await unit_state('anything-else.service')
    async def test_budget_persists_and_fails_closed(self):
        p=self.path/'budget.json'; budget=live.Budget(p)
        for _ in range(live.CALL_LIMIT): self.assertTrue(budget.reserve())
        self.assertFalse(live.Budget(p).reserve())
        atomic_json(p,{'calls':[time.time()-live.WINDOW-1]*live.CALL_LIMIT})
        self.assertTrue(budget.reserve()); p.write_text('broken'); self.assertFalse(budget.reserve())

class AudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_resampling_and_chunk_boundaries(self):
        samples=np.array([-30000,-1000,0,1000,30000],dtype='<i2').tobytes()
        up=live.pcm_up(samples); self.assertEqual(len(up),len(samples)*2)
        down=live.Downsampler(); split=b''.join(down.convert(up[i:i+3]) for i in range(0,len(up),3))
        self.assertEqual(split,live.Downsampler().convert(up)); self.assertEqual(len(split),len(samples))
        self.assertEqual(live.pcm_up(bytes(320)),bytes(640))
    async def test_live_start_uses_documented_schema(self):
        ws=AsyncMock(); ws.receive_json.return_value={'type':'session.started'}
        await live.live_connect(ws)
        event=ws.send_json.call_args.args[0]
        self.assertEqual(event['type'],'session.start'); self.assertEqual(event['session']['model'],'gpt-live-1.1')
        self.assertEqual(event['session']['audio']['format'],{'type':'audio/pcm','rate':16000})
        ws.receive_json.return_value={'type':'error','error':{'message':'untrusted'}}
        with self.assertRaises(RuntimeError): await live.live_connect(ws)
    async def test_public_fallback_protocol(self):
        async def fake_public(reader,writer):
            from bridge import receive,packet
            kind,data=await receive(reader); self.assertEqual(kind,1); self.assertEqual(len(data),16)
            writer.write(packet(16,b'\x01\x00'*160)+packet(0)); await writer.drain(); writer.close(); await writer.wait_closed()
        server=await asyncio.start_server(fake_public,'127.0.0.1',0)
        port=server.sockets[0].getsockname()[1]; original=asyncio.open_connection
        async def redirect(host,requested,*args,**kwargs):
            self.assertEqual((host,requested),('127.0.0.1',9019)); return await original(host,port,*args,**kwargs)
        call=live.PhoneCall(None,None)
        async def drain():
            while not call.ended.is_set():
                if call.output: self.assertEqual(bytes(call.output),b'\x01\x00'*160); call.output.clear(); return
                await asyncio.sleep(.01)
        task=asyncio.create_task(drain())
        try:
            with patch('live_voice.asyncio.open_connection',side_effect=redirect): await asyncio.wait_for(call.fallback(uuid.uuid4().bytes),3)
            await task
        finally:
            task.cancel(); server.close(); await server.wait_closed()

if __name__=='__main__': unittest.main()
