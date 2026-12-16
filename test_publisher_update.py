import base64
import copy
import dataclasses
import hashlib
import json
import time
import unittest
from unittest.mock import patch, Mock
import io
import stat
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import publisher_update as u




def make_engine_fixture(yt_version='2099.1.1', ejs_version='0.9.0', yt_requires=None,
                        yt_extra=None, ejs_extra=None):
    """A tiny but structurally valid signed yt-dlp/yt-dlp-ejs pair for offline tests."""
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw().hex()
    now = int(time.time())
    core = b'core unminified'
    core_min = b'core minified'
    lib_min = b'library minified'
    hashes = {
        'yt.solver.core.js': hashlib.sha3_512(core).hexdigest(),
        'yt.solver.core.min.js': hashlib.sha3_512(core_min).hexdigest(),
        'yt.solver.lib.js': hashlib.sha3_512(b'library unminified').hexdigest(),
        'yt.solver.lib.min.js': hashlib.sha3_512(lib_min).hexdigest(),
        'yt.solver.deno.lib.js': hashlib.sha3_512(b'deno library').hexdigest(),
        'yt.solver.bun.lib.js': hashlib.sha3_512(b'bun library').hexdigest(),
    }
    info = 'VERSION = "0.9.0"\nHASHES = {\n' + ''.join(
        "    '%s': '%s',\n" % item for item in hashes.items()) + '}\n'
    if yt_requires is None:
        yt_requires = ['yt-dlp-ejs==0.9.0; extra == "pin"']
    yt_meta = ('Metadata-Version: 2.1\nName: yt-dlp\nVersion: '+yt_version+'\nLicense-Expression: Unlicense\nRequires-Python: >=3.11\n'
               + ''.join('Requires-Dist: '+x+'\n' for x in yt_requires))
    yt_entries = {
        'yt_dlp/__init__.py': b'',
        'yt_dlp/version.py': ('__version__ = "'+yt_version+'"').encode(),
        'yt_dlp/utils/_jsruntime.py': b'class NodeJsRuntime:\n    MIN_SUPPORTED_VERSION = (22, 0, 0)\n',
        'yt_dlp/extractor/youtube/jsc/_builtin/vendor/_info.py': info.encode(),
        'yt_dlp/extractor/youtube/jsc/_builtin/vendor/yt.solver.core.js': core,
        'yt_dlp-'+yt_version+'.dist-info/METADATA': yt_meta.encode(),
    }
    yt_entries.update(yt_extra or {})
    ejs_meta = 'Metadata-Version: 2.1\nName: yt-dlp-ejs\nVersion: '+ejs_version+'\nLicense-Expression: Unlicense AND MIT AND ISC\nRequires-Python: >=3.11\n'
    ejs_entries = {
        'yt_dlp_ejs/__init__.py': b'',
        'yt_dlp_ejs/_version.py': ('__version__ = version = "'+ejs_version+'"').encode(),
        'yt_dlp_ejs/yt/solver/core.min.js': core_min,
        'yt_dlp_ejs/yt/solver/lib.min.js': lib_min,
        'yt_dlp_ejs-'+ejs_version+'.dist-info/METADATA': ejs_meta.encode(),
    }
    ejs_entries.update(ejs_extra or {})
    blobs = {}
    filenames = {}
    for package, entries, filename in [
            ('yt-dlp', yt_entries, 'yt_dlp-'+yt_version+'-py3-none-any.whl'),
            ('yt-dlp-ejs', ejs_entries, 'yt_dlp_ejs-'+ejs_version+'-py3-none-any.whl')]:
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as wheel:
            for name, data in entries.items(): wheel.writestr(name, data)
        blobs[package] = out.getvalue(); filenames[package] = filename
    components = []
    for package in ('yt-dlp', 'yt-dlp-ejs'):
        version = yt_version if package == 'yt-dlp' else ejs_version
        components.append({'name': package, 'version': version,
            'url': 'https://files.pythonhosted.org/packages/aa/bb/'+filenames[package],
            'filename': filenames[package], 'size': len(blobs[package]),
            'sha256': hashlib.sha256(blobs[package]).hexdigest()})
    body = {'schema': 2, 'type': 'download-engine', 'product': u.PRODUCT, 'version': yt_version,
            'issued': now, 'expires': now + u.ENGINE_MANIFEST_TTL,
            'source': {'repo': u.REPOSITORY, 'commit': 'a'*40},
            'requires': {'bgutil': '1.3.1'}, 'components': components}
    return {'key': key, 'public': public, 'now': now, 'body': body,
            'raw': u.sign_manifest(body, key), 'blobs': blobs, 'filenames': filenames}


class TrustTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw().hex()
        self.now = int(time.time())
        self.body = {'schema': 1, 'product': u.PRODUCT, 'version': '1.11.1',
                     'issued': self.now, 'expires': self.now + 86400,
                     'size': 6000000, 'sha256': 'ab' * 32,
                     'source': 'a' * 40}

    def signed(self, body=None):
        body = self.body if body is None else body
        return u.sign_manifest(body, self.key)

    def verify(self, raw):
        return u.verify_manifest(raw, '1.11.0', public_key=self.public, now=self.now)

    def test_signature_and_canonical_asset(self):
        asset = self.verify(self.signed())
        self.assertEqual(asset.version, '1.11.1')
        self.assertEqual(asset.url, 'https://github.com/' + u.REPOSITORY + '/releases/download/v1.11.1/SsakSsakKimchiDownloader-Setup-v1.11.1.exe')

    def test_tampered_payload_rejected(self):
        envelope = json.loads(self.signed())
        envelope['payload']['sha256'] = 'cd' * 32
        with self.assertRaises(ValueError): self.verify(json.dumps(envelope).encode())

    def test_wrong_key_rejected(self):
        with self.assertRaises(ValueError):
            self.verify(u.sign_manifest(self.body, Ed25519PrivateKey.generate()))

    def test_expired_future_wrong_product_and_invalid_fields(self):
        for field, value in [('expires', self.now - 1), ('issued', self.now + 3600),
                             ('product', 'different-app'), ('schema', 2),
                             ('size', True), ('size', 999999999), ('sha256', 'bad'),
                             ('version', '../evil'), ('source', 'not-a-commit')]:
            with self.subTest(field=field, value=value):
                body = dict(self.body, **{field: value})
                with self.assertRaises(ValueError): self.verify(self.signed(body))

    def test_replay_and_current_version_rejected(self):
        for version in ['1.10', '1.11.0']:
            with self.assertRaises(ValueError): self.verify(self.signed(dict(self.body, version=version)))
        with self.assertRaises(ValueError):
            u.verify_manifest(self.signed(), '1.11.0', minimum='1.11.2', public_key=self.public)

    def test_duplicate_keys_rejected(self):
        raw = self.signed().replace(b'"schema":1', b'"schema":1,"schema":1')
        with self.assertRaises(ValueError): self.verify(raw)

    def test_payload_digest_size_and_pe_mismatch_rejected(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp)/'setup.exe'
            data = b'MZ' + b'0' * (6000000 - 2)
            p.write_bytes(data)
            body = dict(self.body, sha256=hashlib.sha256(data).hexdigest())
            asset = self.verify(self.signed(body))
            u.verify_file(p, asset)
            p.write_bytes(b'MZevil')
            with self.assertRaises(ValueError): u.verify_file(p, asset)
            p.unlink(); p.symlink_to(Path(tmp)/'missing')
            with self.assertRaises((ValueError, OSError)): u.verify_file(p, asset)

    def test_download_cancellation_and_oversize_preserve_old_application(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);old=root/'old.exe';old.write_bytes(b'old version')
            asset=self.verify(self.signed())
            service=u.PublisherUpdater('1.11.0',root/'cache',lambda url:io.BytesIO(b'MZ'+b'x'*asset.size),public_key=self.public)
            for cancelled in [lambda:True,lambda:False]:
                with self.assertRaises(ValueError):service.download(asset,cancelled)
            self.assertEqual(old.read_bytes(),b'old version')
            self.assertEqual(list((root/'cache').iterdir()),[])

    def test_installer_failure_restores_old_files_and_relaunches_old_app(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp);installed=root/'installed';installed.mkdir()
            exe=installed/(u.PRODUCT+'.exe');exe.write_bytes(b'old application')
            directory=root/'publisher/verified-test';directory.mkdir(parents=True)
            asset=self.verify(self.signed());setup=directory/asset.name;setup.write_bytes(b'MZ')
            ticket=directory/'ticket.json';u.atomic_json(ticket,{'manifest':json.loads(asset.raw),'current':'1.11.0','parent':123,'install':str(installed)})
            kernel=Mock();kernel.OpenProcess.return_value=1;kernel.WaitForSingleObject.return_value=0
            def image(handle,unused,buffer,size):buffer.value=str(exe);return 1
            kernel.QueryFullProcessImageNameW.side_effect=image
            def fail_install(*args,**kwargs):exe.write_bytes(b'broken new application');return Mock(returncode=5)
            with patch('ctypes.WinDLL',return_value=kernel),patch.object(u,'verify_manifest',return_value=asset),patch.object(u,'verify_file'),patch.object(u,'deny_write_lock',lambda path:__import__('contextlib').nullcontext()),patch.object(u.subprocess,'run',side_effect=fail_install),patch.object(u.subprocess,'Popen') as launch:
                u.apply_ticket(ticket)
            self.assertEqual(exe.read_bytes(),b'old application')
            state=json.loads((root/'publisher/state.json').read_text())
            self.assertEqual(state['failed'],'1.11.1')
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0],[str(exe)])

    def test_windowed_startup_probe_writes_health_without_stdout(self):
        import main
        with TemporaryDirectory() as tmp:
            destination=Path(tmp)/'health.json'
            with patch.object(main.sys,'argv',['SsakSsakKimchiDownloader.exe','--self-test',str(destination)]),patch.object(main.sys,'stdout',None),patch.object(main,'potprovider_dir',return_value=Path(tmp)),patch.object(main,'_ui_html_path',return_value=__file__):
                main.main()
            self.assertEqual(json.loads(destination.read_text())['version'],main.APP_VERSION)

    def test_prune_only_authenticated_owned_caches(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            for number in range(4):
                folder=root/('verified-'+str(number));folder.mkdir()
                (folder/'manifest.json').write_bytes(self.signed())
                (folder/'old-backup.exe').write_bytes(b'old')
            unrelated=root/'verified-unrelated';unrelated.mkdir();(unrelated/'keep').write_text('user')
            service=u.PublisherUpdater('1.11.0',root,None,public_key=self.public)
            service.prune_cache()
            self.assertEqual(len(list(root.glob('verified-*'))),3)
            self.assertEqual((unrelated/'keep').read_text(),'user')

    def test_api_update_reserves_both_download_and_analysis_admission(self):
        import main
        api=main.Api()
        api._updating=True
        with patch.object(main,'validate_public_http_url'):
            self.assertFalse(api.analyze('https://example.com/a.mp4')['ok'])
            self.assertFalse(api.start_download('test_job','https://example.com/a.mp4',main.QUALITY_TABLE[0][0],main.FORMAT_TABLE[0][0])['ok'])
        api._shutdown()

    def test_updater_redirect_rejected_before_connecting_to_untrusted_host(self):
        import main
        import urllib.request
        handler=main._PublisherRedirectHandler()
        req=urllib.request.Request('https://github.com/'+u.REPOSITORY+'/releases/latest')
        for url in ['http://github.com/insecure','https://127.0.0.1/private','https://attacker.example/file.exe']:
            with self.subTest(url=url),patch.object(main,'validate_public_http_url') as public:
                with self.assertRaises(RuntimeError):handler.redirect_request(req,None,302,'redirect',{},url)
                public.assert_not_called()

    def test_check_for_updates_shows_popup_and_confirmed_update_runs_helper(self):
        import main
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            data=b'MZ'+b'0'*(6000000-2)
            body=dict(self.body,version='9.9.9',sha256=hashlib.sha256(data).hexdigest())
            manifest=self.signed(body)
            def fake_open(url):
                if url.endswith('stable.json'): return io.BytesIO(manifest)
                return io.BytesIO(data)
            api=main.Api()
            api._publisher=u.PublisherUpdater('1.11.0',root/'cache',fake_open,public_key=self.public)
            calls=[]
            api._js_call=lambda fn,*args:calls.append((fn,args))
            self.assertTrue(api._check_for_updates())
            self.assertIsNotNone(api._pending_publisher_release)
            self.assertEqual(calls[0][0],'updateAvailable')
            self.assertEqual(calls[0][1][0],'9.9.9')

            launched=[]
            exited=[]
            with patch.object(api._publisher,'launch_helper',side_effect=lambda s,r,e:launched.append((Path(s),r.version))) as lh, \
                 patch.object(api,'exit_confirmed',side_effect=lambda:exited.append(True)):
                api._run_publisher_update(api._pending_publisher_release)
            self.assertEqual(len(launched),1)
            self.assertEqual(launched[0][1],'9.9.9')
            self.assertEqual(exited,[True])
            self.assertTrue(any(fn=='appUpdate' and args[0]=='downloading' for fn,args in calls))
            api._shutdown()


class EngineTrustTests(unittest.TestCase):
    def fixture(self, **kwargs):
        return make_engine_fixture(**kwargs)

    def verified(self, fixture, current='2026.12.12', **kwargs):
        return u.verify_engine_manifest(fixture['raw'], current, public_key=fixture['public'], now=fixture['now'], **kwargs)

    def inspect_pair(self, fixture):
        verified = self.verified(fixture)
        inspections = {}
        for name, component in verified.components.items():
            inspections[name] = u.inspect_wheel(fixture['blobs'][name], component)
        u.validate_engine_pair(inspections['yt-dlp'], inspections['yt-dlp-ejs'], verified.components)
        return verified, inspections

    def test_signed_engine_manifest_and_matching_wheel_pair_validate(self):
        fixture = self.fixture()
        verified, inspections = self.inspect_pair(fixture)
        self.assertEqual(verified.version, '2099.1.1')
        self.assertEqual(inspections['yt-dlp'].ejs_pin, '0.9.0')
        self.assertEqual(inspections['yt-dlp'].node_min, (22, 0, 0))

    def test_tampered_engine_payload_or_wrong_key_rejected(self):
        fixture = self.fixture()
        envelope = json.loads(fixture['raw'])
        envelope['payload']['components'][0]['sha256'] = '0' * 64
        with self.assertRaises(ValueError):
            self.verified(fixture | {'raw': json.dumps(envelope).encode()})
        wrong = dict(fixture, raw=u.sign_manifest(fixture['body'], Ed25519PrivateKey.generate()))
        with self.assertRaises(ValueError): self.verified(wrong)

    def test_engine_replay_downgrade_expiry_and_untrusted_transport_rejected(self):
        fixture = self.fixture()
        self.assertEqual(self.verified(fixture, current='2099.1.1').version, '2099.1.1')  # equality is not a downgrade
        for current in ('2099.1.2', '3000.1.1'):
            with self.subTest(current=current), self.assertRaises(ValueError):
                self.verified(fixture, current=current)
        future = fixture['now'] + u.ENGINE_MANIFEST_TTL + 10
        with self.assertRaises(ValueError):
            u.verify_engine_manifest(fixture['raw'], '2026.12.12', public_key=fixture['public'], now=future)
        self.assertEqual(u.verify_engine_manifest(fixture['raw'], '2026.12.12', public_key=fixture['public'],
                                                  now=future, enforce_expiry=False).version, '2099.1.1')
        body = copy.deepcopy(fixture['body'])
        body['components'][0]['url'] = 'https://evil.example/'+body['components'][0]['filename']
        bad = dict(fixture, raw=u.sign_manifest(body, fixture['key']))
        with self.assertRaises(ValueError): self.verified(bad)

    def test_requires_python_evaluation_is_small_and_fail_closed(self):
        for spec in ('>=3.11', '>=3.11, <4', '>=3.13.0', '==3.13.*', '!=3.12.*'):
            with self.subTest(spec=spec): self.assertTrue(u.python_spec_allows(spec, '3.13.7'))
        self.assertTrue(u.python_spec_allows('', '3.13.7'))  # no declared restriction
        for spec in ('>=3.14', '<3.13', '==3.12.*', '!=3.13.*', '~=3.11', '>=3.11 or <4'):
            with self.subTest(spec=spec): self.assertFalse(u.python_spec_allows(spec, '3.13.7'))

    def test_zip_slip_symlink_windows_device_and_ads_paths_rejected(self):
        for bad in ('yt_dlp/../evil.py', 'yt_dlp/CON.py', 'yt_dlp/evil.py:stream'):
            with self.subTest(bad=bad):
                fixture = self.fixture(yt_extra={bad: b'evil'})
                verified = self.verified(fixture)
                with self.assertRaises(ValueError):
                    u.inspect_wheel(fixture['blobs']['yt-dlp'], verified.components['yt-dlp'])
        fixture = self.fixture()
        blob = io.BytesIO(fixture['blobs']['yt-dlp'])
        with zipfile.ZipFile(blob, 'a') as wheel:
            info = zipfile.ZipInfo('yt_dlp/link.py')
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            wheel.writestr(info, b'target')
        verified = self.verified(fixture)
        with self.assertRaises(ValueError): u.inspect_wheel(blob.getvalue(), verified.components['yt-dlp'])

    def test_wheel_data_directory_is_ignored_and_unexpected_roots_rejected(self):
        fixture = self.fixture(yt_extra={'yt_dlp-2099.1.1.data/data/share/man/man1/yt-dlp.1': b'manual'})
        verified = self.verified(fixture)
        inspection = u.inspect_wheel(fixture['blobs']['yt-dlp'], verified.components['yt-dlp'])
        self.assertFalse(any(name.startswith('yt_dlp-2099.1.1.data/') for name in inspection.files))
        for bad in ('other/evil.py', 'yt_dlp-2099.1.0.data/data/bin/tool'):
            with self.subTest(bad=bad):
                bad_fixture = self.fixture(yt_extra={bad: b'x'})
                bad_verified = self.verified(bad_fixture)
                with self.assertRaises(ValueError):
                    u.inspect_wheel(bad_fixture['blobs']['yt-dlp'], bad_verified.components['yt-dlp'])
        changed_license = self.fixture(yt_extra={'yt_dlp-2099.1.1.dist-info/METADATA':
            b'Metadata-Version: 2.1\nName: yt-dlp\nVersion: 2099.1.1\nLicense-Expression: MIT\nRequires-Python: >=3.11\nRequires-Dist: yt-dlp-ejs==0.9.0; extra == "pin"\n'})
        verified = self.verified(changed_license)
        with self.assertRaisesRegex(ValueError, 'license'):
            u.inspect_wheel(changed_license['blobs']['yt-dlp'], verified.components['yt-dlp'])

    def test_new_mandatory_dependency_and_helper_contract_mismatch_rejected(self):
        fixture = self.fixture(yt_requires=['cryptography==50.0.2', 'yt-dlp-ejs==0.9.0; extra == "pin"'])
        verified = self.verified(fixture)
        with self.assertRaises(ValueError): u.inspect_wheel(fixture['blobs']['yt-dlp'], verified.components['yt-dlp'])

        mismatched = self.fixture(ejs_version='0.9.1')
        verified = self.verified(mismatched)
        inspections = {name: u.inspect_wheel(mismatched['blobs'][name], component)
                       for name, component in verified.components.items()}
        with self.assertRaises(ValueError):
            u.validate_engine_pair(inspections['yt-dlp'], inspections['yt-dlp-ejs'], verified.components)

    def test_extracted_engine_inventory_is_reverified_and_tampering_rejected(self):
        fixture = self.fixture()
        verified, inspections = self.inspect_pair(fixture)
        with TemporaryDirectory() as tmp:
            root = Path(tmp); (root/'artifacts').mkdir(); (root/'payload').mkdir()
            (root/'manifest.json').write_bytes(fixture['raw'])
            for name, component in verified.components.items():
                blob = fixture['blobs'][name]
                (root/'artifacts'/component.filename).write_bytes(blob)
                u.extract_wheel(blob, component, inspections[name], root/'payload')
            self.assertEqual(u.verify_installed_engine(root, expected_version='2099.1.1',
                                                       public_key=fixture['public']).version, '2099.1.1')
            (root/'payload'/'yt_dlp'/'unexpected.py').write_text('evil')
            with self.assertRaises(ValueError):
                u.verify_installed_engine(root, expected_version='2099.1.1', public_key=fixture['public'])
            (root/'payload'/'yt_dlp'/'unexpected.py').unlink()
            target = root/'payload'/'yt_dlp'/'version.py'
            target.write_bytes(target.read_bytes()+b' ')
            with self.assertRaises(ValueError):
                u.verify_installed_engine(root, expected_version='2099.1.1', public_key=fixture['public'])

    def test_extract_refuses_changed_inventory_and_never_writes_outside_payload(self):
        fixture = self.fixture()
        verified, inspections = self.inspect_pair(fixture)
        files = dict(inspections['yt-dlp'].files); files.pop('yt_dlp/version.py')
        changed = dataclasses.replace(inspections['yt-dlp'], files=files)
        with TemporaryDirectory() as tmp:
            payload = Path(tmp)/'payload'; payload.mkdir()
            with self.assertRaises(ValueError):
                u.extract_wheel(fixture['blobs']['yt-dlp'], verified.components['yt-dlp'], changed, payload)
            self.assertFalse((Path(tmp)/'evil.py').exists())


if __name__ == '__main__': unittest.main()
