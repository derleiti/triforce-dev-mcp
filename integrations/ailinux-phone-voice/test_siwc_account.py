"""Offline protocol, storage, inference and owner authorization tests."""
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch, AsyncMock
from urllib.parse import parse_qs,urlsplit,urlencode
import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
import siwc_account as a
import phone_siwc as p

CID='oaiapp_offline_test'
SUB='synthetic-test-subject'

class ProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        cls.jwk=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key()));cls.jwk.update(kid='offline-key',alg='RS256',use='sig')
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=a.Profiles(Path(self.tmp.name)/'state');self.host=self.store.host_id()
    def tearDown(self): self.tmp.cleanup()
    def token(self,**changes):
        now=int(time.time());claims={'iss':a.ISSUER,'aud':CID,'sub':SUB,'iat':now,'exp':now+3600,'nonce':'synthetic-nonce','email':'test@example.invalid'};claims.update(changes)
        return jwt.encode(claims,self.key,algorithm='RS256',headers={'kid':'offline-key'})
    def http(self,handler=None):
        def handle(req):
            if str(req.url)==a.JWKS:return httpx.Response(200,json={'keys':[self.jwk]})
            if handler:return handler(req)
            self.fail('unexpected network request')
        return httpx.Client(transport=httpx.MockTransport(handle),trust_env=False)
    def record(self,**changes):
        value={'issuer':a.ISSUER,'subject':SUB,'client_id':CID,'email':'test@example.invalid','scopes':sorted(a.PLAN_SCOPES),'access_token':'synthetic-access','refresh_token':'synthetic-refresh','expires_at':time.time()+3600,'session_id':'synthetic-session','model':None};value.update(changes);return value
    def test_pkce_host_and_callback(self):
        self.assertEqual(self.host,a.Profiles(self.store.path).host_id())
        self.assertNotEqual(self.host,a.Profiles(Path(self.tmp.name)/'other').host_id())
        url,state,nonce,verifier=a.authorization(self.host,'http://127.0.0.1:1455/auth/callback')
        q=parse_qs(urlsplit(url).query);self.assertEqual(q['client_id'],['dynamic_agent_client']);self.assertEqual(q['ext_agent_host_id'],[self.host]);self.assertEqual(q['scope'][0],a.SCOPES)
        self.assertEqual(q['code_challenge'][0],base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('='))
        query=urlencode({'state':state,'client_id':CID,'code':'test-code'});self.assertEqual(a.parse_callback(query,state),('test-code',CID))
        for bad in (query+'&state=another',query.replace(state,'wrong'),query.replace(CID,'dynamic_agent_client'),urlencode({'state':state,'error':'access_denied'})):
            with self.assertRaises(a.AccountError):a.parse_callback(bad,state)
        old=self.record();url,*_=a.authorization(self.host,'http://127.0.0.1:1455/auth/callback',old);q=parse_qs(urlsplit(url).query);self.assertEqual(q['client_id'],[CID]);self.assertNotIn('agent_name_hint',q);self.assertNotIn('id_token_hint',q)
        self.assertEqual(a.parse_callback(urlencode({'state':state,'code':'x'}),state,old),('x',CID))
        with self.assertRaises(a.AccountError):a.parse_callback(urlencode({'state':state,'code':'x','client_id':'oaiapp_other'}),state,old)
    def test_identity_validation_and_scopes(self):
        with self.http() as c:
            self.assertEqual(a.validate_id(c,self.token(),CID,'synthetic-nonce')['sub'],SUB)
            for change in ({'iss':'https://example.invalid'},{'aud':'oaiapp_wrong'},{'nonce':'wrong'},{'exp':int(time.time())-300},{'sub':'other','aud':[CID,'extra'],'azp':'extra'}):
                with self.assertRaises(a.AccountError):a.validate_id(c,self.token(**change),CID,'synthetic-nonce')
            other=rsa.generate_private_key(public_exponent=65537,key_size=2048);forged=jwt.encode(jwt.decode(self.token(),options={'verify_signature':False}),other,algorithm='RS256',headers={'kid':'offline-key'})
            with self.assertRaises(a.AccountError):a.validate_id(c,forged,CID,'synthetic-nonce')
            data={'id_token':self.token(),'access_token':'fake-access','refresh_token':'fake-refresh','expires_in':3600,'token_type':'Bearer','scope':'openid email'}
            with self.assertRaises(a.AccountError):a.token_record(c,data,CID,self.host,'synthetic-nonce')
            data['scope']=a.SCOPES;record=a.token_record(c,data,CID,self.host,'synthetic-nonce');self.assertEqual(record['subject'],SUB);self.assertTrue(record['session_id'])
    def test_profiles_permissions_and_isolation(self):
        first=self.store.save(self.record(),True);second=self.store.save(self.record(client_id='oaiapp_other'),False)
        self.assertNotEqual(first,second);self.assertEqual(self.store.active_id(),first);self.assertEqual(len(self.store.list()),2)
        path=self.store.record_path(first);self.assertEqual(path.stat().st_mode&0o777,0o600);path.chmod(0o644)
        with self.assertRaises(a.AccountError):self.store.get(first)
        path.chmod(0o600);path.unlink();path.symlink_to(self.store.record_path(second))
        with self.assertRaises(OSError):self.store.get(first)
    def test_refresh_rotates_and_preserves_scopes(self):
        ident=self.store.save(self.record(expires_at=time.time()-1),True)
        def handler(req):
            self.assertEqual(str(req.url),a.TOKEN);data=parse_qs(req.content.decode());self.assertEqual(data['client_id'],[CID]);self.assertEqual(data['grant_type'],['refresh_token']);self.assertNotIn('scope',data)
            return httpx.Response(200,json={'access_token':'rotated-access','refresh_token':'rotated-refresh','token_type':'Bearer','expires_in':3600})
        with self.http(handler) as c:record=a.access(self.store,c)
        self.assertEqual(record['refresh_token'],'rotated-refresh');self.assertEqual(self.store.get(ident)['access_token'],'rotated-access');self.assertEqual(set(record['scopes']),a.PLAN_SCOPES)
        self.assertEqual(record['session_id'],'synthetic-session')
    def test_model_selection_and_stream_contract(self):
        rec=self.record();events=[{'type':'response.output_text.delta','delta':'Hallo '},{'type':'response.output_text.delta','delta':'Nova'},{'type':'response.completed'}]
        def handler(req):
            self.assertEqual(req.headers['Authorization'],'Bearer synthetic-access')
            if req.url.path=='/v1/models':return httpx.Response(200,json={'models':[{'slug':'gpt-6.2-sol','display_name':'GPT-6.2','visibility':'list'},{'slug':'hidden','display_name':'hidden','visibility':'hidden'}]})
            self.assertEqual(str(req.url),a.RESOURCE+'/responses');body=json.loads(req.content);self.assertFalse(body['store']);self.assertTrue(body['stream']);self.assertEqual(body['model'],'gpt-6.2-sol');self.assertNotIn('max_output_tokens',body);self.assertNotIn('temperature',body);self.assertEqual(body['instructions'],'test')
            return httpx.Response(200,text=''.join('data: '+json.dumps(e)+'\n\n' for e in events))
        with self.http(handler) as c:
            models=a.catalog(c,rec);self.assertEqual(models,[('gpt-6.2-sol','GPT-6.2')]);self.assertEqual(a.selected_model(rec,models),'gpt-6.2-sol');self.assertEqual(a.stream_answer(c,rec,'gpt-6.2-sol','test',[{'role':'user','content':'test'}]),'Hallo Nova')
            for terminal in (None,{'type':'response.failed','response':{'error':{'code':'subscription_sharing_usage_limit_exceeded'}}},{'type':'response.incomplete'}):
                events[:]=[{'type':'response.output_text.delta','delta':'partial'}]+([terminal] if terminal else [])
                with self.assertRaises(a.AccountError):a.stream_answer(c,rec,'gpt-6.2-sol','test',[])
            with self.assertRaises(a.AccountError):a.stream_answer(c,rec,'gpt-6.2-sol','test',[],lambda:False)
    def test_logout_clears_credentials_on_network_failure(self):
        ident=self.store.save(self.record(),True)
        with patch.object(a,'client',side_effect=httpx.ConnectError('offline')):self.assertFalse(a.logout(self.store))
        self.assertIsNone(self.store.active());self.assertNotIn('refresh_token',self.store.get(ident));self.assertNotIn('access_token',self.store.get(ident))

class GateTests(unittest.IsolatedAsyncioTestCase):
    async def test_unapproved_or_disabled_never_reads_account(self):
        approval=unittest.mock.Mock();approval.authorized.return_value=False
        with patch.dict(os.environ,{'TRIFORCE_PHONE_SIWC_ENABLED':'1'}),patch.object(p,'Profiles') as store,patch.object(p,'phone_answer') as call:
            self.assertEqual(await p.owner_answer(approval,'synthetic','test',[]),('disabled',None));store.assert_not_called();call.assert_not_called()
        approval.authorized.return_value=True
        with patch.dict(os.environ,{'TRIFORCE_PHONE_SIWC_ENABLED':'0'}),patch.object(p,'Profiles') as store:
            self.assertEqual(await p.owner_answer(approval,'synthetic','test',[]),('disabled',None));store.assert_not_called()
    async def test_connected_account_failure_does_not_return_private_answer(self):
        approval=unittest.mock.Mock();approval.authorized.return_value=True
        with patch.dict(os.environ,{'TRIFORCE_PHONE_SIWC_ENABLED':'1'}),patch.object(p,'Profiles') as store,patch.object(p,'phone_answer',side_effect=a.AccountError('offline')):
            store.return_value.active.return_value={'refresh_token':'synthetic','scopes':list(a.PLAN_SCOPES)}
            self.assertEqual(await p.owner_answer(approval,'synthetic','test',[]),('unavailable',None))

if __name__=='__main__':unittest.main()
