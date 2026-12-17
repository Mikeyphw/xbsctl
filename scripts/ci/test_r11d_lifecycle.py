#!/usr/bin/env python3
"""Real vault/proc/filesystem evidence, deterministic Android observation fixtures."""
import os
from pathlib import Path
import tempfile
import unittest

import r11a_readiness as q
import r11b_recovery as r
import r11d_lifecycle as d
import test_r11c_install as fixture


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        self.identity={'source':'a'*40,'tree':'b'*40,'daemon_sha256':'c'*64,'module_sha256':'d'*64}
        self.boot='e'*64;self.counter=1000
    def clock(self):
        self.counter+=3;return self.counter
    def private(self,name,data):
        p=self.root/name;p.write_bytes(r.canonical(data));p.chmod(0o600)
    def sensor(self,charging='Charging',level='50',wake='Awake'):
        return d.sensors(read=lambda p,n:(charging if p.endswith('status') else level).encode(),run=lambda _:f'mWakefulness={wake}')
    def test_sensor_parser_strict(self):
        self.assertEqual(self.sensor(),{'charging':True,'screen_off':False,'battery_percent':50})
        self.assertEqual(self.sensor('Discharging','0','Asleep'),{'charging':False,'screen_off':True,'battery_percent':0})
        for row in [('Unknown','50','Awake'),('Charging','101','Awake'),('Charging','50','Dozing'),('Charging','50','Awake\nmWakefulness=Asleep')]:
            with self.subTest(row=row),self.assertRaises(q.Refused):self.sensor(*row)
    def receipt(self,**changes):
        self.private('supervisor_v1.json',{'version':1,'boot_sha256':self.boot,'attempts':2,'state':'running','supervisor_pid':12,'child_pid':13,'updated_unix':1,'exit_code':-1}|changes)
    def test_runtime_redaction_and_process_binding(self):
        self.receipt()
        self.private('daemon_state_v1.json',{'version':1,'mode':'normal','active':['charging','private-profile-name'],'original':{'secret-key':'secret-value'},'automatic_owned':['charging']})
        self.private('boot_once_v1.json',{'version':1,'boot_id':'private-boot-id','state':'applied'})
        def process(pid,expected,boot,cache):
            self.assertEqual(expected,'c'*64);self.assertEqual(boot,self.boot)
            return {'identity_sha256':str(pid%10)*64,'parent':12 if pid==13 else 1}
        result=d.runtime_snapshot(self.root,self.boot,'c'*64,process=process)
        self.assertEqual(result['active_builtins'],['charging']);self.assertEqual(result['custom_active_count'],1);self.assertEqual(result['journal_entries'],1)
        self.assertEqual(result['daemon_identity_sha256'],'3'*64)
        self.assertNotIn(b'private-profile-name',r.canonical(result));self.assertNotIn(b'secret-value',r.canonical(result));self.assertNotIn(b'private-boot-id',r.canonical(result))
        with self.assertRaisesRegex(q.Refused,'DAEMON_PARENT_DRIFT'):
            d.runtime_snapshot(self.root,self.boot,'c'*64,process=lambda *a,**k:{'identity_sha256':'1'*64,'parent':99})
    def test_stale_receipt_and_missing_process_are_not_live(self):
        self.receipt(boot_sha256='a'*64)
        result=d.runtime_snapshot(self.root,self.boot,'c'*64,process=lambda *a,**k:self.fail('prior boot process read'))
        self.assertEqual(result['supervisor_state'],'prior_boot_receipt');self.assertIsNone(result['daemon_identity_sha256'])
        self.receipt()
        def gone(*a,**kw):raise FileNotFoundError()
        result=d.runtime_snapshot(self.root,self.boot,'c'*64,process=gone)
        self.assertEqual(result['supervisor_state'],'child_not_observed');self.assertIsNone(result['daemon_identity_sha256'])
    def test_runtime_symlink_refused(self):
        target=self.root/'foreign';target.write_text('{}');(self.root/'supervisor_v1.json').symlink_to(target)
        with self.assertRaises(OSError):d.runtime_snapshot(self.root,self.boot,'c'*64)
    @unittest.skipUnless(os.geteuid()==0,'root process identity fixture')
    def test_actual_linux_proc_executable_identity(self):
        pid=os.getpid();raw=Path(f'/proc/{pid}/exe').read_bytes();expected=q.digest(raw)
        cache=set();first=d.process_identity(pid,expected,self.boot,cache=cache)
        self.assertEqual(first,d.process_identity(pid,expected,self.boot,cache=cache));self.assertEqual(len(cache),1)
        with self.assertRaisesRegex(q.Refused,'PROCESS_EXECUTABLE_DRIFT'):d.process_identity(pid,'0'*64,self.boot,cache=cache)
    def report(self,boot,rows):
        sensors=iter(x[0] for x in rows);runtime=iter(x[1] for x in rows)
        return d.collect(self.identity,self.root,len(rows),2,boot=lambda:boot,observe=lambda:next(sensors),snapshot=lambda *a,**kw:next(runtime),clock=self.clock,sleep=lambda _:None)
    def test_capture_and_compare_lifecycle(self):
        a={'daemon_identity_sha256':'1'*64};b={'daemon_identity_sha256':'2'*64}
        first=self.report(self.boot,[(self.sensor(),a),(self.sensor('Discharging','50','Asleep'),b)])
        second=self.report('f'*64,[(self.sensor(),b)])
        comparison=d.compare([first,second]);self.assertEqual([x['kind'] for x in comparison['observed_transitions']],['charging_changed','screen_off_changed','daemon_identity_changed','boot_identity_changed']);self.assertFalse(comparison['physical_qualified'])
        first['samples'][0]['sensors']['charging']=False
        with self.assertRaisesRegex(q.Refused,'REPORT_IDENTITY_INVALID'):d.compare([first])
    def test_unknown_sample_does_not_bridge_transition(self):
        a={'daemon_identity_sha256':'1'*64}
        report=self.report(self.boot,[(self.sensor(),a),(None,a),(self.sensor('Discharging'),a)])
        result=d.compare([report]);self.assertEqual(result['incomplete_samples'],1);self.assertEqual(result['observed_transitions'],[])
    def test_boot_change_during_capture_refuses(self):
        boots=iter([self.boot,self.boot,'f'*64])
        with self.assertRaisesRegex(q.Refused,'BOOT_CHANGED_DURING_CAPTURE'):
            d.collect(self.identity,self.root,1,2,boot=lambda:next(boots),observe=self.sensor,snapshot=lambda *a,**kw:{},clock=self.clock,sleep=lambda _:None)
    @unittest.skipUnless(os.geteuid()==0,'root installation fixture')
    def test_real_installation_vault_and_exact_slot(self):
        f=fixture.TransactionTests();f.setUp();self.addCleanup(f.doCleanups)
        f.setup_transaction();f.install();f.reboot();f.execute('verify')
        vault=f.f.vault;before={p.name:q.digest(p.read_bytes()) for p in vault.iterdir() if p.is_file()}
        identity,files,archive=d.candidate_context(vault,f.backup,f.h,f.source,f.tree)
        d.verify_module(identity,files,archive,root=f.f.modroot,manager_bins={'kernelsu':f.f.bin})
        self.assertEqual(identity['daemon_sha256'],files['runtime/arm64-v8a/XtremeBSd'])
        self.assertEqual(before,{p.name:q.digest(p.read_bytes()) for p in vault.iterdir() if p.is_file()})
        with self.assertRaisesRegex(q.Refused,'CANDIDATE_CONTEXT_DRIFT'):d.candidate_context(vault,f.backup,f.h,'f'*40,f.tree)
        (f.f.modroot/'modules'/'XtremeBS'/'service.sh').write_bytes(b'changed')
        with self.assertRaises(q.Refused):d.verify_module(identity,files,archive,root=f.f.modroot,manager_bins={'kernelsu':f.f.bin})


if __name__=='__main__':unittest.main()
