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
import urllib.request
import release_gate

ROOT=Path(__file__).resolve().parent
REPO='gyqls051-arch/ssakssak-downloader'
SOURCE_BRANCH='codex/family-freeware-hardening-20261023'
VERSIONED_FILES=('main.py','version_info.txt','README.md','web/index.html','version.json')
# 2026-12-17 오너 승인: 빌드·시험·설치 전환을 모두 통과한 새 판은 자동으로 공개한다.
# False 로 바꾸면 초안에서 멈추고, 사람이 실행 번호(resume_run)를 넣어 돌릴 때만 공개한다.
AUTO_PUBLISH=True


def api(url):
    with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'SsakSsak-Maintenance'}),timeout=30) as response:
        raw=response.read(10*1024*1024+1)
    if len(raw)>10*1024*1024: raise ValueError('Oversized metadata')
    return json.loads(raw)


def lock_entries():
    """Exact release-lock package pins as normalized name -> (version, wheel sha256)."""
    entries={}
    for line in (ROOT/'requirements-release-win.lock').read_text(encoding='utf-8').splitlines():
        match=re.fullmatch(r'([A-Za-z0-9_.-]+)==([^ ]+) --hash=sha256:([a-f0-9]{64})',line.strip())
        if match:entries[re.sub(r'[-_.]+','-',match.group(1).lower())]=(match.group(2),match.group(3))
    return entries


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


def release_blockers():
    blockers=release_gate.publication_failures()
    if not blockers:
        # The pin alone proves nothing: look at the uploaded file before making a candidate.
        # A new mirror tag may still be the draft that mirror() completes and publishes.
        try:require_mirrored_sources(draft_ok=True)
        except ValueError as error:blockers=['B2: '+str(error)]
    return blockers


def prepare(force=False):
    blockers=release_blockers()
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


def candidate():
    """Draft run: build exactly the checked-out commit. No engine update, commit or push."""
    blockers=release_gate.publication_failures()
    if blockers:raise RuntimeError('Release is blocked: '+'; '.join(blockers))
    require_mirrored_sources()
    version=re.search(r'^APP_VERSION = "([^"]+)"',(ROOT/'main.py').read_text(encoding='utf-8'),re.M).group(1)
    sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a') as out:out.write(f'build=true\nsha={sha}\nversion={version}\n')
    print(json.dumps({'build':True,'sha':sha,'version':version}))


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
    # The old homepage filename is an installer alias, never a raw app executable.
    (folder/'SsakSsakKimchiDownloader.exe').write_bytes(setup.read_bytes())
    (folder/'SHA256SUMS.txt').write_text(''.join(hashlib.sha256(p.read_bytes()).hexdigest()+'  '+p.name+'\n' for p in sorted(folder.iterdir()) if p.name!='SHA256SUMS.txt'),encoding='utf-8')
    print('Signed tested candidate',version,source)


def reject_downgrade(releases,version):
    """이미 공개된 더 높은 앱 판이 있으면 내지 않는다. 같은 판은 실패한 채널 갱신을 다시 돌리려고 허용한다."""
    import publisher_update as trust
    newer=[r['tag_name'] for r in releases if not r['draft'] and re.fullmatch(r'v[0-9]+(\.[0-9]+){1,3}',r['tag_name'])
           and trust.version_tuple(r['tag_name'][1:])>trust.version_tuple(version)]
    if newer:raise ValueError('A newer version is already published: '+', '.join(newer)+' > v'+version)


def reject_unexpected_assets(assets,expected):
    extra=sorted(a['name'] for a in assets if a['name'] not in expected)
    if extra:raise ValueError('Release has unexpected files: '+', '.join(extra))


def publish(draft_only=False,approved=False):
    import publisher_update as trust
    blockers=release_gate.publication_failures()
    if blockers:raise RuntimeError('Release is blocked: '+'; '.join(blockers))
    require_mirrored_sources()
    folder=ROOT/'release-assets'
    manifest=(folder/'publisher-manifest.json').read_bytes()
    release=trust.verify_manifest(manifest,'0.0')
    setup=folder/release.name;trust.verify_file(setup,release)
    version=release.version
    source=json.loads(manifest)['payload']['source']
    tag='v'+version
    pages=json.loads(subprocess.check_output(['gh','api','--paginate','--slurp',f'repos/{REPO}/releases?per_page=100&_={time.time_ns()}'],text=True))
    releases=[r for page in pages for r in page]
    reject_downgrade(releases,version)
    current=next((r for r in releases if r['tag_name']==tag),None)
    if current is None:
        request=ROOT/'release-request.json'
        request.write_text(json.dumps({'tag_name':tag,'target_commitish':source,'draft':True,
            'name':'싹싹다운로더 '+version,
            'body':'무료 Windows 설치판. 앱 내 고정 공개키로 업데이트 전자서명을 검증합니다. Windows Authenticode 인증서는 사용하지 않습니다. 실제 다운로드·설치 전환 검사 통과.\n\n'
                   f'이 버전은 GPL-3.0-only로 배포합니다. 소스: https://github.com/{REPO}/tree/{tag} (commit {source})\n'
                   '싹싹김치 이름·로고와 광고 이미지는 BRAND-ASSETS.md를 따릅니다. 제3자 구성요소의 소스는 third-party-corresponding-sources.zip에 있습니다.\n'
                   f"FFmpeg(LGPL 빌드)와 대응 소스: https://github.com/{REPO}/releases/tag/{ffmpeg_pins()['tag']}"},ensure_ascii=False),encoding='utf-8')
        current=json.loads(subprocess.check_output(['gh','api','-X','POST',f'repos/{REPO}/releases','--input',str(request)],text=True))
    if current['target_commitish']!=source:raise ValueError('Existing release belongs to a different candidate')
    # Keep the exact creation response ID. A newly created draft may not appear in lists yet.
    release_id=current['id']
    expected={p.name for p in folder.iterdir()}
    reject_unexpected_assets(current['assets'],expected)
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
    reject_unexpected_assets(remote['assets'],expected)
    for p in folder.iterdir():
        asset=next(a for a in remote['assets'] if a['name']==p.name)
        if asset.get('digest')!='sha256:'+hashlib.sha256(p.read_bytes()).hexdigest() or asset['size']!=p.stat().st_size: raise ValueError('Remote asset mismatch')
    if draft_only or not (approved or AUTO_PUBLISH):print('Draft ready, nothing published:',tag);return
    run('gh','api','-X','PATCH',f'repos/{REPO}/releases/{release_id}','-F','draft=false','-f','make_latest=true')
    update_channel(manifest,version)
    # 워크플로의 refresh 작업은 이 값이 없으면 지금 채널의 서명을 갱신한다.
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a') as out:out.write('published=true\n')


def resume_publish(run_id):
    if not re.fullmatch('[0-9]+',run_id):raise ValueError('Invalid validated run ID')
    jobs=json.loads(subprocess.check_output(['gh','api',f'repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100'],text=True))['jobs']
    for name in ['build','sign','transition']:
        if not any(j['name']==name and j['conclusion']=='success' for j in jobs):raise ValueError('Run did not pass '+name)
    manifest=json.loads((ROOT/'release-assets/publisher-manifest.json').read_bytes())
    changed=subprocess.check_output(['git','diff','--name-only',manifest['payload']['source'],'HEAD'],text=True,cwd=ROOT).splitlines()
    allowed={'maintenance.py','test_maintenance.py','.github/workflows/maintenance.yml'}
    if set(changed)-allowed:raise ValueError('Application changed after validation; rebuild required')
    publish(approved=True)


def put_content(name,content,message):
    result=subprocess.run(['gh','api',f'repos/{REPO}/contents/{name}?ref=main'],capture_output=True,text=True)
    existing=json.loads(result.stdout) if result.returncode==0 else {}
    request={'message':message,'branch':'main','content':base64.b64encode(content).decode()}
    if existing.get('sha'):request['sha']=existing['sha']
    payload=ROOT/'channel-request.json';payload.write_text(json.dumps(request),encoding='utf-8')
    run('gh','api','-X','PUT',f'repos/{REPO}/contents/{name}','--input',str(payload))


def update_channel(manifest,version):
    put_content('updates/stable.json',manifest,'chore: trusted update channel '+version)
    # Bootstrap clients still use the legacy notification-only channel once.
    result=subprocess.run(['gh','api',f'repos/{REPO}/contents/version.json?ref=main'],capture_output=True,text=True,check=True)
    legacy=json.loads(result.stdout)
    data=json.loads(base64.b64decode(legacy['content']))
    data['latest_version']=version
    data['download_url']=f'https://github.com/{REPO}/releases/latest'
    data['release_notes']="'지금 업데이트'를 눌러 주세요. 자동 설치가 안 되면 '브라우저로 받기'를 눌러 설치 파일을 받아 실행해 주세요."
    content=json.dumps(data,ensure_ascii=False,indent=2).encode('utf-8')
    request={'message':'chore: transition update notice '+version,'branch':'main','sha':legacy['sha'],
             'content':base64.b64encode(content).decode()}
    payload=ROOT/'channel-request.json';payload.write_text(json.dumps(request),encoding='utf-8')
    run('gh','api','-X','PUT',f'repos/{REPO}/contents/version.json','--input',str(payload))


def refresh():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import publisher_update as trust
    data=api(trust.CHANNEL_URL);body=data['payload']
    # Authenticate the previous app channel even if its TTL has elapsed.
    trust.verify_manifest(trust.canonical(data),'0.0',now=body['issued'])
    latest=json.loads(subprocess.check_output(['gh','api',f'repos/{REPO}/releases/latest'],text=True))
    if latest['tag_name']!='v'+body['version']:raise ValueError('Stale channel; refusing to re-sign')
    asset=next((a for a in latest['assets'] if a['name']==f"{trust.PRODUCT}-Setup-v{body['version']}.exe"),None)
    if not asset or asset['size']!=body['size'] or asset.get('digest')!='sha256:'+body['sha256']:raise ValueError('Channel/release bytes differ')
    key=Ed25519PrivateKey.from_private_bytes(base64.b64decode(os.environ['PUBLISHER_UPDATE_KEY'],validate=True))
    if key.public_key().public_bytes_raw().hex()!=trust.PUBLIC_KEY: raise ValueError('Wrong renewal key')
    body['issued']=int(time.time());body['expires']=body['issued']+7*86400
    # Download engines ship only inside new app versions. Renewal therefore touches
    # updates/stable.json and the legacy notice only; it does not read or depend on
    # any historical updates/engine.json object.
    update_channel(trust.sign_manifest(body,key),body['version'])
    # 서명 갱신을 마친 뒤에 실패로 끝낸다. prepare 가 [BLOCKED] 로 넘어간 실행이 초록색으로 남지 않는다.
    blockers=release_blockers()
    if blockers:raise RuntimeError('[BLOCKED] Channel renewed, but new releases are blocked: '+'; '.join(blockers))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['prepare','candidate','smoke','mirror','sign','publish','refresh','resume']);p.add_argument('--force',action='store_true');p.add_argument('--source');p.add_argument('--run');p.add_argument('--draft',action='store_true')
    args=p.parse_args()
    if args.action=='prepare':prepare(args.force)
    elif args.action=='candidate':candidate()
    elif args.action=='smoke':smoke(args.source)
    elif args.action=='mirror':mirror()
    elif args.action=='sign':sign()
    elif args.action=='publish':publish(args.draft)
    elif args.action=='refresh':refresh()
    elif args.action=='resume':resume_publish(args.run)
