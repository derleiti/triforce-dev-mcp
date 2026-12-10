import json
import unittest
from unittest.mock import patch, AsyncMock, Mock
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
import httpx
import phone_groq as g

MSG=[{'role':'user','content':'Synthetic test'}]
def reply(content='OK',finish='stop'):
    return {'choices':[{'finish_reason':finish,'message':{'content':content}}]}

class GroqTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_reply_and_documented_parameters(self):
        def handler(req):
            self.assertEqual(str(req.url),g.URL)
            data=json.loads(req.content);self.assertEqual(data['model'],g.MODEL)
            self.assertEqual(data['reasoning_effort'],'low');self.assertFalse(data['include_reasoning']);self.assertEqual(data['max_completion_tokens'],512)
            return httpx.Response(200,json=reply())
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(g.httpx,'AsyncClient',return_value=client):
            self.assertEqual(await g.answer('synthetic',MSG),('OK',None))
    async def test_transient_retry_and_no_auth_quota_retry(self):
        for status,n in ((503,2),(429,1),(401,1),(403,1),(402,1)):
            count=0
            def handler(req):
                nonlocal count
                count+=1
                return httpx.Response(status)
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
            with patch.object(g.httpx,'AsyncClient',return_value=client):
                self.assertEqual(await g.answer('synthetic',MSG),(None,'http_'+str(status)));self.assertEqual(count,n)
    async def test_empty_incomplete_and_malformed(self):
        for data,error in ((reply(''),'empty_answer'),(reply('partial','length'),'incomplete'),({'error':'synthetic'},'malformed')):
            client=httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(200,json=data)))
            with patch.object(g.httpx,'AsyncClient',return_value=client):self.assertEqual(await g.answer('synthetic',MSG),(None,error))
    async def test_private_grant_checked_before_request(self):
        with patch.object(g.httpx,'AsyncClient') as client:
            self.assertEqual(await g.answer('synthetic',MSG,allowed=lambda:False),(None,'revoked'));client.assert_not_called()
    async def test_revocation_prevents_retry(self):
        ok=True;count=0
        def handler(req):
            nonlocal ok,count
            ok=False;count+=1
            return httpx.Response(503)
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(g.httpx,'AsyncClient',return_value=client):self.assertEqual(await g.answer('synthetic',MSG,allowed=lambda:ok),(None,'revoked'))
        self.assertEqual(count,1)
    async def test_provider_failure_returns_local_retry(self):
        import chat
        from types import SimpleNamespace
        approval=Mock();approval.is_candidate.return_value=False;approval.authorized.return_value=False
        with patch.object(chat,'Approval',return_value=approval),patch.object(chat,'diagnostics',new_callable=AsyncMock,return_value='Synthetic health'),patch.object(chat,'get_settings',return_value=SimpleNamespace(groq_api_key='synthetic')),patch.object(g,'answer',new_callable=AsyncMock,return_value=(None,'http_503')):
            r=await chat.respond(MSG);self.assertEqual(r['provider'],'local');self.assertEqual(r['upstream_error'],'http_503');self.assertIn('noch einmal',r['text'])
if __name__=='__main__':unittest.main()
