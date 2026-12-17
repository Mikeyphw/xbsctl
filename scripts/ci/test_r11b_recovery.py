#!/usr/bin/env python3
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import r11b_recovery as r
import r11a_readiness as q


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='xbs-recovery-',dir='/tmp');self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.configroot=self.root/'config';self.configroot.mkdir()
        self.lists=self.configroot/'lists';self.lists.mkdir();self.empty=self.lists/'empty';self.empty.mkdir()
        self.extra=self.root/'custom';self.extra.mkdir();self.rule=self.extra/'rule.txt';self.rule.write_text('rule')
        self.ess=self.lists/'essentials.allowlist';self.ess.write_text('android\n');self.cfg=self.configroot/'XtremeBS.json'
        self.cfg.write_text(json.dumps({'header':{'essentials_allowlist':str(self.ess)},'events':{'template':{},'custom':{'allowlist':str(self.rule)}}}))
        self.vp=self.root/'vault';self.modroot=self.root/'adb';self.modroot.mkdir()
        self.module=self.modroot/'modules'/'XtremeBS';self.module.mkdir(parents=True)
        (self.module/'module.prop').write_text('id=XtremeBS\nversion=v2.1.6\nversionCode=216\n')
        self.info={'boot_nonce_sha256':r.boot_digest(),'module_present':False,'companion_present':False}
    def stage(self):
        return r.stage(self.vp,self.cfg,self.lists,self.ess,[self.configroot,self.extra],inventory=self.info)
    def disabled(self,h):
        r.emergency_disable(self.vp,h,root=self.modroot)
        ctx=patch.object(r,'boot_digest',return_value='b'*64);ctx.start();self.addCleanup(ctx.stop)
    def test_backup_restore_custom_and_empty_dir(self):
        os.chmod(self.rule,0o640);h=self.stage();self.disabled(h)
        self.rule.write_text('changed');os.chmod(self.rule,0o600);self.empty.rmdir();self.ess.unlink()
        a,_=r.plan(self.vp,h,root=self.modroot);r.restore(self.vp,h,a,root=self.modroot)
        self.assertEqual(self.rule.read_text(),'rule');self.assertEqual(self.rule.stat().st_mode&0o777,0o640)
        self.assertTrue(self.empty.is_dir());self.assertEqual(self.ess.read_text(),'android\n')
        self.assertTrue(r.restore(self.vp,h,a,root=self.modroot)['restored'])
    def test_fresh_configuration_rollback_removes_only_recorded_paths(self):
        self.cfg.unlink();self.ess.unlink();self.empty.rmdir();self.lists.rmdir()
        h=self.stage();self.disabled(h)
        self.cfg.write_text('new config');self.lists.mkdir();self.ess.write_text('new essentials')
        a,_=r.plan(self.vp,h,root=self.modroot);r.restore(self.vp,h,a,root=self.modroot)
        self.assertFalse(self.cfg.exists());self.assertFalse(self.lists.exists())
        self.assertTrue(r.restore(self.vp,h,a,root=self.modroot)['restored'])

    def test_fresh_rollback_unknown_child_refuses_before_writes(self):
        self.cfg.unlink();self.ess.unlink();self.empty.rmdir();self.lists.rmdir()
        h=self.stage();self.disabled(h)
        self.cfg.write_text('new config');self.lists.mkdir();self.ess.write_text('new essentials')
        a,_=r.plan(self.vp,h,root=self.modroot)
        unknown=self.lists/'unrelated';unknown.write_text('keep')
        with self.assertRaisesRegex(q.Refused,'UNRECORDED_CHILD_IN_NEW_DIRECTORY'):r.restore(self.vp,h,a,root=self.modroot)
        self.assertEqual(self.cfg.read_text(),'new config');self.assertEqual(unknown.read_text(),'keep');self.assertEqual(self.ess.read_text(),'new essentials')
        unknown.unlink();r.restore(self.vp,h,a,root=self.modroot);self.assertFalse(self.lists.exists())

    def test_r11g_existing_list_tree_unknown_child_refuses_before_write(self):
        h=self.stage();self.disabled(h);self.rule.write_text('changed')
        a,_=r.plan(self.vp,h,root=self.modroot)
        extra=self.lists/'personal';extra.write_text('preserve')
        with self.assertRaisesRegex(q.Refused,'UNRECORDED_MANAGED_LIST_MEMBER'):r.restore(self.vp,h,a,root=self.modroot)
        self.assertEqual(self.rule.read_text(),'changed');self.assertEqual(extra.read_text(),'preserve')

    def test_wrong_backup(self):
        h=self.stage()
        with r.vault(self.vp) as fd, self.assertRaisesRegex(r.Refused,'BACKUP_DIGEST_DRIFT'):r.load_backup(fd,'0'*64)
    def test_wrong_module_identity(self):
        h=self.stage();(self.module/'module.prop').write_text('id=other\nversion=v1\nversionCode=1\n')
        with self.assertRaises(q.Refused):r.emergency_disable(self.vp,h,root=self.modroot)
        self.assertFalse((self.module/'disable').exists())
    def test_staged_wrong_identity_prevents_active_disable(self):
        h=self.stage();s=self.modroot/'modules_update'/'XtremeBS';s.mkdir(parents=True);(s/'module.prop').write_text('id=other\n')
        with self.assertRaises(q.Refused):r.emergency_disable(self.vp,h,root=self.modroot)
        self.assertFalse((self.module/'disable').exists())
    def test_same_boot_refused(self):
        h=self.stage();r.emergency_disable(self.vp,h,root=self.modroot)
        with self.assertRaisesRegex(q.Refused,'REBOOT_AFTER_DISABLE_REQUIRED'):r.plan(self.vp,h,root=self.modroot)
    def test_wrong_postboot_identity(self):
        h=self.stage();self.disabled(h);(self.module/'disable').unlink()
        with self.assertRaisesRegex(q.Refused,'MODULE_NOT_DISABLED'):r.plan(self.vp,h,root=self.modroot)
    def test_stale_plan_refused_before_mutation(self):
        h=self.stage();self.disabled(h);self.rule.write_text('first');self.ess.write_text('changed');a,_=r.plan(self.vp,h,root=self.modroot);self.rule.write_text('new drift')
        with self.assertRaisesRegex(q.Refused,'RESTORE_PREIMAGE_DRIFT'):r.restore(self.vp,h,a,root=self.modroot)
        self.assertEqual(self.ess.read_text(),'changed')
    def test_completed_plan_not_replayed(self):
        h=self.stage();self.disabled(h);self.rule.write_text('changed');a,_=r.plan(self.vp,h,root=self.modroot);r.restore(self.vp,h,a,root=self.modroot);self.rule.write_text('changed')
        with self.assertRaisesRegex(q.Refused,'COMPLETED_RESTORE_DRIFT'):r.restore(self.vp,h,a,root=self.modroot)
    def test_interrupted_file_resume(self):
        h=self.stage();self.disabled(h);self.rule.write_text('bad');self.ess.write_text('bad');a,_=r.plan(self.vp,h,root=self.modroot)
        original=r.atomic_at
        def fail_after(fd,name,data,**kw):
            original(fd,name,data,**kw)
            if name==self.ess.name:raise RuntimeError('interrupt')
        with patch.object(r,'atomic_at',side_effect=fail_after),self.assertRaises(RuntimeError):r.restore(self.vp,h,a,root=self.modroot)
        r.restore(self.vp,h,a,root=self.modroot);self.assertEqual(self.rule.read_text(),'rule');self.assertEqual(self.ess.read_text(),'android\n')
    def test_corrupted_backup(self):
        h=self.stage();blob=self.vp/('blob-'+q.digest(b'rule'));blob.write_bytes(b'wrong')
        with r.vault(self.vp) as fd,self.assertRaisesRegex(q.Refused,'BACKUP_BLOB_DRIFT'):r.load_backup(fd,h)
    def test_outside_roots(self):
        with self.assertRaisesRegex(q.Refused,'CONFIG_PATH_OUTSIDE_APPROVED_ROOT'):r.stage(self.vp,self.cfg,self.lists,self.ess,[self.configroot],inventory=self.info)
    def test_symlink_refused(self):
        self.rule.unlink();self.rule.symlink_to(self.ess)
        with self.assertRaises(OSError):self.stage()
    def test_vault_permissions(self):
        h=self.stage();os.chmod(self.vp,0o755)
        with self.assertRaisesRegex(q.Refused,'PRIVATE_VAULT_REQUIRED'):
            with r.vault(self.vp):pass
    def test_xattrs_python_and_libc(self):
        with self.rule.open('rb') as f:
            try:os.setxattr(f.fileno(),'user.xbs',b'original')
            except (AttributeError,OSError):self.skipTest('host xattr unavailable')
            lib=r.Xattrs(force_libc=True);self.assertEqual(lib.read(f.fileno()),r.X.read(f.fileno()))
        h=self.stage();self.disabled(h);os.setxattr(self.rule,'user.xbs',b'changed');self.rule.write_text('bad')
        a,_=r.plan(self.vp,h,root=self.modroot);r.restore(self.vp,h,a,root=self.modroot);self.assertEqual(os.getxattr(self.rule,'user.xbs'),b'original')
    @unittest.skipUnless(os.geteuid()==0 and shutil.which('flock'),'root fixture and flock required')
    def test_shell_disable_and_python_interop(self):
        h=self.stage();script=Path(r.__file__).with_name('r11b_emergency_disable.sh');env={**os.environ,'XBS_RECOVERY_FIXTURE_ROOT':str(self.modroot)}
        subprocess.run(['sh',str(script),str(self.vp),h,'--confirm-disable-xbs'],env=env,check=True,capture_output=True)
        self.assertTrue((self.module/'disable').is_file())
        with self.assertRaisesRegex(q.Refused,'REBOOT_AFTER_DISABLE_REQUIRED'):r.plan(self.vp,h,root=self.modroot)
        with patch.object(r,'boot_digest',return_value='b'*64):
            a,_=r.plan(self.vp,h,root=self.modroot);self.assertTrue(r.restore(self.vp,h,a,root=self.modroot)['restored'])
    def test_previous_assets_required(self):
        self.info['module_present']=True
        with self.assertRaisesRegex(q.Refused,'PREVIOUS_ASSET_REQUIRED_IF_PRESENT'):self.stage()

    def test_relative_rules_require_daemon_cwd(self):
        cfg=json.loads(self.cfg.read_text());cfg['events']['custom']['allowlist']='rule.txt';self.cfg.write_text(json.dumps(cfg))
        with self.assertRaisesRegex(q.Refused,'RELATIVE_RULE_REQUIRES_ACTUAL_DAEMON_CWD'):self.stage()
        h=r.stage(self.vp,self.cfg,self.lists,self.ess,[self.configroot,self.extra],inventory=self.info,daemon_cwd=self.extra)
        with r.vault(self.vp) as fd:self.assertIn(str(self.rule),[x['path'] for x in r.load_backup(fd,h)['records']])

    def test_libc_metadata_write(self):
        if not hasattr(os,'setxattr'):self.skipTest('host xattr support required')
        original=r.X;lib=r.Xattrs(force_libc=True)
        with self.rule.open('rb') as f:
            try:os.setxattr(f.fileno(),'user.xbs',b'value')
            except OSError:self.skipTest('host xattr support required')
            attrs=lib.read(f.fileno());lib.restore(f.fileno(),{'user.xbs': 'bmV3'})
            self.assertEqual(os.getxattr(f.fileno(),'user.xbs'),b'new');lib.restore(f.fileno(),attrs)
        h=self.stage();self.disabled(h);self.rule.write_text('bad');os.setxattr(self.rule,'user.xbs',b'bad')
        a,_=r.plan(self.vp,h,root=self.modroot)
        with patch.object(r,'X',lib):r.restore(self.vp,h,a,root=self.modroot)
        self.assertEqual(os.getxattr(self.rule,'user.xbs'),b'value')

    def test_interrupted_missing_directory_resume(self):
        h=self.stage();self.disabled(h);self.empty.rmdir();a,_=r.plan(self.vp,h,root=self.modroot)
        original=r.os.rename
        def stop_before(*args,**kwargs):raise RuntimeError('before directory rename')
        with patch.object(r.os,'rename',side_effect=stop_before),self.assertRaises(RuntimeError):r.restore(self.vp,h,a,root=self.modroot)
        self.assertFalse(self.empty.exists());r.restore(self.vp,h,a,root=self.modroot);self.assertTrue(self.empty.is_dir())
        self.assertFalse(any(self.lists.glob('.xbs-recovery-*')))

    def test_interrupted_existing_directory_metadata_resume(self):
        if not hasattr(os,'setxattr'):self.skipTest('host xattr support required')
        try:os.setxattr(self.empty,'user.xbs',b'original')
        except OSError:self.skipTest('host xattr support required')
        h=self.stage();self.disabled(h);os.chmod(self.empty,0o700);os.setxattr(self.empty,'user.xbs',b'changed');a,_=r.plan(self.vp,h,root=self.modroot)
        original=r.apply_metadata
        def stop_before_attrs(fd,target):
            os.fchmod(fd,target['mode']);raise RuntimeError('after mode change')
        with patch.object(r,'apply_metadata',side_effect=stop_before_attrs),self.assertRaises(RuntimeError):r.restore(self.vp,h,a,root=self.modroot)
        r.restore(self.vp,h,a,root=self.modroot);self.assertEqual(os.getxattr(self.empty,'user.xbs'),b'original')

    @unittest.skipUnless(hasattr(os,'fork'),'host process fixture')
    def test_process_exit_before_file_rename(self):
        h=self.stage();self.disabled(h);self.ess.write_text('bad');a,plan=r.plan(self.vp,h,root=self.modroot)
        real=r.os.replace
        def exit_before(src,dst,*args,**kwargs):
            if dst==self.ess.name:os._exit(71)
            return real(src,dst,*args,**kwargs)
        pid=os.fork()
        if pid==0:
            with patch.object(r.os,'replace',side_effect=exit_before):r.restore(self.vp,h,a,root=self.modroot)
            os._exit(99)
        _,status=os.waitpid(pid,0);self.assertEqual(os.waitstatus_to_exitcode(status),71)
        self.assertEqual(self.ess.read_text(),'bad');self.assertTrue(any(self.lists.glob('.xbs-recovery-*')))
        r.restore(self.vp,h,a,root=self.modroot);self.assertEqual(self.ess.read_text(),'android\n');self.assertFalse(any(self.lists.glob('.xbs-recovery-*')))

    @unittest.skipUnless(hasattr(os,'fork'),'host process fixture')
    def test_process_exit_after_file_rename(self):
        h=self.stage();self.disabled(h);self.ess.write_text('bad');self.rule.write_text('bad');a,_=r.plan(self.vp,h,root=self.modroot)
        real=r.os.replace
        def exit_after(src,dst,*args,**kwargs):
            real(src,dst,*args,**kwargs)
            if dst==self.ess.name:os._exit(72)
        pid=os.fork()
        if pid==0:
            with patch.object(r.os,'replace',side_effect=exit_after):r.restore(self.vp,h,a,root=self.modroot)
            os._exit(99)
        _,status=os.waitpid(pid,0);self.assertEqual(os.waitstatus_to_exitcode(status),72)
        r.restore(self.vp,h,a,root=self.modroot);self.assertEqual(self.rule.read_text(),'rule')

    def personal_candidate(self):
        c={'source_sha':'a'*40,'source_tree':'b'*40,'module_sha256':'c'*64,'module_id':'XtremeBS','module_version':'v2.1.6','module_version_code':216,
           'module_prop_sha256':'d'*64,'runtime_manifest_sha256':'e'*64,'runtime_sha256':{n:'f'*64 for n in ('xbs','XBSctl','XtremeBSd')},
           'debug_apk_sha256':'1'*64,'debug_signer_sha256':'2'*64,'local_native_and_apk_tools_verified':True,'scope':'LIVE_PROVIDER_BYTES_ONLY'}
        i={'schema':'xbs-r11a-inventory/v1','source_sha':c['source_sha'],'source_tree':c['source_tree'],'api':36,'abi':'arm64-v8a','is_emulator':False,'device_is_disposable':False,
           'read_only_consent':True,'manager':'kernelsu','manager_package':'me.weishu.kernelsu','manager_version':'1','manager_signer_sha256':'3'*64,
           'boot_nonce_sha256':r.boot_digest(),'state_snapshot_sha256':'4'*64,'module_present':False,'companion_present':False,
           **{k:None for k in ('module_id','module_version','module_version_code','module_prop_sha256','runtime_manifest_sha256','runtime_sha256','installed_companion_sha256','installed_companion_signer_sha256')}}
        return i,c

    def test_personal_case_requires_recovery_and_bound_approval(self):
        i,c=self.personal_candidate();self.info=i;h=self.stage()
        with self.assertRaisesRegex(q.Refused,'INDEPENDENT_RECOVERY_CONFIRMATION_REQUIRED'):r.eligibility(i,c,'RD-002',self.vp,h,None)
        with self.assertRaisesRegex(q.Refused,'CASE_SPECIFIC_APPROVAL_REQUIRED') as exc:r.eligibility(i,c,'RD-002',self.vp,h,None,independent_recovery=True)
        approval=str(exc.exception).split()[-1]
        result=r.eligibility(i,c,'RD-002',self.vp,h,approval,independent_recovery=True)
        self.assertFalse(result['effect_authorized']);self.assertFalse(result['physical_qualified']);self.assertEqual(result['case_approval_sha256'],approval)
        with self.assertRaisesRegex(q.Refused,'PREINSTALL_INVENTORY_DRIFT'):r.eligibility({**i,'state_snapshot_sha256':'5'*64},c,'RD-002',self.vp,h,approval,independent_recovery=True)
        with self.assertRaisesRegex(q.Refused,'CASE_NOT_SUPPORTED'):r.eligibility(i,c,'RD-012',self.vp,h,approval,independent_recovery=True)
        with self.assertRaisesRegex(q.Refused,'BOUNDED_EFFECT_FAMILY_REQUIRED'):r.eligibility(i,c,'RD-011',self.vp,h,approval,independent_recovery=True)

    def test_personal_postinstall_reboot_uses_new_inventory(self):
        i,c=self.personal_candidate();self.info=i;h=self.stage()
        with patch.object(r,'boot_digest',return_value='9'*64):
            current={**i,'boot_nonce_sha256':'9'*64,'module_present':True,'companion_present':True,
                     **{k:c[k] for k in ('module_id','module_version','module_version_code','module_prop_sha256','runtime_manifest_sha256','runtime_sha256')},
                     'installed_companion_sha256':c['debug_apk_sha256'],'installed_companion_signer_sha256':c['debug_signer_sha256']}
            with self.assertRaisesRegex(q.Refused,'CASE_SPECIFIC_APPROVAL_REQUIRED') as exc:r.eligibility(current,c,'RD-003',self.vp,h,None,independent_recovery=True)
            result=r.eligibility(current,c,'RD-003',self.vp,h,str(exc.exception).split()[-1],independent_recovery=True)
            self.assertEqual(result['case'],'RD-003');self.assertFalse(result['effect_executed'])

    def test_interrupted_restore_reboot_renewed_approval(self):
        h=self.stage();self.disabled(h);self.ess.write_text('bad');self.rule.write_text('bad');a,_=r.plan(self.vp,h,root=self.modroot)
        real=r.atomic_at
        def fail_after(fd,name,data,**kw):
            real(fd,name,data,**kw)
            if name==self.ess.name:raise RuntimeError('interrupt')
        with patch.object(r,'atomic_at',side_effect=fail_after),self.assertRaises(RuntimeError):r.restore(self.vp,h,a,root=self.modroot)
        with patch.object(r,'boot_digest',return_value='8'*64):
            with self.assertRaisesRegex(q.Refused,'RENEWED_BOOT_APPROVAL_REQUIRED'):r.restore(self.vp,h,a,root=self.modroot)
            new,_=r.plan(self.vp,h,root=self.modroot);self.assertNotEqual(a,new)
            r.restore(self.vp,h,new,root=self.modroot);self.assertEqual(self.rule.read_text(),'rule')

if __name__=='__main__':unittest.main(verbosity=2)
