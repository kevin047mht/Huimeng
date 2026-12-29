"""Refine straight RGBA by sampling the local foreground and exposed backdrop."""
import numpy as np
import cv2 as cv
U=np.uint8
F=np.float32
def ramp(a,start,end):
    t=np.clip((a-start)/(end-start),0,1)
    return t*t*(3-2*t)
def blur(a,r):
    return cv.boxFilter(a,-1,(2*r+1,2*r+1),borderType=cv.BORDER_REPLICATE)
def gauss(a,s):
    return cv.GaussianBlur(a,(0,0),s,borderType=cv.BORDER_REPLICATE)
def guide(g,a,r,eps):
    mg=blur(g,r);ma=blur(a,r)
    slope=(blur(g*a,r)-ma*mg)/(blur(g*g,r)-mg*mg+eps)
    return blur(slope,r)*g+blur(ma-slope*mg,r)
def process(img):
    alpha=img[:,:,3]
    x,y,w,h=cv.boundingRect((alpha>90).astype(U))
    target=np.zeros_like(img)
    if w<8 or h<8:return img.copy()
    region=np.s_[max(0,y-32):min(img.shape[0],y+h+32),max(0,x-32):min(img.shape[1],x+w+32)]
    buf=img[region]
    rgb=np.ascontiguousarray(buf[:,:,:3])
    a=buf[:,:,3].astype(F)/255.
    luma=cv.cvtColor(rgb,cv.COLOR_RGB2GRAY).astype(F)
    strength=float(ramp(F(w),180.,530.))
    # Refine the narrow optical edge, away from illumination in the interior.
    small=cv.getStructuringElement(cv.MORPH_ELLIPSE,(3,3))
    inside=cv.erode(a,small)
    outside=cv.dilate(a,small)
    matte=guide(luma,a,3,39)
    matte=np.clip((matte-.066)*1.04,0,1)
    matte=np.clip(.68*matte+.32*inside,0,1)
    matte=np.maximum(matte,np.minimum(inside,.995))
    # Only suppress highlights backed by nearby bright exterior AND dark foreground.
    # Never infer the backdrop from transparent black (e.g. a pre-multiplied source).
    neutral=rgb.min(axis=2).astype(F)
    white=ramp(neutral,145+strength*12,202+strength*10)
    exposed=white*(1-ramp(a,.025,.25))
    dark=(1-ramp(neutral,105,157))*ramp(inside,.55,.95)
    radius=max(5,min(26,round(min(w,h)*.18)))
    def nearby(field,r):
        return cv.dilate(blur(field,1),np.ones((2*r+1,2*r+1),U))
    bright_bg=nearby(exposed,radius)
    dark_fg=nearby(dark,8)
    field=nearby(exposed,7)*dark_fg
    # Tighten a connected, bright slit only in a predominantly dark subject.
    # Protect internal white details which cannot be reached from the exterior.
    _,ids,stats,_=cv.connectedComponentsWithStats((neutral>151).astype(U))
    allowed=np.zeros(int(ids.max())+1,U)
    allowed[ids[exposed>.52]]=1
    allowed[0]=0
    hardbg=ramp(blur(white,2),.11,.55)*bright_bg*allowed[ids]*dark_fg
    fraction=float(dark.sum()/max(1.,inside.sum()))
    silhouette=float(ramp(F(fraction),.72,.97))
    # Enclosed slits can be separated from the exterior by an occluding limb.
    # Require very dark surroundings, similar exposed white and a narrow gap.
    deep=(1-ramp(luma,42.,86.))*ramp(inside,.6,.98)
    shadow=float(ramp(F(deep.sum()/max(1.,inside.sum())),.64,.84))
    if shadow>0 and exposed.max()>.6:
        reach=max(8,min(46,round(min(w,h)*.45)))
        source=nearby(exposed,reach)
        # A compact highlight, e.g. a white badge on a dark shirt, is not a slit.
        widths,heights=stats[:,cv.CC_STAT_WIDTH],stats[:,cv.CC_STAT_HEIGHT]
        narrow=(np.maximum(widths,heights)>=1.7*np.minimum(widths,heights))
        slit=(narrow & (np.minimum(widths,heights)<=reach*.76)) | (allowed!=0)
        slit[0]=False
        evidence=nearby(slit[ids].astype(F),2)
        match=ramp(source,.22,.78)*nearby(deep,15)*shadow*evidence
        shadow_band=match*ramp(blur(white,2),.03,.38)
        hardbg=np.maximum(hardbg,shadow_band)
        field=np.maximum(field,match*nearby(white,5))
    haze=ramp(neutral,38.,111.)*silhouette*shadow
    matte*=1-np.maximum(white,haze)*hardbg
    # Use locally sampled inner foreground and outer background to solve edge opacity.
    kernel=cv.getStructuringElement(cv.MORPH_RECT,(11,11))
    lo=cv.erode(matte,small,iterations=3)
    hi=cv.dilate(matte,small,iterations=4)
    band=(hi>.01)&(lo<.995)
    if not band.any():return img.copy()
    yy,xx=np.nonzero(band)
    fgsel=(lo>.62)&(white*field<.12)
    weight=fgsel.astype(F)
    norm=blur(weight,6)
    ref=blur(rgb.astype(F)*weight[:,:,None],6)[yy,xx]/np.maximum(norm[yy,xx,None],.0001)
    v=rgb[yy,xx].astype(F)
    ok=norm[yy,xx]>.01
    ref[~ok]=v[~ok]
    high=cv.dilate(luma,kernel)[yy,xx]
    low=cv.erode(luma,kernel)[yy,xx]
    mix=matte[yy,xx]
    Y=luma[yy,xx]
    Yref=ref@np.array([.299,.587,.114],F)
    # Suppress spill from the bright exterior only along supported edges.
    darkbg=field[yy,xx]*ramp(high,166.,222.)*ramp(high-low,46.,115.)
    brightY=np.maximum(high-5,186)
    base=np.minimum(np.maximum(Yref,low+4),brightY-45)
    cover=np.clip((brightY-Y)/(brightY-base),0,1)
    cover=ramp(cover,.045,.94)
    maygrow=ramp(outside[yy,xx],.0,.65)
    cover=np.minimum(cover,np.maximum(maygrow,mix))
    mix=mix*(1-darkbg)+cover*darkbg
    mix*=1-np.maximum(white[yy,xx],haze[yy,xx])*hardbg[yy,xx]
    mix*=1-haze[yy,xx]*field[yy,xx]
    matte[yy,xx]=mix
    # Smooth the residual subpixel bright edge but keep the interior opaque.
    # Straight RGB decontamination only at uncertain edge pixels.
    fringe=ramp(Y-base,5.,55.)*darkbg
    factor=np.maximum((1-mix)*.73,fringe*.96)
    factor=np.maximum(factor,field[yy,xx]*shadow*ramp(neutral[yy,xx],15.,57.)*.6)
    factor*=np.where(ok,1.,.63)
    rgb[yy,xx]=np.clip(v+(ref-v)*factor[:,None],0,255).astype(U)
    # Retain small detail, with a subpixel roll-off to avoid a hard digital contour.
    matte=gauss(matte,.63+strength*.17)
    matte=np.clip((matte-.013)/.98,0,1)
    dst=target[region]
    dst[:,:,:3]=rgb
    dst[:,:,3]=np.rint(matte*255).astype(U)
    if matte.sum()<a.sum()*.55:return img.copy()
    return target
