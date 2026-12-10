import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from fastapi import HTTPException
import phone_nim as nim
from phone_admin import atomic_json

MSG=[{'role':'system','content':'Nur Testdaten.'},{'role':'user','content':'Testfrage'}]

def reply(text='Test OK',finish='stop',calls=None):
    return {'content':json.dumps({'answer':text}),'provider_diagnostics':{'finish_reason':finish},'tool_calls':calls or []}

class BudgetTests(unittest.TestCase):
    def test_persistent_limit_corruption_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            with patch.object(nim,'DAILY_ATTEMPTS',2):
                b=nim.Budget(path); self.assertTrue(b.reserve()); self.assertTrue(b.reserve());self.assertFalse(nim.Budget(path).reserve())
                atomic_json(path/'attempts.json',{'attempts':[time.time()-nim.WINDOW-1]*2});self.assertTrue(b.reserve())
                atomic_json(path/'attempts.json',{'attempts':['invalid']});self.assertFalse(b.reserve())
                (path/'attempts.json').unlink(); (path/'attempts.json').symlink_to('/nonexistent'); self.assertFalse(b.reserve())
                (path/'attempts.json').unlink();path.chmod(0o755);self.assertFalse(b.reserve())
    def test_answer_validation(self):
        self.assertEqual(nim.parse_answer(reply('  Test   OK  ')),'Test OK')
        for bad in (reply(finish='length'),reply(calls=[{}]),reply(''),reply('x'*801),{'content':'{"answer":"a","answer":"b"}','provider_diagnostics':{'finish_reason':'stop'}},{'content':'{"answer":"a","extra":1}','provider_diagnostics':{'finish_reason':'stop'}},None):
            with self.assertRaises((ValueError,TypeError)):nim.parse_answer(bad)
    def test_endpoint_restriction(self):
        for url,expected in [('https://integrate.api.nvidia.com/v1',True),('https://integrate.api.nvidia.com/v1/',True),('http://integrate.api.nvidia.com/v1',False),('https://example.invalid/v1',False),('https://integrate.api.nvidia.com:8443/v1',False),('https://integrate.api.nvidia.com:bad/v1',False),('https://integrate.api.nvidia.com/v1?x=y',False)]:
            with patch.object(nim,'get_settings',return_value=SimpleNamespace(nvidia_base_url=url)):
                self.assertEqual(nim.configured_endpoint(),expected)

class RoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.approval=Mock(); self.approval.is_candidate.return_value=True;self.approval.authorized.return_value=False
        self.budget=Mock();self.budget.reserve.return_value=True
        self.env=patch.dict(os.environ,{'TRIFORCE_PHONE_NIM_ENABLED':'1'}); self.env.start(); self.addCleanup(self.env.stop)
        self.endpoint=patch.object(nim,'configured_endpoint',return_value=True);self.endpoint.start();self.addCleanup(self.endpoint.stop)
    async def run_answer(self,private=False):
        return await nim.owner_answer(self.approval,'call',MSG,private=private,budget=self.budget)
    async def test_ultra_first_and_thinking_disabled_via_shared_provider(self):
        with patch.object(nim.provider_chat,'chat_completion',new_callable=AsyncMock,return_value=reply()) as send:
            self.assertEqual(await self.run_answer(),('nim-ultra','Test OK'));self.assertEqual(send.await_count,1)
            args,kw=send.call_args;self.assertEqual(args[1],nim.ULTRA);self.assertTrue(kw['nvidia_compact_json']);self.assertEqual(kw['max_tokens'],256);self.assertNotIn('tools',kw);self.assertIn('550B',args[2][0]['content']);self.assertEqual(len([m for m in args[2] if m['role']=='system']),1)
            self.budget.reserve.assert_called_once()
    async def test_fallback_on_incomplete_or_provider_error(self):
        for first in (reply(finish='length'),HTTPException(503)):
            with patch.object(nim.provider_chat,'chat_completion',new_callable=AsyncMock,side_effect=[first,reply('Lightning OK')]) as send:
                self.assertEqual(await self.run_answer(),('nim-lightning','Lightning OK')); self.assertEqual([x.args[1] for x in send.await_args_list],[nim.ULTRA,nim.LIGHTNING])
    async def test_account_wide_failure_does_not_retry(self):
        for status in (401,402,403,429):
            with patch.object(nim.provider_chat,'chat_completion',new_callable=AsyncMock,side_effect=HTTPException(status)) as send:
                self.assertEqual(await self.run_answer(),(None,None));self.assertEqual(send.await_count,1)
    async def test_public_and_private_denied_before_budget(self):
        with patch.object(nim.provider_chat,'chat_completion',new_callable=AsyncMock) as send:
            self.assertEqual(await self.run_answer(private=True),(None,None));self.approval.is_candidate.return_value=False
            self.assertEqual(await self.run_answer(),(None,None));self.budget.reserve.assert_not_called();send.assert_not_awaited()
    async def test_expired_grant_discards_answer(self):
        self.approval.authorized.return_value=True
        async def revoke(*args,**kwargs):
            self.approval.authorized.return_value=False;return reply()
        with patch.object(nim.provider_chat,'chat_completion',new_callable=AsyncMock,side_effect=revoke):
            self.assertEqual(await self.run_answer(private=True),(None,None))
    async def test_budget_and_disabled_gate(self):
        with patch.object(nim.provider_chat,'chat_completion',new_callable=AsyncMock) as send:
            self.budget.reserve.return_value=False;self.assertEqual(await self.run_answer(),(None,None))
            self.budget.reserve.reset_mock()
            with patch.dict(os.environ,{'TRIFORCE_PHONE_NIM_ENABLED':'0'}):self.assertEqual(await self.run_answer(),(None,None))
            self.budget.reserve.assert_not_called();send.assert_not_awaited()
    async def test_timeout_falls_back(self):
        async def slow(*args,**kwargs):
            if args[1]==nim.ULTRA:await asyncio.sleep(.2)
            return reply()
        with patch.object(nim,'ROUTES',((nim.ULTRA,'nim-ultra',.01),(nim.LIGHTNING,'nim-lightning',1))),patch.object(nim.provider_chat,'chat_completion',new_callable=AsyncMock,side_effect=slow):
            self.assertEqual(await self.run_answer(),('nim-lightning','Test OK'))

class ChatIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_scope_and_private_fallback(self):
        import chat
        approval=Mock();approval.is_candidate.return_value=False;approval.authorized.return_value=False
        history=[{'role':'user','content':'synthetic'}]
        with patch.dict(os.environ,{'TRIFORCE_PHONE_NIM_ENABLED':'1'}),patch.object(chat,'Approval',return_value=approval),patch.object(chat,'diagnostics',new_callable=AsyncMock,return_value='Test health'),patch.object(nim,'owner_answer',new_callable=AsyncMock,return_value=('nim-ultra','Test OK')) as send,patch.object(chat,'get_settings',return_value=SimpleNamespace(groq_api_key='synthetic-key')),patch.object(chat.phone_groq,'answer',new_callable=AsyncMock,return_value=('Test OK',None)) as groq:
            public=await chat.respond(history,'public');self.assertEqual(public['provider'],'groq');send.assert_not_awaited()
            approval.is_candidate.return_value=True; owner=await chat.respond(history,'owner');self.assertEqual(owner['provider'],'nim-ultra');self.assertFalse(owner['private']);self.assertEqual(groq.await_count,1)
            send.return_value=(None,None); fallback=await chat.respond(history,'owner');self.assertEqual(fallback['provider'],'groq');self.assertTrue(fallback['nim_fallback'])
            approval.authorized.return_value=True; denied=await chat.respond(history,'owner');self.assertEqual(denied['provider'],'local');self.assertEqual(groq.await_count,2);self.assertTrue(send.await_args.kwargs['private'])
            approval.authorized.return_value=False; before=send.await_count
            expired=await chat.respond([{'role':'user','content':'private synthetic','private':True}],'owner')
            self.assertEqual(expired['provider'],'local');self.assertEqual(groq.await_count,2);self.assertEqual(send.await_count,before)

if __name__=='__main__':unittest.main()
