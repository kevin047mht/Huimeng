"""Region repairs in original frame coordinates, before effects and cropping."""
import math
from PIL import Image,ImageDraw

def check(r,d):
    if not isinstance(r,dict):raise ValueError('请重新框选水印')
    x,y,w,h=r['box']
    s,t=r['start'],r['end']
    if not all(type(v) in (int,float) and math.isfinite(v) for v in (x,y,w,h,s,t)):
        raise ValueError('范围无效')
    if not (0<=x<x+w<=1.000001 and 0<=y<y+h<=1.000001 and 0<=s<t<=d+.001):
        raise ValueError('请检查水印选区和时间范围')
    if w*h>.15:raise ValueError('请贴着水印框选，避免大范围误修')
    if r.get('shape','rect') not in ('rect','ellipse'):raise ValueError('水印框无效')
def validate(e,d):
    rows=e.get('repairs',[])
    if not isinstance(rows,list) or len(rows)>20:raise ValueError('同一工程最多 20 处修补')
    for r in rows:check(r,d)
def filters(rows,m,tmp,start,end,still=False):
    result=[]
    W,H=m['w'],m['h']
    for idx,r in enumerate(rows):
        check(r,m['d'])
        s,t=r['start'],r['end']
        if t<=start or s>=end:continue
        x,y,w,h=r['box']
        X,Y=max(0,int(x*W)-1),max(0,int(y*H)-1)
        R,B=min(W,math.ceil((x+w)*W)+1),min(H,math.ceil((y+h)*H)+1)
        if R-X<5 or B-Y<5:raise ValueError('范围太窄，请稍微扩大水印框')
        if min(X,Y,W-R,H-B)<4:
            # Sample from the nearest clean interior line. The mask interpolator
            # has no outer neighbours at a frame edge and can produce false colour.
            X,Y=X//2*2,Y//2*2
            R,B=min(W,(R+1)//2*2),min(H,(B+1)//2*2)
            rw,rh=R-X,B-Y
            if max(Y,H-B)>=4 and (rh<=rw or max(X,W-R)<4):
                sy=B if H-B>=Y else Y-4
                sample=f'crop={rw}:4:{X}:{sy}'
            elif max(X,W-R)>=4:
                sx=R if W-R>=X else X-4
                sample=f'crop=4:{rh}:{sx}:{Y}'
            else:raise ValueError('水印周边可用区域太小')
            f=(f'split=2[b{idx}][s{idx}];[s{idx}]{sample},scale={rw}:{rh}:flags=bilinear[r{idx}];'
               f'[b{idx}][r{idx}]overlay=x={X}:y={Y}')
        elif r.get('shape','rect')=='rect':
            f=f'delogo=x={X}:y={Y}:w={R-X}:h={B-Y}'
        else:
            # For interior ellipses preserve the corners of the rectangle.
            path=tmp/f'repair{idx}.png'
            mask=Image.new('L',(W,H))
            draw=ImageDraw.Draw(mask)
            shape=draw.ellipse if r.get('shape')=='ellipse' else draw.rectangle
            shape((X,Y,R-1,B-1),fill=255)
            mask.save(path)
            arg=path.resolve().as_posix().replace(':',chr(92)+':')
            f="removelogo=filename='"+arg+"'"
        if not still:f+=f":enable='gte(t,{s-start:.9f})*lt(t,{t-start:.9f})'"
        result.append(f)
    return ','.join(result)
