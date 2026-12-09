"""Synthetic local integration test; no public call and no PIN output."""
import argparse
import asyncio
import uuid
from bridge import PIN_FILE, PROMPTS, FRAME, receive, packet, synthesize, MODEL_DIR

async def prompt(reader, name):
    pcm = (PROMPTS/(name+'.pcm')).read_bytes()
    frames = [pcm[i:i+FRAME].ljust(FRAME,b'\0') for i in range(0,len(pcm),FRAME)]
    first = next(i for i,f in enumerate(frames) if any(f))
    async with asyncio.timeout(20):
        while True:
            kind, payload = await receive(reader)
            assert kind == 16 and len(payload) == FRAME
            if any(payload):
                assert payload == frames[first], 'Wrong telephone greeting'
                break
        for expected in frames[first+1:]:
            assert await receive(reader) == (16, expected), 'Prompt audio mismatch'

async def main(public=False):
    question = await synthesize('Wie viel ist zwei plus zwei?')
    r,w = await asyncio.open_connection('127.0.0.1',9019)
    try:
        w.write(packet(1,uuid.uuid4().bytes)); await w.drain()
        if public:
            await prompt(r,'public')
            print('Live AudioSocket public greeting without PIN: OK',flush=True)
        else:
            await prompt(r,'pin')
            pin = PIN_FILE.read_text().strip()
            w.write(b''.join(packet(3,d.encode()) for d in pin+'#')); await w.drain()
            await prompt(r,'ready')
            print('Live AudioSocket PIN authentication: OK',flush=True)
        await asyncio.sleep(.2)
        for i in range(0,len(question),FRAME):
            w.write(packet(16,question[i:i+FRAME].ljust(FRAME,b'\0'))); await w.drain(); await asyncio.sleep(.02)
        for _ in range(60):
            w.write(packet(16,bytes(FRAME))); await w.drain(); await asyncio.sleep(.02)
        result=[]
        started=False
        quiet=0
        async with asyncio.timeout(45):
            while True:
                kind,data=await receive(r)
                if kind==0: break
                if kind!=16: continue
                if any(data):
                    started=True; quiet=0
                elif started:
                    quiet += len(data)/16000
                if started:
                    result.append(data)
                    if quiet >= 1.5: break
        raw=b''.join(result)
        assert len(raw)>3200,'No spoken reply'
        print('Received reply PCM bytes:',len(raw),flush=True)
        from faster_whisper import WhisperModel
        import numpy as np
        model=WhisperModel(str(MODEL_DIR),device='cpu',compute_type='int8',cpu_threads=2,local_files_only=True)
        samples=np.frombuffer(raw,dtype='<i2').astype('float32')/32768
        samples=np.interp(np.arange(2*len(samples))/2,np.arange(len(samples)),samples).astype('float32')
        segments,_=model.transcribe(samples,language='de',beam_size=3,condition_on_previous_text=False)
        answer=' '.join(s.text.strip() for s in segments)
        print('Synthetic reply recognition:',answer[:200],flush=True)
        assert 'vier' in answer.lower() or '4' in answer,'Expected mathematical reply not detected'
        print('Live STT -> LLM -> TTS roundtrip: OK',flush=True)
    finally:
        try:
            w.write(packet(0)); await w.drain()
        except (ConnectionError, OSError):
            pass
        w.close()
        try: await w.wait_closed()
        except (ConnectionError, OSError): pass

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public',action='store_true',help='Test explicitly enabled public mode')
    asyncio.run(main(parser.parse_args().public))
