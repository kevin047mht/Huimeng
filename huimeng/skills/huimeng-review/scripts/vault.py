"""Local media catalogue. Only the server selects source paths."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

EXT = {'.'+x:k for k,group in {
    '视频':'mp4 mov mkv webm avi m4v flv ts mpeg mpg',
    '图片':'jpg jpeg png gif webp bmp avif',
    '音频':'mp3 m4a wav flac ogg aac opus'
}.items() for x in group.split()}
_available = {}
_workers = threading.BoundedSemaphore(2)
_lock = threading.RLock()
_flags = getattr(subprocess,'CREATE_NO_WINDOW',0)
_allow = ['-protocol_whitelist','file,pipe','-format_whitelist',
          'mov,matroska,webm,avi,flv,mpegts,mpeg,mpegvideo,mp3,wav,flac,ogg,aac,image2,png_pipe,jpeg_pipe,webp_pipe,bmp_pipe,gif']


def root(base):
    return base.parent/'素材库'


@contextmanager
def database(base):
    home = root(base)
    home.mkdir(exist_ok=True)
    db = sqlite3.connect(home/'catalog.sqlite',timeout=8)
    try:
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS copies(file TEXT PRIMARY KEY,name TEXT NOT NULL)')
            db.execute("CREATE TABLE IF NOT EXISTS labels(id TEXT PRIMARY KEY,star INTEGER DEFAULT 0,hidden INTEGER DEFAULT 0,tags TEXT DEFAULT '')")
            yield db
    finally:
        db.close()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def regular(path):
    return path.is_file() and not path.is_symlink() and path.resolve() == path.absolute()


def scan(base,extra_dirs=()):
    # Only explicit copies are shared. Project references come from this conversation.
    index, items = {}, {}
    def include(path,source,name=None):
        try:
            kind = EXT.get(path.suffix.lower())
            if not kind or not regular(path):
                return
            stat = path.stat()
            if not stat.st_size:
                return
            key = digest(os.path.normcase(str(path.absolute())))[:32]
            if key in index:
                return
            index[key] = (path,name or path.name,stat.st_size,stat.st_mtime_ns)
            items[key] = dict(id=key,name=name or path.name,kind=kind,source=source,
                              size=stat.st_size,modified=stat.st_mtime_ns//1000000,
                              tags='',hidden=False,star=False)
        except OSError:
            pass

    with database(base) as db:
        for file,name in db.execute("SELECT file,name FROM copies"):
            if re.fullmatch(r'[0-9a-f]{64}\.[a-z0-9]+',file):
                include(root(base)/file,'本地',name)
        for directory,source in [(base/'导出','导出')]+[(Path(d),'目录') for d in extra_dirs]:
            try:
                for file in directory.iterdir():
                    if source=='导出' or EXT.get(file.suffix.lower())=='视频':
                        include(file,source)
            except OSError:
                continue
        for file in base.glob('*/project.json'):
            if not re.fullmatch('[0-9a-f]{16}',file.parent.name) or not regular(file):
                continue
            try:
                project = json.loads(file.read_bytes())
                path = Path(project['src'])
                if path.is_absolute() and EXT.get(path.suffix.lower())=='视频':
                    include(path,'工程',str(project.get('name') or path.name))
            except (OSError,ValueError,KeyError,TypeError):
                continue
        for key,star,hidden,tags in db.execute('SELECT id,star,hidden,tags FROM labels'):
            if key in items:
                items[key].update(star=bool(star),hidden=bool(hidden),tags=tags)
                if hidden:
                    index.pop(key,None)
    _available[base] = index
    return sorted(items.values(),key=lambda x:x['modified'],reverse=True)


def lookup(base,asset_id):
    item = _available.get(base,{}).get(asset_id)
    if item:
        path,name,size,stamp = item
        if regular(path):
            stat = path.stat()
            if (size,stamp)==(stat.st_size,stat.st_mtime_ns):
                return path,name
    raise ValueError('素材已更改或不可用，请刷新素材库')


def upload(handler,base,q,length):
    name = q.get('name',[''])[0]
    if not name or len(name)>255 or re.search(r'[\\/:*?"<>|\x00-\x1f]',name):
        raise ValueError('文件名无效')
    suffix = Path(name).suffix.lower()
    if suffix not in EXT or not 0<length<=32*1024**3:
        raise ValueError('请添加支持的音视频或图片，单个文件上限 32 GB')
    home = root(base)
    home.mkdir(exist_ok=True)
    if length+1024**3 > shutil.disk_usage(home).free:
        raise ValueError('素材库所在磁盘空间不足，请至少留出 1 GB')
    with tempfile.TemporaryDirectory(dir=home) as staging:
        temp = Path(staging)/('media'+suffix)
        sha = hashlib.sha256()
        with temp.open('xb') as out:
            while length:
                buf = handler.rfile.read(min(length,1024*1024))
                if not buf:
                    raise ValueError('传输中断，未加入素材库')
                sha.update(buf)
                out.write(buf)
                length -= len(buf)
        file = home/(sha.hexdigest()+suffix)
        result = subprocess.run(['ffprobe','-v','error',*_allow,'-show_entries',
                                 'stream=codec_type','-of','csv=p=0',str(temp)],
                                capture_output=True,timeout=30,creationflags=_flags)
        if result.returncode or (b'audio' if EXT[suffix]=='音频' else b'video') not in result.stdout:
            raise ValueError('无法识别该媒体文件，请核对格式')
        key = digest(os.path.normcase(str(file.absolute())))[:32]
        with _lock,database(base) as db:
            if not file.exists():
                temp.rename(file)
            db.execute('INSERT OR IGNORE INTO copies VALUES(?,?)',(file.name,name))
            db.execute('UPDATE labels SET hidden=0 WHERE id=?',(key,))
        return key


def thumbnail(base,key):
    path,_ = lookup(base,key)
    stat = path.stat()
    cache = root(base)/'预览'
    cache.mkdir(exist_ok=True)
    dest = cache/(digest(f'{key}|{stat.st_mtime_ns}|{stat.st_size}')+'.jpg')
    with _workers:
        if not dest.is_file():
            args = ['ffmpeg','-nostdin','-v','error','-threads','2',*_allow]
            flags = ['-ss','0.5'] if EXT[path.suffix.lower()]=='视频' else []
            for seek in ([flags,[]] if flags else [[]]):
                out = subprocess.run([*args,*seek,'-i',str(path),'-frames:v','1','-vf',
                                      'scale=360:220:force_original_aspect_ratio=decrease',
                                      '-threads','1','-c:v','mjpeg','-f','image2pipe','pipe:1'],
                                     capture_output=True,timeout=16,creationflags=_flags)
                if out.stdout and not out.returncode:
                    dest.write_bytes(out.stdout)
                    break
            else:
                raise ValueError('没有可用缩略图')
        return dest.read_bytes()


def dispatch(handler,action,post,q,base,extra_dirs):
    key = q.get('id',[''])[0]
    if not post:
        if action=='vault-list':
            return handler.respond({'items':scan(base,extra_dirs)})
        if action=='vault-media':
            return handler.media(lookup(base,key)[0])
        if action=='vault-thumb':
            return handler.respond(thumbnail(base,key),200,'image/jpeg')
    else:
        length = int(handler.headers.get('Content-Length','0'))
        if action=='vault-add':
            return handler.respond({'id':upload(handler,base,q,length)})
        if action=='vault-edit' and 0<length<4096:
            data = json.loads(handler.rfile.read(length))
            key = data['id']
            if not any(row['id']==key for row in scan(base,extra_dirs)):
                raise ValueError('素材不存在，请刷新')
            with database(base) as db:
                db.execute('INSERT OR IGNORE INTO labels(id) VALUES(?)',(key,))
                for col in ('star','hidden','tags'):
                    if col in data:
                        value = str(data[col]).strip()[:120] if col=='tags' else int(bool(data[col]))
                        db.execute('UPDATE labels SET '+col+'=? WHERE id=?',(value,key))
            if data.get('hidden'):
                _available[base].pop(key,None)
            return handler.respond({'ok':True})
    return handler.respond({'error':'无效的素材库操作'},404)
