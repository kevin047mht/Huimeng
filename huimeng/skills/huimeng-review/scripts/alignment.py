"""Keep source-time lineage for each local export. Never resolve paths from browser input."""
import json, hashlib, secrets, os, re, contextlib
from pathlib import Path
import stems

def record(loc,file,kind,start,end,label):
    src=Path(file).resolve(strict=True)
    parent=loc/'sync-assets'
    parent.mkdir(exist_ok=True)
    st=src.stat()
    item=dict(name=src.name,start=start,end=end,label=label,kind=kind,size=st.st_size,stamp=st.st_mtime_ns)
    tag=hashlib.sha256(src.name.encode()).hexdigest()[:20]
    temp=parent/(secrets.token_hex(10)+'.tmp')
    temp.write_text(json.dumps(item,ensure_ascii=False),encoding='utf8')
    os.replace(temp,parent/(tag+'.json'))
def catalog(loc,p,public=True):
    d=p['meta']['d'];out=(loc.parent/'导出').resolve()
    videos=[dict(id='original',label='原画',start=0,end=d)]
    sounds=[]
    if p['meta']['audio']:sounds.append(dict(id='original',key='original',label='原声',start=0,end=d))
    if (loc/'stems/tracks.json').is_file() and all((loc/'stems'/(k+'.wav')).is_file() for k in stems.KEYS):
        for k in ['voice','fx','music','mix']:
            sounds.append(dict(id=k,key=k,label='当前混音' if k=='mix' else stems.LABELS[k],start=0,end=d))
    seen=set()
    def add(a):
        path=(out/a['name']).resolve()
        if path.parent!=out or not path.is_file() or path.name in seen:return
        if path.suffix.lower() not in ('.mov','.wav'):return
        st=path.stat()
        if 'size' in a and (st.st_size!=a['size'] or st.st_mtime_ns!=a['stamp']):return
        if not 0<=a['start']<a['end']<=d+.05:return
        if path.suffix.lower()=='.mov':dest=videos;kind='movie'
        else:dest=sounds;kind='wav'
        tag=hashlib.sha256(path.name.encode()).hexdigest()[:20]
        item=dict(id=tag,key=kind,label=a['label'],start=a['start'],end=min(d,a['end']),name=path.name)
        if not public:item['file']=str(path)
        dest.append(item);seen.add(path.name)
    for f in sorted((loc/'sync-assets').glob('*.json'),key=lambda a:a.stat().st_mtime_ns,reverse=True):
        add(json.loads(f.read_bytes()))
    if (loc/'cutout.json').exists():
        r=json.loads((loc/'cutout.json').read_bytes())
        if r.get('movie') and Path(r['file']).resolve().parent==out and not (loc/'sync-assets'/(hashlib.sha256(Path(r['file']).name.encode()).hexdigest()[:20]+'.json')).exists():
            add(dict(name=Path(r['file']).name,start=r['start'],end=r['end'],label='透明角色'))
    return dict(videos=videos,sounds=sounds)
def resolve(loc,p):
    e=p['edit'];c=e.get('align') or {}
    cat=catalog(loc,p,False)
    v=next((z for z in cat['videos'] if z['id']==c.get('video','original')),None)
    if not v:raise ValueError('所选画面文件已移动或修改，请重新选择')
    keys=c.get('sounds',[])
    if not keys:raise ValueError('请至少选择一种声音')
    if not isinstance(keys,list) or len(keys)>16 or len(set(keys))!=len(keys):raise ValueError('请检查音轨选择，最多同时选择 16 条')
    if len(keys)>1 and ('original' in keys or 'mix' in keys):raise ValueError('原声和当前混音需单独使用')
    if keys==['line']:
        import dialogue
        src,a,b=dialogue.validate(loc.parent,c['line'])
        sources=[dict(key='line',file=str(src/'stems/voice.wav'),start=0,end=p['meta']['d'],
                      src_in=a,src_out=b,label='换配台词')]
    else:sources=[a for a in cat['sounds'] if a['id'] in keys]
    if len(sources)!=len(keys):raise ValueError('音轨已移动或尚未完成分离')
    if 'mix' in keys and not e.get('audio'):raise ValueError('请先在声音分层里设置混音')
    keep=[a for a in e['clips'] if a['kind']=='keep']
    mode=c.get('range','selection')
    if mode=='keep':spans=keep
    elif mode=='selection':spans=[e]
    elif mode=='video':spans=[v]
    else:spans=[a for a in keep if a['id']==mode]
    if not spans:raise ValueError('没有找到保留片段，请重新选择')
    ranges=[]
    for a in spans:
        start,end=max(v['start'],a['start']),min(v['end'],a['end'])
        if end-start<.5/p['meta']['fps']:raise ValueError('有片段与所选画面不重叠，请换片段或画面')
        ranges.append(dict(start=start,end=end))
    for src in sources:
        if not any(max(a['start'],src['start'])<min(a['end'],src['end']) for a in ranges):
            raise ValueError(src['label']+' 与画面没有共同时间，请重新选择')
    return None if v['id']=='original' else v,sources,ranges
def run(base,loc,p,preview,progress):
    import syncmix
    video,sources,ranges=resolve(loc,p)
    data=syncmix.render(base,loc,p,video,sources,ranges,preview,progress)
    data.update(ranges=ranges,choice=p['edit']['align'],rev=p['rev'],preview=preview)
    name='aligned-preview.json' if preview else 'aligned.json'
    temp=loc/(secrets.token_hex(10)+'.tmp')
    temp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf8')
    os.replace(temp,loc/name)
    if preview:
        for old in loc.glob('sync_*.webm'):
            if re.fullmatch('sync_[0-9a-f]{16}\\.webm',old.name) and old!=Path(data['file']):
                with contextlib.suppress(OSError):old.unlink()
    return data
