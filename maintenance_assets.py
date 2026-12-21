"""Assemble release inputs, preserving pinned corresponding GPL component sources."""
from pathlib import Path
import hashlib
import json
import shutil
import urllib.request
import zipfile
import release_gate

ROOT=Path(__file__).resolve().parent


def main():
    metadata,failures=release_gate.static_failures(unsigned=True)
    if failures: raise RuntimeError('\n'.join(failures))
    folder=ROOT/'release-assets';folder.mkdir(exist_ok=True)
    canonical=ROOT/'dist'/metadata.canonical_setup_name
    shutil.copy2(canonical,folder/metadata.canonical_setup_name)
    # 공개 1.11.x/1.12.0 때 쓰던 버전별 파일 이름 규칙을 깨지 않으려고 같은 바이트를 함께 둔다.
    # 옛 helper 열쇠는 다시 쓰지 않으므로 이 사본은 옛 자동 설치를 켜는 수단이 아니라 공개 파일 이름 호환용이다.
    legacy=f'SsakSsakKimchiDownloader-Setup-v{metadata.app_version}.exe'
    if legacy!=metadata.canonical_setup_name: shutil.copy2(canonical,folder/legacy)
    for name in ['PRIVACY.md','THIRD-PARTY-NOTICES.md','EULA.txt']:shutil.copy2(ROOT/'docs'/name,folder/name)
    for name in ['LICENSE','BRAND-ASSETS.md']:shutil.copy2(ROOT/name,folder/name)
    with zipfile.ZipFile(folder/'third-party-corresponding-sources.zip','w',zipfile.ZIP_DEFLATED) as bundle:
        for item in json.loads((ROOT/'third_party_sources.json').read_text(encoding='utf-8')):
            with urllib.request.urlopen(item['url'],timeout=90) as response:raw=response.read(40*1024*1024+1)
            if len(raw)>40*1024*1024 or hashlib.sha256(raw).hexdigest()!=item['sha256']:raise ValueError('Source archive mismatch')
            bundle.writestr(item['name']+('.zip' if item['url'].endswith('.zip') else '.tar.gz'),raw)
        bundle.write(ROOT/'third_party_sources.json','SOURCE-MANIFEST.json')
        # Our modification of the GPL-3.0 PO-token server and the script that applies it.
        bundle.write(ROOT/'pot_guard/ssak_guard.js','bgutil-modifications/ssak_guard.js')
        bundle.write(ROOT/'prepare_bundle.py','bgutil-modifications/prepare_bundle.py')
        for p in (ROOT/'docs/licenses').rglob('*'):
            if p.is_file():bundle.write(p,str(p.relative_to(ROOT/'docs')))
    (folder/'SHA256SUMS.txt').write_text(
        ''.join(hashlib.sha256(p.read_bytes()).hexdigest()+'  '+p.name+'\n'
                for p in sorted(folder.iterdir()) if p.name!='SHA256SUMS.txt'),
        encoding='ascii')


if __name__=='__main__':main()
