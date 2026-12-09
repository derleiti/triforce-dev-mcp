"""Synthetic local integration test; no public call and no PIN output."""
import asyncio
import math
import uuid
from bridge import PIN_FILE, PROMPTS, FRAME, receive, packet, synthesize, MODEL_DIR

async def prompt(reader, name):
    n = math.ceil((PROMPTS/(name+'.pcm')).stat().st_size/FRAME)
    for _ in range(n):
        kind, payload = await asyncio.wait_for(receive(reader), 5)
        assert kind == 16 and len(payload) == FRAME

async def main():
    question = await synthesize('Wie viel ist zwei plus zwei?')
    pin = PIN_FILE.read_text().strip()
    r,w = await asyncio.open_connection('127.0.0.1',9019)
    try:
        w.write(packet(1,uuid.uuid4().bytes)); await w.drain()
        await prompt(r,'pin')
        w.write(b''.join(packet(3,d.encode()) for d in pin+'#')); await w.drain()
        await prompt(r,'ready')
        print('Live AudioSocket PIN authentication: OK',flush=True)
        await asyncio.sleep(.2)
        for i in range(0,len(question),FRAME):
            w.write(packet(16,question[i:i+FRAME].ljust(FRAME,b'\0'))); await w.drain(); await asyncio.sleep(.02)
        for _ in range(60):
            w.write(packet(16,bytes(FRAME))); await w.drain(); await asyncio.sleep(.02)
        result=[]
        while True:
            try:
                kind,data=await asyncio.wait_for(receive(r),45 if not result else 1.5)
            except asyncio.TimeoutError:
                if result: break
                raise
            if kind==0: break
            if kind==16: result.append(data)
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
        w.write(packet(0)); await w.drain(); w.close(); await w.wait_closed()

if __name__=='__main__': asyncio.run(main())
