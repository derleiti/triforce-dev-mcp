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
    approval = Approval()
    candidate = approval.is_candidate(call_id)
    granted = approval.authorized(call_id)
    facts = await diagnostics(approval if granted else None, call_id)
    if granted and not approval.authorized(call_id):
        granted = False
        facts = await diagnostics()
    messages = [{'role': 'system', 'content': SYSTEM},
                {'role': 'system', 'content': 'Aktuell gemessener, erlaubter Support-Kontext: '+facts}]
    if not granted and any(isinstance(i,dict) and i.get('provider')=='chatgpt' for i in history):
        return {'text':'Bitte bestaetige den Anruf erneut lokal. Ich leite dein ChatGPT-Gespraech nicht an einen anderen Anbieter weiter.','private':False,'provider':'local'}
    if (candidate or any(isinstance(i,dict) and i.get('private') for i in history)) and not granted:
        history = history[-1:]  # Never replay earlier privileged answers after revocation.
    for item in history[-8:]:
        if item.get('role') in ('user', 'assistant'):
            messages.append({'role': item['role'], 'content': str(item.get('content', ''))[:550]})
    result = None
    provider = 'groq'
    if granted:
        from phone_siwc import owner_answer
        state, result = await owner_answer(approval, call_id, SYSTEM+'\nAktuell gemessener, erlaubter Support-Kontext: '+facts, messages[2:])
        if state=='chatgpt' and result:
            provider = 'chatgpt'
        elif state in ('unavailable','expired') or any(isinstance(i,dict) and i.get('provider')=='chatgpt' for i in history):
            return {'text':'Dein ChatGPT-Kontingent ist gerade nicht verfuegbar. Bitte pruefe die Verbindung und die Nutzungseinstellungen. Private Inhalte werden nicht an einen anderen Anbieter weitergegeben.','private':False,'provider':'local'}
    if granted and not approval.authorized(call_id):
        return {'text':'Die interne Freigabe ist abgelaufen. Bitte bestaetige sie erneut.','private':False,'provider':'local'}
    if not result:
        settings = get_settings()
        if not settings.groq_api_key:
            raise RuntimeError('Provider not configured')
        os.environ['GROQ_API_KEY'] = settings.groq_api_key
        answer = await asyncio.wait_for(api_proxy.chat('groq/openai/gpt-oss-20b', messages, temperature=0.4, max_tokens=220), 6 if granted else 28)
        from scripts.discord_voice_chat import normalize_answer
        result = normalize_answer(answer)
    if granted and not approval.authorized(call_id):
        return {'text':'Die interne Freigabe ist abgelaufen. Bitte bestaetige sie erneut.','private':False,'provider':'local'}
    if not result:
        raise RuntimeError('Empty answer')
    return {'text':result,'private':granted,'provider':provider}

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
