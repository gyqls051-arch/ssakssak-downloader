"""Trusted CI control plane. No upstream package code runs in the signing job."""
from pathlib import Path
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
import release_gate

ROOT=Path(__file__).resolve().parent
REPO='gyqls051-arch/ssakssak-downloader'
SOURCE_BRANCH='codex/family-freeware-hardening-20261023'
VERSIONED_FILES=('main.py','version_info.txt','README.md','web/index.html','version.json')


def api(url):
    with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'SsakSsak-Maintenance'}),timeout=30) as response:
        raw=response.read(10*1024*1024+1)
    if len(raw)>10*1024*1024: raise ValueError('Oversized metadata')
    return json.loads(raw)


def api_or_none(url):
    try:return api(url)
    except urllib.error.HTTPError as error:
        if error.code==404:return None
        raise


def lock_entries():
    """Exact release-lock package pins as normalized name -> (version, wheel sha256)."""
    entries={}
    for line in (ROOT/'requirements-release-win.lock').read_text(encoding='utf-8').splitlines():
        match=re.fullmatch(r'([A-Za-z0-9_.-]+)==([^ ]+) --hash=sha256:([a-f0-9]{64})',line.strip())
        if match:entries[re.sub(r'[-_.]+','-',match.group(1).lower())]=(match.group(2),match.group(3))
    return entries


def pypi_locked_wheel(package,version,sha256):
    """PyPI metadata for the exact locked pure-Python wheel; CI cross-checks the pin."""
    data=api(f'https://pypi.org/pypi/{package}/{version}/json')
    if data.get('info',{}).get('version')!=version:raise ValueError('PyPI version mismatch for '+package)
    matches=[f for f in data.get('urls',[]) if f.get('packagetype')=='bdist_wheel'
             and f.get('filename','').endswith('-py3-none-any.whl') and not f.get('yanked')]
    if len(matches)!=1:raise ValueError('Expected one PyPI wheel for '+package)
    wheel=matches[0]
    if wheel.get('digests',{}).get('sha256')!=sha256:raise ValueError('PyPI wheel hash differs from the lock: '+package)
    if not str(wheel.get('url','')).startswith('https://files.pythonhosted.org/') or '?' in wheel['url'] or '#' in wheel['url']:
        raise ValueError('Untrusted PyPI wheel URL: '+package)
    if type(wheel.get('size')) is not int or not 0<wheel['size']<40*1024*1024:raise ValueError('Invalid PyPI wheel size: '+package)
    return wheel


def engine_body(source):
    """Unsigned publisher payload for the exact yt-dlp + yt-dlp-ejs pair in the release lock."""
    import publisher_update as trust
    pins=lock_entries();missing={'yt-dlp','yt-dlp-ejs','bgutil-ytdlp-pot-provider'}-set(pins)
    if missing:raise ValueError('Engine pins missing from release lock: '+', '.join(sorted(missing)))
    yt_version,yt_sha=pins['yt-dlp'];ejs_version,ejs_sha=pins['yt-dlp-ejs'];bgutil_version=pins['bgutil-ytdlp-pot-provider'][0]
    yt_info=api(f'https://pypi.org/pypi/yt-dlp/{yt_version}/json')['info']
    ejs_info=api(f'https://pypi.org/pypi/yt-dlp-ejs/{ejs_version}/json')['info']
    pins_found=[]
    mandatory=[]
    for requirement in yt_info.get('requires_dist') or []:
        spec,_,marker=requirement.partition(';')
        if 'extra' not in marker.lower():mandatory.append(requirement)
        pin=re.fullmatch(r'\s*yt-dlp-ejs\s*==\s*([0-9]+(?:\.[0-9]+){1,3})\s*',spec)
        if pin and re.search(r"extra\s*==\s*[\"']pin[\"']",marker,re.I):pins_found.append(pin.group(1))
    for requirement in ejs_info.get('requires_dist') or []:
        spec,_,marker=requirement.partition(';')
        if 'extra' not in marker.lower():mandatory.append(requirement)
    if mandatory:raise ValueError('New mandatory engine dependencies require review: '+str(mandatory))
    if len(set(pins_found))!=1 or pins_found[0]!=ejs_version:
        raise ValueError('yt-dlp does not exactly pin the locked yt-dlp-ejs version')
    if (yt_info.get('license_expression') or '').lower()!='unlicense':
        raise ValueError('yt-dlp license contract changed')
    if (ejs_info.get('license_expression') or '').lower()!='unlicense and mit and isc':
        raise ValueError('yt-dlp-ejs license contract changed')
    if not trust.python_spec_allows(yt_info.get('requires_python',''),'3.13'):
        raise ValueError('yt-dlp no longer supports the release Python')
    if not trust.python_spec_allows(ejs_info.get('requires_python',''),'3.13'):
        raise ValueError('yt-dlp-ejs no longer supports the release Python')
    components=[]
    for package,version,sha in [('yt-dlp',yt_version,yt_sha),('yt-dlp-ejs',ejs_version,ejs_sha)]:
        wheel=pypi_locked_wheel(package,version,sha)
        components.append({'name':package,'version':version,'url':wheel['url'],'filename':wheel['filename'],
                           'size':wheel['size'],'sha256':sha})
    issued=int(time.time())
    return {'schema':2,'type':'download-engine','product':trust.PRODUCT,'version':yt_version,
            'issued':issued,'expires':issued+trust.ENGINE_MANIFEST_TTL,
            'source':{'repo':REPO,'commit':source},'requires':{'bgutil':bgutil_version},'components':components}


def signed_engine_manifest(source,key):
    import publisher_update as trust
    manifest=trust.sign_manifest(engine_body(source),key)
    trust.verify_engine_manifest(manifest,'0.0')
    return manifest


def run(*args,**kwargs):
    return subprocess.run(list(args),check=True,cwd=ROOT,**kwargs)


def bump_version(filename,text,old,new):
    """Move one release input to the next version. Covers links that end right after the version."""
    if filename=='version_info.txt':
        four=lambda version:'.'.join((version.split('.')+['0']*4)[:4])
        text=text.replace(four(old),four(new))
        return re.sub(r'(filevers|prodvers)=\([^)]+\)',lambda m:m.group(1)+'=('+four(new).replace('.',', ')+')',text)
    if filename=='version.json':
        data=json.loads(text.lstrip('\ufeff'));data['latest_version']=new
        return json.dumps(data,ensure_ascii=False,indent=2)+'\n'
    text=text.replace('APP_VERSION = "'+old+'"','APP_VERSION = "'+new+'"').replace('Setup-v'+old+'.exe','Setup-v'+new+'.exe')
    return re.sub(r'/v'+re.escape(old)+r'(?!\.?\d)','/v'+new,text)


def update_bundled_engine_constant(version):
    """Keep the frozen-app engine floor exactly tied to the reviewed release lock."""
    path=ROOT/'main.py';text=path.read_text(encoding='utf-8')
    updated,count=re.subn(r'^BUNDLED_ENGINE_VERSION = "[^"]+"',
                          'BUNDLED_ENGINE_VERSION = "'+version+'"',text,count=1,flags=re.M)
    if count!=1:raise ValueError('main.py BUNDLED_ENGINE_VERSION pin missing')
    path.write_text(updated,encoding='utf-8')


def prepare(force=False):
    blockers=release_gate.publication_failures()
    if not blockers:
        # The pin alone proves nothing: look at the uploaded file before making a candidate.
        # A new mirror tag may still be the draft that mirror() completes and publishes.
        try:require_mirrored_sources(draft_ok=True)
        except ValueError as error:blockers=['B2: '+str(error)]
    if blockers:
        # No candidate and no commit. The refresh job still renews the channel of the released version.
        print('[BLOCKED] No new release candidate:\n  - '+'\n  - '.join(blockers))
        if force:raise RuntimeError('Release is blocked')
        sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
        if os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'],'a') as out:out.write(f'build=false\nsha={sha}\nversion=\n')
        return
    old=re.search(r'^APP_VERSION = "([^"]+)"',(ROOT/'main.py').read_text(encoding='utf-8'),re.M).group(1)
    lock=ROOT/'requirements-release-win.lock';text=lock.read_text(encoding='utf-8')
    pins=lock_entries()
    if 'yt-dlp' not in pins or 'yt-dlp-ejs' not in pins:raise ValueError('Engine pins missing from release lock')
    previous=pins['yt-dlp'][0];previous_ejs=pins['yt-dlp-ejs'][0]
    info=api('https://pypi.org/pypi/yt-dlp/json');latest=info['info']['version']
    if not re.fullmatch(r'\d{4}\.\d{1,2}\.\d{1,2}',latest): raise ValueError('Only dated stable releases are eligible')
    details=info['info'];pins_found=[];mandatory=[]
    for requirement in details.get('requires_dist') or []:
        spec,_,marker=requirement.partition(';')
        if 'extra' not in marker.lower():mandatory.append(requirement)
        pin=re.fullmatch(r'\s*yt-dlp-ejs\s*==\s*([0-9]+(?:\.[0-9]+){1,3})\s*',spec)
        if pin and re.search(r"extra\s*==\s*[\"']pin[\"']",marker,re.I):pins_found.append(pin.group(1))
    if mandatory: raise ValueError('New mandatory engine dependencies require review: '+str(mandatory))
    if len(set(pins_found))!=1: raise ValueError('yt-dlp does not exactly pin yt-dlp-ejs; engine architecture changed')
    ejs_pin=pins_found[0]
    yt_changed=tuple(map(int,latest.split('.')))>tuple(map(int,previous.split('.')))
    ejs_changed=ejs_pin!=previous_ejs
    changed=yt_changed or ejs_changed
    if changed:
        candidates=[f for f in info['urls'] if f['filename'].endswith('-py3-none-any.whl') and not f.get('yanked')]
        if len(candidates)!=1: raise ValueError('Expected one official pure Python engine wheel')
        wheel=candidates[0]
        if not wheel['url'].startswith('https://files.pythonhosted.org/') or not re.fullmatch('[a-f0-9]{64}',wheel['digests']['sha256']): raise ValueError('Invalid engine origin')
        ejs_info=api(f'https://pypi.org/pypi/yt-dlp-ejs/{ejs_pin}/json')
        import publisher_update as trust
        if (details.get('license_expression') or '').lower()!='unlicense':
            raise ValueError('yt-dlp license contract changed')
        if (ejs_info.get('info',{}).get('license_expression') or '').lower()!='unlicense and mit and isc':
            raise ValueError('yt-dlp-ejs license contract changed')
        for requirement in ejs_info.get('info',{}).get('requires_dist') or []:
            spec,_,marker=requirement.partition(';')
            if 'extra' not in marker.lower():mandatory.append(requirement)
        if mandatory: raise ValueError('New mandatory engine dependencies require review: '+str(mandatory))
        if not trust.python_spec_allows(details.get('requires_python',''),'3.13'):
            raise ValueError('yt-dlp no longer supports the release Python')
        if not trust.python_spec_allows(ejs_info.get('info',{}).get('requires_python',''),'3.13'):
            raise ValueError('yt-dlp-ejs no longer supports the release Python')
        ejs_candidates=[f for f in ejs_info['urls'] if f['filename'].endswith('-py3-none-any.whl') and not f.get('yanked')]
        if len(ejs_candidates)!=1: raise ValueError('Expected one official pure Python helper wheel')
        ejs_wheel=ejs_candidates[0]
        if not ejs_wheel['url'].startswith('https://files.pythonhosted.org/') or not re.fullmatch('[a-f0-9]{64}',ejs_wheel['digests']['sha256']): raise ValueError('Invalid helper origin')
        new_text=text
        if yt_changed:new_text=re.sub(r'^yt-dlp==.*$',f"yt-dlp=={latest} --hash=sha256:{wheel['digests']['sha256']}",new_text,flags=re.M)
        if ejs_changed:new_text=re.sub(r'^yt-dlp-ejs==.*$',f"yt-dlp-ejs=={ejs_pin} --hash=sha256:{ejs_wheel['digests']['sha256']}",new_text,flags=re.M)
        if new_text==text: raise ValueError('Engine lock update did not change the lock')
        lock.write_text(new_text,encoding='utf-8')
        if yt_changed:update_bundled_engine_constant(latest)
        run('git','add','requirements-release-win.lock','main.py')
    released=subprocess.run(['gh','release','view','v'+old,'--repo',REPO,'--json','tagName'],capture_output=True,text=True)
    if released.returncode and 'release not found' not in released.stderr.lower():
        raise RuntimeError('Cannot determine release state: '+released.stderr)
    missing=released.returncode!=0
    candidate=changed or force or missing
    if candidate and not missing:
        parts=[int(x) for x in old.split('.')];parts += [0]*(3-len(parts));parts[2]+=1
        new='.'.join(map(str,parts))
        for filename in VERSIONED_FILES:
            p=ROOT/filename
            p.write_text(bump_version(filename,p.read_text(encoding='utf-8'),old,new),encoding='utf-8')
        old=new
    if changed:
        p=ROOT/'docs/THIRD-PARTY-NOTICES.md';s=p.read_text(encoding='utf-8')
        s=re.sub(r'(\| yt-dlp \| )[^|]+',r'\g<1>'+latest+' ',s)
        s=re.sub(r'(\| yt-dlp-ejs \| )[^|]+',r'\g<1>'+ejs_pin+' ',s)
        p.write_text(s,encoding='utf-8')
    dirty=bool(subprocess.check_output(['git','status','--porcelain'],cwd=ROOT,text=True))
    if dirty:
        run('git','config','user.name','github-actions[bot]');run('git','config','user.email','41898282+github-actions[bot]@users.noreply.github.com')
        run('git','add','--','requirements-release-win.lock','main.py','version_info.txt','version.json','README.md','web/index.html','docs/THIRD-PARTY-NOTICES.md')
        run('git','commit','-m','chore: validated engine candidate '+latest)
        run('git','push','origin','HEAD:'+SOURCE_BRANCH)
    sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a') as out:out.write(f'build={str(candidate).lower()}\nsha={sha}\nversion={old}\n')
    print(json.dumps({'build':candidate,'sha':sha,'version':old,'engine':latest}))


def smoke(source):
    import main
    fixture=ROOT/'tests/fixtures/update-smoke.mp4'
    url=f'https://raw.githubusercontent.com/{REPO}/{source}/tests/fixtures/update-smoke.mp4'
    destination=ROOT/'build/network-smoke';destination.mkdir(parents=True,exist_ok=True)
    outcomes=[]
    config=main.DownloadConfig(url=url,out_dir=str(destination),format_str='best',is_audio_only=False,
                               container='mp4',ffmpeg_dir=str(ROOT/'build/ffmpeg/bin'),cookies_browser=None,
                               embed_metadata=False,use_playwright=False,target_height=None)
    ffmpeg=main.FfmpegInstaller();asset=ffmpeg._resolve_asset()
    # Use the exact pinned FFmpeg; CI has no user cache or executable fallbacks.
    archive=ROOT/'build/ffmpeg-pinned.zip';archive.parent.mkdir(parents=True,exist_ok=True)
    ffmpeg._download(asset,archive,lambda p:None);ffmpeg._verify_zip(archive)
    binary=Path(config.ffmpeg_dir)/'ffmpeg.exe';binary.parent.mkdir(parents=True,exist_ok=True)
    ffmpeg._extract(archive,binary);ffmpeg._verify_executable(binary,main.FFMPEG_EXECUTABLE_SHA256,main.FFMPEG_EXECUTABLE_SIZE)
    assert ffmpeg._smoke_test(binary)
    files=[]
    worker=main.Downloader(on_progress=lambda p:None,on_done=lambda ok,error:outcomes.append((ok,error)),
                           on_item_done=lambda ident,path=None,dims=None:files.append(path),on_status=lambda message:None)
    worker.run(config)
    if not outcomes or not outcomes[-1][0] or not files: raise RuntimeError('Consumer download smoke failed: '+str(outcomes))
    media=Path(files[-1]);run(str(binary),'-v','error','-i',str(media),'-f','null','-')
    print('Actual guarded network download -> consumer output -> FFmpeg decode PASS',media.stat().st_size)


def ffmpeg_pins():
    src=(ROOT/'main.py').read_text(encoding='utf-8')
    pin=lambda name,value:re.search('^FFMPEG_'+name+' = '+value,src,re.M).group(1)
    return {'tag':pin('RELEASE_TAG','"([^"]+)"'),'name':pin('ASSET_NAME','"([^"]+)"'),'upstream':pin('UPSTREAM_TAG','"([^"]+)"'),
            'size':int(pin('ARCHIVE_SIZE',r'(\d+)')),'sha256':pin('ARCHIVE_SHA256','"([a-f0-9]{64})"')}


def source_pins():
    """The reviewed source archives. None of them can be the FFmpeg binary itself."""
    binary=ffmpeg_pins()
    try:return release_gate.ffmpeg_source_assets(binary['name'],binary['sha256'])
    except release_gate.GateError as error:raise ValueError(str(error)) from error


def mirror_release(tag):
    """Mirror release including drafts, which the tag lookup cannot see."""
    out=subprocess.check_output(['gh','api','--paginate',f'repos/{REPO}/releases?per_page=100&_={time.time_ns()}',
        '--jq','.[]|{id,tag_name,draft,assets:[.assets[]|{name,size,digest}]}'],text=True)
    found=[r for r in map(json.loads,out.splitlines()) if r['tag_name']==tag]
    return next((r for r in found if not r['draft']),found[0] if found else None)


def has_asset(release,name,size,sha256):
    """False when absent. A file with that name but other bytes is never overwritten."""
    asset=next((a for a in release['assets'] if a['name']==name),None) if release else None
    if asset and (asset['size']!=size or asset.get('digest')!='sha256:'+sha256):raise ValueError('Mirror asset differs from its pin: '+name)
    return asset is not None


def require_mirrored_sources(draft_ok=False):
    """The mirror must serve every pinned corresponding source archive, as files of their own."""
    pins=source_pins();release=mirror_release(ffmpeg_pins()['tag'])
    if release and release['draft'] and not draft_ok:release=None
    missing=[p['asset'] for p in pins if not has_asset(release,p['asset'],p['size'],p['sha256'])]
    if missing:raise ValueError('FFmpeg corresponding source is missing from the mirror release: '+', '.join(missing))


def file_matches(path,size,sha256):
    if not path.is_file() or path.stat().st_size!=size:return False
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()==sha256


def mirror():
    """Serve the pinned FFmpeg binary, but never before its corresponding source.

    A public mirror must already hold every source archive. A new tag stays a draft until all files are verified.
    """
    blockers=release_gate.publication_failures()
    if blockers:raise RuntimeError('Mirror is blocked: '+'; '.join(blockers))
    pins=source_pins();ff=ffmpeg_pins();tag=ff['tag'];release=mirror_release(tag);folder=ROOT/'build'/'ffmpeg-mirror'
    uploads=[]
    for pin in pins:
        if has_asset(release,pin['asset'],pin['size'],pin['sha256']):continue
        if release and not release['draft']:raise ValueError('FFmpeg corresponding source is missing from the mirror release: '+pin['asset'])
        if not file_matches(folder/pin['asset'],pin['size'],pin['sha256']):
            raise ValueError('New mirror needs the reviewed source archive '+pin['asset']+': upload it to a draft release of '+tag+' first')
        uploads.append(folder/pin['asset'])
    if not has_asset(release,ff['name'],ff['size'],ff['sha256']):
        zip_path=folder/ff['name']
        if not file_matches(zip_path,ff['size'],ff['sha256']):
            zip_path.parent.mkdir(parents=True,exist_ok=True)
            urllib.request.urlretrieve(f"https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/{ff['upstream']}/{ff['name']}",zip_path)
            if not file_matches(zip_path,ff['size'],ff['sha256']):raise ValueError('Upstream FFmpeg asset does not match the pinned digest')
        uploads.append(zip_path)
    if release and not release['draft'] and not uploads:print('Already mirrored',ff['name']);return
    if release is None:
        source=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
        run('gh','release','create',tag,'--draft','--repo',REPO,'--title','FFmpeg mirror','--notes','앱이 사용하는 고정 FFmpeg 자산(LGPL 빌드)과 대응 소스의 자체 미러. 삭제하면 ffmpeg 설치가 깨지므로 지우지 않는다.','--latest=false','--target',source)
    for path in uploads:run('gh','release','upload',tag,str(path),'--repo',REPO)
    remote=mirror_release(tag)
    if not all([has_asset(remote,p['asset'],p['size'],p['sha256']) for p in pins]+[has_asset(remote,ff['name'],ff['size'],ff['sha256'])]):
        raise ValueError('Mirror upload is incomplete')
    if remote['draft']:run('gh','api','-X','PATCH',f"repos/{REPO}/releases/{remote['id']}",'-F','draft=false','-f','make_latest=false')
    print('Mirrored FFmpeg asset',ff['name'],'->',tag)


def sign():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import publisher_update as trust
    folder=ROOT/'release-assets';files=list(folder.glob('*Setup-v*.exe'))
    if len(files)!=1: raise ValueError('One canonical Setup is required')
    setup=files[0];version=re.fullmatch(r'SsakSsakKimchiDownloader-Setup-v([0-9.]+)\.exe',setup.name).group(1)
    trust.version_tuple(version)
    source=os.environ['CANDIDATE_SHA']
    body={'schema':1,'product':trust.PRODUCT,'version':version,'issued':int(time.time()),
          'expires':int(time.time())+7*86400,'size':setup.stat().st_size,
          'sha256':hashlib.sha256(setup.read_bytes()).hexdigest(),'source':source}
    key=Ed25519PrivateKey.from_private_bytes(base64.b64decode(os.environ['PUBLISHER_UPDATE_KEY'],validate=True))
    if key.public_key().public_bytes_raw().hex()!=trust.PUBLIC_KEY: raise ValueError('Signing key does not match bundled trust root')
    manifest=trust.sign_manifest(body,key);trust.verify_file(setup,trust.verify_manifest(manifest,'0.0'))
    (folder/'publisher-manifest.json').write_bytes(manifest)
    engine_manifest=signed_engine_manifest(source,key)
    (folder/'engine-manifest.json').write_bytes(engine_manifest)
    # The old homepage filename is an installer alias, never a raw app executable.
    (folder/'SsakSsakKimchiDownloader.exe').write_bytes(setup.read_bytes())
    (folder/'SHA256SUMS.txt').write_text(''.join(hashlib.sha256(p.read_bytes()).hexdigest()+'  '+p.name+'\n' for p in sorted(folder.iterdir()) if p.name!='SHA256SUMS.txt'),encoding='utf-8')
    print('Signed tested candidate',version,source)


def publish():
    import publisher_update as trust
    blockers=release_gate.publication_failures()
    if blockers:raise RuntimeError('Release is blocked: '+'; '.join(blockers))
    require_mirrored_sources()
    folder=ROOT/'release-assets'
    manifest=(folder/'publisher-manifest.json').read_bytes()
    release=trust.verify_manifest(manifest,'0.0')
    engine_manifest=(folder/'engine-manifest.json').read_bytes()
    trust.verify_engine_manifest(engine_manifest,'0.0')
    setup=folder/release.name;trust.verify_file(setup,release)
    version=release.version
    source=json.loads(manifest)['payload']['source']
    tag='v'+version
    releases=json.loads(subprocess.check_output(['gh','api',f'repos/{REPO}/releases?per_page=100&_={time.time_ns()}'],text=True))
    current=next((r for r in releases if r['tag_name']==tag),None)
    if current is None:
        request=ROOT/'release-request.json'
        request.write_text(json.dumps({'tag_name':tag,'target_commitish':source,'draft':True,
            'name':'싹싹김치 다운로더 '+version,
            'body':'무료 Windows 설치판. 앱 내 고정 공개키로 업데이트 전자서명을 검증합니다. Windows Authenticode 인증서는 사용하지 않습니다. 실제 다운로드·설치 전환 검사 통과.\n\n'
                   f'이 버전은 GPL-3.0-only로 배포합니다. 소스: https://github.com/{REPO}/tree/{tag} (commit {source})\n'
                   '싹싹김치 이름·로고와 광고 이미지는 BRAND-ASSETS.md를 따릅니다. 제3자 구성요소의 소스는 third-party-corresponding-sources.zip에 있습니다.\n'
                   f"FFmpeg(LGPL 빌드)와 대응 소스: https://github.com/{REPO}/releases/tag/{ffmpeg_pins()['tag']}"},ensure_ascii=False),encoding='utf-8')
        current=json.loads(subprocess.check_output(['gh','api','-X','POST',f'repos/{REPO}/releases','--input',str(request)],text=True))
    if current['target_commitish']!=source:raise ValueError('Existing release belongs to a different candidate')
    # Keep the exact creation response ID. A newly created draft may not appear in lists yet.
    release_id=current['id']
    for p in folder.iterdir():
        existing=next((a for a in current['assets'] if a['name']==p.name),None)
        if existing:
            if existing.get('digest')!='sha256:'+hashlib.sha256(p.read_bytes()).hexdigest(): raise ValueError('Existing release differs')
        else:
            from urllib.parse import quote
            upload=f'https://uploads.github.com/repos/{REPO}/releases/{release_id}/assets?name={quote(p.name)}'
            request=urllib.request.Request(upload,data=p.read_bytes(),method='POST',headers={
                'Authorization':'Bearer '+os.environ['GH_TOKEN'],'Content-Type':'application/octet-stream',
                'Accept':'application/vnd.github+json','User-Agent':'SsakSsak-Maintenance'})
            with urllib.request.urlopen(request,timeout=180) as response:uploaded=json.load(response)
            if uploaded.get('digest')!='sha256:'+hashlib.sha256(p.read_bytes()).hexdigest():raise ValueError('Uploaded asset digest differs')
    remote=json.loads(subprocess.check_output(['gh','api',f'repos/{REPO}/releases/{release_id}?_={time.time_ns()}'],text=True))
    for p in folder.iterdir():
        asset=next(a for a in remote['assets'] if a['name']==p.name)
        if asset.get('digest')!='sha256:'+hashlib.sha256(p.read_bytes()).hexdigest() or asset['size']!=p.stat().st_size: raise ValueError('Remote asset mismatch')
    run('gh','api','-X','PATCH',f'repos/{REPO}/releases/{release_id}','-F','draft=false','-f','make_latest=true')
    update_channel(manifest,version,engine_manifest)


def resume_publish(run_id):
    if not re.fullmatch('[0-9]+',run_id):raise ValueError('Invalid validated run ID')
    jobs=json.loads(subprocess.check_output(['gh','api',f'repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100'],text=True))['jobs']
    for name in ['build','sign','transition']:
        if not any(j['name']==name and j['conclusion']=='success' for j in jobs):raise ValueError('Run did not pass '+name)
    manifest=json.loads((ROOT/'release-assets/publisher-manifest.json').read_bytes())
    changed=subprocess.check_output(['git','diff','--name-only',manifest['payload']['source'],'HEAD'],text=True,cwd=ROOT).splitlines()
    allowed={'maintenance.py','test_maintenance.py','.github/workflows/maintenance.yml'}
    if set(changed)-allowed:raise ValueError('Application changed after validation; rebuild required')
    publish()


def put_content(name,content,message):
    result=subprocess.run(['gh','api',f'repos/{REPO}/contents/{name}?ref=main'],capture_output=True,text=True)
    existing=json.loads(result.stdout) if result.returncode==0 else {}
    request={'message':message,'branch':'main','content':base64.b64encode(content).decode()}
    if existing.get('sha'):request['sha']=existing['sha']
    payload=ROOT/'channel-request.json';payload.write_text(json.dumps(request),encoding='utf-8')
    run('gh','api','-X','PUT',f'repos/{REPO}/contents/{name}','--input',str(payload))


def update_channel(manifest,version,engine_manifest=None):
    put_content('updates/stable.json',manifest,'chore: trusted update channel '+version)
    if engine_manifest is not None:
        put_content('updates/engine.json',engine_manifest,'chore: signed download engine channel '+version)
    # Bootstrap clients still use the legacy notification-only channel once.
    result=subprocess.run(['gh','api',f'repos/{REPO}/contents/version.json?ref=main'],capture_output=True,text=True,check=True)
    legacy=json.loads(result.stdout)
    data=json.loads(base64.b64decode(legacy['content']))
    data['latest_version']=version
    data['download_url']=f'https://github.com/{REPO}/releases/latest'
    data['release_notes']='전자서명 기반 자동 업데이트 지원. 이 전환 버전은 한 번 직접 설치해 주세요.'
    content=json.dumps(data,ensure_ascii=False,indent=2).encode('utf-8')
    request={'message':'chore: transition update notice '+version,'branch':'main','sha':legacy['sha'],
             'content':base64.b64encode(content).decode()}
    payload=ROOT/'channel-request.json';payload.write_text(json.dumps(request),encoding='utf-8')
    run('gh','api','-X','PUT',f'repos/{REPO}/contents/version.json','--input',str(payload))


def refresh():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import publisher_update as trust
    data=api(trust.CHANNEL_URL);body=data['payload']
    # Authenticate the previous channel even if its TTL has elapsed.
    trust.verify_manifest(trust.canonical(data),'0.0',now=body['issued'])
    latest=json.loads(subprocess.check_output(['gh','api',f'repos/{REPO}/releases/latest'],text=True))
    if latest['tag_name']!='v'+body['version']:raise ValueError('Stale channel; refusing to re-sign')
    asset=next((a for a in latest['assets'] if a['name']==f"{trust.PRODUCT}-Setup-v{body['version']}.exe"),None)
    if not asset or asset['size']!=body['size'] or asset.get('digest')!='sha256:'+body['sha256']:raise ValueError('Channel/release bytes differ')
    key=Ed25519PrivateKey.from_private_bytes(base64.b64decode(os.environ['PUBLISHER_UPDATE_KEY'],validate=True))
    if key.public_key().public_bytes_raw().hex()!=trust.PUBLIC_KEY: raise ValueError('Wrong renewal key')
    body['issued']=int(time.time());body['expires']=body['issued']+7*86400
    engine_data=api_or_none(trust.ENGINE_CHANNEL_URL)
    head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    if engine_data is None:
        engine_manifest=signed_engine_manifest(head,key)
    else:
        engine_body_old=engine_data.get('payload')
        if not isinstance(engine_body_old,dict):raise ValueError('Engine channel is not a signed object')
        # Authenticate the previous engine channel at its own issuance time, even if TTL elapsed.
        trust.verify_engine_manifest(trust.canonical(engine_data),'0.0',now=engine_body_old['issued'])
        current=engine_body(head)
        for field in ('schema','type','product','version','source','requires','components'):
            if field!='source' and engine_body_old.get(field)!=current.get(field):
                raise ValueError('Engine lock and published engine channel differ; publish or review required')
        renewed=dict(engine_body_old)
        renewed['issued']=int(time.time());renewed['expires']=renewed['issued']+trust.ENGINE_MANIFEST_TTL
        engine_manifest=trust.sign_manifest(renewed,key)
        trust.verify_engine_manifest(engine_manifest,'0.0')
    update_channel(trust.sign_manifest(body,key),body['version'],engine_manifest)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['prepare','smoke','mirror','sign','publish','refresh','resume']);p.add_argument('--force',action='store_true');p.add_argument('--source');p.add_argument('--run')
    args=p.parse_args()
    if args.action=='prepare':prepare(args.force)
    elif args.action=='smoke':smoke(args.source)
    elif args.action=='mirror':mirror()
    elif args.action=='sign':sign()
    elif args.action=='publish':publish()
    elif args.action=='refresh':refresh()
    elif args.action=='resume':resume_publish(args.run)
