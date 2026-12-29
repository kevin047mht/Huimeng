"""Align Framecut tracks on the source timeline before joining selected ranges."""
import contextlib
import json
import math
import secrets
import shutil
import subprocess
import tempfile
from datetime import datetime
from fractions import Fraction
from pathlib import Path

import stems

RATE = stems.RATE


def _run(*args, probe=False):
    cmd = ['ffprobe'] if probe else ['ffmpeg', '-nostdin', '-filter_threads', '2']
    cmd += ['-v', 'error', '-protocol_whitelist', 'file,pipe']
    result = subprocess.run(cmd + list(map(str, args)), capture_output=True,
                            creationflags=subprocess.CREATE_NO_WINDOW,
                            timeout=60 if probe else 7200)
    if result.returncode:
        raise ValueError(result.stderr.decode('utf8', 'replace')[-500:] or '音画对轴失败')
    return result.stdout


def _audio(out, tmp, loc, p, sources, start, length, output_offset=0):
    """Write exactly length samples. Only extracted WAVs have a nonzero file origin."""
    import numpy as np
    import soundfile as sf
    first = round(start * RATE)
    inputs = []
    with contextlib.ExitStack() as stack:
        for i, source in enumerate(sources):
            key = source['key']
            left = round(source['start'] * RATE)
            right = round(source['end'] * RATE)
            a, b = max(first, left), min(first + length, right)
            if b <= a:
                continue
            if key == 'line':
                # The sentence starts once, at the start of the joined output.
                origin = first - round(source['src_in'] * RATE) - output_offset
                file = Path(source['file'])
                b = min(b, origin + round(source['src_out'] * RATE))
                if b <= a:
                    continue
            elif key in stems.KEYS:
                file, origin = loc / 'stems' / (key + '.wav'), 0
            elif key == 'wav':
                file, origin = Path(source['file']), left
            else:
                file, origin = tmp / f'sound{i}.wav', a
                stack.callback(file.unlink, missing_ok=True)
                if key == 'mix':
                    stems.mixfile(loc, p['edit']['audio'], a / RATE, b / RATE, file)
                elif key == 'original':
                    _run('-ss', f'{a/RATE:.9f}', '-i', p['src'], '-map', '0:a:0',
                         '-af', f'aresample={RATE}:async=1:first_pts=0,apad',
                         '-t', f'{(b-a)/RATE:.9f}', '-ac', 2, '-c:a', 'pcm_s16le', file)
                else:
                    raise ValueError('无法识别要对轴的声轨')
            reader = stack.enter_context(sf.SoundFile(file))
            if reader.samplerate != RATE or reader.channels != 2:
                raise ValueError('声轨格式已变化，请重新提取绘梦的立体声 WAV')
            b = min(b, origin + len(reader))
            if b > a:
                reader.seek(a - origin)
                inputs.append((reader, a - first, b - first))
        for pos in range(0, length, RATE * 4):
            size = min(RATE * 4, length - pos)
            block = np.zeros((size, 2), dtype='float32')
            for reader, left, right in inputs:
                lo, hi = max(left, pos) - pos, min(right - pos, size)
                if hi > lo:
                    block[lo:hi] += reader.read(hi - lo, dtype='float32')
            out.write(np.clip(block, -1, 1))
    return bool(inputs)


def _check(file, expected, fps, alpha, preview):
    data = json.loads(_run('-show_streams', '-show_format', '-of', 'json', file, probe=True))
    tracks = {s['codec_type']: s for s in data['streams']}
    if 'video' not in tracks or 'audio' not in tracks:
        raise ValueError('对轴结果缺少声音或画面')
    v, a = tracks['video'], tracks['audio']
    tags = {key.lower(): value for key, value in v.get('tags', {}).items()}
    if alpha and not ('yuva' in v['pix_fmt'] or tags.get('alpha_mode') == '1'):
        raise ValueError('对轴结果没有保留透明通道')
    duration = float(data['format']['duration'])
    def span(stream):
        # WebM stores the end timestamp in per-track DURATION tags.
        tag = stream.get('tags', {}).get('DURATION')
        if preview and tag:
            h, m, s = tag.split(':')
            return int(h) * 3600 + int(m) * 60 + float(s)
        return float(stream.get('duration', duration))
    if (abs(span(a) - expected) > .05 or abs(span(v) - expected) > .5 / fps + .025
            or abs(span(a) - span(v)) > .5 / fps + .05):
        raise ValueError('音画时长不一致，请检查选段和源文件')


def render(base, loc, p, video, sources, ranges, preview, progress):
    import soundfile as sf
    base, loc = Path(base), Path(loc)
    alpha = video is not None
    path = video['file'] if alpha else p['src']
    origin = video['start'] if alpha else 0
    meta = p['meta']
    fps = float(meta['fps'])
    if not 0 < fps <= 240 or not 1 <= len(ranges) <= 100 or not 1 <= len(sources) <= 32:
        raise ValueError('请检查帧率、选段和声音数量')
    sizes = [r['end'] - r['start'] for r in ranges]
    total = math.fsum(sizes)
    if not 0 < total <= 21600 or min(sizes) <= 0:
        raise ValueError('请检查选段，对轴时长上限为 6 小时')
    if not any(max(s['start'], r['start']) < min(s['end'], r['end'])
               for s in sources for r in ranges):
        raise ValueError('所选声音和画面没有重叠时间，请更换声轨或选段')
    if shutil.disk_usage(loc).free < 8 * RATE * total + 32_000_000:
        raise ValueError('剩余空间不足，请缩短对轴选段或释放空间')
    rate = Fraction(fps).limit_denominator(100000)
    stream = '0:v:0' if alpha else '0:' + str(meta.get('stream', 0))
    if preview:
        suffix, audio = '.webm', ['-c:a', 'libopus', '-b:a', '128k']
        scale = "scale=w='min(960,iw)':h='min(540,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
        codec = ['-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p' if alpha else 'yuv420p',
                 '-auto-alt-ref', 0, '-deadline', 'realtime', '-cpu-used', 6, '-b:v', 0, '-crf', 29]
    elif alpha:
        suffix, audio, scale = '.mov', ['-c:a', 'pcm_s16le'], 'null'
        codec = ['-c:v', 'prores_ks', '-profile:v', 4, '-pix_fmt', 'yuva444p10le', '-alpha_bits', 16]
    else:
        suffix, audio = '.mp4', ['-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart']
        scale = 'pad=ceil(iw/2)*2:ceil(ih/2)*2'
        codec = ['-c:v', 'libx264', '-crf', 17, '-preset', 'veryfast', '-pix_fmt', 'yuv420p']
    folder = loc if preview else base / '导出'
    folder.mkdir(exist_ok=True)
    name = ('sync_' if preview else '自动对轴_' + datetime.now().strftime('%m%d_%H%M%S_'))
    dest = folder / (name + secrets.token_hex(8) + suffix)
    progress(2, '按原片时间定位声音和画面')
    with tempfile.TemporaryDirectory(dir=loc, prefix='align_') as work:
        tmp = Path(work)
        manifest, sound, result = tmp / 'list.txt', tmp / 'aligned.wav', tmp / ('result' + suffix)
        elapsed, frames, samples, overlap = 0., 0, 0, False
        with sf.SoundFile(sound, 'x', RATE, 2, subtype='PCM_16') as out, manifest.open('w', encoding='ascii') as listing:
            for i, (r, size) in enumerate(zip(ranges, sizes)):
                start = r['start']
                # Quantize cumulative boundaries, never round and accumulate clip lengths.
                end = elapsed + size
                nf, ns = round(end * fps) - frames, round(end * RATE) - samples
                if nf < 1:
                    raise ValueError(f'第 {i+1} 段不足一帧，请延长选段')
                progress(3 + int(82 * elapsed / total), f'对齐声音  {i+1} / {len(ranges)}')
                overlap |= _audio(out, tmp, loc, p, sources, start, ns, samples)
                progress(3 + int(82 * (elapsed + .25 * size) / total), f'同步画面  {i+1} / {len(ranges)}')
                part = tmp / (str(i) + suffix)
                vf = f'setpts=PTS-STARTPTS,fps={rate}:round=near,tpad=stop_mode=clone:stop=2,{scale}'
                # Input -ss discards frames with earlier PTS. Seek just before the
                # displayed frame so a cut within the last frame cannot skip it.
                frame = math.floor((start - origin) * fps + 1e-7)
                if alpha:
                    frame = min(frame, round((video['end'] - origin) * fps) - 1)
                seek = max(0, frame / fps - .0005)
                _run('-ss', f'{seek:.9f}', '-threads', 3, '-i', path,
                     '-map', stream, '-an', '-vf', vf, '-frames:v', nf,
                     *codec, '-threads', 4, part)
                listing.write(f'file {part.name}\nduration {nf / fps:.9f}\n')
                elapsed, frames, samples = end, frames + nf, samples + ns
        if not overlap:
            raise ValueError('选段没有可用的声音数据，请重新提取声轨')
        progress(88, '合成音画')
        _run('-f', 'concat', '-safe', 1, '-i', manifest, '-protocol_whitelist', 'file,pipe',
             '-i', sound, '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy', *audio, result)
        progress(97, '核对音画时长和轨道')
        _check(result, total, fps, alpha, preview)
        result.rename(dest)
    return dict(file=str(dest.resolve()), duration=total, alpha=alpha, preview=preview)
