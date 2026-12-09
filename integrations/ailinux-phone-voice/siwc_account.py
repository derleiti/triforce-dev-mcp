"""Private Nova phone profile using the documented Sign in with ChatGPT OSS flow.

No ChatGPT passwords, browser cookies, Codex credentials or private endpoints.
Run sign-in interactively as the owner. Never log token or callback contents.
"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import hmac
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid
import webbrowser

import httpx
import jwt

ISSUER = 'https://auth.openai.com'
DISCOVERY = ISSUER + '/.well-known/openid-configuration'
AUTHORIZE = ISSUER + '/api/accounts/authorize'
TOKEN = ISSUER + '/api/accounts/oauth/token'
JWKS = ISSUER + '/.well-known/jwks.json'
REVOKE = ISSUER + '/api/accounts/oauth/revoke'
RESOURCE = 'https://api.openai.com/v1'
APP_NAME = 'AILinux TriForce Phone'
SCOPES = 'openid profile email offline_access resource.invoke chatgpt.tokens.use.direct'
PLAN_SCOPES = {'resource.invoke', 'chatgpt.tokens.use.direct'}
DEFAULT_STATE = Path('/var/lib/triforce-phone-siwc')
USAGE_URL = 'https://chatgpt.com/settings/usage'
CLIENT_ID_PATTERN = re.compile(r'oaiapp_[A-Za-z0-9_-]{1,256}\Z')
MODEL_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z')
PROFILE_PATTERN = re.compile(r'[a-f0-9]{64}\Z')


class AccountError(Exception):
    """Only fixed, non-sensitive error messages may escape this module."""


def secure_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise AccountError('Private credential directory must be owned by this user and mode 0700.')
    return path


def read_record(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > 256000:
            raise AccountError('Unsafe credential record.')
        with os.fdopen(fd, 'r') as stream:
            fd = -1
            data = json.load(stream)
        if not isinstance(data, dict):
            raise AccountError('Invalid credential record.')
        return data
    except (ValueError, UnicodeError) as exc:
        raise AccountError('Invalid credential record.') from exc
    finally:
        if fd >= 0: os.close(fd)


def write_record(path, value):
    fd, tmp = tempfile.mkstemp(prefix='.siwc-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def profile_id(client_id, subject):
    if not isinstance(client_id, str) or not CLIENT_ID_PATTERN.fullmatch(client_id) or not isinstance(subject,str) or not subject:
        raise AccountError('Invalid account registration identity.')
    return hashlib.sha256((client_id+'\0'+subject).encode()).hexdigest()


class Profiles:
    def __init__(self, path=DEFAULT_STATE):
        self.path=secure_dir(Path(path))
        self.records=secure_dir(self.path/'profiles')

    @contextlib.contextmanager
    def lock(self):
        fd=os.open(self.path/'lock', os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_CLOEXEC, 0o600)
        try:
            st=os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise AccountError('Unsafe account lock.')
            deadline=time.monotonic()+8
            while True:
                try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB); break
                except BlockingIOError:
                    if time.monotonic()>=deadline: raise AccountError('Account operation busy.')
                    time.sleep(.05)
            yield
        finally: os.close(fd)

    def host_id(self):
        with self.lock():
            path=self.path/'host.json'; rec=read_record(path)
            if rec is None:
                rec={'ext_agent_host_id':'urn:uuid:'+str(uuid.uuid4())}; write_record(path,rec)
            value=rec.get('ext_agent_host_id','')
            try:
                if 'urn:uuid:'+str(uuid.UUID(value.removeprefix('urn:uuid:'))) != value: raise ValueError()
            except (ValueError,AttributeError): raise AccountError('Invalid host identifier.')
            return value

    def record_path(self, ident):
        if not isinstance(ident,str) or not PROFILE_PATTERN.fullmatch(ident): raise AccountError('Invalid profile selection.')
        return self.records/(ident+'.json')

    def get(self, ident):
        rec=read_record(self.record_path(ident))
        if rec is None: raise AccountError('Selected account does not exist.')
        if profile_id(rec.get('client_id'),rec.get('subject'))!=ident or rec.get('issuer')!=ISSUER:
            raise AccountError('Account registration identity mismatch.')
        return rec

    def active_id(self):
        rec=read_record(self.path/'active.json')
        return rec.get('profile') if rec else None

    def save(self, rec, select=False):
        ident=profile_id(rec.get('client_id'),rec.get('subject'))
        write_record(self.record_path(ident),rec)
        if select: write_record(self.path/'active.json',{'profile':ident})
        return ident

    def active(self):
        ident=self.active_id()
        return self.get(ident) if ident else None

    def list(self):
        return [(p.stem,self.get(p.stem)) for p in sorted(self.records.glob('*.json')) if PROFILE_PATTERN.fullmatch(p.stem)]


def client(timeout=8):
    return httpx.Client(timeout=timeout,follow_redirects=False,trust_env=False)


def response_json(response):
    if response.status_code != 200: raise AccountError('OpenAI request unsuccessful (HTTP '+str(response.status_code)+').')
    try: data=response.json()
    except ValueError: raise AccountError('Invalid OpenAI response.')
    if not isinstance(data,dict): raise AccountError('Invalid OpenAI response.')
    return data


def discovery(http):
    doc=response_json(http.get(DISCOVERY))
    for key,expected in [('issuer',ISSUER),('authorization_endpoint',AUTHORIZE),('token_endpoint',TOKEN),('jwks_uri',JWKS),('revocation_endpoint',REVOKE)]:
        if doc.get(key)!=expected: raise AccountError('Unexpected OpenID configuration; update the application before continuing.')
    if 'RS256' not in doc.get('id_token_signing_alg_values_supported',[]): raise AccountError('Unsupported identity-token signing algorithm.')
    return doc


def validate_id(http, token, client_id, nonce=None, subject=None):
    if not isinstance(token,str) or len(token)>32000: raise AccountError('Invalid identity token.')
    try:
        header=jwt.get_unverified_header(token)
        if header.get('alg')!='RS256' or not isinstance(header.get('kid'),str): raise ValueError()
        keys=response_json(http.get(JWKS)).get('keys',[])
        matches=[k for k in keys if k.get('kid')==header['kid'] and k.get('kty')=='RSA' and k.get('use','sig')=='sig' and k.get('alg','RS256')=='RS256']
        if len(matches)!=1: raise ValueError()
        key=jwt.PyJWK.from_dict(matches[0],algorithm='RS256').key
        claims=jwt.decode(token,key,algorithms=['RS256'],audience=client_id,issuer=ISSUER,leeway=30,
                          options={'require':['iss','aud','exp','sub','iat']})
        audience=claims['aud']
        if (isinstance(audience,list) and len(audience)>1 and claims.get('azp')!=client_id) or ('azp' in claims and claims['azp']!=client_id): raise ValueError()
        if nonce is not None and (not isinstance(claims.get('nonce'),str) or not hmac.compare_digest(claims['nonce'],nonce)): raise ValueError()
        if subject is not None and claims['sub']!=subject: raise ValueError()
        if not isinstance(claims['sub'],str) or not claims['sub']: raise ValueError()
        return claims
    except (jwt.PyJWTError,ValueError,KeyError,TypeError) as exc:
        raise AccountError('OpenAI identity verification failed.') from exc


def authorization(host_id, redirect, saved=None):
    state=secrets.token_urlsafe(32); nonce=secrets.token_urlsafe(32); verifier=secrets.token_urlsafe(64)
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    params={'client_id':saved['client_id'] if saved else 'dynamic_agent_client','ext_agent_host_id':host_id,
            'response_type':'code','redirect_uri':redirect,'scope':SCOPES,'resource':RESOURCE,
            'state':state,'nonce':nonce,'code_challenge_method':'S256','code_challenge':challenge}
    if not saved: params['agent_name_hint']=APP_NAME
    return AUTHORIZE+'?'+urlencode(params),state,nonce,verifier


def parse_callback(query, expected_state, saved=None):
    values=parse_qs(query,keep_blank_values=True,max_num_fields=16)
    if any(len(v)!=1 for v in values.values()): raise AccountError('Invalid authorization callback.')
    data={k:v[0] for k,v in values.items()}
    if not hmac.compare_digest(data.get('state',''),expected_state): raise AccountError('Authorization state mismatch.')
    if 'error' in data: raise AccountError('ChatGPT authorization was not granted.')
    cid=data.get('client_id',saved['client_id'] if saved else '')
    if not CLIENT_ID_PATTERN.fullmatch(cid) or (saved and cid!=saved['client_id']): raise AccountError('Missing or mismatched issued OAuth client ID.')
    code=data.get('code','')
    if not code or len(code)>8192: raise AccountError('Invalid authorization code.')
    return code,cid


class Callback(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        parsed=urlsplit(self.path)
        if parsed.path!='/auth/callback' or parsed.netloc or self.headers.get('Host')!=self.server.expected_host:
            self.send_error(404); return
        try:
            self.server.result=parse_callback(parsed.query,self.server.state,self.server.saved)
            body=b'Authorization received. Return to your AILinux terminal. No token is shown here.'
            status=200
        except (AccountError,ValueError):
            body=b'Invalid or denied authorization. Return to the terminal.'; status=400
            # A request without valid state must not terminate the attempt.
            try:
                q=parse_qs(parsed.query,max_num_fields=16)
                if q.get('state')==[self.server.state]: self.server.error=True
            except ValueError: pass
        self.send_response(status)
        self.send_header('Content-Type','text/plain; charset=utf-8'); self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy','no-referrer'); self.send_header('Content-Security-Policy',"default-src 'none'")
        self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)


def safe_label(value):
    return ''.join(c for c in value[:160] if c.isprintable()) if isinstance(value,str) and value else '(verified account)'

def token_record(http, data, cid, host_id, nonce, saved=None):
    claims=validate_id(http,data.get('id_token'),cid,nonce,saved.get('subject') if saved else None)
    scopes=data.get('scope','').split() if isinstance(data.get('scope'),str) else []
    if not PLAN_SCOPES.issubset(scopes): raise AccountError('Identity authorized, but ChatGPT plan usage was not granted.')
    if data.get('token_type','').lower()!='bearer': raise AccountError('Unsupported token type.')
    for name in ('access_token','refresh_token'):
        if not isinstance(data.get(name),str) or not data[name] or len(data[name])>32000: raise AccountError('Required renewable session not granted.')
    expires=data.get('expires_in')
    if not isinstance(expires,(int,float)) or not 1<=expires<=86400*31: raise AccountError('Invalid token expiry.')
    return {'issuer':ISSUER,'subject':claims['sub'],'email':claims.get('email',''),'client_id':cid,
            'ext_agent_host_id':host_id,'id_token':data['id_token'],'access_token':data['access_token'],
            'refresh_token':data['refresh_token'],'scopes':scopes,'expires_at':time.time()+expires,
            'model':saved.get('model') if saved else None, 'session_id':str(uuid.uuid4())}


def login(store, port=1455, open_browser=True, profile=None, new=False):
    host=store.host_id()
    with store.lock():
        ident=profile if profile else (None if new else store.active_id())
        saved=store.get(ident) if ident else None
    with client() as http:
        discovery(http)
        with http_server(port) as server:
            redirect='http://127.0.0.1:'+str(server.server_port)+'/auth/callback'
            url,server.state,nonce,verifier=authorization(host,redirect,saved)
            server.saved=saved; server.result=None; server.error=False; server.expected_host='127.0.0.1:'+str(server.server_port); server.timeout=.5
            print('Continue with ChatGPT — '+APP_NAME,flush=True)
            print('Approve plan usage only if you want this private phone agent to use it.',flush=True)
            print('Manage usage: '+USAGE_URL,flush=True)
            # Never include an ID-token hint or other credential in the printed URL.
            print(url,flush=True)
            if open_browser: webbrowser.open(url)
            deadline=time.monotonic()+300
            while server.result is None and not server.error and time.monotonic()<deadline: server.handle_request()
            if server.result is None: raise AccountError('Sign-in denied or timed out. Existing account unchanged.')
            code,cid=server.result
        data=response_json(http.post(TOKEN,data={'grant_type':'authorization_code','client_id':cid,'code':code,
                                  'code_verifier':verifier,'redirect_uri':redirect,'resource':RESOURCE}))
        rec=token_record(http,data,cid,host,nonce,saved)
        with store.lock(): ident=store.save(rec,select=True)
    print('Connected account:',safe_label(rec.get('email')))
    print('Profile:',ident)
    print('ChatGPT plan usage authorized. Select a model using the models/model commands.')


class LoopbackServer(http.server.HTTPServer):
    def get_request(self):
        conn,addr=super().get_request()
        conn.settimeout(3)
        return conn,addr

def http_server(port):
    return LoopbackServer(('127.0.0.1',port),Callback)


def access(store,http):
    with store.lock():
        rec=store.active()
        if not rec or not PLAN_SCOPES.issubset(rec.get('scopes',[])) or not rec.get('refresh_token') or not rec.get('access_token'):
            raise AccountError('No connected ChatGPT plan account.')
        expires_at=rec.get('expires_at',0)
        if isinstance(expires_at,(int,float)) and expires_at>time.time()+90: return rec
        data=response_json(http.post(TOKEN,data={'grant_type':'refresh_token','client_id':rec['client_id'],
                            'refresh_token':rec['refresh_token'],'resource':RESOURCE}))
        scope=data.get('scope',' '.join(rec['scopes']))
        scopes=scope.split() if isinstance(scope,str) else []
        if not PLAN_SCOPES.issubset(scopes): raise AccountError('ChatGPT plan permission no longer granted.')
        expires=data.get('expires_in'); token=data.get('access_token'); refresh=data.get('refresh_token',rec['refresh_token'])
        if data.get('token_type','').lower()!='bearer' or not isinstance(expires,(int,float)) or not 1<=expires<=86400*31 or not isinstance(token,str) or not token or len(token)>32000 or not isinstance(refresh,str) or not refresh or len(refresh)>32000:
            raise AccountError('Invalid refreshed session.')
        if data.get('id_token'):
            validate_id(http,data['id_token'],rec['client_id'],subject=rec['subject']); rec['id_token']=data['id_token']
        rec.update(access_token=token,refresh_token=refresh,scopes=scopes,expires_at=time.time()+expires)
        store.save(rec); return rec


def bearer(rec): return {'Authorization':'Bearer '+rec['access_token']}


def catalog(http,rec):
    data=response_json(http.get(RESOURCE+'/models',headers=bearer(rec)))
    models=[]
    entries=data.get('models',[])
    if not isinstance(entries,list): raise AccountError('Invalid account model catalog.')
    for m in entries:
        if not isinstance(m,dict) or m.get('visibility')!='list': continue
        slug=m.get('slug'); name=m.get('display_name')
        if isinstance(slug,str) and MODEL_PATTERN.fullmatch(slug) and isinstance(name,str): models.append((slug,name))
    if not models: raise AccountError('No eligible models returned by the ChatGPT account.')
    return models


def selected_model(rec,models):
    available={s for s,_ in models}
    if rec.get('model') in available: return rec['model']
    if rec.get('model'): raise AccountError('Selected ChatGPT model unavailable; choose an available model.')
    for prefer in ('gpt-6.2-sol','gpt-6.2','gpt-6.1-sol'):
        if prefer in available: return prefer
    raise AccountError('Select an eligible ChatGPT model before using the phone.')


def stream_answer(http,rec,model,instructions,messages,allowed=lambda:True):
    if not allowed(): raise AccountError('Local owner approval expired.')
    request={'model':model,'instructions':instructions,'input':messages,'store':False,'stream':True}
    result=[]; count=0; complete=False; deadline=time.monotonic()+23
    with http.stream('POST',RESOURCE+'/responses',headers=bearer(rec),json=request) as response:
        if response.status_code!=200: raise AccountError('ChatGPT plan request unavailable (HTTP '+str(response.status_code)+').')
        for line in response.iter_lines():
            if not allowed() or time.monotonic()>deadline: raise AccountError('ChatGPT response stopped.')
            if not line.startswith('data:'): continue
            value=line[5:].strip()
            if not value or value=='[DONE]': continue
            if len(value)>512000: raise AccountError('ChatGPT event exceeds limit.')
            try: event=json.loads(value)
            except ValueError: raise AccountError('Invalid ChatGPT response event.')
            if not isinstance(event,dict): raise AccountError('Invalid ChatGPT response event.')
            typ=event.get('type')
            if typ=='response.output_text.delta':
                delta=event.get('delta','')
                if not isinstance(delta,str): raise AccountError('Invalid text response.')
                count+=len(delta)
                if count>8000: raise AccountError('ChatGPT response too long for phone.')
                result.append(delta)
            elif typ=='response.completed': complete=True; break
            elif typ in ('response.failed','response.incomplete','error','response.cancelled'):
                err=(event.get('response') or {}).get('error') or event.get('error') or {}
                code=err.get('code','') if isinstance(err,dict) else ''
                if code in ('subscription_sharing_usage_limit_exceeded','subscription_sharing_usage_unavailable'):
                    raise AccountError('ChatGPT plan usage unavailable. Manage limits in ChatGPT settings.')
                raise AccountError('ChatGPT response did not complete.')
    if not complete or not result or not allowed(): raise AccountError('ChatGPT response did not complete.')
    return ''.join(result).strip()[:1000]


def phone_answer(instructions,messages,allowed,store_path=DEFAULT_STATE):
    # Authorization comes only from the local approval checker, not model input.
    if not allowed(): raise AccountError('Owner approval required.')
    with client(timeout=7) as http:
        store=Profiles(store_path); rec=access(store,http)
        if not allowed(): raise AccountError('Owner approval expired.')
        model=selected_model(rec,catalog(http,rec))
        if not allowed(): raise AccountError('Owner approval expired.')
        ident=profile_id(rec['client_id'],rec['subject'])
        def session_allowed():
            if not allowed() or store.active_id()!=ident: return False
            current=store.get(ident)
            return bool(current.get('refresh_token') and current.get('session_id')==rec.get('session_id'))
        return stream_answer(http,rec,model,instructions,messages,session_allowed)


def logout(store):
    with store.lock():
        rec=store.active()
        if not rec: return True
        confirmed=False
        if rec.get('refresh_token'):
            try:
                with client() as http:
                    discovery(http)
                    for attempt in range(2):
                        try:
                            status=http.post(REVOKE,data={'token':rec['refresh_token'],'token_type_hint':'refresh_token','client_id':rec['client_id']}).status_code
                            confirmed=status==200
                            if status<500: break
                        except httpx.HTTPError: pass
                        if attempt==0: time.sleep(.3)
            except (httpx.HTTPError,AccountError): pass
        else: confirmed=True
        for key in ('access_token','refresh_token','id_token','expires_at','scopes','session_id'): rec.pop(key,None)
        store.save(rec); (store.path/'active.json').unlink(missing_ok=True)
        return confirmed


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state',type=Path,default=DEFAULT_STATE)
    sub=parser.add_subparsers(dest='action',required=True)
    p=sub.add_parser('login');p.add_argument('--port',type=int,default=1455);p.add_argument('--no-browser',action='store_true');selection=p.add_mutually_exclusive_group();selection.add_argument('--profile');selection.add_argument('--new',action='store_true')
    for name in ('status','models','accounts','logout','host-init','test'):sub.add_parser(name)
    sub.add_parser('model').add_argument('slug')
    sub.add_parser('select').add_argument('profile')
    args=parser.parse_args();store=Profiles(args.state)
    if args.action=='login':login(store,args.port,not args.no_browser,args.profile,args.new)
    elif args.action=='host-init': store.host_id(); print('Stable local host ID initialized.')
    elif args.action=='status':
        with store.lock(): rec=store.active()
        print('Connected account:',safe_label(rec.get('email')) if rec else 'not connected')
        print('ChatGPT plan usage:', 'permission saved (live access not checked)' if rec and PLAN_SCOPES.issubset(rec.get('scopes',[])) and rec.get('refresh_token') else 'not authorized')
        print('Selected model:',(rec.get('model') or 'preferred eligible model') if rec else 'none')
        print('Manage usage:',USAGE_URL)
    elif args.action=='accounts':
        with store.lock():
            for ident,rec in store.list():print(ident,safe_label(rec.get('email')), 'active' if ident==store.active_id() else '')
    elif args.action=='select':
        with store.lock():store.get(args.profile);write_record(store.path/'active.json',{'profile':args.profile})
        print('Account selected.');print('Manage usage:',USAGE_URL)
    elif args.action in ('models','model'):
        with client() as http:
            rec=access(store,http); models=catalog(http,rec)
            if args.action=='models':
                for slug,name in models:print(slug,safe_label(name))
            else:
                if args.slug not in {s for s,_ in models}:raise AccountError('Model not available to the selected ChatGPT account.')
                with store.lock():
                    latest=store.active()
                    if not latest or (latest['client_id'],latest['subject'])!=(rec['client_id'],rec['subject']):raise AccountError('Active account changed.')
                    latest['model']=args.slug;store.save(latest)
                print('Model selected:',args.slug)
    elif args.action=='test':
        with client() as http:
            rec=access(store,http); model=selected_model(rec,catalog(http,rec))
            answer=stream_answer(http,rec,model,'Reply briefly with the requested test phrase.',[{'role':'user','content':'Say exactly: AILinux test OK'}])
        print('Model:',model);print('Synthetic response:',answer)
    elif args.action=='logout':
        print('Disconnected locally. '+('Remote session revoked.' if logout(store) else 'Remote revocation not confirmed; disconnect the app in ChatGPT settings.'))


if __name__=='__main__':
    try: main()
    except AccountError as exc: print(str(exc),file=sys.stderr);sys.exit(1)
    except (httpx.HTTPError,OSError,ValueError,KeyboardInterrupt): print('Account operation failed or cancelled. No credentials were printed.',file=sys.stderr);sys.exit(1)
