import release_gate as g

def test_unsigned_manual_checks_pass_and_signed_checks_stay_closed():
 metadata,failures=g.static_failures(unsigned=True)
 assert metadata is not None and not failures, failures
 _,signed=g.static_failures()
 assert any("TRUSTED_SIGNER_THUMBPRINTS" in f for f in signed)

def test_unsigned_still_rejects_mutable_dependency(monkeypatch):
 original=g._read
 def read(path):
  text=original(path)
  return text.replace("yt-dlp==", "yt-dlp>=") if path==g.RELEASE_LOCK else text
 monkeypatch.setattr(g,"_read",read)
 _,failures=g.static_failures(unsigned=True)
 assert any("not exactly pinned" in f for f in failures)

def test_unsigned_still_rejects_missing_ffmpeg_pin(monkeypatch):
 import re
 original=g._read
 def read(path):
  text=original(path)
  return re.sub(r'^FFMPEG_EXECUTABLE_SHA256 = .*$', 'FFMPEG_EXECUTABLE_SHA256 = ""',text,flags=re.M) if path.name=="main.py" else text
 monkeypatch.setattr(g,"_read",read)
 _,failures=g.static_failures(unsigned=True)
 assert any("EXE SHA-256 pin" in f for f in failures)

def test_unsigned_still_rejects_unresolved_publication_text(monkeypatch):
 original=g._read
 monkeypatch.setattr(g,"_read",lambda p:original(p)+("\nRELEASE_BLOCKER_TEST" if p.name=="PRIVACY.md" else ""))
 _,failures=g.static_failures(unsigned=True)
 assert any("unresolved legal/release placeholder" in f for f in failures)

def test_publication_is_blocked_until_the_ffmpeg_source_is_pinned(monkeypatch,tmp_path):
 import json,re
 digest=re.search(r'^FFMPEG_ARCHIVE_SHA256 = "([0-9a-f]{64})"',g._read(g.ROOT/"main.py"),re.M).group(1)
 pin=tmp_path/"ffmpeg-corresponding-sources.json"
 monkeypatch.setattr(g,"FFMPEG_SOURCES",pin)
 one={"asset":"src-1of2.tar","size":5,"sha256":"a"*64};two={"asset":"src-2of2.tar","size":6,"sha256":"b"*64}
 good={"binary_sha256":digest,"assets":[one,two]}
 def blocked(data):
  pin.write_text(json.dumps(data),encoding="utf-8");return [f[:2] for f in g.publication_failures({})]==["B2"]
 assert [f[:2] for f in g.publication_failures({})]==["B2"]
 for change in ({"binary_sha256":"c"*64},{"assets":[]},{"assets":None},{"assets":one},{"assets":["x"]},{"assets":[one]},{"assets":[one,one]},{"assets":[one,{**two,"sha256":"a"*64}]}):
  assert blocked({**good,**change}),change
 assert blocked([]) and blocked({**one,"binary_sha256":digest})   # 파일 하나만 적던 옛 형식
 for change in ({"size":0},{"size":"5"},{"size":True},{"sha256":""},{"sha256":None},{"asset":"../x"},{"asset":""},{"asset":None}):
  assert blocked({**good,"assets":[one,{**two,**change}]}),change   # 둘째 파일만 틀려도 막는다
 # 바이너리 ZIP 자체를 소스라고 적은 핀. 이름이나 내용 하나만 같아도 거부한다.
 name=re.search(r'^FFMPEG_ASSET_NAME = "([^"]+)"',g._read(g.ROOT/"main.py"),re.M).group(1)
 for change in ({"asset":name,"sha256":digest},{"asset":name},{"asset":name.upper()},{"sha256":digest}):
  for assets in ([{**one,**change},two],[one,{**two,**change}]):assert blocked({**good,"assets":assets}),change
 pin.write_text(json.dumps(good),encoding="utf-8")
 assert g.publication_failures({})==[]
 pin.write_text(json.dumps({**good,"assets":[{**one,"asset":"src.tar"}]}),encoding="utf-8")
 assert g.publication_failures({})==[]                            # 나누지 않은 묶음 하나도 된다

def test_release_and_publication_are_blocked_if_external_engine_loading_is_reenabled(monkeypatch):
 original=g._read
 def read(path):
  text=original(path)
  if path.name=="main.py":
   return text.replace("EXTERNAL_ENGINE_LOADING_ENABLED = False","EXTERNAL_ENGINE_LOADING_ENABLED = True",1)
  return text
 monkeypatch.setattr(g,"_read",read)
 _,failures=g.static_failures(unsigned=True)
 assert any("EXTERNAL_ENGINE_LOADING_ENABLED must be literal False" in f for f in failures)
 assert any(f.startswith("ENGINE:") and "must stay disabled" in f for f in g.publication_failures({}))

def test_installer_must_not_ask_for_acceptance(monkeypatch):
 original=g._read
 monkeypatch.setattr(g,"_read",lambda p:original(p).replace("InfoBeforeFile=","LicenseFile=") if p.name=="installer.iss" else original(p))
 _,failures=g.static_failures(unsigned=True)
 assert any("must not require accepting" in f for f in failures)

def test_publication_is_blocked_when_an_old_workflow_copy_runs(monkeypatch):
 def m3(env):return [f for f in g.publication_failures(env) if f.startswith("M3")]
 assert m3({"GITHUB_ACTIONS":"true"}) and m3({"GITHUB_ACTIONS":"true","SSAK_WORKFLOW_CONTRACT":"2026-01-01"})
 assert not m3({"GITHUB_ACTIONS":"true","SSAK_WORKFLOW_CONTRACT":g.WORKFLOW_CONTRACT}) and not m3({})
 workflow=(g.ROOT/".github/workflows/maintenance.yml").read_text(encoding="utf-8")
 assert f"SSAK_WORKFLOW_CONTRACT: '{g.WORKFLOW_CONTRACT}'" in workflow

def test_gate_notices_when_the_plugin_pins_drift(monkeypatch):
 original=g._read
 monkeypatch.setattr(g,"_read",lambda p:original(p).replace("af05a9ee","bf05a9ee") if p.name=="prepare_bundle.py" else original(p))
 _,failures=g.static_failures(unsigned=True)
 assert any("POT_PLUGIN_FILES" in f for f in failures)

def test_gate_requires_old_installed_bundles_to_be_removed(monkeypatch):
 original=g._read
 monkeypatch.setattr(g,"_read",lambda p:original(p).replace("Type: filesandordirs","Type: files") if p.name=="installer.iss" else original(p))
 _,failures=g.static_failures(unsigned=True)
 assert sum("must replace the whole installed potprovider" in f for f in failures)==2
