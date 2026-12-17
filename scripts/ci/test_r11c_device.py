#!/usr/bin/env python3
"""Filesystem and command-boundary fixtures; never run Android/manager commands."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import r11a_readiness as q
import r11b_recovery as r
import r11c_device as c


class DeviceTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(dir='/tmp');self.addCleanup(t.cleanup);self.root=Path(t.name)
        self.configroot=self.root/'config';self.configroot.mkdir();self.cfg=self.configroot/'XtremeBS.json';self.lists=self.configroot/'lists';self.lists.mkdir();self.ess=self.lists/'essentials.allowlist';self.ess.write_text('android\n');self.cfg.write_text(json.dumps({'header':{},'events':{}}))
        self.modroot=self.root/'adb';self.modroot.mkdir();self.bin=self.root/'ksud';self.bin.write_bytes(b'fixture');self.bin.chmod(0o700)
        self.manager='me.weishu.kernelsu';self.manager_apk=self.root/'manager.apk';self.manager_apk.write_bytes(b'manager');self.app=self.root/'companion.apk';self.app.write_bytes(b'app');self.apps={self.manager:[self.manager_apk]}
        self.props=dict(zip(c.PROPERTIES,('36','arm64-v8a','0','')));self.calls=[];self.vault=self.root/'vault'
    def run_read(self,argv):
        self.calls.append(argv)
        if argv[0]==c.GETPROP:return self.props[argv[1]]
        self.assertEqual(argv[0],c.PM);self.assertEqual(argv[-3:-1],['--user','0'])
        pkg=argv[-1]
        if argv[1:3]==['list','packages']:return 'package:'+pkg if pkg in self.apps else ''
        self.assertEqual(argv[1],'path');return '\n'.join('package:'+str(p) for p in self.apps[pkg])
    def verify(self,raw,pkg):
        self.assertIn(pkg,(self.manager,q.PKG));return {'sha256':q.digest(raw),'signer':'3'*64 if pkg==self.manager else '2'*64,'version':'1.0','version_code':10}
    def inventory(self,**kw):
        return c.inventory('a'*40,'b'*40,'kernelsu',self.manager,False,self.cfg,self.lists,self.ess,[self.configroot],self.verify,run=self.run_read,module_root=self.modroot,manager_bins={'kernelsu':self.bin},**kw)
    def module(self):
        p=self.modroot/'modules'/'XtremeBS';rt=p/'runtime'/'arm64-v8a';rt.mkdir(parents=True);(p/'module.prop').write_text('id=XtremeBS\nversion=v2.1.6\nversionCode=216\n');entries={}
        for name in c.RUNTIME_NAMES:
            raw=name.encode();(rt/name).write_bytes(raw);entries[name]={'path':'runtime/arm64-v8a/'+name,'kind':'go-native','goos':'android','goarch':'arm64','sha256':q.digest(raw)}
        (rt/'runtime-manifest.json').write_text(json.dumps({'schema_version':2,'module':{'id':'XtremeBS'},'runtime':entries}));return p
    def candidate(self):
        return {'source_sha':'a'*40,'source_tree':'b'*40,'module_sha256':q.digest(b'module'),'module_id':'XtremeBS','module_version':'v2.1.6','module_version_code':216,'module_prop_sha256':'d'*64,'runtime_manifest_sha256':'e'*64,'runtime_sha256':dict.fromkeys(c.RUNTIME_NAMES,'f'*64),'debug_apk_sha256':q.digest(b'app'),'debug_signer_sha256':'2'*64,'local_native_and_apk_tools_verified':True,'scope':'LIVE_PROVIDER_BYTES_ONLY'}
    def stage(self):
        i=self.inventory();h=r.stage(self.vault,self.cfg,self.lists,self.ess,[self.configroot],inventory=i);return i,h
    def rehearsal(self,i,h,**kwargs):
        return c.rehearsal(i,self.candidate(),self.vault,h,b'module',b'app',independent_recovery=True,**kwargs)
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_inventory_and_real_backup_rehearsal(self):
        i,h=self.stage();self.assertEqual(set(i),q.INVENTORY_KEYS);self.assertFalse(i['module_present']);self.assertFalse(i['companion_present'])
        initial=self.rehearsal(i,h);self.assertFalse(initial['payloads_staged']);self.assertFalse((self.vault/'candidate-module').exists())
        with self.assertRaisesRegex(q.Refused,'REHEARSAL_APPROVAL_DRIFT'):self.rehearsal(i,h,approval='0'*64)
        for _ in range(2):
            result=self.rehearsal(i,h,approval=initial['approval_sha256']);self.assertTrue(result['payloads_staged']);self.assertFalse(result['installation_performed'])
        self.assertEqual((self.vault/'candidate-module').read_bytes(),b'module');self.assertEqual((self.vault/'candidate-apk').read_bytes(),b'app');self.assertEqual((self.vault/'candidate-apk').stat().st_mode&0o777,0o600)
        self.assertFalse(any('install' in x for x in self.calls));self.assertFalse((self.modroot/'modules').exists())
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_fresh_absent_config_observed_and_staged(self):
        self.cfg.unlink();self.ess.unlink();self.lists.rmdir();i,h=self.stage();self.assertFalse(self.cfg.exists());self.assertFalse(self.lists.exists())
        with r.vault(self.vault) as fd:self.assertEqual({x['state']['kind'] for x in r.load_backup(fd,h)['records']},{'absent'})
        self.assertFalse(self.rehearsal(i,h)['installation_performed'])
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_drift_refuses_before_staging(self):
        i,h=self.stage();p=self.rehearsal(i,h);self.ess.write_text('changed')
        with self.assertRaisesRegex(q.Refused,'PREINSTALL_CONFIG_SNAPSHOT_DRIFT'):self.rehearsal(i,h,approval=p['approval_sha256'])
        self.assertFalse((self.vault/'candidate-apk').exists())
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_payload_tamper_refused(self):
        i,h=self.stage();p=self.rehearsal(i,h);self.rehearsal(i,h,approval=p['approval_sha256']);(self.vault/'candidate-module').write_bytes(b'tampered')
        with self.assertRaisesRegex(q.Refused,'STAGED_CANDIDATE_DRIFT'):self.rehearsal(i,h,approval=p['approval_sha256'])
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_real_installed_module_and_companion_inventory(self):
        p=self.module();self.apps[q.PKG]=[self.app];i=self.inventory();self.assertTrue(i['module_present']);self.assertTrue(i['companion_present']);self.assertEqual(i['module_version_code'],216);self.assertEqual(i['installed_companion_sha256'],q.digest(b'app'))
        (p/'runtime/arm64-v8a/xbs').write_bytes(b'changed')
        with self.assertRaisesRegex(q.Refused,'INSTALLED_RUNTIME_IDENTITY_DRIFT'):self.inventory()
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_pending_transition_refused(self):
        p=self.module();(p/'remove').touch()
        with self.assertRaisesRegex(q.Refused,'PENDING_XBS_MODULE_TRANSITION'):self.inventory()
        (p/'remove').unlink();(self.modroot/'modules_update').mkdir();p.rename(self.modroot/'modules_update'/'XtremeBS')
        with self.assertRaisesRegex(q.Refused,'PENDING_XBS_MODULE_UPDATE'):self.inventory()
    def test_emulator_refused(self):
        self.props['ro.boot.qemu']='1'
        with self.assertRaisesRegex(q.Refused,'PHYSICAL_API36_ARM64_REQUIRED'):self.inventory()
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_manager_permissions_and_boot_drift(self):
        self.bin.chmod(0o777)
        with self.assertRaisesRegex(q.Refused,'ROOT_MANAGER_BINARY_UNSAFE'):self.inventory()
        self.bin.chmod(0o700);boots=iter(['1'*64,'2'*64])
        with self.assertRaisesRegex(q.Refused,'DEVICE_CHANGED_DURING_INVENTORY'):self.inventory(boot=lambda:next(boots))
    def test_package_paths_no_prefix_confusion_or_duplicate(self):
        self.assertEqual(c.package_paths(q.PKG,lambda a:'package:'+q.PKG+'.other'),[])
        with self.assertRaisesRegex(q.Refused,'PM_PACKAGE_DUPLICATE'):c.package_paths(q.PKG,lambda a:('package:'+q.PKG+'\n')*2)
    def test_companion_splits_refused(self):
        self.apps[q.PKG]=[self.app,self.manager_apk]
        with self.assertRaisesRegex(q.Refused,'COMPANION_SPLIT_INSTALL_UNSUPPORTED'):c.installed_package(q.PKG,self.verify,run=self.run_read,monolithic=True)
    def test_manager_split_signer_drift(self):
        base=self.root/'base.apk';base.write_bytes(b'base');split=self.root/'split.apk';split.write_bytes(b'split');self.apps[self.manager]=[base,split]
        with self.assertRaisesRegex(q.Refused,'SPLIT_APK_IDENTITY_DRIFT'):c.installed_package(self.manager,lambda raw,pkg:{**self.verify(raw,pkg),'signer':q.digest(raw)},run=self.run_read)
    def test_apk_verifier_observes_actual_private_copy(self):
        def run(argv):
            self.assertEqual(Path(argv[-1]).read_bytes(),b'actual')
            if argv[0]=='signer':return 'Signer #1 certificate SHA-256 digest: '+'A'*64
            return "package: name='"+q.PKG+"' versionCode='216' versionName='v2.1.6'"
        result=c.apk_identity(b'actual',q.PKG,'signer','aapt',run=run);self.assertEqual(result['signer'],'a'*64);self.assertEqual(result['version_code'],216)
        with self.assertRaisesRegex(q.Refused,'APK_IDENTITY_INVALID'):c.apk_identity(b'actual',self.manager,'signer','aapt',run=run)
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_historical_evidence_and_missing_recovery_refused(self):
        i,h=self.stage();candidate=self.candidate()
        for fresh,recovery in ((False,True),(True,False)):
            with self.assertRaisesRegex(q.Refused,'FRESH_PROVIDER_AND_RECOVERY_REQUIRED'):c.rehearsal(i,{**candidate,'scope':'LIVE_PROVIDER_BYTES_ONLY' if fresh else 'HISTORICAL_BYTES_ONLY'},self.vault,h,b'module',b'app',independent_recovery=recovery)
    @unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
    def test_upgrade_signer_refused_before_vault_writes(self):
        i=self.inventory();i.update(companion_present=True,installed_companion_sha256=q.digest(b'old'),installed_companion_signer_sha256='8'*64)
        with self.assertRaisesRegex(q.Refused,'COMPANION_UPGRADE_SIGNER_MISMATCH'):self.rehearsal(i,'0'*64)


if __name__=='__main__':unittest.main()
