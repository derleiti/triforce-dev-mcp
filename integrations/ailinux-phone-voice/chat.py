"""Phone-only chat: no tools, account history, or persistent transcripts."""
import asyncio
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.config import get_settings
import phone_groq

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
    if not granted and history and isinstance(history[-1],dict) and history[-1].get('private'):
        return {'text':'Die interne Freigabe ist abgelaufen. Bitte bestaetige den Anruf erneut.','private':False,'provider':'local'}
    if any(isinstance(i,dict) and i.get('private') for i in history) and not granted:
        history = history[-1:]  # Never replay earlier privileged turns after revocation.
    for item in history[-8:]:
        if item.get('role') in ('user', 'assistant'):
            messages.append({'role': item['role'], 'content': str(item.get('content', ''))[:550]})
    result = None
    provider = 'groq'
    # Preserve a connected ChatGPT conversation if one was already started.
    from phone_nim import enabled as nim_enabled, owner_answer as nim_answer
    prior_chatgpt=any(isinstance(i,dict) and i.get('provider')=='chatgpt' for i in history)
    use_nim=candidate and nim_enabled() and not prior_chatgpt
    if use_nim:
        chosen,result=await nim_answer(approval,call_id,messages,private=granted)
        if chosen and result:
            provider=chosen
        elif granted:
            return {'text':'Nemotron ist gerade nicht verfuegbar. Interne Diagnosedaten werden nicht an einen anderen Anbieter weitergeleitet.','private':False,'provider':'local'}
    if granted and not use_nim:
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
        answer,error = await phone_groq.answer(settings.groq_api_key,messages,
            seconds=8 if use_nim or granted else 22,
            allowed=lambda: not granted or approval.authorized(call_id))
        from scripts.discord_voice_chat import normalize_answer
        result = normalize_answer(answer)
        if not result:
            if granted and not approval.authorized(call_id):
                return {'text':'Die interne Freigabe ist abgelaufen. Bitte bestaetige sie erneut.','private':False,'provider':'local'}
            return {'text':'Ich konnte gerade keine KI Antwort abrufen. Bitte stell deine Frage noch einmal.','private':False,'provider':'local','upstream_error':error or 'empty_answer'}
    if granted and not approval.authorized(call_id):
        return {'text':'Die interne Freigabe ist abgelaufen. Bitte bestaetige sie erneut.','private':False,'provider':'local'}
    if not result:
        raise RuntimeError('Empty answer')
    return {'text':result,'private':granted,'provider':provider,'nim_fallback':bool(use_nim and provider=='groq')}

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
