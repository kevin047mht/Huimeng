"""Opt-in local tablet companion. The editor remains loopback-only."""
import os, sys, base64, ipaddress, json, re, secrets, subprocess, threading, time
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
HERE=Path(__file__).resolve().parent
PORT=47826
now=time.monotonic
private=[ipaddress.ip_network(v) for v in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')]
def addresses():
    # Avoid depending on Windows networking cmdlets. List active Wi-Fi and
    # Ethernet before VPNs and virtual adapters, keeping manual selection.
    cmd="""$rows=foreach($a in [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()){
 if($a.OperationalStatus -ne 'Up' -or $a.NetworkInterfaceType -eq 'Loopback'){continue}
 $ip=$a.GetIPProperties()
 foreach($u in $ip.UnicastAddresses){
  if($u.Address.AddressFamily -ne 'InterNetwork' -or $u.DuplicateAddressDetectionState -ne 'Preferred'){continue}
  [pscustomobject]@{ IPAddress=$u.Address.ToString(); Mask=$u.IPv4Mask.ToString(); Kind=[int]$a.NetworkInterfaceType; Gateway=($ip.GatewayAddresses.Count -gt 0); Virtual=($a.Description -match 'Hyper-V|VMware|VirtualBox|Loopback|TAP-Windows|WSL|VPN') }
 }
}
ConvertTo-Json -Compress -InputObject @($rows)"""
    try:
        output=subprocess.check_output(['powershell.exe','-NoProfile','-NonInteractive','-Command',cmd],
            creationflags=subprocess.CREATE_NO_WINDOW,timeout=10,stderr=subprocess.DEVNULL)
        rows=json.loads(output)
    except (OSError,subprocess.SubprocessError,ValueError):
        raise ValueError('未能读取网卡，请检查电脑网络后重试') from None
    result={}
    for row in sorted(rows,key=lambda r:(r['Virtual'],r['Kind'] not in (6,71),not r['Gateway'],r['Kind']!=71)):
        ip=ipaddress.ip_address(row['IPAddress'])
        net=ipaddress.ip_network((str(ip),row['Mask']),strict=False)
        if any(net.subnet_of(n) for n in private) and net.prefixlen<32:
            result[str(ip)]=net
    return result
def qr(peer):
    cmd="""import sys,secrets
import cv2
url=sys.stdin.read().strip()
scanner=cv2.QRCodeDetector()
for i in range(8):
    ticket=secrets.token_urlsafe(24)
    s=url+'#'+ticket
    a=cv2.QRCodeEncoder_create().encode(s)
    a=cv2.copyMakeBorder(a,4,4,4,4,cv2.BORDER_CONSTANT,value=255)
    bmp=cv2.resize(a,None,fx=8,fy=8,interpolation=cv2.INTER_NEAREST)
    if scanner.detectAndDecode(bmp)[0]==s:break
sys.stdout.buffer.write(ticket.encode()+cv2.imencode('.png',bmp)[1].tobytes())"""
    raw=subprocess.check_output([str(Path(os.getenv('HUIMENG_AI_PYTHON') or sys.executable)),'-B','-c',cmd],input=peer.url.encode(),
        creationflags=subprocess.CREATE_NO_WINDOW,timeout=15,stderr=subprocess.DEVNULL)
    peer.ticket=raw[:32].decode('ascii')
    return 'data:image/png;base64,'+base64.b64encode(raw[32:]).decode()
def stroke(ev):
    tool=ev.get('tool')
    if tool not in ('pen','arrow','rect','ellipse','pin'):raise ValueError()
    pts=ev['pts']
    if not isinstance(pts,list) or not 1<=len(pts)<=4096:raise ValueError()
    for pt in pts:
        if not isinstance(pt,list) or len(pt)!=2 or not all(type(v) in (int,float) and 0<=v<=1 for v in pt):raise ValueError()
    if not re.fullmatch('#[0-9a-fA-F]{6}',ev['color']):raise ValueError()
    if not re.fullmatch('[a-f0-9]{20}',ev['id']):raise ValueError()
    return dict(id=ev['id'],pts=pts,tool=tool,color=ev['color'])
class PadServer(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=False
    def verify_request(self,request,addr):
        ip=ipaddress.ip_address(addr[0])
        request.settimeout(6)
        return ip in self.net and (ip.is_loopback or any(ip in n for n in private))
class Tablet(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    disable_nagle_algorithm=True
    def log_message(self,*args):pass
    def send(self,obj,code=200):
        html=isinstance(obj,bytes)
        data=obj if html else json.dumps(obj,separators=(',',':')).encode()
        self.send_response(code)
        self.send_header('Content-Type','text/html; charset=utf-8' if html else 'application/json')
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'none'; connect-src 'self'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        try:
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            self.close_connection=True
    def do_GET(self):
        if self.headers.get('Host')!=self.server.host or self.path!='/':return self.send({},404)
        self.send((HERE/'pad.html').read_bytes())
    def do_POST(self):
        s=self.server
        if self.headers.get('Host')!=s.host or self.headers.get('Origin')!='http://'+s.host or self.path not in ('/pair','/poll','/view'):return self.send({},403)
        try:
            size=int(self.headers['Content-Length'])
            if not 0<size<240000:raise ValueError()
            data=json.loads(self.rfile.read(size))
            with s.guard:obj=s.exchange(self.path,data)
        except PermissionError:return self.send({},403)
        except Exception:return self.send({},400)
        self.send(obj)
class Link:
    def __init__(self,ip,net,project,duration,port=PORT):
        self.guard=threading.RLock()
        self.wake=threading.Condition(self.guard)
        self.scene=secrets.token_hex(12)
        self.freeze=None;self.target=None;self.until=0;self.safe=False
        self.project=project;self.duration=duration
        self.begin=self.desktop=now()
        self.last=0;self.stopped=False;self.closed=threading.Event()
        self.ticket=secrets.token_urlsafe(24);self.code=f'{secrets.randbelow(1000000):06d}'
        self.fail=0;self.key=None
        self.frames={};self.frame=None;self.queue=[];self.ink=None;self.finished=[]
        self.ink_at=0;self.ink_frame=None
        self.s=PadServer((ip,port),Tablet)
        self.s.host=f'{ip}:{self.s.server_port}';self.s.net=net;self.s.guard=self.guard;self.s.exchange=self.exchange
        self.url='http://'+self.s.host+'/'
        threading.Thread(target=self.run,daemon=True).start()
    def alive(self):
        return not self.stopped and now()-self.desktop<25 and now()-self.begin<7200 and (now()-self.last<180 if self.key else now()-self.begin<120)
    def run(self):
        self.s.timeout=.3
        try:
            while self.alive():self.s.handle_request()
        finally:
            self.close()
            self.s.server_close()
            self.closed.set()
    def close(self):
        with self.guard:
            self.wake.notify_all()
            self.stopped=True;self.key=None;self.frame=None;self.frames.clear()
            self.ticket=self.code='';self.ink=None;self.queue.clear()
    def exchange(self,path,data):
        if not self.alive():raise PermissionError()
        if path=='/pair':
            if self.key or self.fail>=8:raise PermissionError()
            token=data.get('ticket','')
            if not isinstance(token,str) or not token.isascii() or not (secrets.compare_digest(token,self.ticket) or secrets.compare_digest(token,self.code)):
                self.fail+=1
                raise PermissionError()
            self.key=secrets.token_urlsafe(32);self.last=now()
            return dict(key=self.key)
        key=data.get('key')
        if not self.key or not isinstance(key,str) or not key.isascii() or not secrets.compare_digest(key,self.key):raise PermissionError()
        self.last=now()
        if self.freeze and now()>self.until:self.resume()
        if path=='/view':
            if (self.frame is None or data.get('seq')==self.frame['seq']) and data.get('hold')==self.freeze:
                self.wake.wait(.30)
            if not self.alive():raise PermissionError()
            r=dict(scene=self.scene,hold=self.freeze,waiting=len(self.queue))
            if self.frame and not data.get('locked') and data.get('seq')!=self.frame['seq']:r['frame']=self.frame
            return r
        ev=data.get('event')
        if self.freeze and data.get('held')==self.freeze and not ev:
            self.safe=True;self.ink=None;self.wake.notify_all()
        if ev and ev.get('action')!='leave' and (data.get('scene')!=self.scene or self.safe):
            return dict(scene=self.scene,stale=True)

        if ev:
            kind=ev.get('action')
            if kind=='leave':
                self.close();return {}
            if kind=='cancel':self.ink=None
            elif kind in ('ink','end','undo'):
                ident=ev['id']
                if ident not in self.finished:
                    if len(self.queue)>=32:raise ValueError()
                    if kind=='undo':
                        if not re.fullmatch('[a-f0-9]{20}',ident):raise ValueError()
                        item=dict(id=ident,undo=True)
                    else:
                        item=stroke(ev)
                        frame=ev['frame']
                        pinned=self.ink and self.ink['id']==ident
                        if pinned and frame!=self.ink_frame:raise ValueError()
                        if not pinned and frame not in self.frames:raise ValueError()
                        item['t']=self.ink['t'] if pinned else self.frames[frame]
                    if kind=='ink':
                        self.ink=item;self.ink_frame=frame;self.ink_at=now()
                    else:
                        self.ink=None;self.queue.append(item);self.finished=(self.finished+[ident])[-100:]
            else:raise ValueError()
        return dict(waiting=len(self.queue),scene=self.scene)
    def resume(self):
        with self.guard:
            self.freeze=self.target=None;self.safe=False;self.wake.notify_all()
    def prepare(self,target):
        with self.guard:
            if not self.alive() or target==self.project:return
            if not self.key:self.close();return
            if self.freeze and now()<self.until:raise ValueError('已在切换视频，请稍候')
            self.target=target;self.freeze=secrets.token_hex(8);self.safe=False
            self.until=now()+16;self.wake.notify_all()
            while not self.safe or self.queue:
                if not self.alive():self.resume();raise ValueError('平板未响应，已保留当前视频。请先恢复连接')
                if now()>self.until-1:
                    self.resume();raise ValueError('平板还有未确认的笔迹，请抬笔并保持画板在前台，再试一次')
                self.wake.wait(.06)
            self.until=now()+12
    def switch(self,p):
        with self.guard:
            if p and self.project==p['id']:return
            if not p or p['id']!=self.target or not self.safe or self.queue or now()>self.until:
                self.close();return
            self.project=p['id'];self.duration=p['meta']['d'];self.desktop=now()
            self.scene=secrets.token_hex(12);self.frame=self.ink=self.ink_frame=None
            self.frames.clear();self.finished.clear();self.ink_at=0
            self.resume()
    def feed(self,data,project):
        with self.guard:
            if self.project!=project:return dict(active=False,switched=True)
            if not self.alive():return dict(active=False)
            self.desktop=now()
            ack=data.get('ack',[])
            self.queue=[x for x in self.queue if x['id'] not in ack]
            if ack:self.wake.notify_all()
            frame=data.get('frame')
            if frame and self.key:
                t=frame['t']
                if not 0<=t<=self.duration+.25 or not frame['jpeg'].startswith('data:image/jpeg;base64,'):raise ValueError('画面异常')
                seq=secrets.token_hex(6)
                self.frames[seq]=min(t,self.duration)
                while len(self.frames)>600:self.frames.pop(next(iter(self.frames)))
                self.frame=dict(seq=seq,t=self.frames[seq],jpeg=frame['jpeg'])
                self.wake.notify_all()
            return dict(active=True,hold=bool(self.freeze),paired=bool(self.key),events=list(self.queue),ink=self.ink if now()-self.ink_at<6 else None,lag=round(now()-self.last,2) if self.key else None)
link=None
start_lock=threading.Lock()
def handle(action,p,data):
    global link
    if action=='pad-ips':return dict(ips=list(addresses()))
    if action=='pad-start':
        with start_lock:
            if link and link.alive():raise ValueError('平板已开启，请先断开')
            if link:link.closed.wait(1)
            ip=data['ip'];net=addresses().get(ip)
            if not net:raise ValueError('网络已变化，请重新选择')
            try:link=Link(ip,net,p['id'],p['meta']['d'])
            except OSError:raise ValueError('画板端口正在使用，请先断开另一工程的平板')
            try:return dict(url=link.url,code=link.code,qr=qr(link))
            except Exception:
                link.close()
                raise ValueError('未能生成二维码，请检查本机图像环境')
    active=link
    if not active:return dict(active=False)
    if active.project!=p['id']:return dict(active=False,switched=True)
    if action=='pad-pass':
        target=data['target']
        if not re.fullmatch('[0-9a-f]{16}',target):raise ValueError('目标视频无效')
        active.prepare(target);return dict(active=active.alive())
    if action=='pad-stop':
        with active.guard:
            if active.project==p['id']:active.close()
        return dict(active=False)
    if action=='pad-info':return dict(active=active.alive(),paired=bool(active.key) and active.alive())
    return active.feed(data,p['id'])
