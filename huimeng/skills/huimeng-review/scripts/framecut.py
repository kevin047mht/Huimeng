"""Framecut: private Codex video markup and cuts, one workspace per thread."""
import argparse, contextlib, hashlib, json, math, mimetypes, os, re, secrets, shutil, subprocess as sp
import msvcrt
import sys, time, threading, urllib.parse as url, urllib.request as request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from fractions import Fraction
from datetime import datetime

HERE=Path(__file__).resolve().parent
THREAD=os.getenv("CODEX_THREAD_ID","")
if not re.fullmatch(r"[a-zA-Z0-9_-]{4,100}",THREAD):
    raise SystemExit("缺少 Codex 对话标识，无法关联当前对话")
DATA_ROOT=Path(os.getenv('HUIMENG_HOME') or Path.home()/'Videos'/'绘梦')
if not DATA_ROOT.is_absolute():raise SystemExit('HUIMENG_HOME 必须是绝对路径')
BASE=DATA_ROOT/THREAD
BASE.mkdir(parents=True,exist_ok=True)
ACTIVE=BASE/"active.json"
RUNTIME=BASE/"runtime.json"
FORMATS={".mp4",".mov",".mkv",".webm",".avi",".m4v",".flv",".ts",".mpeg",".mpg"}
http=request.build_opener(request.ProxyHandler({}))
def encode(v):
    return json.dumps(v,ensure_ascii=False,allow_nan=False,indent=2).encode()
def read(path,default=None):
    return json.loads(path.read_bytes()) if path.exists() else default
def write(path,obj):
    tmp=path.with_suffix("."+secrets.token_hex(5)+".tmp")
    tmp.write_bytes(encode(obj))
    os.replace(tmp,path)
def output(obj):
    sys.stdout.buffer.write(encode(obj)+b"\n")
def run(args,timeout=180):
    r=sp.run(args,capture_output=True,creationflags=sp.CREATE_NO_WINDOW,timeout=timeout)
    if r.returncode: raise ValueError(r.stderr.decode("utf8","replace")[-500:] or "视频处理失败")
    return r.stdout
def ff(*args,timeout=7200):
    return run(["ffmpeg","-nostdin","-v","error","-protocol_whitelist","file,pipe",*map(str,args)],timeout)
def probe(path):
    info=json.loads(run(["ffprobe","-v","error","-protocol_whitelist","file,pipe","-show_streams","-show_format","-of","json",str(path)],60))
    v=next((s for s in info["streams"] if s["codec_type"]=="video" and not s.get("disposition",{}).get("attached_pic")),None)
    if not v: raise ValueError("没有找到视频轨")
    w,h=v["width"],v["height"]
    rot=next((s["rotation"] for s in v.get("side_data_list",[]) if "rotation" in s),0)
    if rot%180: w,h=h,w
    try: fps=float(Fraction(v["avg_frame_rate"])) or 25
    except Exception: fps=25
    d=float(v.get("duration") or info["format"].get("duration",0))
    if not (0<d<604800 and min(w,h)>=2): raise ValueError("时长或尺寸无效")
    return dict(w=w,h=h,d=d,fps=fps,audio=any(s["codec_type"]=="audio" for s in info["streams"]),codec=v["codec_name"],stream=v["index"])
def fingerprint(path):
    st=path.stat()
    return f"{path}|{st.st_size}|{st.st_mtime_ns}"
def folder(key):
    if not re.fullmatch("[a-f0-9]{16}",key): raise ValueError("工程标识不正确")
    return BASE/key
def current(key=None):
    k=key or read(ACTIVE,{}).get("id")
    return read(folder(k)/"project.json") if k else None
def verified(p):
    src=Path(p["src"])
    if not src.is_file() or fingerprint(src)!=p["fingerprint"]:
        raise ValueError("原视频已移动或更改，请重新打开视频。标注仍保留。")
    return src
def save(p):
    p["updated"]=datetime.now().astimezone().isoformat(timespec="milliseconds")
    p["rev"]+=1
    write(folder(p["id"])/"project.json",p)
def add_source(src,name=None):
    src=src.resolve(strict=True)
    if src.suffix.lower() not in FORMATS: raise ValueError("请使用本地视频文件")
    fp=fingerprint(src)
    key=hashlib.sha256(fp.encode()).hexdigest()[:16]
    loc=folder(key)
    loc.mkdir(exist_ok=True)
    if not current(key):
        meta=probe(src)
        edit=dict(marks=[],clips=[],crop=None,selected=None,play=0,start=0,end=meta["d"],serial=0,notes="")
        save(dict(id=key,name=name or src.name,src=str(src),fingerprint=fp,rev=0,meta=meta,edit=edit,brief=""))
    write(ACTIVE,{"id":key})
    return current(key)
def number(x,limit):
    if type(x) not in [float,int] or not 0<=x<=limit: raise ValueError("位置或时间超出范围")
def validate(e,d):
    if type(e.get("refine",True)) is not bool:raise ValueError("修边开关无效")
    effects.validate(e,d)
    repair.validate(e,d)
    stems.check(e.get('audio'),d)
    number(e["play"],d+.05)
    for c in [e,*e["clips"]]:
        number(c["start"],d)
        number(c["end"],d+.001)
        if c["start"]>=c["end"]: raise ValueError("结束时间须晚于起点")
    for c in e["clips"]:
        if c["kind"] not in ("keep","suggest","skip","change"): raise ValueError("未知片段")
    for m in e["marks"]:
        if m["tool"] not in ("pin","rect","pen","arrow","ellipse","circle","square","lasso","include","exclude") or not m["pts"]: raise ValueError("未知标记")
        number(m["t"],d+.05)
        for x,y in m["pts"]: number(x,1);number(y,1)
    if e["crop"]:
        x,y,w,h=e["crop"]
        for v in (x,y,w,h,x+w,y+h): number(v,1.000001)
        if min(w,h)<=0: raise ValueError("裁剪区域过小")

import vault,wallpaper
import stems,tempfile,effects,repair,pad,alignment,dialogue
LIBRARY=BASE.parent
JOBS={}
CONTROL=threading.Lock()
def job_state(p):
    return JOBS.get(p["id"],{"status":"idle"})
def tracks(p):
    return read(folder(p["id"])/"stems"/"tracks.json")
def run_matte(p,movie,progress):
    loc=folder(p["id"])
    e,m=p["edit"],p["meta"]
    ids=e.get("anchors",[])
    marks=[a for a in e["marks"] if a["id"] in ids]
    if not marks:raise ValueError("请先圈出主体，或选中标记并加入锚点")
    if movie:
        start,end=e["start"],e["end"]
        marks=[a for a in marks if start-.0001<=a["t"]<end]
        if not marks: raise ValueError("所选时间内没有锚点，请移动选区或补画一个框")
    else:
        anchor=next((a for a in marks if a["id"]==e["selected"]),marks[-1])
        start=min(anchor["t"],max(0,m["d"]-1/m["fps"]))
        end=min(m["d"],start+1/m["fps"])
        marks=[dict(a,t=start) for a in marks if abs(a["t"]-anchor["t"])<.5/m["fps"]]
    if not any(a["tool"]!="exclude" for a in marks):raise ValueError("请先框选主体再排除背景")
    count=max(1,round((end-start)*m["fps"]))
    if shutil.disk_usage(loc).free < 350000000+count*m["w"]*m["h"]*.94:raise ValueError("选段需要较多空间，请缩短选区或释放 数据盘空间")
    path=delivery_folder()
    path.mkdir(exist_ok=True)
    ext=".mov" if movie else ".png"
    result=path/(("跟踪" if movie else "抠图")+f"_{start:.2f}s_"+datetime.now().strftime("%m%d_%H%M%S")+"_"+secrets.token_hex(3)+ext)
    with tempfile.TemporaryDirectory(dir=loc) as temp:
        tmp=Path(temp)
        write(tmp/"job.json",dict(src=str(verified(p)),meta=m,start=start,end=end,movie=movie,refine=e.get("refine",True),anchors=marks,tmp=temp))
        ai=Path(os.getenv('HUIMENG_AI_PYTHON') or sys.executable)
        with (tmp/"log.txt").open("wb") as log:
            proc=sp.Popen([str(ai),"-B",str(HERE/"matte.py"),str(tmp/"job.json")],stdout=sp.PIPE,stderr=log,cwd=temp,creationflags=sp.CREATE_NO_WINDOW)
            try:
                for line in proc.stdout:
                    if line.strip().startswith(b"["):
                        try: pos,label=json.loads(line)
                        except (ValueError,TypeError):continue
                        progress(pos,label)
                code=proc.wait()
            finally:
                if proc.poll() is None:proc.kill();proc.wait()
        if code:
            err=(tmp/"log.txt").read_text("utf8","replace")
            (loc/"matte-error.log").write_text(err[-5000:],encoding="utf8")
            if 'out of memory' in err.lower():raise ValueError("可用显存不足，请暂停其他 GPU 任务后重试")
            raise ValueError(err.strip().splitlines()[-1][:200] if err else "跟踪失败，请缩短选段后重试")
        info=read(tmp/"result.json")
        (tmp/("result"+ext)).rename(result)
        if movie:
            preview=loc/("preview-"+result.stem+".webm")
            (tmp/"preview.webm").rename(preview)
        else:preview=result
        data=dict(file=str(result),preview=str(preview),movie=movie,start=start,end=end,info=info,anchorNumbers=[a["num"] for a in marks],subject=e.get("subject",""),rev=p["rev"])
        if movie:alignment.record(loc,result,"movie",start,end,"透明角色 · 自动修边" if info.get("refine") else "透明角色 · 原始轮廓")
        write(loc/"cutout.json",data)
        return data
def sub_settings(p):
    e=p["edit"]
    a=next((o for o in e["marks"] if o["id"]==e["selected"] and o["tool"] in ("rect","square")),None)
    if not a or len(a['pts'])<2:raise ValueError("请在画面上拖出字幕矩形框")
    (x,y),(u,v)=a["pts"][0],a["pts"][-1]
    return dict(rect=[min(x,u),min(y,v),abs(x-u),abs(y-v)],start=e["start"],end=e["end"],mark=a["id"],at=a["t"])
def sub_render(p,kind,progress):
    import desub
    verified(p)
    loc=folder(p["id"])
    preview=kind=="subtitle-preview"
    settings=None
    start,end=0,p['meta']['d']
    if kind!='subtitle-soft':
        settings=sub_settings(p)
        start,end=settings['start'],settings['end']
        if not start-.00001<=settings['at']<end:raise ValueError("请把字幕框所在帧包含在选区内")
        if preview:
            start=max(start,min(settings['at']-1.0,end-6.0))
            end=min(end,start+6.0)
        else:
            prev=read(loc/'sub-preview.json',{})
            if not prev.get('changed') or prev.get('settings')!=settings or not Path(prev.get('file','')).is_file():
                raise ValueError("选段或字幕框已变，请重新预览")
    data=desub.render(BASE,loc,p,'burned' if settings else 'soft',settings and settings['rect'],start,end,preview,progress)
    data.update(settings=settings,start=start,end=end)
    write(loc/('sub-preview.json' if preview else 'sub-export.json'),data)
    if preview:
        for f in loc.glob('desub_*.mp4'):
            if re.fullmatch(r'desub_[0-9a-f]{16}\.mp4',f.name) and f!=Path(data['file']):
                with contextlib.suppress(OSError):f.unlink()
    return data
def launch(p,kind,source=None):
    if kind in ("single","movie","align","subtitle-soft","subtitle-burned"):delivery_folder()
    if kind not in ("single","movie","tracks","dialogue","align","align-preview","subtitle-soft","subtitle-preview","subtitle-burned"):raise ValueError("未知任务")
    if not CONTROL.acquire(blocking=False):raise ValueError("上个任务还在本机运行，请稍后再试")
    j=JOBS[p["id"]]=dict(token=secrets.token_hex(4),status="running",kind=kind,percent=0,label="准备中")
    def progress(percent,label):j.update(percent=percent,label=label)
    def work():
        try:
            if kind=="tracks":
                loc=folder(p['id'])
                stems.separate(verified(p),loc,p["meta"],lambda n,t:progress(round(n*.75),t))
                try:j["data"]=dialogue.analyse(loc,lambda n,t:progress(75+round(n*.24),t))
                except Exception as exc:j["data"]=dict(warning=str(exc))
            elif kind=="dialogue":
                loc=dialogue.path_for(BASE,source or p['id'])
                j['data']=dict(dialogue.analyse(loc,progress),source=loc.name)
            elif kind.startswith("subtitle-"):j["data"]=sub_render(p,kind,progress)
            elif kind in ("align","align-preview"):
                verified(p)
                j["data"]=alignment.run(BASE,folder(p["id"]),p,kind=="align-preview",progress)
            else:j["data"]=run_matte(p,kind=="movie",progress)
            j.update(status="done",label="已完成",percent=100)
        except Exception as exc:j.update(status="error",label=str(exc))
        finally: CONTROL.release()
    threading.Thread(target=work,daemon=True).start()
    return j
def cli_audio_anchor(p,args):
    e=p["edit"]
    if args.use_marks is not None:
        nums=json.loads(args.use_marks)
        ids=[a["id"] for a in e["marks"] if a["num"] in nums]
        if len(ids)!=len(nums):raise ValueError("部分锚点编号不存在")
        e["anchors"]=ids
        if ids:e["selected"]=ids[-1]
    if args.anchor:
        t,x,y,w,h=json.loads(args.anchor)
        if w<=0 or h<=0:raise ValueError("无效的主体范围")
        item=dict(id=secrets.token_hex(8),num=e["serial"]+1,t=t,tool="rect",color="#95ffda",pts=[[x,y],[x+w,y+h]],note=args.subject or "")
        e["marks"].append(item)
        e["serial"]+=1
        e["selected"]=item["id"]
        e.setdefault("anchors",[]).append(item["id"])
        e["play"]=t
    if args.points:
        for t,x,y,inc in json.loads(args.points):
            item=dict(id=secrets.token_hex(8),num=e["serial"]+1,t=t,tool="include" if inc else "exclude",color="#95ffda" if inc else "#ff718a",pts=[[x,y]],note=args.subject or "")
            e["marks"].append(item)
            e["serial"]+=1
            e["selected"]=item["id"]
            e.setdefault("anchors",[]).append(item["id"])
            e["play"]=t
    if args.subject:e["subject"]=args.subject
    if args.span:e["start"],e["end"]=json.loads(args.span)
    validate(e,p["meta"]["d"])

def export(p):
    src=verified(p)
    e,m=p["edit"],p["meta"]
    effects.validate(e,m["d"])
    repair.validate(e,m['d'])
    ranges=[c for c in e["clips"] if c["kind"]=="keep"] or [e]
    path=delivery_folder()
    path.mkdir(exist_ok=True)
    name=re.sub(r'[<>:"/\\|?*\x00-\x1f]',"_",Path(p["name"]).stem).lstrip('.~ ')[:60] or '剪辑'
    dst=path/(name+"_"+datetime.now().strftime("%Y%m%d_%H%M%S")+"_"+secrets.token_hex(3)+".mp4")
    temp=folder(p["id"])/("export-"+secrets.token_hex(5))
    temp.mkdir()
    vf="scale=trunc(iw/2)*2:trunc(ih/2)*2"
    if e["crop"]:
        x,y,w,h=e["crop"]
        W,H=m["w"],m["h"]
        vf=f"crop={max(2,int(w*W)//2*2)}:{max(2,int(h*H)//2*2)}:{int(x*W)//2*2}:{int(y*H)//2*2}"
    try:
        parts=[]
        for i,c in enumerate(ranges):
            part=temp/f"{i}.mp4"
            extra=[]
            sound="0:a:0?"
            if m["audio"] and e.get("audio",{}).get("enabled"):
                audio=temp/f"{i}.wav"
                stems.mixfile(folder(p["id"]),e["audio"],c["start"],c["end"],audio)
                extra=["-i",audio]
                sound="1:a:0"
            pre=repair.filters(e.get("repairs",[]),m,temp,c["start"],c["end"])
            plates,graph=effects.filters(e.get("effects",[]),c,temp,i,m,2 if extra else 1,vf,pre)
            ff("-ss",c["start"],"-i",src,*extra,*plates,"-t",c["end"]-c["start"],*graph,"-map",sound,"-pix_fmt","yuv420p","-c:v","libx264","-preset","veryfast","-crf","17","-c:a","aac","-b:a","192k","-avoid_negative_ts","disabled",part)
            probe(part)
            parts.append("file '"+part.name+"'")
        manifest=temp/"list.txt"
        manifest.write_text("\n".join(parts),encoding="utf8")
        ff("-f","concat","-i",manifest,"-c","copy","-movflags","+faststart",temp/"final.mp4")
        check=probe(temp/"final.mp4")
        if abs(check["d"]-sum(c["end"]-c["start"] for c in ranges))>max(.35,.12*len(ranges)): raise ValueError("导出长度检查失败")
        (temp/"final.mp4").rename(dst)
        return dict(file=str(dst),meta=check)
    finally:
        shutil.rmtree(temp,ignore_errors=True)

def render(p,overview=False):
    from PIL import Image, ImageDraw, ImageFont
    from io import BytesIO
    src=verified(p)
    m,e=p["meta"],p["edit"]
    dest=folder(p["id"])/("overview.jpg" if overview else "focus.jpg")
    def frame(t,w):
        t=max(0,min(m["d"]-1/m["fps"],t))
        return Image.open(BytesIO(ff("-ss",t,"-i",src,"-map","0:"+str(m["stream"]),"-frames:v","1","-vf",f"scale={w}:-1","-f","image2pipe","-vcodec","mjpeg","pipe:1",timeout=60))).convert("RGB")
    if overview:
        sheet=Image.new("RGB",(1200,4*212),"#14181d")
        draw=ImageDraw.Draw(sheet)
        for i in range(16):
            t=(i+.5)*m["d"]/16
            im=frame(t,300)
            im.thumbnail((298,184))
            x,y=i%4*300,i//4*212
            sheet.paste(im,(x+int((300-im.width)/2),y))
            draw.text((x+9,y+186),f"{t:.2f} s",fill="#63efcf",font_size=16)
        sheet.save(dest,quality=92)
    else:
        sel=next((a for a in e["marks"] if a["id"]==e["selected"]),None)
        t=sel["t"] if sel else e["play"]
        im=frame(t,min(1280,m["w"]))
        w,h=im.size
        draw=ImageDraw.Draw(im)
        if e["crop"]:
            x,y,a,b=e["crop"]
            draw.rectangle((x*w,y*h,(x+a)*w,(y+b)*h),outline="#55f3b9",width=3)
        for a in e["marks"]:
            if abs(a["t"]-t)>.51/m["fps"]: continue
            pts=[(x*w,y*h) for x,y in a["pts"]]
            x,y=pts[0];X,Y=pts[-1];color=a["color"]
            if a["tool"] in ("rect","square"): draw.rectangle((min(x,X),min(y,Y),max(x,X),max(y,Y)),outline=color,width=4)
            elif a["tool"] in ("circle","ellipse"): draw.ellipse((min(x,X),min(y,Y),max(x,X),max(y,Y)),outline=color,width=4)
            elif a["tool"]=="lasso": draw.line(pts+[pts[0]],fill=color,width=4)
            elif a["tool"]=="arrow":
                ang=math.atan2(Y-y,X-x)
                draw.line([(x,y),(X,Y)],fill=color,width=4)
                for z in (ang+.5,ang-.5): draw.line([(X,Y),(X-22*math.cos(z),Y-22*math.sin(z))],fill=color,width=4)
            elif a["tool"]=="pen": draw.line(pts,fill=color,width=4)
            draw.ellipse((x-14,y-14,x+14,y+14),fill=color)
            draw.text((x,y),str(a["num"]),anchor="mm",fill="#071414",font_size=16)
        im.save(dest,quality=95)
    return str(dest)

LOCK=threading.RLock()
@contextlib.contextmanager
def locked():
    with LOCK, (BASE/"workspace.lock").open("a+b") as mutex:
        mutex.seek(0)
        msvcrt.locking(mutex.fileno(),msvcrt.LK_LOCK,1)
        try: yield
        finally:
            mutex.seek(0)
            msvcrt.locking(mutex.fileno(),msvcrt.LK_UNLCK,1)
def snapshot(p,mode,slot):
    f=live(p,mode)
    if not f: return None
    loc=folder(p["id"])
    for i,item in enumerate([f,*f.get("history",[])]):
        path=Path(item["image"])
        target=loc/f"read-{slot}-{mode}-{i}.jpg"
        tmp=target.with_suffix(".tmp")
        try: os.link(path,tmp)
        except OSError: shutil.copyfile(path,tmp)
        os.replace(tmp,target)
        item["image"]=str(target)
    return f
def snapshot_pair(p):
    with locked():
        count=folder(p["id"])/"read-count.json"
        slot=(read(count,0)+1)%12
        write(count,slot)
        return snapshot(p,"focus",slot),snapshot(p,"live",slot)
PREVIEW=threading.Lock()
def live(p,mode="focus"):
    loc=folder(p["id"])
    f=read(loc/(mode+".json"))
    if f: f["ageSeconds"]=round(time.time()-f["received"],3)
    return f
def capture(p,mode,q,data):
    if mode not in ("focus","live") or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"): raise ValueError("画面格式不正确")
    info=json.loads(q["info"][0])
    for k in ("x","y"):
        if info.get(k)!=None: number(info[k],1)
    number(info["t"],p["meta"]["d"]+.25)
    loc=folder(p["id"])
    prev=live(p,mode) or {}
    if info["at"]<prev.get("at",0): return {"old":True}
    n=prev.get("sequence",0)+1
    capacity=12 if mode=="focus" else 3
    jpg=loc/(mode+str(n%capacity)+".jpg")
    temp=jpg.with_suffix(".part")
    temp.write_bytes(data)
    os.replace(temp,jpg)
    info.update(sequence=n,received=time.time(),image=str(jpg))
    if mode=="focus":
        info["history"]=[{k:v for k,v in prev.items() if k not in ("ageSeconds","history")},*prev.get("history",[])][:capacity-1] if prev else []
    write(loc/(mode+".json"),info)
    return {"sequence":n}
_strip_lock=threading.Lock()
def filmstrip(p,loc):
    from PIL import Image
    import io
    src=verified(p)
    target=loc/'filmstrip.jpg'
    with _strip_lock:
        if target.is_file():return target.read_bytes()
        image=Image.new("RGB",(12*128,72),"#192236")
        for i in range(12):
            if (read(ACTIVE,{}) or {}).get('id')!=p['id']:raise ValueError("视频已切换")
            t=(i+.5)*p['meta']['d']/12
            try:
                data=ff('-ss',round(t,4),'-threads','2','-i',src,'-map','0:V:0','-frames:v',1,'-vf','scale=128:72:force_original_aspect_ratio=increase,crop=128:72','-f','image2pipe','-c:v','mjpeg','pipe:1',timeout=7)
                with Image.open(io.BytesIO(data)) as im:image.paste(im,(i*128,0))
            except (OSError,ValueError,sp.TimeoutExpired):
                if not i:raise
                image.paste(image.crop(((i-1)*128,0,i*128,72)),(i*128,0))
        out=io.BytesIO()
        image.save(out,format="JPEG",quality=86)
        tmp=loc/(secrets.token_hex(8)+'.tmp')
        tmp.write_bytes(out.getvalue())
        os.replace(tmp,target)
        return out.getvalue()

def delivery_folder():
    path=BASE/"导出"
    if path.is_symlink() or (hasattr(path,"is_junction") and path.is_junction()) or path.resolve()!=BASE.resolve()/"导出":
        raise ValueError("导出目录已被重定向，请检查本地路径")
    return path

def delivered_files():
    path=delivery_folder()
    files=[]
    if path.is_dir():
        for f in path.iterdir():
            if f.suffix.lower() not in FORMATS|{'.png','.jpg','.jpeg','.wav','.aac','.m4a','.flac','.mp3','.mka'}:
                continue
            try:
                if f.is_symlink() or not f.is_file() or f.resolve().parent!=path.resolve():continue
                st=f.stat()
                if st.st_size<=0:continue
                files.append(dict(name=f.name,bytes=st.st_size,updated=int(st.st_mtime*1000)))
            except OSError:continue
    files.sort(key=lambda x:(x["updated"],x["name"]),reverse=True)
    return dict(folder=str(path),items=files)

def locate_delivery(name,play):
    if not isinstance(name,str) or not name or any(c in name for c in '/\\:\0') or Path(name).name!=name:
        raise ValueError("请选择列表中的文件")
    if not any(r['name']==name for r in delivered_files()['items']):
        raise ValueError("文件已移动或不在本次导出目录，请刷新记录")
    path=delivery_folder()/name
    if play:
        os.startfile(str(path))
    else:
        sp.Popen([str(Path(os.environ["SystemRoot"])/"explorer.exe"),"/select,",str(path)],shell=False)

def studio_html():
    markup=(HERE/"index.html").read_text("utf8")
    panel=(HERE/"vault.html").read_text("utf8")
    panel+=(HERE/"water.html").read_text("utf8")
    for piece in ('menus.html','motion.html','delivery.html'):
        panel+=(HERE/piece).read_text("utf8")
    return markup.replace("</body>",panel+"</body>").encode("utf8")

class Handler(BaseHTTPRequestHandler):
    disable_nagle_algorithm=True
    def log_message(self,*a): pass
    def respond(self,data,code=200,typ="application/json; charset=utf-8"):
        if not isinstance(data,bytes): data=encode(data)
        self.send_response(code)
        self.send_header("Content-Type",typ)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:")
        self.send_header("X-Content-Type-Options","nosniff")
        self.end_headers()
        self.wfile.write(data)
    def media(self,src):
        size=src.stat().st_size
        start,end=0,size-1
        r=self.headers.get("Range")
        if r:
            match=re.fullmatch(r"bytes=(\d*)-(\d*)",r)
            if not match: return self.respond({},416)
            a,b=match.groups()
            start=int(a) if a else max(0,size-int(b))
            if a and b: end=min(int(b),end)
            if start>end: return self.respond({},416)
        self.send_response(206 if r else 200)
        self.send_header("Accept-Ranges","bytes")
        if r: self.send_header("Content-Range",f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length",str(end-start+1))
        self.send_header("Content-Type",{".wav":"audio/wav",".webm":"video/webm",".png":"image/png"}.get(src.suffix) or mimetypes.guess_type(src.name)[0] or "video/mp4")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Cache-Control","private, no-store")
        self.end_headers()
        with src.open("rb") as f:
            f.seek(start)
            remaining=end-start+1
            while remaining:
                buf=f.read(min(262144,remaining))
                if not buf: break
                self.wfile.write(buf)
                remaining-=len(buf)
    def do_GET(self):
        try: self.dispatch()
        except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError): pass
        except Exception as err:
            with contextlib.suppress(OSError): self.respond({"error":str(err)},400)
    do_POST=do_GET
    def dispatch(self):
        u=url.urlsplit(self.path)
        post=self.command=="POST"
        if self.headers.get("Host")!=self.server.host or not u.path.startswith(self.server.prefix) or (post and self.headers.get("Origin")!="http://"+self.server.host):
            return self.respond({},403)
        self.server.last=time.monotonic()
        action=u.path[len(self.server.prefix):]
        q=url.parse_qs(u.query)
        if not post and action=="": return self.respond(studio_html(),200,"text/html; charset=utf-8")
        if pad.link and pad.link.alive() and pad.link.project!=(read(ACTIVE,{}) or {}).get("id"):
            with locked():pad.link.switch(current())
        if not post and action=="maru.woff":
            return self.respond((HERE/"maru.woff").read_bytes(),200,"font/woff")
        if action.startswith("wallpaper-"):
            return wallpaper.dispatch(self,action,post,q,LIBRARY/"壁纸")
        if not post and action=="deliveries":return self.respond(delivered_files())
        if post and action=="delivery":
            n=int(self.headers.get("Content-Length","0"))
            if not 0<n<=4096:return self.respond({},400)
            data=json.loads(self.rfile.read(n))
            if not isinstance(data,dict) or data.get("op") not in ('folder','play','locate'):
                return self.respond({},400)
            if data['op']=='folder':
                dest=delivery_folder()
                dest.mkdir(exist_ok=True)
                os.startfile(str(dest))
            else:
                locate_delivery(data.get('name'),data['op']=='play')
            return self.respond({})
        if action=="glass":
            path=LIBRARY/'玻璃偏好.json'
            if post:
                n=int(self.headers.get('Content-Length','0'))
                if not 0<n<128:return self.respond({},400)
                values=json.loads(self.rfile.read(n))
                if not (isinstance(values,dict) and set(values)=={'blur','light'} and
                        all(type(x) is int and 0<=x<=100 for x in values.values())):return self.respond({},400)
                write(path,values)
            try:values=read(path,{})
            except (ValueError,OSError):values={}
            return self.respond(values)
        if action=="appearance":
            path=LIBRARY/'界面偏好.json'
            default={"theme":"lake","solid":False,"quiet":False}
            if post:
                length=int(self.headers.get("Content-Length","0"))
                if not 0<length<=256:return self.respond({},400)
                value=json.loads(self.rfile.read(length))
            else:
                try:value=read(path,default)
                except (OSError,ValueError):value=default
            valid=(isinstance(value,dict) and set(value)==set(default) and
                   value["theme"] in ("lake","rose","iris","ink","amber","glass") and
                   type(value['solid']) is bool and type(value['quiet']) is bool)
            if post and not valid:return self.respond({},400)
            if post:write(path,value)
            return self.respond(value if valid else default)
        if action.startswith("vault-"):
            if post and action=="vault-open":
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<2048:raise ValueError("参数无效")
                data=json.loads(self.rfile.read(size))
                path,name=vault.lookup(BASE,data['id'])
                key=hashlib.sha256(fingerprint(path.resolve()).encode()).hexdigest()[:16]
                if not current(key):probe(path)
                def same_project():
                    if data.get('from','')!=(read(ACTIVE,{}) or {}).get('id',''):
                        raise ValueError('视频已切换，请刷新后再打开')
                same_project()
                old=pad.link
                if old and old.alive():old.prepare(key)
                with locked():
                    same_project()
                    p=add_source(path,name)
                    if old and old.alive():old.switch(p)
                return self.respond(p)
            return vault.dispatch(self,action,post,q,BASE,[])
        if not post and action=="state": return self.respond(current())
        if not post and action=="ping":
            p=current()
            return self.respond([p["id"],p["rev"],job_state(p).get("token")] if p else [])
        if post:
            size=int(self.headers.get("Content-Length","0"))
            if action=="import":
                name=Path(q["name"][0]).name
                ext=Path(name).suffix.lower()
                if ext not in FORMATS: raise ValueError("视频格式不支持")
                if not 0<size<shutil.disk_usage(BASE).free-1024**3: raise ValueError("数据盘可用空间不足或文件为空")
                storage=BASE/"导入"
                storage.mkdir(exist_ok=True)
                target=storage/(secrets.token_hex(8)+ext)
                try:
                    with target.open("xb") as out:
                        while size:
                            block=self.rfile.read(min(size,2**20))
                            if not block: raise ValueError("导入中断")
                            size-=len(block)
                            out.write(block)
                    probe(target)
                    old=pad.link
                    if old and old.alive():
                        if q.get('from',[''])[0]!=old.project:raise ValueError('视频已切换，请刷新面板后再拖入')
                        key=hashlib.sha256(fingerprint(target.resolve()).encode()).hexdigest()[:16]
                        old.prepare(key)
                    with locked():
                        p=add_source(target,name)
                        if old and old.alive():old.switch(p)
                except Exception:
                    target.unlink(missing_ok=True)
                    raise
                return self.respond(p)
            if not 0<=size<=16*2**20: raise ValueError("标注过大")
            data=self.rfile.read(size)
        if post and action=='pad-feed':
            key=q.get('id',[''])[0]
            if not key or (read(ACTIVE,{}) or {}).get('id')!=key:
                return self.respond(dict(active=False,switched=True))
            return self.respond(pad.handle(action,{'id':key},json.loads(data)))
        with locked():
            p=current()
            if not p or p["id"]!=q.get("id",[""])[0]: return self.respond({"error":"当前视频已切换，请刷新面板"},409)
            if post and action in ("focus","live"): return self.respond(capture(p,action,q,data))
            if post and action in ("save","export","extract","launch"):
                changes=json.loads(data)
                if changes["rev"]!=p["rev"]:
                    if action=="save":
                        validate(changes["edit"],p["meta"]["d"])
                        write(folder(p["id"])/"conflict.json",changes)
                    return self.respond({"error":"另一面板已修改。已阻止覆盖并保存冲突草稿，请告诉我「恢复冲突草稿」"},409)
                if action=="save":
                    validate(changes["edit"],p["meta"]["d"])
                    p["edit"]=changes["edit"]
                    save(p)
                    return self.respond({"rev":p["rev"]})
        loc=folder(p["id"])
        if post and action in ("pad-start","pad-stop","pad-info","pad-feed","pad-ips","pad-pass"):
            return self.respond(pad.handle(action,p,json.loads(data)))
        if not post and action=="strip":return self.respond(filmstrip(p,loc),200,"image/jpeg")
        if action=="library":return self.respond(effects.library(LIBRARY,json.loads(data) if post else None))
        if post and action=="repair-preview":
            r=json.loads(data)
            m=p['meta']
            repair.check(r,m['d'])
            t=r['frame']
            number(t,m['d']+.05)
            if not r['start']<=t<r['end']:raise ValueError('请在时间选区内暂停，再框选水印')
            t=min(t,max(0,m["d"]-1/m["fps"]))
            with tempfile.TemporaryDirectory(dir=loc) as tmp:
                vf=repair.filters([r],m,Path(tmp),t,t+1/m['fps'],True)
                if not vf:raise ValueError('当前帧超出了选区')
                # Use the same source-resolution repair as export. Return a magnified before/after.
                x,y,w,h=r['box'];W,H=m['w'],m['h']
                cw=min(W,max(120,int(w*W*1.7)));ch=min(H,max(70,int(h*H*2.25)))
                X=max(0,min(W-cw,int((x+w/2)*W-cw/2)))
                Y=max(0,min(H-ch,int((y+h/2)*H-ch/2)))
                crop=f'crop={cw}:{ch}:{X}:{Y},scale=480:-2'
                graph=f"[0:{m['stream']}]split=2[a][b];[a]{crop}[old];[b]{vf},{crop}[new];[old][new]hstack[out]"
                image=ff('-ss',t,'-i',verified(p),'-filter_complex',graph,'-map','[out]','-frames:v',1,'-an','-f','image2pipe','-c:v','png','pipe:1')
                if not image:raise ValueError('预览读取失败，请在视频中间重新定位')
                return self.respond(image,200,'image/png')
        if post and action=="plate":
            return self.respond(effects.preview(json.loads(data),p["meta"]["w"],p["meta"]["h"]),200,"image/png")
        if not post and action=="pad-vector":
            active=pad.link
            if active:
                with active.guard:
                    if active.alive() and active.project==p['id'] and active.key:
                        return self.respond(dict(paired=True,ink=active.ink if pad.now()-active.ink_at<6 else None,queued=active.queue[-1:]))
            return self.respond(dict(paired=False))
        if not post and action=="studio":return self.respond(dict(job=job_state(p),tracks=tracks(p),cutout=read(loc/"cutout.json")))
        if not post and action=="job":return self.respond(job_state(p))
        if not post and action=="stem":
            k=q["key"][0]
            if k not in stems.KEYS:raise ValueError("没有此轨道")
            return self.media(loc/"stems"/(k+".wav"))
        if not post and action=="cutout":
            data=read(loc/"cutout.json")
            path=Path(data["preview"]).resolve()
            if path.parent not in (loc,BASE/"导出") or path.suffix not in (".webm",".png"):raise ValueError("无预览")
            return self.media(path)
        if post and action=="launch":return self.respond(launch(p,changes["kind"],changes.get("source")))
        if not post and action=="speech-sources":
            return self.respond(dialogue.sources(BASE,p['id']))
        if not post and action in ('speech-list','speech-wave','speech-audio'):
            src=dialogue.path_for(BASE,q['source'][0])
            if action=='speech-audio':return self.respond(dialogue.sample(src,float(q['a'][0]),float(q['b'][0])),200,'audio/wav')
            if action=='speech-list':return self.respond(dialogue.index(src))
            return self.respond(dialogue.waveform(src,float(q['a'][0]),float(q['b'][0])))
        if post and action in ("speech-copy","extract"):delivery_folder()
        if post and action=="speech-copy":
            return self.respond(dialogue.extract(BASE,json.loads(data)['line']))
        if post and action=="extract":
            key=changes["key"]
            data=stems.extract(BASE,loc,p,key)
            alignment.record(loc,data["file"],"wav",p["edit"]["start"],p["edit"]["end"],"已提取 · "+stems.LABELS[key])
            return self.respond(data)
        if not post and action=="sub-info":
            import desub
            return self.respond(dict(streams=desub.inspect_source(verified(p)),exported=read(loc/'sub-export.json')))
        if not post and action=="sub-preview":
            prev=read(loc/'sub-preview.json')
            if not prev:raise ValueError("请重新预览")
            path=Path(prev["file"]).resolve()
            if path.parent!=loc.resolve() or not re.fullmatch(r'desub_[0-9a-f]{16}\.mp4',path.name):raise ValueError("预览位置无效")
            return self.media(path)
        if not post and action=="align-list":
            return self.respond(dict(**alignment.catalog(loc,p),exported=read(loc/"aligned.json")))
        if not post and action=="aligned-preview":
            prev=read(loc/"aligned-preview.json")
            if not prev:raise ValueError("预览已失效")
            path=Path(prev["file"]).resolve()
            if path.parent!=loc.resolve() or path.suffix.lower()!=".webm":raise ValueError("预览位置无效")
            return self.media(path)
        if not post and action in ("video","proxy"):
            src=verified(p) if action=="video" else folder(p["id"])/"preview.webm"
            return self.media(src)
        if post and action=="convert":
            with PREVIEW:
                target=folder(p["id"])/"preview.webm"
                if not target.exists():
                    temp=target.with_name("preview_tmp.webm")
                    ff("-y","-i",verified(p),"-map","0:"+str(p["meta"]["stream"]),"-map","0:a:0?","-vf","scale='min(1280,iw)':-2","-c:v","libvpx-vp9","-deadline","realtime","-cpu-used","8","-row-mt","1","-crf","31","-b:v","0","-c:a","libopus",temp)
                    temp.replace(target)
            return self.respond({})
        if post and action=="export": return self.respond(export(p))
        if post and action=="folder":
            dest=delivery_folder()
            dest.mkdir(exist_ok=True)
            os.startfile(str(dest))
            return self.respond({})
        self.respond({},404)
def serve():
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    server.host=f"127.0.0.1:{server.server_port}"
    server.prefix="/"+secrets.token_urlsafe(24)+"/"
    server.last=time.monotonic()
    server.timeout=5
    write(RUNTIME,{"url":"http://"+server.host+server.prefix,"pid":os.getpid(),"build":Path(__file__).stat().st_mtime_ns})
    while time.monotonic()-server.last<4*3600: server.handle_request()
def running():
    try:
        r=read(RUNTIME)
        if r["build"]!=Path(__file__).stat().st_mtime_ns or not re.fullmatch(r"http://127\.0\.0\.1:\d+/[\w-]+/",r["url"]): return
        with http.open(r["url"]+"ping",timeout=.6) as res:
            if res.status==200: return r["url"]
    except Exception: return
def prepare(args):
    if args.project or args.source:
        before=current()
        if before and (addr:=running()):
            if args.source:
                path=Path(args.source).resolve(strict=True)
                if path.suffix.lower() not in FORMATS:raise ValueError('请使用本地视频文件')
                target=hashlib.sha256(fingerprint(path).encode()).hexdigest()[:16]
                if not current(target):probe(path)
            else:
                target=args.project
                if not current(target):raise ValueError('该对话没有此工程')
            if target!=before['id']:
                req=request.Request(addr+'pad-pass?id='+before['id'],data=encode(dict(target=target)),headers={'Origin':addr.rsplit('/',2)[0]})
                with http.open(req,timeout=20) as response:response.read()
    with locked(): return prepare_locked(args)
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--at",type=float)
    for a in ("source","brief","suggest","project","anchor","subject","span","process","points","use-marks"): ap.add_argument("--"+a)
    for a in ("serve","read","frame","overview","live","list","prepare","job"): ap.add_argument("--"+a,action="store_true")
    ap.add_argument("--wait",type=float,default=0)
    ap.add_argument("--library",action="store_true")
    ap.add_argument("--align")
    ap.add_argument("--lines",action="store_true")
    ap.add_argument("--strokes",action="store_true")
    ap.add_argument("--try-effect")
    ap.add_argument("--remove-effect")
    ap.add_argument("--accept-effect",action="store_true")
    ap.add_argument("--cancel-effect",action="store_true")
    ap.add_argument("--repair-mark",type=int)
    ap.add_argument("--effect",help="Place a chosen recipe or update one by id with a JSON object")
    ap.add_argument("--refine",choices=["on","off"])
    args=ap.parse_args()
    if args.serve: return serve()
    if args.library:return output(effects.library(LIBRARY))
    if args.list:
        return output([{k:p[k] for k in ("id","name","updated")} for p in (read(f) for f in BASE.glob("*/project.json"))])
    finish(args,prepare(args))
def prepare_locked(args):
    if args.project:
        if not current(args.project): raise ValueError("该对话没有此工程")
        write(ACTIVE,{"id":args.project})
    p=add_source(Path(args.source)) if args.source else current()
    if sum(bool(x) for x in (args.effect,args.try_effect,args.accept_effect,args.cancel_effect,args.remove_effect))>1:raise ValueError("一次只处理一条效果指令")
    if args.align or args.remove_effect or args.repair_mark or args.try_effect or args.accept_effect or args.cancel_effect or args.effect or args.refine or args.suggest or args.brief or args.at is not None or args.anchor or args.subject or args.span or args.points or args.use_marks:
        if not p: raise ValueError("请先载入视频")
        if args.anchor or args.subject or args.span or args.points or args.use_marks:cli_audio_anchor(p,args)
        e=p["edit"]
        if args.align:
            e["align"]=json.loads(args.align)
            alignment.resolve(folder(p["id"]),p)
        if args.repair_mark:
            mark=next((a for a in e["marks"] if a["num"]==args.repair_mark),None)
            if not mark or mark["tool"] not in ("rect","square","ellipse","circle"):raise ValueError("请先选一个水印框")
            x,y=zip(*mark["pts"])
            row=dict(box=[min(x),min(y),max(x)-min(x),max(y)-min(y)],start=e["start"],end=e["end"],
                     shape="ellipse" if mark["tool"] in ("ellipse","circle") else "rect",num=mark["num"])
            rows=e.setdefault("repairs",[])
            if not any(all(r.get(k)==row[k] for k in ("box","start","end","shape")) for r in rows):rows.append(row)
            repair.validate(e,p["meta"]["d"])
        if args.remove_effect:
            target=e.get("fxSelected") if args.remove_effect=="selected" else args.remove_effect
            if not any(x["id"]==target for x in e.get("effects",[])):raise ValueError("请先选中一条视频里的效果")
            e["effects"]=[x for x in e["effects"] if x["id"]!=target]
            if e.get("fxSelected")==target:e["fxSelected"]=None
            if (e.get("fxDraft") or {}).get("id")==target:e.pop("fxDraft",None)
        if args.cancel_effect:e.pop("fxDraft",None)
        if args.effect or args.try_effect or args.accept_effect:
            items=e.get("effects",[])
            if args.accept_effect:
                a=e.get("fxDraft")
                if not a:raise ValueError("没有待确认的预览")
            else:
                update=json.loads(args.try_effect or args.effect)
                if not isinstance(update,dict):raise ValueError("请提供效果设置")
                target=update.get("id")
                if target=="selected":
                    target=e.get("fxSelected")
                    if not target:raise ValueError("请先选中已放入的效果")
                if target=="draft":
                    old=e.get("fxDraft")
                    if not old:raise ValueError("没有待调整的试稿")
                    target=old["id"]
                else:old=next((x for x in items if x["id"]==target),None)
                if target and not old:raise ValueError("未找到这条效果")
                choice=e.get("fxChoice") or {}
                a={**(old or choice),**(choice if update.get("applyChoice") else {}),**update}
                effects.check(a)
                t=a.get("t",args.at if args.at is not None else e["play"])
                if not 0<=t<p["meta"]["d"]:raise ValueError("落点在片外，请先选时间")
                a={**effects.recipe(a),"text":a["text"],"x":a.get("x",.5),"y":a.get("y",.78),
                   "t":t,"id":target or secrets.token_hex(8)}
            if args.try_effect:e["fxDraft"]=a
            else:
                e.pop("fxDraft",None)
                e["effects"]=items+[a] if not any(x["id"]==a["id"] for x in items) else [a if x["id"]==a["id"] else x for x in items]
                e["fxChoice"]={**effects.recipe(a),"text":a["text"]}
                e["fxSelected"]=a["id"]
            e["play"]=min(max(0,p["meta"]["d"]-1/p["meta"]["fps"]),a["t"]+a["duration"]*.35)
            effects.validate(e,p["meta"]["d"])
        if args.refine:p["edit"]["refine"]=args.refine=="on"
        if args.at is not None:
            number(args.at,p["meta"]["d"])
            p["edit"]["play"]=args.at
            p["edit"]["selected"]=None
        if args.brief: p["brief"]=args.brief
        if args.suggest:
            clips=p["edit"]["clips"]
            for a,b,note in json.loads(args.suggest):
                if not any((c["start"],c["end"],c["note"])==(a,b,note) for c in clips):
                    clips.append(dict(id=secrets.token_hex(6),kind="suggest",start=a,end=b,note=note))
            validate(p["edit"],p["meta"]["d"])
        save(p)
        if args.effect or args.accept_effect:effects.library(LIBRARY,dict(e["fxChoice"],action="use"))
    return p
def finish(args,p):
    if args.job:
        addr=running()
        if not addr or not p: return output({"status":"offline"})
        with http.open(addr+"job?id="+p["id"],timeout=5) as r: return output(json.load(r))
    if args.prepare: return output(p)
    if args.strokes:
        if not p:return output({'empty':True})
        e=p['edit']
        last=next((m for m in reversed(e['marks']) if m.get('padSession')),None)
        def coords(m):
            return {k:m[k] for k in ('tool','pts','color','t','num') if k in m}
        livepad=None
        with contextlib.suppress(Exception):
            if addr:=running():
                with http.open(addr+'pad-vector?id='+p['id'],timeout=.65) as response:
                    livepad=json.load(response)
        return output(dict(at=e['play'],selected=e.get('selected'),tablet=livepad,lastPad=coords(last) if last else None,
            marks=[coords(m) for m in e['marks'] if abs(m['t']-e['play'])<.51/p['meta']['fps']]))
    if args.lines and p:
        return output(dict(sources=dialogue.sources(BASE,p['id']),index=dialogue.index(folder(p['id'])),selection=p['edit'].get('speech')))
    if args.live or args.read or args.frame or args.overview or args.wait:
        if not p: return output({"empty":True})
        focus=live(p)
        changed=False
        if args.wait:
            limit=time.monotonic()+min(args.wait,120)
            while time.monotonic()<limit:
                time.sleep(.07)
                newer=live(p)
                if newer and newer.get("sequence")!=(focus or {}).get("sequence") and newer.get("x") is not None and newer["reason"] in ("标记","选中","裁剪"):
                    changed=True
                    break
            p=current()
        if args.overview: return output({"overview":render(p,True),"meta":p["meta"]})
        if args.frame: return output({"frame":render(p)})
        focus,player=snapshot_pair(p)
        result={"video":p["name"],"focus":focus,"live":player,"liveEnabled":p["edit"].get("live",True),"rev":p["rev"],"selected":p["edit"]["selected"]}
        if args.wait: result["pointReceived"]=changed
        if args.read:
            result["project"]=p
            result["lastPadMark"]=next((a for a in reversed(p["edit"]["marks"]) if a.get("padSession")),None)
            result["tracksReady"]=bool(tracks(p))
            result["subtitleExport"]=read(folder(p["id"])/"sub-export.json")
            result["subtitlePreview"]=read(folder(p["id"])/"sub-preview.json")
            result["dialogueReady"]=bool(dialogue.index(folder(p['id'])))
            result["alignItems"]=alignment.catalog(folder(p["id"]),p)
            result["aligned"]=read(folder(p["id"])/"aligned.json")
            result["cutout"]=read(folder(p["id"])/"cutout.json")
            result["conflict"]=read(folder(p["id"])/"conflict.json")
        return output(result)
    addr=running()
    if not addr:
        with (BASE/"service.log").open("ab") as log:
            sp.Popen([sys.executable,"-B",str(Path(__file__).resolve()),"--serve"],cwd=HERE,stdin=sp.DEVNULL,stdout=log,stderr=log,creationflags=sp.CREATE_NO_WINDOW)
        for _ in range(70):
            time.sleep(.1)
            addr=running()
            if addr: break
    if not addr: raise RuntimeError("绘梦服务未能启动，请检查本对话的 service.log")
    if args.process and p:
        req=request.Request(addr+"launch?id="+p["id"],data=encode(dict(kind=args.process,rev=p["rev"])),headers={"Origin":addr.rsplit("/",2)[0]})
        with http.open(req,timeout=10) as r:output({"url":addr,"job":json.load(r)})
    else:output({"url":addr,"video":p and p["name"]})
if __name__=="__main__": main()
