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

def test_installer_does_not_offer_all_users_installation():
 installer=(g.ROOT/"installer.iss").read_text(encoding="utf-8-sig")
 common=(g.ROOT/"installer_common.iss").read_text(encoding="utf-8")
 assert "PrivilegesRequiredOverridesAllowed" not in installer+common
 assert "PrivilegesRequired=lowest" in common



def test_installer_info_copy_hides_only_the_internal_filename_note():
 source=(g.ROOT/"docs"/"EULA.txt").read_text(encoding="utf-8")
 shown=g.installer_info_text(source)
 assert "파일 이름(EULA.txt)은 이전 링크를 유지하려고" in source
 assert "파일 이름(EULA.txt)은 이전 링크를 유지하려고" not in shown
 assert "이 문서는 안내입니다. 설치하거나 실행하는 데 동의가 필요하지 않습니다." in shown
 assert "1. 라이선스" in shown
 assert len(source) - len(shown) == len(g.INSTALLER_INTERNAL_NOTE)

def test_publication_is_blocked_when_an_old_workflow_copy_runs(monkeypatch):
 def m3(env):return [f for f in g.publication_failures(env) if f.startswith("M3")]
 assert m3({"GITHUB_ACTIONS":"true"}) and m3({"GITHUB_ACTIONS":"true","SSAK_WORKFLOW_CONTRACT":"2026-01-01"})
 assert not m3({"GITHUB_ACTIONS":"true","SSAK_WORKFLOW_CONTRACT":g.WORKFLOW_CONTRACT}) and not m3({})
 workflow=(g.ROOT/".github/workflows/maintenance.yml").read_text(encoding="utf-8")
 assert f"SSAK_WORKFLOW_CONTRACT: '{g.WORKFLOW_CONTRACT}'" in workflow

def test_installer_has_no_all_users_choice_and_keeps_the_public_app_id():
 installer=(g.ROOT/"installer.iss").read_text(encoding="utf-8-sig")
 common=(g.ROOT/"installer_common.iss").read_text(encoding="utf-8-sig")
 assert "PrivilegesRequired=lowest" in common
 assert "PrivilegesRequiredOverridesAllowed" not in common
 assert "{autopf}" in common
 assert '"{{B4C1E7D2-5A83-4F6E-9C21-7E0D34A8F5B9}"' in installer


def test_manual_signed_pipeline_signs_the_onedir_app_exe():
 batch=(g.ROOT/"build_installer.bat").read_text(encoding="ascii")
 assert r'set "APP_EXE=dist\SsakSsakKimchiDownloader\%APP_EXE_NAME%"' in batch
 assert r'set "APP_EXE=build\app\%APP_EXE_NAME%"' not in batch
 assert "/DSigned=1" in batch and "installer.iss" in batch

def test_owner_release_workflow_compares_four_part_version_info_correctly():
    workflow=(g.ROOT/".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "$tag4 = [string]::Join('.', $versionParts[0..3])" in workflow
    assert r"StringStruct\(\s*'ProductVersion'\s*,\s*'([^']+)'\s*\)" in workflow
    assert r"StringStruct\(\s*'FileVersion'\s*,\s*'([^']+)'\s*\)" in workflow
    assert "if ($tag4 -ne $vinfoProduct)" in workflow and "if ($tag4 -ne $vinfoFile)" in workflow
    assert "if ($tag -ne $vinfo)" not in workflow
    # 공백이 들어간 version_info 표기도 같은 정규식으로 읽는다.
    import re
    sample = "StringStruct('ProductVersion', '1.12.1.0')"
    assert re.search(r"StringStruct\(\s*'ProductVersion'\s*,\s*'([^']+)'\s*\)", sample).group(1) == "1.12.1.0"


def test_release_workflow_verifies_production_publisher_key_and_v2_channel():
    workflow=(g.ROOT/".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "Verify publisher update key and channel contract" in workflow
    assert "(?m)^PUBLIC_KEY = \"([0-9a-f]{64})\"\\s*$" in workflow
    assert "the legacy publisher key must not be reused" in workflow
    assert "updates/stable-v2\\.json" in workflow
    assert "SsakSsakKimchiDownloader-Setup\\.exe" in workflow


def test_owner_release_workflow_prepares_pinned_runtime_before_build():
    workflow = (g.ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    before_build, build, _ = workflow.partition("\n        run: python build_unsigned.py\n")
    assert build
    assert "\n        run: python prepare_bundle.py --release-lock bundle-release-lock.json\n" in before_build


def test_owner_release_workflow_has_build_attestation():
 workflow=(g.ROOT/".github/workflows/release.yml").read_text(encoding="utf-8")
 for fragment in ("id-token: write","attestations: write","actions/attest-build-provenance",
                  "release-assets/SsakSsakKimchiDownloader-Setup.exe",
                  "release-assets/SsakSsakKimchiDownloader-Setup-v${{ steps.ver.outputs.version }}.exe"):
  assert fragment in workflow
 assert "PUBLISHER_UPDATE_KEY" not in workflow


def test_legacy_versioned_setup_is_published_next_to_the_fixed_name():
 assets=(g.ROOT/"maintenance_assets.py").read_text(encoding="utf-8")
 assert "SsakSsakKimchiDownloader-Setup-v{metadata.app_version}.exe" in assets
 assert "shutil.copy2(canonical,folder/legacy)" in assets
 assert "SHA256SUMS.txt" in assets


def test_maintenance_does_not_sign_or_publish_the_app_update_channel():
 workflow=(g.ROOT/".github/workflows/maintenance.yml").read_text(encoding="utf-8")
 maintenance=(g.ROOT/"maintenance.py").read_text(encoding="utf-8")
 for forbidden in ("PUBLISHER_UPDATE_KEY","ci_transition","publisher-manifest","resume_run"):
  assert forbidden not in workflow
 for forbidden in ("def sign(", "def publish(", "def refresh(", "def resume_publish(", "def update_channel("):
  assert forbidden not in maintenance
 assert "SSAK_WORKFLOW_CONTRACT: '2026-12-20'" in workflow
 validate=workflow.split("  validate:",1)[1].split("      - uses: actions/checkout",1)[0]
 assert "permissions:\n      contents: write" in validate   # FFmpeg mirror upload only
 assert "choco install innosetup" not in workflow
 assert "innosetup-6.7.1.exe" in workflow and "4d11e8050b6185e0d49bd9e8cc661a7a59f44959a621d31d11033124c4e8a7b0" in workflow


def test_gate_notices_when_the_plugin_pins_drift(monkeypatch):
 original=g._read
 monkeypatch.setattr(g,"_read",lambda p:original(p).replace("af05a9ee","bf05a9ee") if p.name=="prepare_bundle.py" else original(p))
 _,failures=g.static_failures(unsigned=True)
 assert any("POT_PLUGIN_FILES" in f for f in failures)

def test_gate_rejects_recursive_cleanup(monkeypatch):
 original=g._read
 monkeypatch.setattr(g,"_read",lambda p:original(p)+"\nDelTree(Dir, True, True, True);" if p.name=="installer_common.iss" else original(p))
 _,failures=g.static_failures(unsigned=True)
 assert any("must preserve unknown files" in f for f in failures)


def test_installer_preserves_unknown_files_and_settings_on_update_and_uninstall():
    common=(g.ROOT/"installer_common.iss").read_text(encoding="utf-8-sig")
    for forbidden in ("DelTree", "SweepStale", "DeleteUserData"):
        assert forbidden not in common
    for fragment in ("GetSHA256OfFile(", "'# ssak-owned-v1'", "SSAK_PACKAGE_LIST_NAME", "SaveStringsToUTF8File",
                     "CurUninstallStepChanged", "usUninstall", "kept changed file", "PathChainHasReparse", "TreeHasReparse"):
        assert fragment in common, fragment
    assert "InitializeUninstall" not in common and "ScanOwnedFiles" not in common
    text=(g.ROOT/"docs"/"AUTOMATIC-UPDATES.md").read_text(encoding="utf-8")
    assert "잔여 파일 보존" in text and "설정 폴더와 사용자가 저장한 영상은 지우지 않습니다" in text


def test_scheduled_maintenance_is_manual_only_and_documented():
    workflow=(g.ROOT/".github"/"workflows"/"maintenance.yml").read_text(encoding="utf-8")
    assert "schedule:" not in workflow and "cron:" not in workflow
    assert "workflow_dispatch:" in workflow
    text=(g.ROOT/"docs"/"AUTOMATIC-UPDATES.md").read_text(encoding="utf-8")
    assert "예약 작업·옛 목록과의 충돌 방지" in text
    assert "Disable workflow" in text and "updates/stable.json" in text
