"""Desktop effect recipes. No media, positions or wording in the shared library."""
import json, re, sqlite3, hashlib, time, io, contextlib
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageColor, ImageChops
KINDS=['宽字镂空','实心字幕','横飞弹幕','跳动指示','斜光擦屏','故障切片','柔光扫过']
STYLES=['可爱纯色','像素','故障色','赛博朋克','高光']
def recipe(a):
    r={k:a[k] for k in ('kind','style','color','size','duration')}
    if r['kind'] not in KINDS or r['style'] not in STYLES or not re.fullmatch('#[0-9a-fA-F]{6}',r['color']):raise ValueError('未知效果')
    for k,lo,hi in [('size',.5,2),('duration',.2,12)]:
        if type(r[k]) not in (float,int) or not lo<=r[k]<=hi:raise ValueError('效果参数超出范围')
    r["color"]=r["color"].lower()
    for k in ("size","duration"):r[k]=float(r[k])
    return r
def check(a):
    recipe(a)
    if not isinstance(a['text'],str) or len(a['text'])>40 or any(ord(c)<32 for c in a['text']):raise ValueError('文字限单行 40 字')
def validate(e,d):
    items=e.get('effects',[])
    if not isinstance(items,list) or len(items)>60:raise ValueError('每个视频最多叠加 60 个效果')
    if e.get('fxChoice'):check(e['fxChoice'])
    for a in items+([e['fxDraft']] if e.get('fxDraft') else []):
        check(a)
        for k,v in [('x',1),('y',1),('t',d)]:
            if type(a[k]) not in (int,float) or not 0<=a[k]<=v:raise ValueError('请检查效果时间和位置')
def library(root,change=None):
    with contextlib.closing(sqlite3.connect(root/'个人效果库.sqlite3',timeout=8)) as db,db:
        db.execute("CREATE TABLE IF NOT EXISTS fx (key TEXT PRIMARY KEY, data TEXT, used INTEGER, star INTEGER, seen REAL)")
        if change:
            data=json.dumps(recipe(change),sort_keys=True,ensure_ascii=False)
            key=hashlib.sha256(data.encode()).hexdigest()
            if change.get('action')=='star':
                db.execute("INSERT INTO fx VALUES (?,?,0,1,?) ON CONFLICT(key) DO UPDATE SET star=1-star,seen=excluded.seen",(key,data,time.time()))
            elif change.get('action')=='use':
                db.execute("INSERT INTO fx VALUES (?,?,1,0,?) ON CONFLICT(key) DO UPDATE SET used=used+1,seen=excluded.seen",(key,data,time.time()))
            elif change.get('action')=='forget':db.execute('DELETE FROM fx WHERE key=?',(key,))
            else:raise ValueError('未知操作')
        return [dict(json.loads(data),uses=n,star=bool(star)) for data,n,star in db.execute('SELECT data,used,star FROM fx WHERE used>0 OR star=1 ORDER BY star DESC,used DESC,seen DESC')]
def plate(a,w,h):
    check(a)
    k=KINDS.index(a['kind']);st=STYLES.index(a['style'])
    c=ImageColor.getrgb(a['color']); size=a['size']
    u=min(w/1280,h/720);px=max(14,min(260,round(66*size*u)))
    if k<=2:
        text=a['text'].strip() or '绘梦'
        font=ImageFont.truetype('C:/Windows/Fonts/msyhbd.ttc',px)
        x,y,X,Y=font.getbbox(text)
        pad=round(px*.35)
        im=Image.new('RGBA',(max(1,X-x+2*pad),max(1,Y-y+2*pad)))
        stroke=max(1,round(px*(.054 if k==0 else .033)))
        mask=Image.new('L',im.size)
        ImageDraw.Draw(mask).text((pad-x,pad-y),text,font=font,fill=255,stroke_width=stroke,stroke_fill=255)
        hole=Image.new('L',im.size)
        if k==0:
            ImageDraw.Draw(hole).text((pad-x,pad-y),text,font=font,fill=255)
            mask=ImageChops.subtract(mask,hole)
        def layer(color,delta,m=mask):
            im.paste((*color,255),delta+(delta[0]+im.width,delta[1]+im.height),m)
        if st in (3,4):layer(c,(0,0),mask.filter(ImageFilter.GaussianBlur(max(1,px/15))))
        depth=max(1,round(px*.075))
        for i in range(depth,0,-1):layer((30,17,57),(i,i))
        if st in (2,3):
            layer((255,40,111),(-depth,0));layer((20,235,246),(depth,0))
        layer(c,(0,0))
        if k==0:im.putalpha(ImageChops.subtract(im.getchannel('A'),hole))
        maxwidth=int(w*.94)
        target=min(maxwidth,round(im.width*(1.32 if k==0 else 1)))
        im=im.resize((max(2,target),max(2,round(im.height*min(1,target/im.width)))),Image.Resampling.LANCZOS)
    elif k==4:
        wide=int(w*.68*size+h*.26)
        im=Image.new('RGBA',(wide,h));g=ImageDraw.Draw(im)
        sl=int(h*.22)
        for left,right,color in [(0,.025,c),(.05,.81,c),(.81,.92,(245,247,255)),(.94,1,c)]:
            a1=int(left*(wide-sl));b=int(right*(wide-sl))
            g.polygon([(a1+sl,0),(b+sl,0),(b,h),(a1,h)],fill=(*color,245))
    else:
        side=max(24,round([0,0,0,113,0,271,480][k]*u*size))
        im=Image.new('RGBA',(side,side));g=ImageDraw.Draw(im);s=side/100
        if k==3:
            g.ellipse((12*s,12*s,88*s,88*s),outline=(*c,185),width=max(1,int(2*s)))
            g.ellipse((42*s,42*s,58*s,58*s),fill=c)
            for i in (0,90,180,270):g.arc((6*s,6*s,94*s,94*s),i-15,i+15,fill=c,width=max(1,int(s*5)))
        elif k==5:
            for i in range(19):
                x=(i*17)%58;y=(i*23)%67+16
                g.rectangle((x*s,y*s,(x+12+i%5*7)*s,(y+1+i%3)*s),fill=(*(c if i%3 else (255,42,99)),160+i%4*20))
        else:
            for j in range(50,0,-1):
                g.ellipse(((50-j)*s,(50-j)*s,(50+j)*s,(50+j)*s),fill=(*c,round(195*(1-j/50)**2)))
            g.line((10*s,50*s,90*s,50*s),fill=(*c,204),width=max(1,int(s*.6)))
    if st==1:
        f=max(2,round(u*4))
        im=im.resize((max(1,im.width//f),max(1,im.height//f)),Image.Resampling.BOX).resize(im.size,Image.Resampling.NEAREST)
    return im
def preview(a,w,h):
    scale=min(1,840/max(w,h))
    im=plate(a,max(2,round(w*scale)),max(2,round(h*scale)))
    buf=io.BytesIO();im.save(buf,'PNG');return buf.getvalue()
def filters(items,clip,tmp,i,m,offset,vf,pre=''):
    # Match the browser's analytic paths, before applying the original crop.
    inputs=[];ops=[];last='0:'+str(m['stream'])
    if pre:
        ops.append(f'[{last}]{pre}[repaired]')
        last='repaired'
    for j,a in enumerate(items):
        start=a['t']-clip['start'];dur=a['duration']
        if start+dur<=0 or a['t']>=clip['end']:continue
        img=tmp/f'layer{i}_{j}.png';plate(a,m['w'],m['h']).save(img)
        inputs+=['-i',img]
        k=KINDS.index(a['kind']);q=f'((t-({start:.8f}))/{dur:.8f})'
        x=f"W*{a['x']:.8f}-w/2";y=f"H*{a['y']:.8f}-h/2"
        if k<2:y+=f'+H*0.075*pow(max(0,1-{q}*5),3)'
        if k==2:x=f'W-(W+w)*{q}'
        if k==3:y+=f'-H*.025*sin(2*PI*{q})'
        if k==4:x=f'-w+(W+w)*{q}';y='0'
        if k==5:x+=f'+W*.018*sin(30*PI*{q})'
        if k==6:x+=f'+W*.28*({q}-.5)'
        label=f'fx{j}';on=f'gte(t,{start:.8f})*lt(t,{start+dur:.8f})'
        ops.append(f"[{last}][{offset}:v]overlay=x='{x}':y='{y}':enable='{on}':eval=frame:format=auto[{label}]")
        last=label;offset+=1
    if not ops:return [],['-map','0:'+str(m['stream']),'-vf',vf]
    ops.append(f'[{last}]{vf},format=yuv420p[done]')
    return inputs,['-filter_complex',';'.join(ops),'-map','[done]']
