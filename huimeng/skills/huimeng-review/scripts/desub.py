"""Remove subtitle streams or repair light, outlined text within a selected band."""
import json
import os
import math
import secrets
import subprocess as sp
import sys
import tempfile
from datetime import datetime
from fractions import Fraction
from pathlib import Path


def _run(args):
    r = sp.run(list(map(str, args)), capture_output=True, creationflags=sp.CREATE_NO_WINDOW,
               timeout=60 if args[0] == 'ffprobe' else 21600)
    if r.returncode:
        raise ValueError(r.stderr.decode('utf8', 'replace')[-400:] or '视频读写失败')
    return r.stdout


def _info(path):
    return json.loads(_run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                            '-show_streams', '-show_format', '-of', 'json', path]))


def inspect_source(path):
    return sum(s['codec_type'] == 'subtitle' for s in _info(path)['streams'])


def _band(rect, m):
    if not isinstance(rect, (list, tuple)) or len(rect) != 4 or not all(
            type(v) in (int, float) and 0 <= v <= 1.000001 for v in rect):
        raise ValueError('请用矩形圈出字幕')
    x, y, w, h = rect
    if x + w > 1.000001 or y + h > 1.000001 or w * h > .350001:
        raise ValueError('请缩小范围，只框住字幕及其描边')
    W, H = m['w'], m['h']
    a, b = int(x * W), int(y * H)
    c, d = min(W, math.ceil((x+w)*W)), min(H, math.ceil((y+h)*H))
    if c - a < 16 or d - b < 8:
        raise ValueError('字幕框过小，请框住一整行字幕')
    return a, b, c, d


def _mask(bgr, height):
    # Identify light letter interiors near dark strokes. Restrict dilation to
    # letter-sized connected components that share a line with other glyphs.
    cv = cv2
    scale = min(6, max(1, round(height / 420)))
    gray = cv.cvtColor(bgr, cv.COLOR_BGR2GRAY)
    bright = cv.inRange(bgr, (152, 175, 175), (255, 255, 255))
    bright |= cv.inRange(bgr, (0, 159, 190), (151, 255, 255))
    if cv.countNonZero(bright) < 6:
        return None
    k = 2 * max(scale + 1, 3) + 1
    contrast = cv.erode(gray, np.ones((k, k), np.uint8)) < 112
    _, labels, stats, _ = cv.connectedComponentsWithStats(bright, connectivity=8)
    x, y, width, size, area = stats.T
    ok = ((size >= max(3, scale+1)) & (width <= 5*size) & (area >= 4) &
          (size <= max(height*.15, 24)) & (width <= max(height*.36, 50)))
    ok[0] = False
    counts = np.bincount(labels[contrast & (bright > 0)], minlength=len(area))
    ids = np.flatnonzero(ok & (counts > .32*area))
    if len(ids) < 2 or len(ids) > 2500:
        return None
    # A group of neighbouring characters, including separate CJK radicals.
    keep = np.zeros(len(area), np.uint8)
    for i in ids:
        near = ((x[ids] < x[i]+width[i]+size[i]*2.5) &
                (x[ids]+width[ids] > x[i]-size[i]*2.5) &
                (y[ids] < y[i]+size[i]) & (y[ids]+size[ids] > y[i]) &
                (size[ids] >= size[i]*.28) & (size[ids] <= size[i]*3.6))
        if np.count_nonzero(near) >= 2:
            keep[i] = 255
    # Two bright lamps or bokeh dots alone are weak evidence of a subtitle.
    if not np.any((keep > 0) & (area < width.astype(float)*size*np.where(size<11,.50,.66))):
        return None
    glyph = keep[labels]
    typical = np.percentile(size[keep > 0], 80)
    radius = min(10, max(scale + 2, round(typical * .14) + 1))
    def grow(mask, r):
        return cv.dilate(mask, cv.getStructuringElement(cv.MORPH_ELLIPSE, (2*r+1, 2*r+1)))
    # Retain dots and punctuation closely adjacent to the line.
    small = (area <= typical**2 * .50) & (width <= typical*1.6) & (size <= typical) & (counts > area*.28)
    small[0] = False
    nearby = grow(glyph, min(22, round(typical*.52)))
    touches = np.bincount(labels[nearby>0], minlength=len(area))
    glyph |= ((small & (touches>0))[labels].astype('uint8') * 255)
    return grow(glyph, radius)


def _repair(planes, band, height):
    x, y, r, b = band
    H, W = planes[0].shape
    # Include clean context even if the user's box hugs the outline.
    L, T = max(0, x-12)//2*2, max(0, y-12)//2*2
    R, B = min(W, r+13)//2*2, min(H, b+13)//2*2
    w, h = R-L, B-T
    crops = [planes[0][T:B, L:R]] + [p[T//2:B//2, L//2:R//2] for p in planes[1:]]
    yuv = np.concatenate([a.ravel() for a in crops]).reshape(h*3//2, w)
    bgr = cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)
    roi = np.s_[y-T:b-T, x-L:r-L]
    ink = _mask(bgr[roi], height)
    if ink is None:
        return False
    mask = np.zeros((h, w), np.uint8)
    mask[roi] = ink
    repaired = cv2.inpaint(bgr, mask, 3, cv2.INPAINT_TELEA)
    fixed = cv2.cvtColor(repaired, cv2.COLOR_BGR2YUV_I420).ravel()
    mask2 = cv2.resize(mask, (w//2, h//2), interpolation=cv2.INTER_AREA) > 0
    pos = 0
    for i, plane in enumerate(crops):
        changed = mask2 if i else mask > 0
        plane[changed] = fixed[pos:pos+plane.size].reshape(plane.shape)[changed]
        pos += plane.size
    return True


def _planes(frame):
    return [np.frombuffer(p, np.uint8).reshape(p.height, p.line_size)[:, :p.width]
            for p in frame.planes]


def _worker(job):
    global cv2, np
    import av, cv2, numpy as np
    cv2.setNumThreads(2)
    m = job['meta']
    start, end = job['start'], job['end']
    left, right = (start, end) if job['preview'] else (0., m['d'])
    W, H = m['w'], m['h']
    tb = Fraction(1, 90000)
    count = changed = 0
    last = -1
    with av.open(job['src'], options={'protocol_whitelist': 'file,pipe'}) as src, av.open(job['tmp'], 'w') as out:
        video = src.streams[m['stream']]
        video.thread_count = 3
        origin = (src.start_time or 0) / av.time_base
        if left > 0:
            src.seek(int((origin+left)*av.time_base), backward=True)
        rate = Fraction(m['fps']).limit_denominator(100000)
        enc = out.add_stream('libx264', rate=rate)
        enc.width, enc.height = W+W%2, H+H%2
        enc.pix_fmt = 'yuv420p'
        enc.codec_context.time_base = tb
        for key in ('colorspace', 'color_range', 'color_primaries', 'color_trc'):
            setattr(enc.codec_context, key, getattr(video.codec_context, key))
        sar = video.sample_aspect_ratio
        if sar and sar > 0:
            enc.codec_context.sample_aspect_ratio = 1/sar if video.width != W else sar
        enc.thread_count = 4
        enc.options = {'crf':'16', 'preset':'veryfast'}
        for f in src.decode(video):
            if f.pts is None:
                raise ValueError('视频时间戳缺失，无法可靠定位字幕')
            t = f.time-origin
            if t < left-.000001:
                continue
            if job['preview'] and t >= right-.000001:
                break
            pos = min(90, 4 + int(86*(t-left)/(right-left)))
            if pos != last:
                print(pos, flush=True)
                last = pos
            angle = round(f.rotation/90)
            image = f.reformat(format='yuv420p')
            if angle or W%2 or H%2:
                target = av.VideoFrame(enc.width, enc.height, 'yuv420p')
                for a, dest in zip(_planes(image), _planes(target)):
                    rotated = np.rot90(a, angle)
                    h, w = rotated.shape
                    dest[:h, :w] = rotated
                    if h < len(dest):
                        dest[h:, :w] = rotated[-1]
                    if w < dest.shape[1]:
                        dest[:, w:] = dest[:, w-1:w]
                image = target
            if start-.000001 <= t < end-.000001:
                image.make_writable()
                changed += int(_repair(_planes(image), job['band'], H))
            image.pts = round((t-left)/tb)
            image.time_base = tb
            image.pict_type = 0
            out.mux(enc.encode(image))
            count += 1
        out.mux(enc.encode(None))
    if not count:
        raise ValueError('选段过短，未读到画面')
    print('changed', changed, flush=True)


def _process(job, tmp, progress):
    ai = Path(os.getenv('HUIMENG_AI_PYTHON') or sys.executable)
    if not ai.is_file():
        raise ValueError('未找到绘梦的本地画面处理环境')
    changed = None
    with (tmp/'worker.log').open('wb') as err:
        with sp.Popen([str(ai), '-B', '-I', '-X', 'utf8', str(Path(__file__).resolve())],
                      stdin=sp.PIPE, stdout=sp.PIPE, stderr=err,
                      cwd=tmp, creationflags=sp.CREATE_NO_WINDOW) as proc:
            try:
                proc.stdin.write(json.dumps(job).encode())
                proc.stdin.close()
                for line in proc.stdout:
                    if line.startswith(b'changed '):
                        changed = int(line.split()[1])
                    elif line.strip().isdigit():
                        progress(int(line), '逐帧识别并修补字幕')
                proc.wait()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    if proc.returncode or changed is None:
        err = (tmp/'worker.log').read_text('utf8', 'replace').strip().splitlines()
        raise ValueError(err[-1][-300:] if err else '字幕修补未完成，请检查可用空间')
    return changed


def render(base, loc, p, mode, rect, start, end, preview, progress):
    m, src = p['meta'], str(p['src'])
    if mode not in ('soft', 'burned'):
        raise ValueError('请选择字幕类型')
    if not all(type(t) in (int, float) for t in (start,end)) or not 0 <= start < end <= m['d']+.001:
        raise ValueError('请检查字幕时间范围')
    progress(1, '检查原片字幕和音轨')
    streams = _info(src)['streams']
    if mode == 'soft' and not any(s['codec_type']=='subtitle' for s in streams):
        raise ValueError('原片没有独立字幕轨，若字幕已压进画面，请框选字幕区域')
    band = _band(rect, m) if mode == 'burned' else None
    loc = Path(loc).resolve()
    folder = loc if preview else Path(base).resolve()/'导出'
    folder.mkdir(exist_ok=True)
    tag = secrets.token_hex(8)
    name = 'desub_' if preview else ('去字幕轨_' if mode == 'soft' else '修补字幕_') + datetime.now().strftime('%m%d_%H%M%S_')
    duration = end-start if preview else m['d']
    result = dict(preview=bool(preview), duration=duration)
    with tempfile.TemporaryDirectory(prefix='sub_', dir=loc) as work:
        tmp = Path(work)
        cmd = ['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe']
        if mode == 'burned':
            video = str(tmp/'video.mp4')
            job = dict(src=src, meta=m, start=start, end=end, preview=preview, band=band, tmp=video)
            result['changed'] = _process(job, tmp, progress)
            cmd += ['-i', video, '-protocol_whitelist', 'file,pipe']
        if preview:
            cmd += ['-ss', f'{start:.9f}', '-t', f'{duration:.9f}']
        cmd += ['-i', src]
        progress(92, '写入画面和音轨')
        if mode == 'soft':
            cmd += ['-map', '0:'+str(m['stream']) if preview else '0:V', '-map', '0:a:0?' if preview else '0:a?']
        else:
            cmd += ['-map', '0:v:0', '-map', '1:a:0?' if preview else '1:a?']
        cmd += ['-sn', '-dn', '-map_chapters', '-1' if preview else str(int(mode=='burned'))]
        if preview:
            cmd += ['-c:a', 'aac', '-b:a', '160k', '-ac', '2']
            if mode == 'soft':
                cmd += ['-c:v', 'libx264', '-crf', '17', '-preset', 'veryfast', '-pix_fmt', 'yuv420p',
                        '-vf', 'pad=ceil(iw/2)*2:ceil(ih/2)*2']
            else:
                cmd += ['-c:v', 'copy']
        else:
            cmd += ['-c', 'copy']
        ext = '.mp4' if preview or Path(src).suffix.lower() in ('.mov','.mp4','.m4v') else '.mkv'
        try:
            _run(cmd + (['-movflags', '+faststart'] if ext == '.mp4' else []) + [tmp/('out'+ext)])
        except ValueError:
            if preview or ext != '.mp4':
                raise
            ext = '.mkv'
            _run(cmd + [tmp/'out.mkv'])
        progress(98, '检查字幕处理结果')
        data = _info(tmp/('out'+ext))
        kinds = [s['codec_type'] for s in data['streams']]
        if ('subtitle' in kinds or 'video' not in kinds or
                kinds.count('audio') != min(1 if preview else len(streams), sum(s['codec_type']=='audio' for s in streams))):
            raise ValueError('输出音轨或画面不完整，请检查原片')
        dest = folder/(name+tag+ext)
        (tmp/('out'+ext)).rename(dest)
        result['file'] = str(dest)
    return result


if __name__ == '__main__':
    _worker(json.load(sys.stdin))
