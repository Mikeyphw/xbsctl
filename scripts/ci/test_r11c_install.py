#!/usr/bin/env python3
"""R11C transaction integration: real vault/slot I/O, fake Android commands."""
import io
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch
import zipfile

import r11a_readiness as q
import r11b_recovery as r
import r11c_device as c
import r11c_install as i
import r11c_companion as companion
import sqlite3
import contextlib
import test_r11c_device as fixtures


def archive(version):
    files={'module.prop':f'id=XtremeBS\nversion=v2.1.{version}\nversionCode=21{version}\n'.encode(),'service.sh':b'fixture','customize.sh':b'installer-only','README.md':b'cleanup'}
    entries={}
    for n in c.RUNTIME_NAMES:
        p='runtime/arm64-v8a/'+n;files[p]=(n+str(version)).encode()
        entries[n]={'path':p,'kind':'go-native','goos':'android','goarch':'arm64','sha256':q.digest(files[p])}
    files['runtime/arm64-v8a/runtime-manifest.json']=r.canonical({'schema_version':2,'module':{'id':'XtremeBS'},'runtime':entries})
    b=io.BytesIO()
    with zipfile.ZipFile(b,'w') as z:
        for p,data in files.items():z.writestr(p,data)
    return b.getvalue()


@unittest.skipUnless(os.geteuid()==0,'root-owned manager fixture')
class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.DeviceTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.f.verify=lambda raw,pkg:{'sha256':q.digest(raw),'signer':'3'*64 if pkg==self.f.manager else '2'*64,'version':'1.0','version_code':10 if raw==b'old-app' else 11}
        self.boot='a'*64;self.p=patch.object(r,'boot_digest',lambda:self.boot);self.p.start();self.addCleanup(self.p.stop)
        self.module=archive(6);self.previous=archive(5);self.apk=b'app';self.oldapk=b'old-app';self.calls=[];self.failure=None
        self.source='a'*40;self.tree='b'*40
        self.users=['0'];self.extra_installed=set();self.locked=set();self.disabled_users=set();self.rollback_state=None;self.rollback_supported=True;self.stops=[]
        self.data_roots=(self.f.root/'ce',self.f.root/'de');self.private_backup=None;self.enabled_codes={};self.stopped=set();self.debuggable=True;self.volume='null'
    def put_module(self,raw,slot):
        p=self.f.modroot/slot/'XtremeBS';p.mkdir(parents=True,exist_ok=True)
        for name,data in q.zip_members(raw).items():
            f=p/name;f.parent.mkdir(parents=True,exist_ok=True);f.write_bytes(data)
        return p
    def setup_transaction(self,old=False,manager='kernelsu',disabled=False):
        if old:
            p=self.put_module(self.previous,'modules');(p/'customize.sh').unlink();(p/'README.md').unlink()
            if disabled:(p/'disable').touch()
            self.f.app.write_bytes(self.oldapk);self.f.apps[q.PKG]=[self.f.app]
        self.info=c.inventory(self.source,self.tree,manager,self.f.manager,False,self.f.cfg,self.f.lists,self.f.ess,[self.f.configroot],self.f.verify,run=self.f.run_read,module_root=self.f.modroot,manager_bins={manager:self.f.bin},boot=lambda:self.boot)
        oldmod=self.f.root/'old.zip';oldmod.write_bytes(self.previous)
        oldapk=self.f.root/'old.apk';oldapk.write_bytes(self.oldapk)
        self.backup=r.stage(self.f.vault,self.f.cfg,self.f.lists,self.f.ess,[self.f.configroot],inventory=self.info,previous_module=oldmod if old else None,previous_apk=oldapk if old else None,previous_module_sha=q.digest(self.previous),verify_module=lambda *_:None,verify_apk=lambda _:'2'*64)
        cand=self.f.candidate();files=q.zip_members(self.module)
        cand.update(module_sha256=q.digest(self.module),module_prop_sha256=q.digest(files['module.prop']),runtime_manifest_sha256=q.digest(files['runtime/arm64-v8a/runtime-manifest.json']),runtime_sha256={n:q.digest(files['runtime/arm64-v8a/'+n]) for n in c.RUNTIME_NAMES})
        self.h=c.rehearsal(self.info,cand,self.f.vault,self.backup,self.module,self.apk,independent_recovery=True)['approval_sha256']
        c.rehearsal(self.info,cand,self.f.vault,self.backup,self.module,self.apk,independent_recovery=True,approval=self.h)
        self.runtime=self.f.root/'runtime';self.runtime.mkdir(mode=0o700)
        self.d=i.Device(self.info,self.f.verify,root=self.f.modroot,manager_bins={manager:self.f.bin},read=self.read,mutate=self.mutate,boot=lambda:self.boot,data_roots=self.data_roots,runtime=self.runtime)
    def read(self,args):
        if args==[c.GETPROP,'sys.boot_completed']:return '1'
        if args==[c.GETPROP,'ro.debuggable']:return '0'
        if args==[c.PM,'list','users']:return 'Users:\n'+'\n'.join('  UserInfo{'+u+':profile:13} running' for u in self.users)
        if args[0]==companion.AM:return 'RUNNING_LOCKED' if args[-1] in self.locked else 'RUNNING_UNLOCKED'
        if args==[companion.DUMPSYS,'package',q.PKG]:
            users=(["0"] if q.PKG in self.f.apps else [])+sorted(self.extra_installed)
            return '  codePath=/data/app/fixture\n  volumeUuid='+self.volume+'\n  pkgFlags=[ '+('DEBUGGABLE ' if self.debuggable else '')+'HAS_CODE ]\n'+'\n'.join('  User '+u+': installed=true stopped='+str(u in self.stopped).lower()+' enabled='+str(self.enabled_codes.get(u,3 if u in self.disabled_users else 0)) for u in users)
        if args==[companion.DUMPSYS,'rollback']:
            if not self.rollback_state:return ''
            return '123:\n  -state: '+self.rollback_state+'\n  -rollbackImpactLevel: 2\n  -isStaged: false\n  -packages:\n    '+q.PKG+' 11 -> 10 [0]'
        if args[0]==c.PM and args[-1]==q.PKG and '--user' in args:
            u=args[args.index('--user')+1]; present=q.PKG in self.f.apps if u=='0' else u in self.extra_installed
            if args[1:3]==['list','packages']:
                if '-U' in args:return 'package:'+q.PKG+' uid:'+str(int(u)*100000+10123) if present else ''
                if '-e' in args:return 'package:'+q.PKG if present and u not in self.disabled_users else ''
                if '-d' in args:return 'package:'+q.PKG if present and u in self.disabled_users else ''
                return 'package:'+q.PKG if present or ('-u' in args and q.PKG in self.f.apps) else ''
            if args[1]=='path':return 'package:'+str(self.f.app) if present else ''
        return self.f.run_read(args)
    def db(self,user='0',version=1):
        p=self.data_roots[0]/user/q.PKG/'databases'/'xbs_history.db';p.parent.mkdir(parents=True,exist_ok=True)
        with contextlib.closing(sqlite3.connect(p)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, value TEXT)')
            db.execute('INSERT INTO history(value) VALUES (?)',(f'v{version}',));db.execute('PRAGMA user_version='+str(version));db.commit()
        return p
    @staticmethod
    def copy_private_tree(source,dest):
        shutil.copytree(source,dest)
        for p in [source,*source.rglob('*')]:
            st=p.stat();os.chown(dest/p.relative_to(source),st.st_uid,st.st_gid)

    def mutate(self,args,*,data=None):
        if args[0]==companion.AM:self.stops.append(args);self.stopped.add(args[3]);return 'returned-zero'
        self.calls.append((args,data))
        if self.failure=='before':return 'returned-nonzero'
        if args[0]==str(self.f.bin):
            raw=Path(args[-1]).read_bytes();staged=self.put_module(raw,'modules_update');(staged/'customize.sh').unlink();(staged/'README.md').unlink()
            if self.failure=='partial':
                (staged/'runtime/arm64-v8a/XBSctl').unlink();return 'returned-nonzero'
            if self.failure=='handoff':return 'returned-nonzero'
            active=self.f.modroot/'modules'/'XtremeBS';active.mkdir(parents=True,exist_ok=True)
            (active/'update').touch();(active/'module.prop').write_bytes(q.zip_members(raw)['module.prop'])
            (active/'disable').unlink(missing_ok=True);(active/'remove').unlink(missing_ok=True)
        elif args[1] in companion.ENABLE_COMMANDS.values():
            u=args[3];code=next(k for k,v in companion.ENABLE_COMMANDS.items() if v==args[1]);self.enabled_codes[u]=code
            if code in (2,3,4):self.disabled_users.add(u)
            else:self.disabled_users.discard(u)
        elif args[1]=='install':
            if '--enable-rollback' in args and self.rollback_supported:
                self.rollback_state='available';self.private_backup=self.f.root/'private-backup';self.private_backup.mkdir()
                for k,root in enumerate(self.data_roots):
                    if root.exists():self.copy_private_tree(root,self.private_backup/str(k))
            self.f.app.write_bytes(data);self.f.apps[q.PKG]=[self.f.app]
        elif args[1]=='rollback-app':
            self.assertEqual(self.rollback_state,'available');self.rollback_state='committed'
            self.f.app.write_bytes(self.oldapk)
            for k,root in enumerate(self.data_roots):
                if root.exists():shutil.rmtree(root)
                if self.private_backup and (self.private_backup/str(k)).exists():self.copy_private_tree(self.private_backup/str(k),root)
        elif args[1]=='uninstall':self.f.apps.pop(q.PKG,None)
        else:raise AssertionError(args)
        if self.failure=='after' or self.failure=='after-apk' and args[0]==c.PM:raise KeyboardInterrupt
        return 'returned-zero'
    def execute(self,action,**kw):return i.execute(self.f.vault,self.backup,self.h,self.source,self.tree,self.d,action=action,**kw)
    def install(self):
        h=self.execute('plan')['approval_sha256'];return self.execute('install',approval=h)
    def reboot(self,boot='b'*64):
        staged=self.f.modroot/'modules_update'/'XtremeBS';active=self.f.modroot/'modules'/'XtremeBS'
        if staged.exists():
            if active.exists():shutil.rmtree(active)
            active.parent.mkdir(exist_ok=True);staged.rename(active)
        if (active/'remove').exists():shutil.rmtree(active)
        self.boot=boot
    def recover(self):
        r.emergency_disable(self.f.vault,self.backup,root=self.f.modroot);self.reboot('c'*64)
        h,_=r.plan(self.f.vault,self.backup,root=self.f.modroot);r.restore(self.f.vault,self.backup,h,root=self.f.modroot)
    def test_r11g_upgrade_refuses_unbacked_list_member(self):
        self.setup_transaction(old=True)
        new=self.f.lists/'external-added';new.write_text('personal')
        with self.assertRaisesRegex(q.Refused,'PREINSTALL_OBSERVATION_DRIFT'):self.execute('plan')
        self.assertEqual(new.read_text(),'personal');self.assertEqual(self.calls,[])

    def test_r11g_upgrade_refuses_unresolved_runtime_and_no_replay(self):
        self.setup_transaction(old=True);h=self.execute('plan')['approval_sha256']
        wal=self.runtime/'daemon_state_v1.json'
        wal.write_bytes(r.canonical({'version':1,'mode':'safe','active':[],'original':{'wifi':'owned'}}));wal.chmod(0o600)
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_RECOVERY_REQUIRED'):self.execute('install',approval=h)
        self.assertEqual(self.calls,[])

    def test_r11g_interrupted_staged_module_not_promoted_with_new_journal(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.failure='after'
        with self.assertRaises(KeyboardInterrupt):self.execute('install',approval=h)
        self.failure=None
        wal=self.runtime/'daemon_state_v1.json'
        wal.write_bytes(r.canonical({'version':1,'mode':'safe','active':[],'original':{'wifi':'owned'}}));wal.chmod(0o600)
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_RECOVERY_REQUIRED'):self.execute('install',approval=h)
        self.assertEqual(len(self.calls),1)
        wal.unlink();self.execute('install',approval=h);self.assertEqual(len(self.calls),2)

    def test_r11g_postboot_upgrade_reports_configuration_drift(self):
        self.setup_transaction(old=True);self.install();self.reboot()
        self.f.cfg.write_text('{}')
        with self.assertRaisesRegex(q.Refused,'UPGRADE_CONFIGURATION_DRIFT'):self.execute('verify')

    def test_fresh_install_reboot_and_rollback(self):
        self.setup_transaction();self.assertTrue(self.install()['candidate_staged']);self.assertEqual(len(self.calls),2)
        self.assertEqual(self.calls[0][0][1:3],['module','install']);self.assertEqual(self.calls[1][0][-2:],['3','-'])
        with self.assertRaisesRegex(q.Refused,'REAL_COMPLETED_REBOOT_REQUIRED'):self.execute('verify')
        self.reboot();self.assertTrue(self.execute('verify')['installed_exact_candidate'])
        self.f.cfg.write_text('changed');self.recover();h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h)
        self.assertEqual(self.calls[-1][0],[c.PM,'uninstall','--user','0',q.PKG]);self.reboot('d'*64)
        self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])
    def test_upgrade_magisk_and_previous_payload_rollback(self):
        self.setup_transaction(old=True,manager='magisk');self.install();self.assertEqual(self.calls[0][0][1],'--install-module')
        self.reboot();self.execute('verify');self.recover();h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h)
        self.assertEqual(self.calls[-1][0],[c.PM,'rollback-app',q.PKG]);self.assertEqual(self.f.app.read_bytes(),self.oldapk)
        self.reboot('d'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])
    def test_reconcile_interrupted_apk_without_replay(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.failure='after-apk'
        with self.assertRaises(KeyboardInterrupt):self.execute('install',approval=h)
        self.failure=None;self.execute('install',approval=h);self.assertEqual(len(self.calls),2)
    def test_interrupted_rollback_reconciles_staged_previous_module(self):
        self.setup_transaction(old=True);self.install();self.reboot();self.execute('verify');self.recover()
        h=self.execute('rollback-plan')['approval_sha256'];self.failure='after'
        with self.assertRaises(KeyboardInterrupt):self.execute('rollback',approval=h)
        self.failure=None;self.execute('rollback',approval=h);self.assertEqual(len(self.calls),4)
        self.reboot('d'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])
    def test_unexpected_startup_file_refused(self):
        self.setup_transaction();self.install();self.reboot();(self.f.modroot/'modules/XtremeBS/post-fs-data.sh').touch()
        with self.assertRaisesRegex(q.Refused,'UNEXPECTED_MODULE_CONTROL_FILE'):self.execute('verify')
    def test_wrong_approval_and_payload_drift_refused_without_commands(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256']
        with self.assertRaisesRegex(q.Refused,'INSTALL_APPROVAL_REQUIRED'):self.execute('install',approval='0'*64)
        (self.f.vault/'candidate-apk').write_bytes(b'tamper')
        with self.assertRaisesRegex(q.Refused,'INSTALL_PAYLOAD_DRIFT'):self.execute('install',approval=h)
        self.assertEqual(self.calls,[])
    def test_reconcile_interrupted_manager_without_replaying(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.failure='after'
        with self.assertRaises(KeyboardInterrupt):self.execute('install',approval=h)
        self.failure=None;self.execute('install',approval=h);self.assertEqual(len(self.calls),2)
        self.execute('install',approval=h);self.assertEqual(len(self.calls),2)
    def test_unobserved_manager_requires_exact_retry(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.failure='before'
        with self.assertRaisesRegex(q.Refused,'STEP_TARGET_NOT_OBSERVED module'):self.execute('install',approval=h)
        self.failure=None
        with self.assertRaisesRegex(q.Refused,'INTERRUPTED_STEP_RETRY_REQUIRES_REVIEW') as caught:self.execute('install',approval=h)
        self.assertEqual(len(self.calls),1);self.execute('install',approval=h,retry=str(caught.exception).split()[-1]);self.assertEqual(len(self.calls),3)
    def test_unrecognized_module_refused(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];p=self.put_module(archive(4),'modules')
        with self.assertRaisesRegex(q.Refused,'UNRECOGNIZED_MODULE_SLOT'):self.execute('install',approval=h)
        self.assertEqual(self.calls,[])
    def test_postboot_runtime_drift_refused(self):
        self.setup_transaction();self.install();self.reboot();(self.f.modroot/'modules/XtremeBS/service.sh').write_text('drift')
        with self.assertRaisesRegex(q.Refused,'UNRECOGNIZED_MODULE_PAYLOAD'):self.execute('verify')
    def test_previous_disabled_marker_preserved_on_rollback(self):
        self.setup_transaction(old=True,disabled=True);self.install();self.reboot();self.execute('verify');self.recover()
        h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h)
        self.reboot('d'*64);result=self.execute('verify-rollback');self.assertTrue(result['previous_installation_restored']);self.assertTrue(result['previous_module_disabled'])
    def test_previous_enabled_activation_repair_requires_separate_approval(self):
        self.setup_transaction(old=True);self.install();self.reboot();self.execute('verify');self.recover()
        h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h)
        self.reboot('d'*64);(self.f.modroot/'modules/XtremeBS/disable').touch();self.assertTrue(self.execute('verify-rollback')['activation_restoration_pending'])
        h=self.execute('activation-plan')['approval_sha256']
        with self.assertRaisesRegex(q.Refused,'ACTIVATION_APPROVAL_REQUIRED'):self.execute('activation',approval='0'*64)
        self.execute('activation',approval=h)
        with self.assertRaisesRegex(q.Refused,'REAL_COMPLETED_REBOOT_REQUIRED'):self.execute('verify-rollback')
        self.reboot('e'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])
    def test_multiuser_room_migration_and_platform_restore(self):
        self.setup_transaction(old=True);self.users.append('10');self.extra_installed.add('10');self.disabled_users.add('10')
        self.db('0');self.db('10');before=self.d.private_snapshot(['0','10'])
        plan=self.execute('plan');self.assertEqual(plan['affected_android_users'],['0','10'])
        self.execute('install',approval=plan['approval_sha256']);self.assertIn('--enable-rollback',self.calls[1][0]);self.assertIn('--skip-enable',self.calls[1][0]);self.assertIn('10',[a[3] for a in self.stops])
        self.db('0',2);self.db('10',2);self.assertNotEqual(self.d.private_snapshot(['0','10']),before)
        self.reboot();self.execute('verify');self.recover();h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h)
        self.assertEqual(self.d.private_snapshot(['0','10']),before);self.reboot('d'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])
    def test_profile_added_after_approval_refuses_before_mutation(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.users.append('10')
        with self.assertRaisesRegex(q.Refused,'INSTALL_APPROVAL_REQUIRED'):self.execute('install',approval=h)
        self.assertEqual(self.calls,[])
    def test_locked_installed_profile_refuses(self):
        self.setup_transaction(old=True);self.users.append('10');self.extra_installed.add('10');self.locked.add('10')
        with self.assertRaisesRegex(q.Refused,'COMPANION_USER_NOT_UNLOCKED'):self.execute('plan')
        self.assertEqual(self.calls,[])
    def test_expired_snapshot_unchanged_data_downgrade(self):
        self.setup_transaction(old=True);self.db();self.install();self.reboot();self.execute('verify');self.recover();self.rollback_state=None
        h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h)
        self.assertIn('-d',self.calls[-1][0]);self.reboot('d'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])
    def test_missing_snapshot_changed_db_never_blindly_downgrades(self):
        self.setup_transaction(old=True);self.db();self.rollback_supported=False
        with self.assertRaisesRegex(q.Refused,'DATA_RESTORING_ROLLBACK_NOT_VERIFIED'):self.install()
        self.db(version=2);self.reboot();self.recover()
        with self.assertRaisesRegex(q.Refused,'COMPANION_SANDBOX_OWNER_DRIFT'):self.execute('rollback-plan')
        self.assertEqual(self.f.app.read_bytes(),self.apk);self.assertFalse(any('-d' in a for a,_ in self.calls))
    def own_data(self,user):
        uid=int(user)*100000+10123
        for base in self.data_roots:
            top=base/user/q.PKG
            if top.exists():
                for p in [top,*top.rglob('*')]:
                    os.chown(p,uid,uid,follow_symlinks=False)

    def fallback_setup(self,*,multi=False):
        self.setup_transaction(old=True)
        if multi:
            self.users.append('10');self.extra_installed.add('10');self.disabled_users.add('10');self.enabled_codes['10']=4
        self.enabled_codes['0']=1
        users=['0','10'] if multi else ['0']
        for u in users:
            self.db(u);top=self.data_roots[0]/u/q.PKG
            (top/'files').mkdir();(top/'files'/'old.txt').write_bytes(b'old')
            (top/'files'/'old.txt').chmod(0o640)
            (top/'files'/'type').write_bytes(b'file')
            self.own_data(u)
        before=self.d.private_snapshot(users)
        self.install();self.reboot();self.execute('verify');self.recover();self.rollback_state=None
        for u in users:
            self.db(u,2);top=self.data_roots[0]/u/q.PKG
            (top/'files'/'old.txt').unlink();(top/'files'/'new.txt').write_bytes(b'trial')
            (top/'files'/'type').unlink();(top/'files'/'type').mkdir();(top/'files'/'type'/'new').write_bytes(b'trial directory')
            (top/'databases'/'xbs_history.db-shm').write_bytes(b'stale shared memory')
            self.own_data(u)
        return users,before

    def test_vault_restore_two_profiles_expired_platform_snapshot(self):
        users,before=self.fallback_setup(multi=True)
        plan=self.execute('rollback-plan');self.assertEqual(plan['companion_data_policy'],'vault-restore-discard-trial-data');self.assertGreater(plan['companion_restore_operations'],0)
        self.execute('rollback',approval=plan['approval_sha256'])
        self.assertEqual(self.d.private_snapshot(users),before)
        self.assertEqual(self.enabled_codes,{'0':1,'10':4})
        self.assertEqual(sum(a[1]=='install' and '-d' in a for a,_ in self.calls),1)
        self.assertEqual(self.f.app.read_bytes(),self.oldapk)
        for u in users:
            top=self.data_roots[0]/u/q.PKG
            self.assertFalse((top/'databases'/'xbs_history.db-shm').exists())
            self.assertFalse((top/'files'/'new.txt').exists())
            self.assertEqual((top/'files'/'type').read_bytes(),b'file')
        self.reboot('d'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])

    def test_vault_restore_interrupted_after_atomic_db_write(self):
        users,before=self.fallback_setup();h=self.execute('rollback-plan')['approval_sha256'];original=r.atomic_at
        def interrupt(fd,name,data,**kw):
            original(fd,name,data,**kw)
            if name=='xbs_history.db' and kw.get('attrs') is not None:raise KeyboardInterrupt
        with patch.object(r,'atomic_at',interrupt):
            with self.assertRaises(KeyboardInterrupt):self.execute('rollback',approval=h)
        self.assertEqual(self.enabled_codes['0'],3);self.assertEqual(self.f.app.read_bytes(),self.oldapk)
        self.execute('rollback',approval=h);self.assertEqual(self.enabled_codes['0'],1)
        self.assertEqual(self.d.private_snapshot(users),before)
        self.assertEqual(sum(a[1]=='install' and '-d' in a for a,_ in self.calls),1)

    def interrupted_vault(self):
        users,before=self.fallback_setup();h=self.execute('rollback-plan')['approval_sha256'];original=r.atomic_at
        def interrupt(fd,name,data,**kw):
            original(fd,name,data,**kw)
            if name=='xbs_history.db' and kw.get('attrs') is not None:raise KeyboardInterrupt
        with patch.object(r,'atomic_at',interrupt):
            with self.assertRaises(KeyboardInterrupt):self.execute('rollback',approval=h)
        return users,before,h

    def test_second_reboot_resumes_cursor_without_reinstall(self):
        users,before,h=self.interrupted_vault();self.reboot('d'*64)
        self.assertTrue((self.f.modroot/'modules/XtremeBS/disable').is_file())
        with self.assertRaisesRegex(q.Refused,'COMPANION_RESTORE_RESUME_APPROVAL_REQUIRED'):self.execute('rollback',approval=h)
        plan=self.execute('rollback-plan');self.assertEqual(plan['companion_data_policy'],'vault-resume');self.assertGreater(plan['restore_cursor'],0)
        self.execute('rollback',approval=plan['approval_sha256']);self.assertEqual(self.d.private_snapshot(users),before)
        self.assertEqual(sum(a[1]=='install' and '-d' in a for a,_ in self.calls),1)
        self.reboot('e'*64);self.assertTrue(self.execute('verify-rollback')['activation_restoration_pending'])
        a=self.execute('activation-plan')['approval_sha256'];self.execute('activation',approval=a);self.reboot('f'*64)
        self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])

    def test_same_path_sandbox_relocation_rebinds_exact_cursor(self):
        users,before,h=self.interrupted_vault();top=self.data_roots[0]/'0'/q.PKG
        moved=top.with_name('old-inode');top.rename(moved);shutil.copytree(moved,top);self.own_data('0')
        # copytree retains the tracked modes; UID/GID are re-established by PM.
        plan=self.execute('rollback-plan');self.assertTrue(plan['sandbox_rebound'])
        self.execute('rollback',approval=plan['approval_sha256']);self.assertEqual(self.d.private_snapshot(users),before)
        self.assertTrue(moved.exists())

    def test_second_reboot_during_profile_state_restoration(self):
        users,before=self.fallback_setup(multi=True);h=self.execute('rollback-plan')['approval_sha256'];original=self.d.mutate
        def interrupt(args,**kw):
            result=original(args,**kw)
            if args[:2]==[c.PM,'enable']:raise KeyboardInterrupt
            return result
        self.d.mutate=interrupt
        with self.assertRaises(KeyboardInterrupt):self.execute('rollback',approval=h)
        self.d.mutate=original;self.reboot('d'*64)
        plan=self.execute('rollback-plan');self.assertEqual(plan['companion_data_policy'],'vault-resume')
        self.execute('rollback',approval=plan['approval_sha256']);self.assertEqual(self.d.private_snapshot(users),before)
        self.assertEqual(self.enabled_codes,{'0':1,'10':4})

    def test_reboot_after_data_restored_before_final_receipt(self):
        users,before=self.fallback_setup();h=self.execute('rollback-plan')['approval_sha256'];original=i.save
        def interrupt(fd,journal):
            original(fd,journal)
            if journal.get('companion_data_restored') and journal['phase']=='rollback':raise KeyboardInterrupt
        with patch.object(i,'save',interrupt):
            with self.assertRaises(KeyboardInterrupt):self.execute('rollback',approval=h)
        self.reboot('d'*64);plan=self.execute('rollback-plan');self.assertEqual(plan['companion_data_policy'],'vault-resume')
        self.execute('rollback',approval=plan['approval_sha256']);self.assertEqual(self.d.private_snapshot(users),before)
        self.assertEqual(sum(a[1]=='install' and '-d' in a for a,_ in self.calls),1)

    def test_tasker_pin_snapshot_does_not_claim_keystore_continuity(self):
        self.setup_transaction(old=True);self.db();top=self.data_roots[0]/'0'/q.PKG
        prefs=top/'shared_prefs';prefs.mkdir();pin=prefs/'tasker_host_pin_v2.xml';pin.write_bytes(b'<map><string name="key_continuity_v1">fixture</string></map>');self.own_data('0')
        self.install();self.reboot();self.execute('verify');self.recover();h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h);self.reboot('d'*64)
        result=self.execute('verify-rollback');self.assertEqual(result['tasker_pinned_users'],['0']);self.assertFalse(result['tasker_authorization_continuity_verified']);self.assertEqual(result['tasker_continuity'],'device-verification-required')

    def test_reboot_resume_refuses_unrecorded_data(self):
        _,_,h=self.interrupted_vault();self.reboot('d'*64)
        (self.data_roots[0]/'0'/q.PKG/'files'/'foreign').write_text('new data')
        n=len(self.calls)
        with self.assertRaisesRegex(q.Refused,'COMPANION_RESTORE_PREIMAGE_DRIFT'):self.execute('rollback-plan')
        self.assertEqual(len(self.calls),n)

    def test_release_downgrade_refused_before_freeze_or_manager_step(self):
        self.fallback_setup();self.debuggable=False;n=len(self.calls)
        with self.assertRaisesRegex(q.Refused,'COMPANION_PLATFORM_DOWNGRADE_RESTRICTED'):self.execute('rollback-plan')
        self.assertEqual(len(self.calls),n);self.assertEqual(self.enabled_codes['0'],1)

    def test_adopted_volume_rejected_before_backup_or_install(self):
        self.setup_transaction(old=True);self.volume='foreign-volume';h=self.execute('plan')['approval_sha256']
        with self.assertRaisesRegex(q.Refused,'COMPANION_STORAGE_VOLUME_UNVERIFIED_OR_UNSUPPORTED'):self.execute('install',approval=h)
        self.assertFalse(self.calls)

    def test_vault_restore_refuses_changed_approval_before_mutation(self):
        self.fallback_setup();h=self.execute('rollback-plan')['approval_sha256'];n=len(self.calls)
        self.db(version=3);self.own_data('0')
        with self.assertRaisesRegex(q.Refused,'ROLLBACK_APPROVAL_REQUIRED'):self.execute('rollback',approval=h)
        self.assertEqual(len(self.calls),n)

    def test_vault_restore_corrupt_candidate_database(self):
        users,before=self.fallback_setup();db=self.data_roots[0]/'0'/q.PKG/'databases'/'xbs_history.db'
        db.write_bytes(b'not a sqlite database')
        h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h)
        self.assertEqual(self.d.private_snapshot(users),before)

    def test_vault_restore_interrupted_profile_freeze(self):
        users,before=self.fallback_setup(multi=True);h=self.execute('rollback-plan')['approval_sha256'];original=self.d.mutate
        def interrupt(args,**kw):
            result=original(args,**kw)
            if args[0]==c.PM and args[1]=='disable-user':raise KeyboardInterrupt
            return result
        self.d.mutate=interrupt
        with self.assertRaises(KeyboardInterrupt):self.execute('rollback',approval=h)
        self.d.mutate=original;self.execute('rollback',approval=h)
        self.assertEqual(self.enabled_codes,{'0':1,'10':4});self.assertEqual(self.d.private_snapshot(users),before)

    def test_owned_partial_stage_retries_only_after_exact_review(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.failure='partial'
        with self.assertRaisesRegex(q.Refused,'STEP_TARGET_NOT_OBSERVED module'):self.execute('install',approval=h)
        self.failure=None
        with self.assertRaisesRegex(q.Refused,'PARTIAL_MODULE_RETRY_REQUIRES_REVIEW') as caught:self.execute('install',approval=h)
        token=str(caught.exception).split()[-1];self.assertEqual(len(self.calls),1)
        self.execute('install',approval=h,retry=token);self.assertEqual(len(self.calls),3)
    def test_partial_stage_unknown_member_refused(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.failure='partial'
        with self.assertRaisesRegex(q.Refused,'STEP_TARGET_NOT_OBSERVED module'):self.execute('install',approval=h)
        (self.f.modroot/'modules_update/XtremeBS/foreign').write_text('not ours');self.failure=None
        with self.assertRaisesRegex(q.Refused,'PARTIAL_MODULE_UNKNOWN_MEMBER'):self.execute('install',approval=h)
        self.assertEqual(len(self.calls),1)
    def test_complete_stage_missing_update_handoff_reconciles(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.failure='handoff'
        with self.assertRaisesRegex(q.Refused,'STEP_TARGET_NOT_OBSERVED module'):self.execute('install',approval=h)
        self.failure=None
        with self.assertRaisesRegex(q.Refused,'PARTIAL_MODULE_RETRY_REQUIRES_REVIEW') as caught:self.execute('install',approval=h)
        self.execute('install',approval=h,retry=str(caught.exception).split()[-1]);self.assertEqual(len(self.calls),3)
    def test_rollback_partial_previous_stage_reconciles(self):
        self.setup_transaction(old=True);self.install();self.reboot();self.execute('verify');self.recover()
        h=self.execute('rollback-plan')['approval_sha256'];self.failure='partial'
        with self.assertRaisesRegex(q.Refused,'STEP_TARGET_NOT_OBSERVED rollback-module'):self.execute('rollback',approval=h)
        self.failure=None
        with self.assertRaisesRegex(q.Refused,'PARTIAL_MODULE_RETRY_REQUIRES_REVIEW') as caught:self.execute('rollback',approval=h)
        self.execute('rollback',approval=h,retry=str(caught.exception).split()[-1]);self.reboot('d'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])
    def test_independent_private_backup_preserved_and_tamper_refused(self):
        self.setup_transaction(old=True);p=self.db();previous=p.read_bytes();self.install();digest=q.digest(previous)
        blob=self.f.vault/('companion-blob-'+digest);self.assertEqual(blob.read_bytes(),previous);self.assertEqual(blob.stat().st_mode&0o777,0o600)
        blob.write_bytes(b'corrupt')
        with self.assertRaisesRegex(q.Refused,'COMPANION_BACKUP_BLOB_DRIFT'):self.execute('status')
    def test_uninstalled_retained_profile_blocks_upgrade(self):
        self.setup_transaction(old=True);self.users.append('10');self.db('10')
        with self.assertRaisesRegex(q.Refused,'COMPANION_RETAINED_PROFILE_DATA_REQUIRES_REVIEW'):self.execute('plan')
        self.assertEqual(self.calls,[])
    def test_fresh_owner_only_on_multiuser_device(self):
        self.setup_transaction();self.users.append('10');self.install();self.reboot();self.execute('verify');self.recover();h=self.execute('rollback-plan')['approval_sha256'];self.execute('rollback',approval=h)
        self.reboot('d'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored']);self.assertEqual(self.extra_installed,set())
    def test_data_snapshot_rollback_committed_after_interruption(self):
        self.setup_transaction(old=True);self.db();self.install();self.db(version=2);self.reboot();self.execute('verify');self.recover();h=self.execute('rollback-plan')['approval_sha256']
        original=self.d.mutate
        def interrupted(args,**kw):
            result=original(args,**kw)
            if args[0]==c.PM and args[1]=='rollback-app':raise KeyboardInterrupt
            return result
        self.d.mutate=interrupted
        with self.assertRaises(KeyboardInterrupt):self.execute('rollback',approval=h)
        self.d.mutate=original;self.execute('rollback',approval=h);self.assertEqual(sum(a[1]=='rollback-app' for a,_ in self.calls),1)
        self.reboot('d'*64);self.assertTrue(self.execute('verify-rollback')['previous_installation_restored'])
    def test_manager_binary_drift_refused(self):
        self.setup_transaction();h=self.execute('plan')['approval_sha256'];self.failure='after'
        with self.assertRaises(KeyboardInterrupt):self.execute('install',approval=h)
        self.failure=None;self.f.bin.write_bytes(b'new-manager')
        with self.assertRaisesRegex(q.Refused,'ROOT_MANAGER_BINARY_DRIFT'):self.execute('install',approval=h)
        self.assertEqual(len(self.calls),1)
    def test_rollback_requires_disable_reboot_and_config_restore(self):
        self.setup_transaction();self.install();self.reboot();self.execute('verify')
        with self.assertRaises(FileNotFoundError):self.execute('rollback-plan')
        self.assertEqual(len(self.calls),2)


class CompanionPolicyTests(unittest.TestCase):
    def test_reject_multipackage_or_wrong_policy(self):
        prefix='123:\n  -state: available\n  -rollbackImpactLevel: 2\n  -isStaged: false\n  -packages:\n    '+q.PKG+' 11 -> 10 [0]'
        with self.assertRaisesRegex(q.Refused,'ROLLBACK_RECORD_UNSAFE'):
            companion.rollback_records(lambda _:prefix+'\n    com.other.app 2 -> 1 [0]')
        record=companion.rollback_records(lambda _:prefix.replace('[0]','[1]'))
        with self.assertRaisesRegex(q.Refused,'DATA_RESTORING_ROLLBACK_NOT_VERIFIED'):
            companion.exact_record(record,[],{'version_code':11},{'version_code':10})
    def test_watchdog_and_historical_records_not_live(self):
        self.assertEqual(companion.rollback_records(lambda _:'Package Watchdog status\n  '+q.PKG+':'),[])
        self.assertEqual(companion.rollback_records(lambda _:'Historical rollbacks:\n  123:\n    -state: deleted\n    -packages:\n      '+q.PKG+' 11 -> 10 [0]\nPackage Watchdog status'),[])
    def test_wrong_rollback_id_and_old_record_refused(self):
        record={'id':123,'state':'available','from':11,'to':10,'policy':0,'impact':2}
        for ids,selected in [([123],None),([],124)]:
            with self.assertRaisesRegex(q.Refused,'DATA_RESTORING_ROLLBACK_NOT_VERIFIED'):
                companion.exact_record([record],ids,{'version_code':11},{'version_code':10},rollback_id=selected)


class CommandBoundaryTests(unittest.TestCase):
    def test_real_subprocess_input_and_failure(self):
        self.assertEqual(i.run_mutation([sys.executable,'-c','import sys;sys.exit(sys.stdin.buffer.read()!=b"abc")'],data=b'abc'),'returned-zero')
        self.assertEqual(i.run_mutation([sys.executable,'-c','raise SystemExit(9)']),'returned-nonzero')
    def test_timeout_kills_process(self):
        self.assertEqual(i.run_mutation([sys.executable,'-c','import time;time.sleep(10)'],timeout=.1),'timeout')


if __name__=='__main__':unittest.main()
