"""Local speech indexing and project-scoped dialogue clips. No remote inference."""
import json, os, re, secrets, subprocess as sp, sys, tempfile
from pathlib import Path
from datetime import datetime

ROOT=Path(os.getenv('HUIMENG_HOME') or Path.home()/'Videos'/'绘梦')/'模型/Whisper'
RATE=44100
def path_for(base,key):
    if not isinstance(key,str) or not re.fullmatch('[0-9a-f]{16}',key):
        raise ValueError('台词来源无效')
    loc=base/key
    if not (loc/'project.json').is_file():raise ValueError('未找到来源工程')
    if not (loc/'stems/voice.wav').is_file():raise ValueError('请先分离人声')
    return loc

def stamp(loc):
    stat=(loc/'stems/voice.wav').stat()
    return f'{stat.st_size}-{stat.st_mtime_ns}'

def index(loc):
    f=loc/'dialogue.json'
    if not f.is_file() or not (loc/'stems/voice.wav').is_file():return None
    obj=json.loads(f.read_bytes())
    return obj if obj['stamp']==stamp(loc) else None

def sources(base,current):
    result=[]
    for f in base.glob('*/project.json'):
        loc=f.parent
        if not re.fullmatch('[0-9a-f]{16}',loc.name) or not (loc/'stems/voice.wav').is_file():continue
        p=json.loads(f.read_bytes())
        result.append(dict(id=loc.name,name=p['name'],duration=p['meta']['d'],indexed=bool(index(loc))))
    return sorted(result,key=lambda a:(a['id']!=current,a['name']))

def bound(a,b,d):
    if not all(type(x) in (int,float) for x in (a,b)) or not 0<=a<b<=d+.00001 or b-a<.02:
        raise ValueError('请检查台词起止位置')
    return a,min(b,d)

def validate(base,line):
    loc=path_for(base,line['project'])
    obj=index(loc)
    if not obj or obj['stamp']!=line.get('stamp'):raise ValueError('台词来源已变化，请重新选句')
    if not any(r['id']==line['id'] for r in obj['items']):raise ValueError('请重新选择台词')
    a,b=bound(line['start'],line['end'],obj['duration'])
    return loc,a,b

def extract(base,line):
    import soundfile as sf
    loc,a,b=validate(base,line)
    out=base/'导出'
    out.mkdir(exist_ok=True)
    path=out/('台词_'+datetime.now().strftime('%m%d_%H%M%S_')+secrets.token_hex(4)+'.wav')
    with tempfile.TemporaryDirectory(dir=out) as staging:
        tmp=Path(staging)/'speech.wav'
        with sf.SoundFile(loc/'stems/voice.wav') as src, sf.SoundFile(tmp,'x',RATE,2,subtype='PCM_16') as dst:
            first,last=round(a*RATE),round(b*RATE)
            src.seek(first)
            for pos in range(first,last,4*RATE):
                dst.write(src.read(min(4*RATE,last-pos),dtype='int16'))
        tmp.rename(path)
    import alignment
    alignment.record(loc,path,'wav',a,b,'已提取 · 台词')
    return dict(file=str(path),start=a,end=b)

def sample(loc,start,end):
    import wave,io
    d=json.loads((loc/'project.json').read_bytes())['meta']['d']
    a,b=bound(start,end,d)
    if b-a>90.1:raise ValueError('每句最多试听 90 秒')
    buf=io.BytesIO()
    with wave.open(str(loc/'stems/voice.wav'),'rb') as src, wave.open(buf,'wb') as dest:
        dest.setnchannels(2);dest.setsampwidth(2);dest.setframerate(RATE)
        src.setpos(round(a*RATE))
        dest.writeframes(src.readframes(round(b*RATE)-round(a*RATE)))
    return buf.getvalue()

def waveform(loc,start,end):
    import numpy as np,soundfile as sf
    d=json.loads((loc/'project.json').read_bytes())['meta']['d']
    a,b=bound(start,end,d)
    if b-a>90.1:raise ValueError('波形窗口过长')
    with sf.SoundFile(loc/'stems/voice.wav') as stream:
        stream.seek(round(a*RATE))
        data=np.max(abs(stream.read(max(1,round(b*RATE)-round(a*RATE)),dtype='float32')),axis=1)
    if not len(data):return []
    return np.maximum.reduceat(data,np.arange(0,len(data),max(1,(len(data)+799)//800))).tolist()

def analyse(loc,progress):
    existing=index(loc)
    if existing:return dict(count=len(existing['items']))
    src=loc/'stems/voice.wav'
    sig=stamp(loc)
    exe=Path(os.getenv('HUIMENG_AI_PYTHON') or sys.executable)
    d=json.loads((loc/'project.json').read_bytes())['meta']['d']
    if not (ROOT/'small/model.bin').exists() or not exe.exists():
        raise ValueError('未找到 本机语音模型或识别环境')
    progress(1,'载入本机语音模型')
    with tempfile.TemporaryDirectory(dir=loc,prefix='speech_') as tmp:
        tmp=Path(tmp)
        result=tmp/'result.json'
        with (tmp/'worker.log').open('wb') as log:
            with sp.Popen([str(exe),'-I','-B','-X','utf8',str(Path(__file__).resolve()),str(src),str(result),str(d)],
                    cwd=tmp,stdout=sp.PIPE,stderr=log,creationflags=sp.CREATE_NO_WINDOW) as proc:
                for row in proc.stdout:
                    if row.strip().isdigit():progress(int(row),'正在按台词整理人声')
                proc.wait()
        if proc.returncode or not result.is_file():
            log=(tmp/'worker.log').read_text('utf8','replace').strip().splitlines()
            raise ValueError('语音识别失败，三轨仍可用。'+(log[-1][-190:] if log else '请检查本地模型'))
        obj=json.loads(result.read_bytes())
        if stamp(loc)!=sig:raise ValueError('人声文件已更新，请重新识别')
        obj.update(stamp=sig,duration=d)
        result.write_bytes(json.dumps(obj,ensure_ascii=False).encode())
        os.replace(result,loc/'dialogue.json')
    return dict(count=len(obj['items']))

def worker(path,result,duration):
    os.environ.update(HF_HUB_OFFLINE='1',TOKENIZERS_PARALLELISM='false',OMP_NUM_THREADS='3',OPENBLAS_NUM_THREADS='1')
    import numpy as np, wave
    from faster_whisper import WhisperModel
    model=WhisperModel(str(ROOT/'small'),device='cpu',compute_type='int8',cpu_threads=5,local_files_only=True)
    print(4,flush=True)
    items=[];languages=[]
    def add(lo,hi,words,confidence):
        lo=max(0,lo);hi=min(duration,hi)
        if hi-lo<.04:return
        items.append(dict(start=round(lo,5),end=round(hi,5),text=words.strip(),uncertain=bool(confidence<.5)))
    # Bounded windows with context. Assign each utterance to the window containing its midpoint.
    with wave.open(path,'rb') as audio:
        assert audio.getnchannels()==2 and audio.getframerate()==RATE and audio.getsampwidth()==2
        for block in range(0,int(duration)+1,240):
            if block>=duration:break
            left=max(0,block-10)
            audio.setpos(left*RATE)
            x=np.frombuffer(audio.readframes((block+250-left)*RATE),dtype='<i2').reshape(-1,2)
            if not len(x):continue
            bins=RATE//100
            meter=np.abs(x[:len(x)//bins*bins].astype('float32')).reshape(-1,2*bins).max(axis=1)/32768.
            if not len(meter) or meter.max()<.001:continue
            # Use ffmpeg's resampler through PyAV for long inputs without keeping a whole movie in memory.
            import av
            samples=np.concatenate([f.to_ndarray().ravel() for f in resample(x,av)])
            segs,info=model.transcribe(samples,vad_filter=True,vad_parameters=dict(threshold=.33,
                min_silence_duration_ms=430,speech_pad_ms=320),temperature=0,beam_size=4,
                condition_on_previous_text=False,word_timestamps=True)
            if info.duration_after_vad>0:languages.append(info.language)
            def emit(words):
                if not words:return
                a,b=words[0].start,words[-1].end
                if b<=a:return
                i,j=max(0,int(a*100)-12),min(len(meter),int(b*100)+32)
                if i>=j or meter[i:j].max()<.001:return
                # Include quiet consonants and word tails. UI retains independent handles for corrections.
                gate=max(.0009,float(meter[i:j].max())*.008)
                audible=np.flatnonzero(meter[i:j]>gate)
                if not len(audible):return
                lo=max(a-.12,min(a,(i+audible[0])/100)-.075)
                hi=max(b+.12,(i+audible[-1]+1)/100+.09)
                mid=left+(a+b)/2
                if not block<=mid<block+240:return
                text=''.join(w.word for w in words).strip()
                if not text:return
                add(left+lo,left+hi,text,sum(w.probability for w in words)/len(words))
            for seg in segs:
                if seg.no_speech_prob>.8 and seg.avg_logprob<-.7:continue
                current=[]
                for w in seg.words or []:
                    if current and (w.start-current[-1].end>.55 or w.end-current[0].start>9):
                        emit(current);current=[]
                    current.append(w)
                    if re.search(r'[。！？!?…]|[.][”’"\x27]*$',w.word):emit(current);current=[]
                emit(current)
                print(min(98,5+int(92*(left+seg.end)/duration)),flush=True)
            # Unlabelled, audible intervals stay accessible without inventing words.
            hot=meter>max(.003,float(np.percentile(meter,10))*3)
            for line in items:
                if line['end']<left:continue
                hot[max(0,int((line['start']-left)*100)-20):max(0,int((line['end']-left)*100)+20)]=False
            indices=np.flatnonzero(hot)
            if len(indices):
                for group in np.split(indices,np.where(np.diff(indices)>36)[0]+1):
                    if len(group)<9:continue
                    a=left+group[0]/100;b=left+(group[-1]+1)/100
                    if block<=(a+b)/2<block+240:
                        for k in range(0,int(b-a)+1,12):
                            if a+k<b:add(a+k-.1,min(a+k+12,b)+.12,'',0)
    items.sort(key=lambda x:x['start'])
    lines=[]
    for r in items:
        if lines and r['text'] and r['text']==lines[-1]['text'] and r['start']<lines[-1]['end']-.3:continue
        r['id']=str(len(lines)+1)
        lines.append(r)
    Path(result).write_bytes(json.dumps(dict(items=lines,languages=sorted(set(languages)))).encode())
def resample(x,av):
    reformat=av.AudioResampler(format='fltp',layout='mono',rate=16000)
    for i in range(0,len(x),RATE):
        f=av.AudioFrame.from_ndarray(x[i:i+RATE].reshape(1,-1),format='s16',layout='stereo')
        f.sample_rate=RATE
        yield from reformat.resample(f)
    yield from reformat.resample(None)

if __name__=='__main__':worker(sys.argv[1],sys.argv[2],float(sys.argv[3]))
