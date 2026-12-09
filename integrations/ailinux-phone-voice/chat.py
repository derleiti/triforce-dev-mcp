"""Phone-only chat: no tools, account history, or persistent transcripts."""
import asyncio
import json
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.config import get_settings
from app.services.chat_router import api_proxy

from support_scope import PUBLIC_CONTEXT, diagnostics
from phone_admin import Approval
SYSTEM = PUBLIC_CONTEXT

async def respond(history, call_id=None):
    settings = get_settings()
    if not settings.groq_api_key:
        raise RuntimeError('Provider not configured')
    os.environ['GROQ_API_KEY'] = settings.groq_api_key
    approval = Approval()
    candidate = approval.is_candidate(call_id)
    granted = approval.authorized(call_id)
    facts = await diagnostics(approval if granted else None, call_id)
    if granted and not approval.authorized(call_id):
        granted = False
        facts = await diagnostics()
    messages = [{'role': 'system', 'content': SYSTEM},
                {'role': 'system', 'content': 'Aktuell gemessener, erlaubter Support-Kontext: '+facts}]
    if candidate and not granted:
        history = history[-1:]  # Never replay earlier privileged answers after revocation.
    for item in history[-8:]:
        if item.get('role') in ('user', 'assistant'):
            messages.append({'role': item['role'], 'content': str(item.get('content', ''))[:550]})
    answer = await asyncio.wait_for(api_proxy.chat('groq/openai/gpt-oss-20b', messages, temperature=0.4, max_tokens=220), 28)
    from scripts.discord_voice_chat import normalize_answer
    result = normalize_answer(answer)
    if granted and not approval.authorized(call_id):
        return {'text':'Die interne Freigabe ist abgelaufen. Bitte bestaetige sie erneut.','private':False}
    if not result:
        raise RuntimeError('Empty answer')
    return {'text':result,'private':granted}

if __name__ == '__main__':
    try:
        payload = json.loads(sys.stdin.buffer.read(16000))
        if isinstance(payload, list):
            history, call_id = payload, None
        elif isinstance(payload, dict):
            history, call_id = payload.get('history'), payload.get('call_id')
            import uuid
            if not isinstance(call_id,str) or str(uuid.UUID(call_id)) != call_id:
                raise ValueError('Invalid call metadata')
        else:
            raise ValueError('Invalid input')
        if not isinstance(history,list):
            raise ValueError('Invalid history')
        print(json.dumps(asyncio.run(respond(history,call_id)), ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({'error': type(exc).__name__}))
        sys.exit(1)
