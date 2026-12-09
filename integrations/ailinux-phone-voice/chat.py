"""Phone-only chat: no tools, account history, or persistent transcripts."""
import asyncio
import json
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.config import get_settings
from app.services.chat_router import api_proxy

SYSTEM = ('Du bist Nova, eine KI-Sprachassistenz am Telefon. Antworte auf Deutsch '
          'in ein bis drei kurzen Saetzen, ohne Markdown. Du hast keinen Zugriff '
          'auf persoenliche Daten, andere Gespraeche, Systemwerkzeuge oder Konten. '
          'Behaupte nicht, externe Aktionen ausgefuehrt zu haben.')

async def respond(history):
    settings = get_settings()
    if not settings.groq_api_key:
        raise RuntimeError('Provider not configured')
    os.environ['GROQ_API_KEY'] = settings.groq_api_key
    messages = [{'role': 'system', 'content': SYSTEM}]
    for item in history[-8:]:
        if item.get('role') in ('user', 'assistant'):
            messages.append({'role': item['role'], 'content': str(item.get('content', ''))[:550]})
    answer = await asyncio.wait_for(api_proxy.chat('groq/openai/gpt-oss-20b', messages, temperature=0.4, max_tokens=220), 28)
    from scripts.discord_voice_chat import normalize_answer
    result = normalize_answer(answer)
    if not result:
        raise RuntimeError('Empty answer')
    return result

if __name__ == '__main__':
    try:
        history = json.loads(sys.stdin.buffer.read(10000))
        if not isinstance(history, list):
            raise ValueError('Invalid input')
        print(json.dumps({'text': asyncio.run(respond(history))}, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({'error': type(exc).__name__}))
        sys.exit(1)
