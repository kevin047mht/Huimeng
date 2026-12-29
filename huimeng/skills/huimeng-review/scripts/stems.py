"""Local three-stem analysis and sample-aligned mixing."""
from pathlib import Path
import os, math, hashlib, shutil, tempfile, subprocess, secrets, json, contextlib
from datetime import datetime
MODEL=Path(os.getenv('HUIMENG_HOME') or Path.home()/'Videos'/'绘梦')/'模型/MRX/mrx.int8.onnx'
RATE=44100
KEYS=('voice','music','fx')
LABELS={'voice':'人声','music':'背景音乐','fx':'效果音','mix':'混音'}
def check(audio,d):
    if not audio:return
    for key in KEYS:
        item=audio[key]
        if type(item['gain']) not in (int,float) or not 0<=item['gain']<=1.5: raise ValueError('音量无效')
        if type(item['mute'])!=bool:raise ValueError('静音设置无效')
        for a,b in item['cuts']:
            if not 0<=a<b<=d+.001:raise ValueError('静音区间无效')
def separate(src,loc,m,progress):
    import numpy as np, onnxruntime as ort, soundfile as sf
    from scipy.fft import rfft,irfft
    if not m['audio']:raise ValueError('原片没有声音')
    if not MODEL.is_file() or hashlib.sha256(MODEL.read_bytes()).hexdigest()!='d876c92d224f5d8cd2207d528b23369da895a6de71fb24132416fcb16f9f8424':raise ValueError('请检查绘梦数据目录下的 MRX 模型')
    n=round(m['d']*RATE)
    if n*4>4190000000 or shutil.disk_usage(loc).free<n*16+300000000:raise ValueError('请先缩短原片或释放 数据盘空间')
    dest=loc/'stems'
    if (dest/'tracks.json').exists():return json.loads((dest/'tracks.json').read_bytes())
    opt=ort.SessionOptions()
    opt.intra_op_num_threads=4
    opt.graph_optimization_level=ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    opt.log_severity_level=3
    model=ort.InferenceSession(str(MODEL),opt,providers=['CPUExecutionProvider'])
    step=RATE*4
    side=RATE//2
    def project(wave):
        import numpy as np
        from scipy.fft import rfft,irfft
        x=wave.mean(axis=1)
        specs={};windows={};inputs={}
        sizes=(1024,2048,8192)
        level=min(30.,.04467/(np.sqrt(np.mean(x*x))+1e-6))
        for size in sizes:
            window=windows[size]=np.hanning(size+1)[:-1].astype('f')
            chunk=np.lib.stride_tricks.sliding_window_view(np.pad(x,size//2,mode='reflect'),size)[::256]
            spec=specs[size]=rfft(chunk*window,axis=1)
            inputs['mag_'+str(size)]=(np.abs(spec).T[None]*np.float32(level/math.sqrt(size))).copy()
        masks=model.run(['mask_'+str(sz) for sz in sizes],inputs)
        result=np.zeros((3,len(x)),'f')
        for size,mask in zip(sizes,masks):
            window=windows[size]
            z=irfft(mask[0].transpose(0,2,1)*specs[size][None],axis=-1)*window
            y=np.zeros((3,len(x)+size),'f')
            den=np.zeros(y.shape[1],'f')
            for i in range(size//256):
                view=z[:,i::size//256,:].reshape(3,-1)
                pos=i*256
                y[:,pos:pos+view.shape[1]]+=view
                den[pos:pos+view.shape[1]]+=np.tile(window**2,view.shape[1]//size)
            result+=y[:,size//2:size//2+len(x)]/den[None,size//2:size//2+len(x)]
        result=result[[1,0,2]]
        if not np.isfinite(result).all(): raise ValueError("模型输出无效")
        from scipy.ndimage import uniform_filter1d
        power=np.maximum(0,uniform_filter1d(result**2,1001,axis=1))+1e-10
        weights=power/power.sum(0)
        tracks=result[:,:,None]+weights[:,:,None]*(wave-result.sum(0)[:,None])
        return tracks[:,side:side+step]
    progress(3,'读取原声音轨')
    with tempfile.TemporaryDirectory(dir=loc) as work:
        tmp=Path(work)
        source=tmp/'source.wav'
        args=['ffmpeg','-nostdin','-v','error','-protocol_whitelist','file,pipe','-i',str(src),'-map','0:a:0','-af','aresample=44100:async=1:first_pts=0,apad','-ac','2','-ar','44100','-t',str(m['d']),str(source)]
        subprocess.run(args,capture_output=True,check=True,creationflags=subprocess.CREATE_NO_WINDOW)
        cache=tmp/'stems'
        cache.mkdir()
        bins=min(2800,n)
        peaks={k:np.zeros(bins,'f') for k in KEYS}
        with contextlib.ExitStack() as stack:
            files={key:stack.enter_context(sf.SoundFile(cache/(key+'.wav'),'w',RATE,2,subtype='PCM_16')) for key in KEYS}
            wav=stack.enter_context(sf.SoundFile(source))
            for start in range(0,n,step):
                progress(5+round(90*start/n),'分离人声、效果音和音乐')
                length=min(n-start,step)
                wave=np.zeros((step+side*2,2),'f')
                pos=max(0,start-side)
                off=max(0,side-start)
                wav.seek(pos)
                data=wav.read(len(wave)-off,dtype='float32')
                wave[off:off+len(data)]=data
                tracks=project(wave)[:,:length]
                for i,k in enumerate(KEYS):
                    files[k].write(tracks[i])
                    chunk=max(1,n//bins//3)
                    peak=np.maximum.reduceat(np.max(np.abs(tracks[i]),axis=1),np.arange(0,length,chunk))
                    np.maximum.at(peaks[k],(start+np.arange(0,length,chunk))*bins//n,peak)
        manifest={'rate':RATE,'duration':n/RATE,'peaks':{k:np.minimum(255,np.rint(a*255)).astype(int).tolist() for k,a in peaks.items()}}
        (cache/'tracks.json').write_bytes(json.dumps(manifest).encode())
        if not dest.exists():cache.rename(dest)
        return manifest
def mixfile(loc,audio,start,end,target,key='mix'):
    import soundfile as sf,numpy as np
    if key not in LABELS:raise ValueError('未知声轨')
    keys=KEYS if key=='mix' else [key]
    with contextlib.ExitStack() as stack:
        out=stack.enter_context(sf.SoundFile(target,'x',RATE,2,subtype='PCM_16'))
        inputs={k:stack.enter_context(sf.SoundFile(loc/'stems'/(k+'.wav'))) for k in keys}
        for f in inputs.values():f.seek(round(start*RATE))
        for offset in range(round(start*RATE),round(end*RATE),RATE*5):
            length=min(RATE*5,round(end*RATE)-offset)
            result=np.zeros((length,2),'f')
            for k,f in inputs.items():
                sig=f.read(length,dtype='float32',fill_value=0)
                if key=='mix':
                    setting=audio[k]
                    if setting['mute']:continue
                    sig*=setting['gain']
                    for a,b in setting['cuts']:
                        first=max(0,round(a*RATE)-offset)
                        last=min(length,round(b*RATE)-offset)
                        if last>first:sig[first:last]=0
                result+=sig
            out.write(np.clip(result,-1,1))
def extract(base,loc,p,key):
    e=p['edit']
    if key not in LABELS:raise ValueError('未选择音轨')
    path=base/'导出'
    path.mkdir(exist_ok=True)
    dest=path/(LABELS[key]+f"_{e['start']:.2f}-{e['end']:.2f}s_"+datetime.now().strftime('%m%d_%H%M%S')+'_'+secrets.token_hex(2)+'.wav')
    with tempfile.TemporaryDirectory(dir=path) as staging:
        tmp=Path(staging)/'mix.wav'
        mixfile(loc,e['audio'],e['start'],e['end'],tmp,key)
        tmp.rename(dest)
    return {'file':str(dest)}
