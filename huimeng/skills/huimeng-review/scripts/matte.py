"""Local video object tracking, with multiple anchors and correction points."""
import sys,os,json,subprocess as sp,math,time,shutil
from pathlib import Path
import contextlib
LIB=Path(os.getenv('HUIMENG_HOME') or Path.home()/'Videos'/'绘梦')/'模型/SAM2'
def update(percent,label):
    print(json.dumps([int(percent),label]),flush=True)
def args(*cmd):
    return ['ffmpeg','-v','error','-nostdin','-y',*map(str,cmd)]
def ff(*cmd):
    sp.run(args(*cmd),check=True,creationflags=sp.CREATE_NO_WINDOW)
def execute(job):
    update(1,'加载主体跟踪模型')
    import torch,cv2,numpy as np
    import sam2.sam2_video_predictor as predictor
    from sam2.build_sam import build_sam2_video_predictor
    torch.set_num_threads(3)
    cv2.setNumThreads(2)
    gpu=torch.cuda.is_available()
    src=job['src']
    m=job['meta']
    rate=round(m['fps'],6)
    start,end=job['start'],job['end']
    movie=job['movie']
    n=max(1,round((end-start)*rate)) if movie else 1
    w,h=m['w'],m['h']
    tmp=Path(job['tmp'])
    out=tmp/'masks'
    out.mkdir()
    frames=tmp/'frames'
    frames.mkdir()
    scale=min(1,1024/max(w,h))
    fw,fh=max(2,round(w*scale/2)*2),max(2,round(h*scale/2)*2)
    first_time=max(0,math.floor(start*rate+1e-7)/rate-.0005) if movie else start
    seed=['-protocol_whitelist','file,pipe','-ss',first_time,'-i',src]
    
    feed=['-map','0:'+str(m['stream']),'-an','-sn']
    vf=f'setpts=PTS-STARTPTS,fps={rate}:round=near,tpad=stop_mode=clone:stop=2,setpts=N/({rate}*TB)'
    update(5,'准备选区画面')
    ff(*seed,*feed,'-vf',f'{vf},scale={fw}:{fh}','-frames:v',n,'-q:v',2,'-start_number',0,frames/'%07d.jpg')
    if not (frames/f'{n-1:07d}.jpg').is_file():raise ValueError('未读到完整选段，请将终点前移一帧')
    class Lazy:
        def __init__(self,size):self.size=size
        def __len__(self):return n
        def __getitem__(self,i):
            f=cv2.imdecode(np.fromfile(frames/f'{i:07d}.jpg',dtype='uint8'),cv2.IMREAD_COLOR)
            x=cv2.resize(f,(self.size,self.size),interpolation=cv2.INTER_LINEAR)[:,:,::-1].astype('float32')/255.
            x-=np.array([.485,.456,.406],'float32')
            x/=np.array([.229,.224,.225],'float32')
            return torch.from_numpy(x).permute(2,0,1)
    predictor.load_video_frames=lambda video_path,image_size,**kw:(Lazy(image_size),fh,fw)
    update(9,'计算锚点轮廓')
    dev='cuda' if gpu else 'cpu'
    net=build_sam2_video_predictor('configs/sam2.1/sam2.1_hiera_t.yaml',str(LIB/'sam2.1_hiera_tiny.pt'),device=dev,apply_postprocessing=False,hydra_overrides_extra=["++model.sam_mask_decoder_extra_args.dynamic_multimask_via_stability=true","++model.sam_mask_decoder_extra_args.dynamic_multimask_stability_delta=0.05","++model.sam_mask_decoder_extra_args.dynamic_multimask_stability_thresh=0.98"])
    anchors={}
    for mark in job['anchors']:
        idx=max(0,min(n-1,round((mark['t']-start)*rate)))
        data=anchors.setdefault(idx,{'points':[],'labels':[]})
        pts=np.array(mark['pts'],dtype='float32')*np.array([fw,fh],'float32')
        if mark['tool'] in ('pin','include','exclude','arrow'):
            data['points'].append(pts[-1] if mark['tool']=='arrow' else pts[0])
            data['labels'].append(int(mark['tool']!='exclude'))
        else:
            lo,hi=pts.min(0),pts.max(0)
            if np.min(hi-lo)<3:
                data['points'].append(pts[0]);data['labels'].append(1)
            else:
                margin=(hi-lo)*.038
                data['box']=np.concatenate((np.maximum(lo-margin,0),np.minimum(hi+margin,[fw-1,fh-1]))).astype('float32')
    if not anchors:raise ValueError('请先添加锚点')
    seen=set()
    missing=[]
    def store(i,logits):
        if i in seen:return
        score=logits[0,0].float().cpu().numpy()
        alpha=(score>0).astype(np.uint8)*255
        alpha=cv2.morphologyEx(alpha,cv2.MORPH_CLOSE,np.ones((3,3),np.uint8))
        if np.count_nonzero(alpha>127)<15: missing.append(round(start+i/rate,3))
        alpha=cv2.GaussianBlur(alpha,(3,3),.54)
        cv2.imencode('.png',alpha,[cv2.IMWRITE_PNG_COMPRESSION,1])[1].tofile(out/f'{i:07d}.png')
        seen.add(i)
        if len(seen)%3==0 or len(seen)==1:update(12+75*len(seen)/n,f'跟踪主体  {len(seen)} / {n}')
    with torch.inference_mode(), (torch.autocast('cuda',dtype=torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16) if gpu else contextlib.nullcontext()):
        state=net.init_state(str(frames),offload_video_to_cpu=True,offload_state_to_cpu=True)
        for i,marks in sorted(anchors.items()):
            kw={'box':marks.get('box')}
            if marks['points']:kw.update(points=np.stack(marks['points']),labels=np.array(marks['labels'],'int32'))
            _,_,logits=net.add_new_points_or_box(state,i,1,**kw)
            store(i,logits)
        first=min(anchors)
        if first<n-1:
            for i,_,logits in net.propagate_in_video(state,start_frame_idx=first):store(i,logits)
        if first>0:
            for i,_,logits in net.propagate_in_video(state,start_frame_idx=first,reverse=True):store(i,logits)
    if len(seen)!=n or len(missing)==n:raise ValueError('没有跟到主体，请在主体清晰的帧重新框选')
    # Repair a single-frame hole only when adjacent silhouettes agree closely.
    def alpha(i):
        return cv2.imdecode(np.fromfile(out/f'{i:07d}.png',dtype='uint8'),0)
    if n>2:
        prev,cur=alpha(0),alpha(1)
        for i in range(1,n-1):
            after=alpha(i+1)
            if 0 not in anchors.get(i,{}).get('labels',[]) and cur.max()>0:
                common=cv2.min(prev,after)
                if common.sum()>.78*cv2.max(prev,after).sum() and cv2.subtract(common,cur).sum()>.025*common.sum():
                    restored=cv2.max(cur,common)
                    cv2.imencode('.png',restored)[1].tofile(out/f'{i:07d}.png')
            prev,cur=cur,after
    update(89,'合成透明通道')
    matte=['-framerate',rate,'-start_number',0,'-i',out/'%07d.png']
    graph=f'[0:{m["stream"]}]{vf},format=rgba[src];[1:v]scale={w}:{h}:flags=bicubic,format=gray[mask];[src][mask]alphamerge[alpha]'
    common=[*seed,*matte,'-filter_complex',graph,'-map','[alpha]','-frames:v',n,'-an']
    refine=job.get('refine',True)
    def output(*opts):
        if not refine:
            ff(*common,*opts)
            return
        from refine import process
        update(89,'自动修边 · 检查背景残色')
        color=['-vf','scale=out_color_matrix=bt709,format=yuva444p10le',
               '-colorspace','bt709','-color_primaries','bt709','-color_trc','bt709'] if movie else []
        decode=sp.Popen(args(*common,'-pix_fmt','rgba','-f','rawvideo','pipe:1'),
                        stdout=sp.PIPE,creationflags=sp.CREATE_NO_WINDOW)
        encode=None
        try:
            encode=sp.Popen(args('-f','rawvideo','-pix_fmt','rgba','-video_size',f'{w}x{h}',
                                 '-r',rate,'-i','pipe:0',*color,*opts),
                            stdin=sp.PIPE,creationflags=sp.CREATE_NO_WINDOW)
            for i in range(n):
                raw=decode.stdout.read(w*h*4)
                if len(raw)!=w*h*4:raise ValueError('修边时原始画面读取不完整，请检查原片和磁盘')
                rgba=np.frombuffer(raw,np.uint8).reshape(h,w,4)
                encode.stdin.write(memoryview(process(rgba)))
                if i%4==0 or i==n-1:update(89+6*(i+1)/n,f'自动修边  {i+1} / {n}')
            encode.stdin.close()
            if decode.wait() or encode.wait():raise ValueError('修边素材编码失败，请检查空间和视频格式')
        finally:
            for proc in (decode,encode):
                if proc and proc.poll() is None:proc.kill();proc.wait()
            decode.stdout.close()
            if encode and not encode.stdin.closed:
                with contextlib.suppress(OSError):encode.stdin.close()
    if movie:
        output('-c:v','prores_ks','-profile:v','4','-pix_fmt','yuva444p10le','-alpha_bits','16','-threads','4',tmp/'result.mov')
        update(96,'生成透明素材预览')
        ff('-i',tmp/'result.mov','-vf','scale=720:-2,format=yuva420p','-an','-c:v','libvpx-vp9','-auto-alt-ref',0,'-deadline','realtime','-cpu-used',6,'-b:v','0','-crf',30,tmp/'preview.webm')
    else:
        output('-pix_fmt','rgba','-update',1,tmp/'result.png')
    (tmp/'result.json').write_text(json.dumps({'missing':missing[:24],'lost':len(missing),'frames':n,'gpu':gpu,'refine':refine}),encoding='utf8')
if __name__=='__main__':execute(json.loads(Path(sys.argv[1]).read_bytes()))
