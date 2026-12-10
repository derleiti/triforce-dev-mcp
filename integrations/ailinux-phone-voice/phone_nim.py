"""Bounded private phone routing through the existing TriForce NVIDIA provider."""
import asyncio
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import stat
import time
from urllib.parse import urlsplit

from fastapi import HTTPException
import httpx
from app.config import get_settings
from app.services.model_registry import ModelInfo
from app.services import provider_chat
from app.services.nvidia_free_endpoints import is_nvidia_build_free_endpoint
from phone_admin import read_json, atomic_json

LOG = logging.getLogger('nova-phone-nim')
ULTRA = 'nvidia/nvidia/nemotron-3-ultra-550b-a55b'
LIGHTNING = 'nvidia/nvidia/nemotron-3.5-lightning-30b-a3b'
ROUTES = ((ULTRA, 'nim-ultra', 9), (LIGHTNING, 'nim-lightning', 5))
STATE = Path('/var/lib/triforce-phone-nim')
DAILY_ATTEMPTS = 60
WINDOW = 86400
MAX_TOKENS = 256


def enabled():
    return os.environ.get('TRIFORCE_PHONE_NIM_ENABLED', '0') == '1'


def configured_endpoint():
    try:
        u = urlsplit(str(get_settings().nvidia_base_url))
        return (u.scheme == 'https' and u.hostname == 'integrate.api.nvidia.com'
                and u.port in (None, 443) and u.path.rstrip('/') == '/v1'
                and not (u.username or u.password or u.query or u.fragment))
    except (ValueError,TypeError,AttributeError):
        return False


class Budget:
    """Persistent, fail-closed request budget; counts attempts, not just successes."""
    def __init__(self, path=STATE):
        self.path = Path(path)

    def reserve(self):
        fd = None
        try:
            st = self.path.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                return False
            fd = os.open(self.path/'lock', os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_CLOEXEC, 0o600)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                return False
            fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
            path = self.path/'attempts.json'
            if path.is_symlink(): return False
            rec = read_json(path)
            if path.exists() and rec is None: return False
            old = [] if rec is None else rec.get('attempts')
            if not isinstance(old,list) or len(old) > DAILY_ATTEMPTS or any(type(x) not in (int,float) or not math.isfinite(x) or x < 0 for x in old):
                return False
            now = time.time()
            valid = [x for x in old if x > now-WINDOW]
            if len(valid) >= DAILY_ATTEMPTS: return False
            atomic_json(path, {'attempts':valid+[now]})
            return True
        except (OSError,ValueError,TypeError,OverflowError):
            return False
        finally:
            if fd is not None: os.close(fd)


def parse_answer(result):
    """Never speak reasoning fragments, tool calls or a truncated JSON answer."""
    if not isinstance(result,dict) or result.get('tool_calls'):
        raise ValueError('Invalid phone model result')
    if (result.get('provider_diagnostics') or {}).get('finish_reason') != 'stop':
        raise ValueError('Incomplete phone answer')
    raw = result.get('content')
    if not isinstance(raw,str) or not raw or len(raw)>4096:
        raise ValueError('Invalid phone answer size')
    def unique(pairs):
        out = {}
        for k,v in pairs:
            if k in out: raise ValueError('Duplicate answer field')
            out[k]=v
        return out
    data=json.loads(raw,object_pairs_hook=unique)
    if not isinstance(data,dict) or set(data)!={'answer'} or not isinstance(data['answer'],str):
        raise ValueError('Invalid phone answer shape')
    text=' '.join(data['answer'].split())
    if not text or len(text)>800:
        raise ValueError('Invalid spoken answer length')
    return text


async def owner_answer(approval,call_id,messages,private=False,budget=None):
    # Number recognition routes ordinary conversation only. An independent
    # local grant is required before any private diagnostic context leaves.
    def allowed():
        return approval.is_candidate(call_id) and (not private or approval.authorized(call_id))
    if not enabled() or not allowed(): return None,None
    if not configured_endpoint():
        LOG.warning('NIM phone endpoint is not the configured official hosted endpoint')
        return None,None
    budget=Budget() if budget is None else budget
    # Keep the existing provider's validated compact mode; no native tools.
    system='\n'.join(m['content'] for m in messages if m.get('role')=='system')
    turns=[{'role':m['role'],'content':m['content']} for m in messages if m.get('role') in ('user','assistant')]
    for model,label,seconds in ROUTES:
        if not allowed() or not is_nvidia_build_free_endpoint(model.removeprefix('nvidia/')) or not budget.reserve():
            return None,None
        start=time.monotonic()
        name='NVIDIA Nemotron 3 Ultra 550B-A55B' if model==ULTRA else 'NVIDIA Nemotron 3.5 Lightning 30B-A3B'
        prompt=[{'role':'system','content':system+'\nDu antwortest ueber '+name+'. Nenne diesen Modellnamen, falls danach gefragt wird. Antworte ausschliesslich mit einem JSON-Objekt mit genau einem String-Feld answer. Kurze natuerliche deutsche Sprachantwort, maximal drei kurze Saetze und 600 Zeichen. Kein Markdown, keine ausgedachten Messwerte.'}]+turns
        try:
            if not allowed(): return None,None
            info=ModelInfo(id=model,provider='nvidia',capabilities=['chat'],free_endpoint=True)
            result=await asyncio.wait_for(provider_chat.chat_completion(info,model,prompt,temperature=0.3,max_tokens=MAX_TOKENS,nvidia_compact_json=True),seconds)
            answer=parse_answer(result)
            if not allowed(): return None,None
            LOG.info('NIM phone inference: %s success in %d ms',label,int((time.monotonic()-start)*1000))
            return label,answer
        except HTTPException as exc:
            LOG.info('NIM phone inference: %s HTTP %s',label,exc.status_code)
            # Account-wide auth, payment and quota errors must not be retried.
            if exc.status_code in (401,402,403,429): return None,None
        except (TimeoutError,httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError,OSError):
            LOG.info('NIM phone inference: %s unavailable or incomplete',label)
    return None,None
