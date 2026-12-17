#!/usr/bin/env python3
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import r11a_readiness as q
import r11b_recovery as r
import r11f_effects as f

class EffectTests(unittest.TestCase):
    def setUp(self):
        self.boot='a'*64;self.identity={'source':'b'*40,'tree':'c'*40};self.now=10
    def clock(self):self.now+=1;return self.now
    def row(self, family, value, original, **kw):
        return f.sample(self.identity,Path('/unused'),family,boot=lambda:self.boot,wal=lambda _:('d'*64,original),process=lambda *a:('e'*64,321,value),run=lambda _:str(value).lower(),clock=self.clock,**kw)
    def process(self,value,records):return self.row('owned-process',value,records,pid=123,executable='f'*64)
    def test_process_round_trip_and_redaction(self):
        before=self.process(0,{});active=self.process(10,{'nice:123@321':'0:10:'+self.boot});after=self.process(0,{})
        self.assertTrue(f.compare([before,active,after])['original_value_restored']);self.assertNotIn(b'nice:123',r.canonical(active));self.assertFalse(f.compare([before,active,after])['physical_qualified'])
    def test_doze_round_trip(self):
        reports=[self.row('owned-doze',False,{}),self.row('owned-doze',True,{'doze:owned':'unforce:'+self.boot}),self.row('owned-doze',False,{})]
        self.assertTrue(f.compare(reports)['owned_transition_observed']);reports[1]['value']=False
        with self.assertRaises(q.Refused):f.compare(reports)
    def test_unbound_or_prior_boot_doze_rejected(self):
        for record in ('unforce','unforce:'+'b'*64):
            with self.subTest(record=record),self.assertRaises(q.Refused):
                self.row('owned-doze',True,{'doze:owned':record})
    def test_legacy_nice_rejected(self):
        with self.assertRaises(q.Refused):self.process(10,{'nice:123@321':'0'})
    def test_other_journal_changes_and_wrong_restoration_rejected(self):
        before=self.process(0,{});active=self.process(10,{'nice:123@321':'0:10:'+self.boot,'low_ram':'false'});after=self.process(0,{})
        with self.assertRaises(q.Refused):f.compare([before,active,after])
        active=self.process(10,{'nice:123@321':'0:10:'+self.boot});after=self.process(5,{})
        with self.assertRaises(q.Refused):f.compare([before,active,after])
    def test_changed_boot_rejected(self):
        before=self.process(0,{});active=self.process(10,{'nice:123@321':'0:10:'+self.boot});self.boot='b'*64;after=self.process(0,{})
        with self.assertRaises(q.Refused):f.compare([before,active,after])
    def test_actual_linux_proc_fixture(self):
        if os.geteuid()!=0:self.skipTest('root fixture')
        with subprocess.Popen(['sleep','30']) as p:
            try:
                exe=q.digest(Path(f'/proc/{p.pid}/exe').read_bytes());boot=r.boot_digest();a=f.proc_nice(p.pid,exe,boot);b=f.proc_nice(p.pid,exe,boot);self.assertEqual(a,b)
            finally:p.terminate();p.wait(timeout=5)

if __name__=='__main__':unittest.main()
