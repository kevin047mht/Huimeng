"""Per-user wallpaper copies and framing preferences for the local display."""
import hashlib
import io
import json
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

_FORMATS = {'.png':'PNG', '.jpg':'JPEG', '.jpeg':'JPEG', '.webp':'WEBP'}
_BUILTINS = {'default', 'abstract'}
_DECODE = threading.Semaphore(1)


@contextmanager
def _database(base):
    base.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(base/'wallpapers.sqlite', timeout=10)
    try:
        with db:
            db.execute('''CREATE TABLE IF NOT EXISTS pictures(
                id TEXT PRIMARY KEY, digest TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL, w INTEGER NOT NULL, h INTEGER NOT NULL,
                image BLOB NOT NULL)''')
            db.execute('CREATE TABLE IF NOT EXISTS config(slot INTEGER PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS thumbs(id TEXT PRIMARY KEY, image BLOB NOT NULL)')
            yield db
    finally:
        db.close()


def _listing(db):
    items = [dict(id=k, name=name, w=w, h=h) for k,name,w,h in
             db.execute('SELECT id,name,w,h FROM pictures ORDER BY rowid DESC')]
    row = db.execute('SELECT data FROM config WHERE slot=1').fetchone()
    prefs = json.loads(row[0]) if row else dict(selected='default', auto=False, profiles={})
    return dict(items=items, **prefs)


def _save(db, prefs):
    keys = {row[0] for row in db.execute('SELECT id FROM pictures')}
    valid = keys | _BUILTINS
    if (not isinstance(prefs,dict) or set(prefs) != {'selected','auto','profiles'} or
        not isinstance(prefs['selected'],str) or prefs['selected'] not in valid or
        type(prefs['auto']) is not bool or not isinstance(prefs['profiles'],dict)):
        raise ValueError('壁纸已移除或设置无效，请刷新后重试')
    def valid_crop(f):
        return (isinstance(f,dict) and set(f)=={'zoom','x','y'} and
                all(type(v) in (int,float) for v in f.values()) and
                1 <= f['zoom'] <= 2 and 0 <= f['x'] <= 1 and 0 <= f['y'] <= 1)

    for key, frame in prefs['profiles'].items():
        if (key not in valid or not isinstance(frame,dict) or
            not valid_crop({k:v for k,v in frame.items() if k != 'narrow'}) or
            ('narrow' in frame and not valid_crop(frame['narrow']))):
            raise ValueError('壁纸缩放或位置无效，请重新调整')
    prefs['auto'] = prefs['auto'] and bool(keys)
    db.execute('INSERT OR REPLACE INTO config VALUES(1,?)', (json.dumps(prefs,allow_nan=False),))


def _read(handler, limit):
    length = int(handler.headers.get('Content-Length','0'))
    if not 0 < length <= limit:
        raise ValueError('图片大小需在 32 MB 以内' if limit == 32*1024**2 else '壁纸设置大小无效')
    data = handler.rfile.read(length)
    if len(data) != length:
        raise ValueError('数据传输中断，请重试')
    return data


def _preview(image):
    from PIL import Image
    image.thumbnail((256,256), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out,format='PNG')
    return out.getvalue()


def _thumb(base,key):
    # Libraries created before previews were introduced are upgraded on first view.
    with _database(base) as db:
        row = db.execute('SELECT image FROM thumbs WHERE id=?',(key,)).fetchone()
        if row:
            return row[0]
        with _DECODE:
            row = db.execute('SELECT image FROM pictures WHERE id=?',(key,)).fetchone()
            if not row:
                return None
            from PIL import Image
            with Image.open(io.BytesIO(row[0]),formats=('PNG',)) as image:
                preview = _preview(image)
            db.execute('INSERT OR IGNORE INTO thumbs SELECT id,? FROM pictures WHERE id=?',(preview,key))
            return preview


def _decode(name, data):
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(data), formats=('JPEG','PNG','WEBP')) as source:
            if source.format != _FORMATS[Path(name).suffix.lower()] or getattr(source,'is_animated',False):
                raise ValueError
            if max(source.size) > 16384 or source.width*source.height > 36_000_000:
                raise OverflowError
            source.load()
            ImageOps.exif_transpose(source, in_place=True)
            alpha = 'A' in source.getbands() or 'transparency' in source.info
            image = source.convert('RGBA' if alpha else 'RGB')
            if alpha and image.getextrema()[-1] == (255,255):
                image = image.convert('RGB')
            # Only decoded pixels enter the library, without EXIF, GPS, comments or filenames.
            image.info.clear()
            out = io.BytesIO()
            image.save(out, format='PNG', compress_level=3)
            return image.width, image.height, out.getvalue(), _preview(image)
    except (OverflowError, Image.DecompressionBombError):
        raise ValueError('壁纸长边需在 16384 像素以内，总像素不超过 3600 万') from None
    except (ValueError, OSError, SyntaxError, TypeError):
        raise ValueError('图片无效，请选择与扩展名匹配的静态 PNG、JPG 或 WebP') from None


def _add(handler, base, name):
    if (not 0 < len(name) <= 255 or re.search(r'[\\/:*?"<>|\x00-\x1f]',name) or
        Path(name).suffix.lower() not in _FORMATS):
        raise ValueError('请选择 PNG、JPG 或 WebP 文件，请勿提交路径')
    with _DECODE:
        w,h,image,preview = _decode(name, _read(handler,32*1024**2))
        digest = hashlib.sha256(image).hexdigest()
        with _database(base) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id FROM pictures WHERE digest=?',(digest,)).fetchone()
            if row:
                return row[0]
            key = secrets.token_hex(16)
            db.execute('INSERT INTO pictures VALUES(?,?,?,?,?,?)',(key,digest,name,w,h,image))
            db.execute('INSERT INTO thumbs VALUES(?,?)',(key,preview))
            return key


def dispatch(handler, action, post, q, base):
    if not post and action == 'wallpaper-list':
        with _database(base) as db:
            db.execute('BEGIN')
            result = _listing(db)
        return handler.respond(result)
    if not post and action == 'wallpaper-thumb':
        thumb = _thumb(base,q.get('id',[''])[0])
        if thumb is None:
            return handler.respond({'error':'壁纸不存在'},404)
        return handler.respond(thumb,200,'image/png')
    if not post and action == 'wallpaper-image':
        key = q.get('id',[''])[0]
        with _database(base) as db:
            row = db.execute('SELECT image FROM pictures WHERE id=?',(key,)).fetchone()
        if not row:
            return handler.respond({'error':'壁纸不存在'},404)
        return handler.respond(row[0],200,'image/png')
    if post and action == 'wallpaper-add':
        return handler.respond({'id':_add(handler,base,q.get('name',[''])[0])})
    if post and action in ('wallpaper-save','wallpaper-remove'):
        data = json.loads(_read(handler, 256*1024 if action == 'wallpaper-save' else 512))
        with _database(base) as db:
            db.execute('BEGIN IMMEDIATE')
            if action == 'wallpaper-remove':
                if not isinstance(data,dict) or set(data) != {'id'} or not isinstance(data['id'],str):
                    raise ValueError('无效的壁纸编号')
                key = data['id']
                if not db.execute('DELETE FROM pictures WHERE id=?',(key,)).rowcount:
                    raise ValueError('此壁纸不在库中')
                db.execute('DELETE FROM thumbs WHERE id=?',(key,))
                data = _listing(db)
                data.pop('items')
                data['profiles'].pop(key,None)
                if data['selected'] == key:
                    data['selected'] = 'default'
            elif isinstance(data,dict) and 'changes' in data:
                # Merge only the crops touched by this window inside the write transaction.
                changes = data.pop('changes')
                latest = _listing(db)
                latest.pop('items')
                if not isinstance(changes,dict) or not set(data).issubset({'auto','selected'}):
                    raise ValueError('无效的壁纸调整')
                latest.update(data)
                for key, patch in changes.items():
                    if not isinstance(patch,dict):
                        raise ValueError('无效的构图')
                    initial = dict(x=.55,y=.42,zoom=1) if key=='default' else dict(x=.5,y=.5,zoom=1)
                    previous = latest['profiles'].setdefault(key,initial)
                    previous.update(patch)
                data = latest
            _save(db,data)
            result = _listing(db)
        return handler.respond(result)
    return handler.respond({'error':'无效的壁纸操作'},404)
