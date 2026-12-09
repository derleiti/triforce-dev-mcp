"""Local owner-only selection of the optional ChatGPT account provider."""
import asyncio
import os
import logging
import threading
from siwc_account import AccountError, Profiles, PLAN_SCOPES, phone_answer
import httpx

LOG=logging.getLogger('nova-phone-siwc')


async def owner_answer(approval,call_id,instructions,messages):
    if os.environ.get('TRIFORCE_PHONE_SIWC_ENABLED','0')!='1' or not approval.authorized(call_id):
        return 'disabled', None
    # The local grant is checked before even accessing account storage.
    # Never substitute API keys, scrape ChatGPT, or use account tokens for public calls.
    try:
        store=Profiles()
        with store.lock(): rec=store.active()
        if rec is None or not rec.get('refresh_token') or not PLAN_SCOPES.issubset(rec.get('scopes',[])):
            return 'not_connected', None
        if not approval.authorized(call_id): return 'expired', None
        stop=threading.Event()
        try:
            answer=await asyncio.wait_for(asyncio.to_thread(phone_answer,instructions,messages,
                                          lambda:not stop.is_set() and approval.authorized(call_id)),27)
        finally:
            stop.set()
        if not approval.authorized(call_id): return 'expired', None
        return 'chatgpt', answer
    except (AccountError,httpx.HTTPError,OSError,ValueError,asyncio.TimeoutError):
        LOG.info('Connected ChatGPT account unavailable; private turn not forwarded')
        return 'unavailable', None
