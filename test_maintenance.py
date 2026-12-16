import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import maintenance as m
import publisher_update as trust
import release_gate


class PublishRecoveryTests(unittest.TestCase):
    def exercise(self, existing):
        with TemporaryDirectory() as temporary:
            root=Path(temporary);folder=root/'release-assets';folder.mkdir()
            setup=folder/'SsakSsakKimchiDownloader-Setup-v1.11.0.exe';setup.write_bytes(b'tested bytes')
            manifest={'payload':{'source':'a'*40}}
            (folder/'publisher-manifest.json').write_text(json.dumps(manifest))
            (folder/'engine-manifest.json').write_text(json.dumps({'payload':{},'signature':'x'}))
            release=SimpleNamespace(name=setup.name,version='1.11.0')
            record={'id':423150362,'tag_name':'v1.11.0','target_commitish':'a'*40,'draft':True,
                    'assets':[{'name':p.name,'size':p.stat().st_size,'digest':'sha256:'+hashlib.sha256(p.read_bytes()).hexdigest()} for p in folder.iterdir()]}
            calls=[]
            def api(args,**kwargs):
                calls.append(args)
                if any('/releases?' in a for a in args):return json.dumps([record] if existing else []).encode()
                return json.dumps(record).encode()
            with patch.object(m,'ROOT',root),patch.object(m.subprocess,'check_output',side_effect=api),patch.object(m,'run') as mutate,patch.object(m,'update_channel') as channel,patch.object(trust,'verify_manifest',return_value=release),patch.object(trust,'verify_engine_manifest'),patch.object(trust,'verify_file'),patch.object(release_gate,'publication_failures',return_value=[]),patch.object(m,'require_mirrored_sources') as sources,patch.object(m,'ffmpeg_pins',return_value={'tag':'ffmpeg-mirror-x'}):
                m.publish()
            sources.assert_called_once_with()               # 공개된 미러만 인정한다
            posts=[c for c in calls if 'POST' in c]
            self.assertEqual(len(posts),0 if existing else 1)
            request=root/'release-request.json'
            if posts:                                       # 릴리스 본문에 라이선스와 그 버전의 소스 위치가 있다
                body=json.loads(request.read_text(encoding='utf-8'))['body']
                for text in ('GPL-3.0-only','/tree/v1.11.0','a'*40,'/releases/tag/ffmpeg-mirror-x','BRAND-ASSETS.md'):self.assertIn(text,body)
            self.assertEqual(mutate.call_args.args[0:5],('gh','api','-X','PATCH','repos/'+m.REPO+'/releases/423150362'))
            channel.assert_called_once()

    def test_existing_draft_reused_without_duplicate_release(self):self.exercise(True)

    def test_new_draft_creation_response_id_used_without_list_visibility(self):self.exercise(False)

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
        (self.root/'main.py').write_text('FFMPEG_RELEASE_TAG = "ffmpeg-mirror"\nFFMPEG_UPSTREAM_TAG = "up"\nFFMPEG_ASSET_NAME = "ff.zip"\n'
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


class EngineManifestTests(unittest.TestCase):
    """서명 엔진 채널은 release lock 과 PyPI 의 exact wheel 계약만 담는다."""
    def exercise(self,requires=None,ejs_version='0.9.0',yt_hash='a'*64,ejs_hash='b'*64,metadata_yt_hash=None):
        with TemporaryDirectory() as temporary:
            root=Path(temporary)
            (root/'requirements-release-win.lock').write_text('\n'.join([
                'yt-dlp==2099.1.1 --hash=sha256:'+yt_hash,
                'yt-dlp-ejs==0.9.0 --hash=sha256:'+ejs_hash,
                'bgutil-ytdlp-pot-provider==1.3.1 --hash=sha256:'+'c'*64]))
            if requires is None:requires=['yt-dlp-ejs==0.9.0; extra == "pin"']
            def meta(package,version,hash_,dist):
                filename=package.replace('-','_')+'-'+version+'-py3-none-any.whl'
                return {'info':{'version':version,'requires_dist':dist,'requires_python':'>=3.11','license_expression':'Unlicense AND MIT AND ISC' if package=='yt-dlp-ejs' else 'Unlicense'},
                        'urls':[{'packagetype':'bdist_wheel','filename':filename,'yanked':False,'size':100,
                                 'url':'https://files.pythonhosted.org/packages/aa/'+filename,
                                 'digests':{'sha256':hash_}}]}
            def api(url):
                if url=='https://pypi.org/pypi/yt-dlp/2099.1.1/json':return meta('yt-dlp','2099.1.1',metadata_yt_hash or yt_hash,requires)
                if url=='https://pypi.org/pypi/yt-dlp-ejs/0.9.0/json':return meta('yt-dlp-ejs',ejs_version,ejs_hash,[])
                raise AssertionError(url)
            with patch.object(m,'ROOT',root),patch.object(m,'api',side_effect=api):
                return m.engine_body('d'*40)

    def test_engine_payload_contains_exact_signed_pair_and_bgutil_requirement(self):
        body=self.exercise()
        self.assertEqual((body['schema'],body['type'],body['product'],body['version']),(2,'download-engine',trust.PRODUCT,'2099.1.1'))
        self.assertEqual(body['source'],{'repo':m.REPO,'commit':'d'*40})
        self.assertEqual(body['requires'],{'bgutil':'1.3.1'})
        self.assertEqual([c['name'] for c in body['components']],['yt-dlp','yt-dlp-ejs'])
        self.assertEqual(body['components'][1]['filename'],'yt_dlp_ejs-0.9.0-py3-none-any.whl')
        self.assertEqual(body['expires']-body['issued'],trust.ENGINE_MANIFEST_TTL)

    def test_mandatory_dependencies_or_wrong_helper_pin_stop_signing(self):
        with self.assertRaisesRegex(ValueError,'mandatory'):
            self.exercise(requires=['cryptography==50.0.2','yt-dlp-ejs==0.9.0; extra == "pin"'])
        with self.assertRaisesRegex(ValueError,'exactly pin'):
            self.exercise(requires=['yt-dlp-ejs==0.9.1; extra == "pin"'])
        with self.assertRaisesRegex(ValueError,'exactly pin'):
            self.exercise(requires=[])

    def test_pypi_metadata_must_match_the_lock_hash(self):
        with self.assertRaisesRegex(ValueError,'hash differs'):
            self.exercise(metadata_yt_hash='0'*64)


class EngineCandidatePinTests(unittest.TestCase):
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
