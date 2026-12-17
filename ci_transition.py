"""Disposable Windows runner only: exercise real signed helper old->new transition."""
from pathlib import Path
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import time
import urllib.request
import publisher_update as trust


def wait_for(predicate,timeout,message):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if predicate(): return
        time.sleep(.3)
    raise RuntimeError(message)


def digest(path):
    try:return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:return None              # 설치 프로그램이 쓰는 중


def owned_files(install,exe_name):
    """apply_ticket 이 백업하고 되돌리는 파일."""
    files=[install/exe_name]+[p for name in ('potprovider','docs') for p in (install/name).rglob('*') if p.is_file()]
    return {p.relative_to(install).as_posix():digest(p) for p in files}


def pids_of(exe):
    query=("Get-CimInstance Win32_Process -Filter \"Name='"+exe.name+"'\" | "
           "ForEach-Object { \"$($_.ProcessId)|$($_.ExecutablePath)\" }")
    out=subprocess.check_output(['powershell','-NoProfile','-Command',query],text=True,errors='replace',timeout=60)
    rows=(line.strip().split('|',1) for line in out.splitlines() if '|' in line)
    return [pid for pid,path in rows if path and Path(path).resolve()==exe.resolve()]


def close_windows(exe):
    """Close only this test installation's owned windows."""
    kernel=ctypes.WinDLL('kernel32',use_last_error=True);kernel.OpenProcess.restype=ctypes.c_void_p
    kernel.QueryFullProcessImageNameW.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_wchar_p,ctypes.POINTER(ctypes.c_ulong)]
    kernel.CloseHandle.argtypes=[ctypes.c_void_p]
    callback=ctypes.WINFUNCTYPE(ctypes.c_bool,ctypes.c_void_p,ctypes.c_void_p)
    def close_owned(hwnd,unused):
        pid=ctypes.c_ulong();ctypes.windll.user32.GetWindowThreadProcessId(hwnd,ctypes.byref(pid))
        handle=kernel.OpenProcess(0x1000,False,pid.value)
        if handle:
            try:
                size=ctypes.c_ulong(32768);buf=ctypes.create_unicode_buffer(size.value)
                if kernel.QueryFullProcessImageNameW(handle,0,buf,ctypes.byref(size)) and Path(buf.value).resolve()==exe.resolve():
                    ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd),0x10,0,0)
            finally:kernel.CloseHandle(handle)
        return True
    ctypes.windll.user32.EnumWindows(callback(close_owned),0)


def stop_app(exe):
    close_windows(exe)
    deadline=time.monotonic()+35
    while pids_of(exe) and time.monotonic()<deadline:time.sleep(1)
    for pid in pids_of(exe):subprocess.run(['taskkill','/F','/T','/PID',pid],check=False)
    wait_for(lambda:not pids_of(exe),20,'Test application did not stop')


def read_log(log):
    return log.read_text(encoding='utf-8',errors='replace') if log.is_file() else ''


def run_update(root,name,installed,candidate,exe_name,raw,release,setup,watch=None):
    """설치된 1.10 을 띄우고, 새 판의 도우미로 서명된 Setup 을 적용한다. watch 는 도우미가 도는 동안 계속 부른다."""
    profile=root/('profile' if name=='test' else 'profile-'+name);profile.mkdir(exist_ok=True)   # 'profile' 의 로그는 CI 가 보관한다
    env=os.environ.copy();env['LOCALAPPDATA']=str(profile);env['APPDATA']=str(profile/'Roaming');env['PYINSTALLER_RESET_ENVIRONMENT']='1'
    parent=subprocess.Popen([str(installed/exe_name)],env=env)
    log=profile/trust.PRODUCT/'app.log'
    wait_for(lambda:'WebView UI ready' in read_log(log),60,'Old packaged UI did not load')
    directory=root/'publisher'/('verified-'+name);directory.mkdir(parents=True)
    shutil.copy2(setup,directory/release.name);helper=directory/'update-helper.exe';shutil.copy2(candidate/exe_name,helper)
    ticket=directory/'ticket.json';trust.atomic_json(ticket,{'manifest':json.loads(raw),'current':'1.10','install':str(installed),'parent':parent.pid})
    helper_error=root/('helper-'+name+'-stderr.log')
    with helper_error.open('wb') as error:
        process=subprocess.Popen([str(helper),'--apply-publisher-update',str(ticket)],env=env,stdout=error,stderr=error)
        try:
            wait_for(lambda:(directory/'ready').is_file(),35,'Helper ownership/ready check failed')
        except Exception:
            print('Helper pid/exit:',process.pid,process.poll(),flush=True)
            print('Helper stderr:',helper_error.read_text(encoding='utf-8',errors='replace'),flush=True)
            print('Application log:',read_log(log),flush=True)
            raise
    # Close the old application only after helper acknowledgement.
    close_windows(installed/exe_name)
    parent.wait(timeout=35)
    deadline=time.monotonic()+420
    while process.poll() is None:
        if time.monotonic()>deadline:raise RuntimeError('Update helper did not finish')
        if watch:watch()
        time.sleep(.05)
    state=json.loads((root/'publisher/state.json').read_text(encoding='utf-8'))
    return state,log


def check_rollback(root,installed,candidate,exe_name,raw,release,setup,expected):
    """실제 Setup 이 도중에 실패하게 만든다: 새 판에만 있는 파일 자리에 폴더를 둔다(실행 파일을 바꾼 뒤에 걸린다)."""
    obstacle=installed/'docs'/'BRAND-ASSETS.md'
    if obstacle.exists():raise RuntimeError('Rollback fixture path already exists in the old version')
    before=owned_files(installed,exe_name);obstacle.mkdir(parents=True)
    seen=[]
    def watch():
        if not seen and digest(installed/exe_name)==expected:seen.append(True)
    state,log=run_update(root,'rollback',installed,candidate,exe_name,raw,release,setup,watch)
    kept=root/'profile'/trust.PRODUCT;kept.mkdir(parents=True,exist_ok=True)
    print('Rollback run state:',state,flush=True);print(read_log(log),flush=True)
    if log.is_file():shutil.copy2(log,kept/'rollback.log')
    if state.get('failed')!=release.version or not str(state.get('error','')).startswith('Installer failed'):
        raise RuntimeError('The real installer did not fail as arranged: '+str(state))
    if not seen:raise RuntimeError('Installer failed before replacing the application, so nothing was rolled back')
    after=owned_files(installed,exe_name)
    broken=sorted(name for name,value in before.items() if after.get(name)!=value)
    if broken:raise RuntimeError('Previous version was not restored: '+str(broken[:10]))
    wait_for(lambda:read_log(log).count('WebView UI ready')>=2,60,'Previous app did not relaunch after rollback')
    if not pids_of(installed/exe_name):raise RuntimeError('Previous app is not running after rollback')
    print('Files left over from the failed version:',sorted(set(after)-set(before))[:20],flush=True)
    stop_app(installed/exe_name);obstacle.rmdir()
    print('REAL ROLLBACK PASS: new Setup failed ('+state['error']+') -> previous files restored -> previous app running',flush=True)


def main():
    if os.environ.get('GITHUB_ACTIONS')!='true':raise RuntimeError('Installation test requires a disposable GitHub runner')
    root=Path(os.environ['RUNNER_TEMP'])/'ssak-update-transition';root.mkdir()
    assets=Path('release-assets').resolve();raw=(assets/'publisher-manifest.json').read_bytes()
    release=trust.verify_manifest(raw,'1.10');setup=assets/release.name;trust.verify_file(setup,release)
    candidate=root/'candidate';installed=root/'installed'
    args=['/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/AUTORUN=0','/NOICONS','/TASKS=']
    subprocess.run([str(setup),*args,'/DIR='+str(candidate)],check=True,timeout=240)
    exe_name=trust.PRODUCT+'.exe';expected=hashlib.sha256((candidate/exe_name).read_bytes()).hexdigest()
    candidate_health=root/'candidate-health.json'
    subprocess.run([str(candidate/exe_name),'--self-test',str(candidate_health)],check=True,timeout=45)
    candidate_info=json.loads(candidate_health.read_text(encoding='utf-8'))
    if candidate_info.get('version')!=release.version or candidate_info.get('publisher_key')!=trust.PUBLIC_KEY:
        raise RuntimeError('Candidate identity mismatch: '+str(candidate_info))
    if candidate_info.get('pot_provider') is not True or candidate_info.get('pot_server') is not True:
        raise RuntimeError('Installed EXE did not load the bundled PO-token provider: '+str(candidate_info))
    print('Installed candidate health:',candidate_info,flush=True)
    old=root/'old-setup.exe'
    url='https://github.com/'+trust.REPOSITORY+'/releases/download/icons-20261024-v1.10/SsakSsakKimchiDownloader-Setup-v1.10.exe'
    with urllib.request.urlopen(url,timeout=60) as response,old.open('wb') as out:shutil.copyfileobj(response,out)
    if hashlib.sha256(old.read_bytes()).hexdigest()!='8e734ccd15ca786054a11eb542afe8749c970db00e0f97006c3981de627c039f':raise ValueError('Bootstrap fixture digest changed')
    subprocess.run([str(old),*args,'/DIR='+str(installed)],check=True,timeout=240)
    if hashlib.sha256((candidate/exe_name).read_bytes()).hexdigest()!=expected:raise RuntimeError('Old installer modified the isolated candidate')
    check_rollback(root,installed,candidate,exe_name,raw,release,setup,expected)
    state,log=run_update(root,'test',installed,candidate,exe_name,raw,release,setup)
    if state.get('installed')!=release.version:raise RuntimeError('Transition/rollback result: '+str(state))
    if hashlib.sha256((installed/exe_name).read_bytes()).hexdigest()!=expected:raise ValueError('Installed app does not match tested candidate')
    tree=lambda base:{p.relative_to(base).as_posix() for p in (base/'potprovider').rglob('*')}
    if tree(installed)!=tree(candidate):raise RuntimeError('Files of the old PO-token bundle survived: '+str(sorted(tree(installed)^tree(candidate))[:10]))
    wait_for(lambda:('v'+release.version) in read_log(log),60,'New app did not relaunch')
    print('REAL TRANSITION PASS: pinned old Setup -> signed helper -> verified new Setup -> startup health check -> relaunch',flush=True)


if __name__=='__main__':main()
