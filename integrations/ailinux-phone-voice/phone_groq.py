"""Bounded phone-only GPT-OSS fallback; never log provider response bodies."""
import asyncio
import time
import httpx

URL = 'https://api.groq.com/openai/v1/chat/completions'
MODEL = 'openai/gpt-oss-20b'
TRANSIENT = {408, 500, 502, 503, 504}


async def answer(key, messages, *, seconds=22, allowed=lambda: True):
    if not key:
        return None, 'not_configured'
    if not allowed():
        return None, 'revoked'
    deadline = time.monotonic() + seconds
    payload = {'model': MODEL, 'messages': messages, 'temperature': 0.5,
               'max_completion_tokens': 512, 'reasoning_effort': 'low',
               'include_reasoning': False, 'stream': False}
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        for attempt in range(2):
            if not allowed(): return None, 'revoked'
            remaining = deadline - time.monotonic()
            if remaining <= 0: return None, 'timeout'
            retry = False
            try:
                async with asyncio.timeout(min(8, remaining)):
                    response = await client.post(URL, headers={'Authorization': 'Bearer '+key}, json=payload)
                if not allowed(): return None, 'revoked'
                if response.status_code != 200:
                    error = 'http_'+str(response.status_code)
                    retry = response.status_code in TRANSIENT
                else:
                    obj = response.json()
                    choice = obj['choices'][0]
                    msg = choice['message']
                    content = msg.get('content')
                    if choice.get('finish_reason') != 'stop' or msg.get('tool_calls'):
                        error = 'incomplete'
                    elif not isinstance(content,str) or not content.strip():
                        error = 'empty_answer'
                    else:
                        return content, None
            except (TimeoutError, httpx.TimeoutException):
                error, retry = 'timeout', True
            except httpx.RequestError:
                error, retry = 'transport', True
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                error = 'malformed'
            if not retry or attempt or deadline-time.monotonic() < 1:
                return None, error
            await asyncio.sleep(.2)
    return None, 'unavailable'
