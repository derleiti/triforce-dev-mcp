"""Generate fixed non-sensitive spoken prompts in the private phone state dir."""
import asyncio
import os
import tempfile
from pathlib import Path
from bridge import PROMPTS, synthesize

TEXTS = {
    'live': 'Hallo, hier ist Nova. Ich bin eine KI. Deine Sprache wird fuer dieses Gespraech ueber OpenAI verarbeitet.',
    'public': 'Hallo, hier ist Nova, eine KI-Sprachassistenz. Was moechtest du mich fragen?',
    'pin': 'Hallo, hier ist Nova, die KI-Sprachassistenz. Bitte gib deine achtstellige Telefon-PIN ein und bestaetige mit der Raute.',
    'ready': 'Anmeldung erfolgreich. Hallo! Was moechtest du mich fragen?',
    'denied': 'Die Anmeldung war nicht erfolgreich. Auf Wiederhoeren.',
    'repeat': 'Das habe ich nicht verstanden. Sag es bitte noch einmal.',
    'error': 'Die Sprachverbindung hat gerade ein technisches Problem. Bitte versuche es spaeter erneut.',
}

async def main():
    sem = asyncio.Semaphore(2)
    async def one(name, text):
        async with sem:
            dest = PROMPTS / (name + '.pcm')
            if dest.exists() and dest.stat().st_size > 3200:
                return
            pcm = await synthesize(text)
            if len(pcm) < 3200 or len(pcm) % 2:
                raise RuntimeError('Invalid generated prompt')
            fd, temp = tempfile.mkstemp(dir=PROMPTS, prefix='.prompt-')
            try:
                with os.fdopen(fd, 'wb') as f:
                    f.write(pcm)
                os.replace(temp, dest)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
    await asyncio.gather(*(one(n,t) for n,t in TEXTS.items()))
    print('Fixed telephone prompts ready:',len(TEXTS))

if __name__ == '__main__': asyncio.run(main())
