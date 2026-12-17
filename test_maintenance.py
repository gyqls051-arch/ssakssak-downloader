import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import ci_skips
import maintenance as m
import publisher_update as trust
import release_gate

ci_skips.fail_unlisted_unittest_skips()


class PublishRecoveryTests(unittest.TestCase):
    def exercise(self, existing, draft_only=False, approved=True, auto=False, published=(), extra=None):
        with TemporaryDirectory() as temporary:
            root=Path(temporary);folder=root/'release-assets';folder.mkdir()
            setup=folder/'SsakSsakKimchiDownloader-Setup-v1.11.0.exe';setup.write_bytes(b'tested bytes')
            manifest={'payload':{'source':'a'*40}}
            (folder/'publisher-manifest.json').write_text(json.dumps(manifest))
            release=SimpleNamespace(name=setup.name,version='1.11.0')
            record={'id':423150362,'tag_name':'v1.11.0','target_commitish':'a'*40,'draft':True,
                    'assets':[{'name':p.name,'size':p.stat().st_size,'digest':'sha256:'+hashlib.sha256(p.read_bytes()).hexdigest()} for p in folder.iterdir()]}
            if extra:record['assets'].append({'name':extra,'size':1,'digest':'sha256:'+'0'*64})
            calls=[]
            def api(args,**kwargs):
                calls.append(args)
                if any('/releases?' in a for a in args):return json.dumps([[*published],[record] if existing else []]).encode()
                return json.dumps(record).encode()
            with patch.object(m,'ROOT',root),patch.object(m.subprocess,'check_output',side_effect=api),patch.object(m,'run') as mutate,patch.object(m,'update_channel') as channel,patch.object(trust,'verify_manifest',return_value=release),patch.object(trust,'verify_file'),patch.object(release_gate,'publication_failures',return_value=[]),patch.object(m,'require_mirrored_sources') as sources,patch.object(m,'ffmpeg_pins',return_value={'tag':'ffmpeg-mirror-x'}),patch.object(m,'AUTO_PUBLISH',auto),patch.dict(m.os.environ,{'GITHUB_OUTPUT':str(root/'out')}):
                m.publish(draft_only,approved)
            sources.assert_called_once_with()               # 공개된 미러만 인정한다
            posts=[c for c in calls if 'POST' in c]
            self.assertEqual(len(posts),0 if existing else 1)
            request=root/'release-request.json'
            if posts:                                       # 릴리스 본문에 라이선스와 그 버전의 소스 위치가 있다
                body=json.loads(request.read_text(encoding='utf-8'))['body']
                for text in ('GPL-3.0-only','/tree/v1.11.0','a'*40,'/releases/tag/ffmpeg-mirror-x','BRAND-ASSETS.md'):self.assertIn(text,body)
            if draft_only or not (approved or auto):        # 초안만: 공개도 업데이트 채널 갱신도 없다
                mutate.assert_not_called();channel.assert_not_called();self.assertFalse((root/'out').exists());return
            self.assertEqual(mutate.call_args.args[0:5],('gh','api','-X','PATCH','repos/'+m.REPO+'/releases/423150362'))
            channel.assert_called_once()
            self.assertEqual(len(channel.call_args.args),2)
            self.assertEqual((root/'out').read_text(),'published=true\n')

    def test_existing_draft_reused_without_duplicate_release(self):self.exercise(True)

    def test_new_draft_creation_response_id_used_without_list_visibility(self):self.exercise(False)

    def test_draft_only_stops_before_publishing(self):self.exercise(False,draft_only=True,auto=True)

    def test_scheduled_publish_stops_at_a_draft_when_the_switch_is_off(self):self.exercise(False,approved=False)

    def test_the_single_switch_turns_automatic_publishing_on(self):
        self.assertTrue(m.AUTO_PUBLISH);self.exercise(False,approved=False,auto=True)

    def refuse(self,message,**kwargs):
        with patch.object(m,'update_channel') as channel,self.assertRaisesRegex(ValueError,message):
            self.exercise(True,approved=False,auto=True,**kwargs)
        channel.assert_not_called()

    def test_a_published_higher_version_blocks_publishing(self):
        newer={'id':1,'tag_name':'v1.13.0','draft':False,'assets':[]}
        self.refuse('newer version',published=[newer])

    def test_drafts_mirrors_and_lower_versions_do_not_block(self):
        self.exercise(False,published=[{'tag_name':'v1.13.0','draft':True},{'tag_name':'v1.9','draft':False},
                                       {'tag_name':'ffmpeg-mirror-n9.1-20261215','draft':False}])

    def test_an_unexpected_file_on_the_draft_blocks_publishing(self):
        self.refuse('unexpected files',extra='surprise.exe')

    def test_resume_is_the_step_that_publishes(self):
        passed=json.dumps({'jobs':[{'name':n,'conclusion':'success'} for n in ('build','sign','transition')]})
        with TemporaryDirectory() as temporary,patch.object(m,'ROOT',Path(temporary)),patch.object(m.subprocess,'check_output',side_effect=[passed,'maintenance.py\n']),patch.object(m,'publish') as publish:
            (Path(temporary)/'release-assets').mkdir()
            (Path(temporary)/'release-assets/publisher-manifest.json').write_text(json.dumps({'payload':{'source':'a'*40}}))
            m.resume_publish('49957802098')
        publish.assert_called_once_with(approved=True)

    def test_resume_rejects_a_run_without_successful_real_transition(self):
        with patch.object(m.subprocess,'check_output',return_value=json.dumps({'jobs':[{'name':'build','conclusion':'success'},{'name':'sign','conclusion':'success'},{'name':'transition','conclusion':'failure'}]})),patch.object(m,'publish') as publish:
            with self.assertRaises(ValueError):m.resume_publish('40162322536')
            publish.assert_not_called()


class OpenReleaseItemsTests(unittest.TestCase):
    """B2(FFmpeg 대응 소스)·M3(기본 브랜치 workflow) 가 남아 있으면 새 판을 내지 않는다."""
    blocked=patch.object(release_gate,'publication_failures',return_value=['B2: open'])

    def test_publish_stops_before_any_github_call(self):
        with self.blocked,patch.object(m.subprocess,'check_output') as output,patch.object(m,'run') as run:
            with self.assertRaises((RuntimeError,ValueError)):m.publish()
            output.assert_not_called();run.assert_not_called()

    def test_prepare_skips_the_candidate_but_keeps_the_schedule_alive(self):
        with TemporaryDirectory() as temporary,self.blocked,patch.object(m.subprocess,'check_output',return_value='a'*40+'\n'),patch.object(m,'run') as run,patch.object(m,'api') as pypi:
            output=Path(temporary)/'out'
            with patch.dict(m.os.environ,{'GITHUB_OUTPUT':str(output)}):
                m.prepare()
                self.assertEqual(output.read_text(),'build=false\nsha='+'a'*40+'\nversion=\n')
                with self.assertRaises(RuntimeError):m.prepare(force=True)
            run.assert_not_called();pypi.assert_not_called()

    def test_mirror_must_serve_the_pinned_source(self):
        with TemporaryDirectory() as temporary:
            ff=m.ffmpeg_pins();pin=Path(temporary)/'sources.json'
            good,more=[{'name':f'src-{n}of2.tar','size':5,'digest':'sha256:'+c*64} for n,c in ((1,'a'),(2,'b'))]
            pin.write_text(json.dumps({'binary_sha256':ff['sha256'],'assets':[{'asset':a['name'],'size':5,'sha256':a['digest'][7:]} for a in (good,more)]}))
            other={'id':1,'tag_name':'v1.0','draft':False,'assets':[good,more]}
            for assets,draft,ok in (([good,more],False,True),([],False,False),([good],False,False),([more],False,False),([good,{**more,'size':6}],False,False),([{**good,'digest':None},more],False,False),([good,more],True,False)):
                listing='\n'.join(map(json.dumps,[other,{'id':2,'tag_name':ff['tag'],'draft':draft,'assets':assets}]))
                with patch.object(release_gate,'FFMPEG_SOURCES',pin),patch.object(m.subprocess,'check_output',return_value=listing):
                    if ok:m.require_mirrored_sources()
                    else:
                        with self.assertRaises(ValueError):m.require_mirrored_sources()
                    if draft:m.require_mirrored_sources(draft_ok=True)


class SourceBeforeBinaryTests(unittest.TestCase):
    """FFmpeg 바이너리는 별도의 대응 소스가 미러에 확인된 뒤에만 공개된다."""
    def setUp(self):
        temporary=TemporaryDirectory();self.addCleanup(temporary.cleanup);self.root=Path(temporary.name)
        self.folder=self.root/'build/ffmpeg-mirror';self.folder.mkdir(parents=True)
        self.binary,self.source,self.source2=b'ffmpeg binary zip',b'ffmpeg source archive',b'ffmpeg more sources'
        digest=lambda raw:hashlib.sha256(raw).hexdigest()
        (self.folder/'ff.zip').write_bytes(self.binary)
        (self.root/'main.py').write_text('EXTERNAL_ENGINE_LOADING_ENABLED = False\nFFMPEG_RELEASE_TAG = "ffmpeg-mirror"\nFFMPEG_UPSTREAM_TAG = "up"\nFFMPEG_ASSET_NAME = "ff.zip"\n'
            f'FFMPEG_ARCHIVE_SIZE = {len(self.binary)}\nFFMPEG_ARCHIVE_SHA256 = "{digest(self.binary)}"\n',encoding='utf-8')
        self.entries=[{'asset':n,'size':len(raw),'sha256':digest(raw)} for n,raw in (('src-1of2.tar',self.source),('src-2of2.tar',self.source2))]
        self.binary_sha256=digest(self.binary)
        self.pin_file=self.root/'sources.json';self.write_pin()
        self.releases=[];self.calls=[]
        def asset(path):return {'name':path.name,'size':path.stat().st_size,'digest':'sha256:'+digest(path.read_bytes())}
        def run(*args,**kwargs):                       # 원격 쓰기는 모두 기억 속 릴리스에만 한다
            self.calls.append(args)
            if args[:3]==('gh','release','create'):self.releases.append({'id':9,'tag_name':args[3],'draft':'--draft' in args,'assets':[]})
            elif args[:3]==('gh','release','upload'):self.releases[-1]['assets'].append(asset(Path(args[4])))
            elif 'PATCH' in args:self.assertIn('repos/'+m.REPO+'/releases/9',args);self.releases[-1]['draft']=False
            else:self.fail(args)
        def output(args,**kwargs):return 'c'*40 if args[0]=='git' else '\n'.join(map(json.dumps,self.releases))
        for target in (patch.object(m,'ROOT',self.root),patch.object(release_gate,'ROOT',self.root),patch.object(release_gate,'FFMPEG_SOURCES',self.pin_file),
                       patch.dict(m.os.environ,{'GITHUB_ACTIONS':'','GITHUB_OUTPUT':''}),patch.object(m,'run',side_effect=run),patch.object(m.subprocess,'check_output',side_effect=output),
                       patch.object(m.urllib.request,'urlretrieve',side_effect=AssertionError('network')),patch.object(m,'api',side_effect=AssertionError('candidate'))):
            target.start();self.addCleanup(target.stop)
        self.assets={**{key:{'name':e['asset'],'size':e['size'],'digest':'sha256:'+e['sha256']} for key,e in zip(('source','source2'),self.entries)},
                     'binary':{'name':'ff.zip','size':len(self.binary),'digest':'sha256:'+digest(self.binary)}}

    def write_pin(self,**change):                      # 둘째 묶음만 바꾼다
        self.pin_file.write_text(json.dumps({'binary_sha256':self.binary_sha256,'assets':[self.entries[0],{**self.entries[1],**change}]}))

    def mirror_holds(self,*names,draft=False):self.releases[:]=[{'id':9,'tag_name':'ffmpeg-mirror','draft':draft,'assets':[self.assets[n] for n in names]}]

    def test_a_pin_to_the_binary_itself_is_refused_by_both_checks(self):
        self.mirror_holds('binary')
        self.write_pin(asset='ff.zip',size=len(self.binary),sha256=self.binary_sha256)
        self.assertEqual([f[:2] for f in release_gate.publication_failures({})],['B2'])
        with self.assertRaisesRegex(ValueError,'binary itself'):m.require_mirrored_sources()
        with self.assertRaises(RuntimeError):m.mirror()
        for change in ({'asset':'FF.zip'},{'sha256':self.binary_sha256}):      # 이름만 · 내용만 같아도
            self.write_pin(**change)
            self.assertEqual([f[:2] for f in release_gate.publication_failures({})],['B2'])
            with self.assertRaisesRegex(ValueError,'binary itself'):m.require_mirrored_sources()
        self.assertEqual(self.calls,[])

    def test_the_binary_is_never_uploaded_without_its_source(self):
        for state in (lambda:None,lambda:self.mirror_holds(),lambda:self.mirror_holds('binary'),lambda:self.mirror_holds(draft=True),
                      lambda:self.mirror_holds('source','binary'),lambda:self.mirror_holds('source2'),lambda:self.mirror_holds('source',draft=True)):
            self.releases.clear();state()
            with self.assertRaises(ValueError):m.mirror()
            self.assertEqual(self.calls,[])
        self.pin_file.unlink()
        with self.assertRaises(RuntimeError):m.mirror()
        self.assertEqual(self.calls,[])

    def test_no_candidate_until_the_source_is_uploaded(self):
        for held in (('binary',),('binary','source'),('binary','source2')):
            self.mirror_holds(*held)
            m.prepare()                                              # 예약 실행은 채널 갱신만 남긴다
            with self.assertRaises(RuntimeError):m.prepare(force=True)
        self.assertEqual(self.calls,[])
        for draft in (False,True):                                   # 소스가 있으면 후보 단계로 넘어간다
            self.mirror_holds('source','source2',draft=draft)
            (self.root/'requirements-release-win.lock').write_text('\n'.join([
                'yt-dlp==2026.1.1 --hash=sha256:'+'a'*64,
                'yt-dlp-ejs==0.9.0 --hash=sha256:'+'b'*64,
                'bgutil-ytdlp-pot-provider==1.3.1 --hash=sha256:'+'c'*64]))
            (self.root/'main.py').write_text((self.root/'main.py').read_text()+'APP_VERSION = "1.0.0"\n')
            with self.assertRaisesRegex(AssertionError,'candidate'):m.prepare()

    def test_a_new_mirror_is_published_only_with_every_file(self):
        (self.folder/'src-1of2.tar').write_bytes(self.source);(self.folder/'src-2of2.tar').write_bytes(self.source2[::-1])
        with self.assertRaises(ValueError):m.mirror()                 # 크기는 같고 내용이 다른 둘째 묶음
        self.assertEqual(self.calls,[])
        (self.folder/'src-2of2.tar').write_bytes(self.source2)
        m.mirror()
        self.assertIn('--draft',self.calls[0])
        self.assertEqual([c[4] if c[2]=='upload' else c[2] for c in self.calls],
                         ['create',str(self.folder/'src-1of2.tar'),str(self.folder/'src-2of2.tar'),str(self.folder/'ff.zip'),'-X'])
        self.assertFalse(self.releases[0]['draft']);self.assertEqual(len(self.releases[0]['assets']),3)
        self.calls.clear();m.mirror();self.assertEqual(self.calls,[])  # 두 번 돌아도 다시 쓰지 않는다

    def test_a_staged_draft_gets_the_binary_and_is_then_published(self):
        self.mirror_holds('source','source2',draft=True);m.mirror()
        self.assertEqual([c[2] for c in self.calls],['upload','-X']);self.assertFalse(self.releases[0]['draft'])

    def test_an_upload_that_arrives_broken_stays_private(self):
        self.mirror_holds('source','source2',draft=True)
        broken=lambda *args,**kwargs:(self.calls.append(args),self.releases[0]['assets'].append({**self.assets['binary'],'digest':'sha256:'+'0'*64}))
        with patch.object(m,'run',side_effect=broken),self.assertRaises(ValueError):m.mirror()
        self.assertTrue(self.releases[0]['draft']);self.assertEqual(len(self.calls),1)


class RefreshChannelTests(unittest.TestCase):
    """stable.json 재서명은 어떤 legacy engine 채널 상태에도 의존하지 않는다."""
    ENGINE_URL='https://raw.githubusercontent.com/gyqls051-arch/ssakssak-downloader/main/updates/engine.json'

    class FakeRenewalKey:
        def sign(self,data):return b'renewal signature'
        def public_key(self):return self
        def public_bytes_raw(self):return bytes.fromhex(trust.PUBLIC_KEY)

    def exercise(self,engine_error=None,lock_text=None,blockers=()):
        import base64
        import urllib.error  # noqa: F401 - error objects document the scenarios below
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        with TemporaryDirectory() as temporary:
            root=Path(temporary)
            if lock_text is not None:(root/'requirements-release-win.lock').write_text(lock_text,encoding='utf-8')
            payload={'schema':1,'product':trust.PRODUCT,'version':'1.11.9','issued':1000,'expires':1000+7*86400,
                     'size':10,'sha256':'a'*64,'source':'d'*40}
            data={'payload':payload,'signature':'previously accepted'}
            latest={'tag_name':'v1.11.9','assets':[{'name':'SsakSsakKimchiDownloader-Setup-v1.11.9.exe','size':10,'digest':'sha256:'+'a'*64}]}
            queries=[]
            def api(url):
                queries.append(url)
                if url==trust.CHANNEL_URL:return data
                if url==self.ENGINE_URL:
                    if engine_error is not None:raise engine_error
                    raise AssertionError('legacy engine channel must not be queried')
                raise AssertionError(url)
            def output(args,**kwargs):
                if args[:2]==['gh','api'] and args[2].endswith('/releases/latest'):return json.dumps(latest)
                raise AssertionError('unexpected command: '+repr(args))
            with patch.object(m,'ROOT',root),patch.object(m,'api',side_effect=api),patch.object(m.subprocess,'check_output',side_effect=output),patch.object(m,'update_channel') as channel,patch.object(trust,'verify_manifest') as verify,patch.dict(m.os.environ,{'PUBLISHER_UPDATE_KEY':base64.b64encode(b'k'*32).decode()}),patch.object(Ed25519PrivateKey,'from_private_bytes',return_value=self.FakeRenewalKey()),patch.object(m,'release_blockers',return_value=list(blockers)):
                if blockers:
                    with self.assertRaisesRegex(RuntimeError,'BLOCKED.*B2'):m.refresh()
                else:m.refresh()
            verify.assert_called_once()
            self.assertEqual(queries,[trust.CHANNEL_URL])
            channel.assert_called_once()
            self.assertEqual(len(channel.call_args.args),2)
            envelope=json.loads(channel.call_args.args[0])
            renewed=envelope['payload']
            self.assertEqual(channel.call_args.args[1],'1.11.9')
            self.assertEqual(renewed['version'],'1.11.9')
            self.assertEqual(renewed['expires']-renewed['issued'],7*86400)

    def test_a_blocked_run_renews_the_channel_and_then_fails(self):
        self.exercise(blockers=['B2: open'])

    def test_stable_renewal_does_not_need_a_missing_legacy_engine_channel(self):
        import urllib.error
        self.exercise(urllib.error.HTTPError(self.ENGINE_URL,404,'missing',{},None))

    def test_stable_renewal_does_not_need_a_queryable_legacy_engine_channel(self):
        import urllib.error
        self.exercise(urllib.error.URLError('network down'))

    def test_stable_renewal_does_not_compare_a_legacy_engine_channel_with_the_lock(self):
        lock='yt-dlp==1999.1.1 --hash=sha256:'+'0'*64+'\nyt-dlp-ejs==0.0.1 --hash=sha256:'+'1'*64+'\n'
        self.exercise(AssertionError('legacy engine channel must not be queried'),lock)


class ChannelFailureTests(unittest.TestCase):
    def test_a_failed_channel_write_fails_the_run(self):
        missing=SimpleNamespace(returncode=1,stdout='')
        with TemporaryDirectory() as temporary,patch.object(m,'ROOT',Path(temporary)),patch.object(m.subprocess,'run',return_value=missing),patch.object(m,'run',side_effect=m.subprocess.CalledProcessError(1,'gh')):
            with self.assertRaises(m.subprocess.CalledProcessError):m.update_channel(b'{}','1.11.0')


class SkipGateTests(unittest.TestCase):
    """목록에 없는 건너뜀은 실패다. 시험이 0개인 묶음도 실패다."""
    def test_an_unlisted_unittest_skip_fails(self):
        class Sample(unittest.TestCase):
            def test_skipped(self):self.skipTest('no reason to skip')
        result=unittest.TestResult();Sample('test_skipped').run(result)
        self.assertEqual((len(result.failures),len(result.skipped)),(1,0))

    def test_node_suites_run_every_test(self):
        for name in ('test_promo.cjs','test_ui.cjs'):
            self.assertEqual(ci_skips.node_problems(run_node(ci_skips.ROOT/name)),[],name)

    def test_node_gate_rejects_skips_todos_and_empty_suites(self):
        with TemporaryDirectory() as temporary:
            for name,body in (('skip',"require('node:test')('a',{skip:true},()=>{})"),('todo',"require('node:test')('a',{todo:true},()=>{})"),('empty','')):
                path=Path(temporary)/(name+'.cjs');path.write_text(body,encoding='utf-8')
                self.assertNotEqual(ci_skips.node_problems(run_node(path)),[],name)


def run_node(path):
    # 빈 파일도 node 는 시험 1개로 센다. 그래서 선언한 시험(# Subtest 제외 파일 자체)은 ci_skips 가 걸러낸다.
    done=m.subprocess.run(['node','--test','--test-reporter=tap',str(path)],capture_output=True,text=True,encoding='utf-8',timeout=120,cwd=ci_skips.ROOT)
    return done.returncode,done.stdout


class ReleaseNoticeTests(unittest.TestCase):
    def test_notice_tells_the_user_what_the_update_button_does(self):
        legacy={'sha':'1','content':m.base64.b64encode(json.dumps({'latest_version':'1.11.9'}).encode()).decode()}
        with TemporaryDirectory() as temporary,patch.object(m,'ROOT',Path(temporary)),patch.object(m,'put_content'),patch.object(m.subprocess,'run',return_value=SimpleNamespace(stdout=json.dumps(legacy))),patch.object(m,'run'):
            m.update_channel(b'{}','1.12.0')
            sent=json.loads((Path(temporary)/'channel-request.json').read_text(encoding='utf-8'))
        notes=json.loads(m.base64.b64decode(sent['content']))['release_notes']
        self.assertIn('지금 업데이트',notes);self.assertIn('브라우저로 받기',notes)
        self.assertNotIn('한 번 직접 설치해',notes)


class BundledEnginePinTests(unittest.TestCase):
    def test_prepare_helper_moves_the_bundled_floor_with_the_locked_engine(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary)
            main=root/'main.py'
            main.write_text('BUNDLED_ENGINE_VERSION = "2026.12.12"\nAPP_VERSION = "1.0.0"\n',encoding='utf-8')
            with patch.object(m,'ROOT',root):
                m.update_bundled_engine_constant('2027.1.2')
            self.assertIn('BUNDLED_ENGINE_VERSION = "2027.1.2"',main.read_text(encoding='utf-8'))
            self.assertIn('APP_VERSION = "1.0.0"',main.read_text(encoding='utf-8'))

    def test_prepare_helper_fails_closed_when_the_floor_pin_is_missing(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary);(root/'main.py').write_text('APP_VERSION = "1.0.0"\n',encoding='utf-8')
            with patch.object(m,'ROOT',root),self.assertRaisesRegex(ValueError,'BUNDLED_ENGINE_VERSION'):
                m.update_bundled_engine_constant('2027.1.2')


class VersionBumpTests(unittest.TestCase):
    """다음 자동 증분 뒤에도 홈페이지의 모든 링크가 새 버전을 가리킨다."""
    def failures(self,change=lambda name,text:text):
        old=release_gate.load_metadata().app_version;parts=old.split('.');new='.'.join(parts[:-1]+[str(int(parts[-1])+1)])
        original=release_gate._read
        def read(path):
            name=path.relative_to(release_gate.ROOT).as_posix();text=original(path)
            return change(name,m.bump_version(name,text,old,new)) if name in m.VERSIONED_FILES else text
        with patch.object(release_gate,'_read',side_effect=read):
            metadata,failures=release_gate.static_failures(unsigned=True)
        self.assertEqual(metadata.app_version,new)
        return old,new,failures

    def test_next_patch_version_passes_the_gate(self):
        self.assertEqual(self.failures()[2],[])

    def test_each_stale_web_link_is_rejected(self):
        old,new,_=self.failures()
        for link in ('/releases/download/v%s/','/releases/tag/v%s"','/blob/v%s/docs/PRIVACY.md','/blob/v%s/docs/EULA.txt','/blob/v%s/docs/THIRD-PARTY-NOTICES.md'):
            def stale(name,text):
                if name!='web/index.html':return text
                self.assertIn(link%new,text);return text.replace(link%new,link%old)
            self.assertTrue(any('web/index.html' in f for f in self.failures(stale)[2]),link)

    def test_only_the_whole_version_is_replaced(self):
        text='/releases/tag/v1.11.9" /blob/v1.11.9/a /tag/v1.11.90 /tag/v1.11.9.1 Setup-v1.11.9.exe'
        self.assertEqual(m.bump_version('web/index.html',text,'1.11.9','1.11.10'),
                         '/releases/tag/v1.11.10" /blob/v1.11.10/a /tag/v1.11.90 /tag/v1.11.9.1 Setup-v1.11.10.exe')


if __name__=='__main__':unittest.main()
