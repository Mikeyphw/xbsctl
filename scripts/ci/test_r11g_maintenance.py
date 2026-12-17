#!/usr/bin/env python3
import fcntl
import os
from pathlib import Path
import tempfile
import unittest

import r11a_readiness as q
import r11b_recovery as r
import r11g_maintenance as g


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name);self.runtime=self.root/'runtime';self.runtime.mkdir(mode=0o700)
        self.config=self.root/'config.json';self.config.write_bytes(r.canonical({'header':{},'events':{}}))
        self.boot='a'*64

    def hold(self,existing=True):
        return g.hold(self.runtime,self.config,lambda:self.boot,existing_module=existing)

    def put(self,name,value):
        p=self.runtime/name;p.parent.mkdir(mode=0o700,exist_ok=True)
        p.write_bytes(r.canonical(value));p.chmod(0o600);return p

    def test_quiescent_and_locks_held(self):
        with self.hold():
            for name in g.LOCKS:
                with open(self.runtime/name,'rb') as f:
                    with self.assertRaises(BlockingIOError):fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with self.hold():pass

    def test_running_daemon_and_supervisor_refused(self):
        for name in g.LOCKS:
            with self.subTest(name=name):
                p=self.runtime/name;p.touch(mode=0o600)
                with open(p,'rb') as f:
                    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    with self.assertRaisesRegex(q.Refused,'MAINTENANCE_RUNTIME_BUSY'):
                        with self.hold():self.fail('entered mutation')

    def test_dirty_wal_and_interrupted_restore_refused(self):
        wal=self.put('daemon_state_v1.json',{'version':1,'mode':'safe','active':[],'original':{'wifi':'old'}})
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_RECOVERY_REQUIRED'):
            with self.hold():self.fail('entered mutation')
        wal.unlink();self.put('safe_restore_v1.json',{})
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_INTERRUPTED_RESTORE'):
            with self.hold():self.fail('entered mutation')

    def test_pending_and_orphaned_command_refused(self):
        p=self.put('xbs.ctl.d/123.json',{'id':'123'})
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_PENDING_COMMAND'):
            with self.hold():self.fail('entered mutation')
        p.unlink();self.put('xbs.ctl.phase/123.applying',{'version':1,'id':'123','phase':'applying'})
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_UNKNOWN_COMMAND'):
            with self.hold():self.fail('entered mutation')
        self.put('xbs.ctl.ack/123.json',{'id':'123','state':'applied'})
        with self.hold():pass

    def test_cancelled_request_needs_exact_terminal_receipt(self):
        self.put('xbs.ctl.d/123.cancelled',{'id':'123'})
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_PENDING_COMMAND'):
            with self.hold():self.fail('entered mutation')
        self.put('xbs.ctl.ack/123.json',{'id':'123','state':'failed','error':'request cancelled before claim; no privileged effects executed'})
        with self.hold():pass

    def test_interference_and_boot_drift_after_invocation(self):
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_PENDING_COMMAND'):
            with self.hold():self.put('xbs.ctl.d/123.json',{'id':'123'})
        (self.runtime/'xbs.ctl.d/123.json').unlink()
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_RUNTIME_OR_BOOT_DRIFT'):
            with self.hold():self.boot='b'*64

    def test_missing_existing_runtime_and_custom_control_refused(self):
        self.runtime.rmdir()
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_RUNTIME_MISSING'):
            with self.hold():self.fail('entered mutation')
        self.assertFalse(self.runtime.exists())
        with self.hold(existing=False):pass
        self.config.write_bytes(r.canonical({'header':{'ctl_file':'/external/control'},'events':{}}))
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_CUSTOM_CONTROL_PATH_REQUIRES_REVIEW'):
            with self.hold():self.fail('entered mutation')

    def test_uncommitted_journal_temp_and_lock_symlink(self):
        p=self.put('.daemon_state_v1.json-orphan.tmp',{})
        with self.assertRaisesRegex(q.Refused,'MAINTENANCE_INTERRUPTED_JOURNAL_WRITE'):
            with self.hold():self.fail('entered mutation')
        p.unlink();(self.runtime/g.LOCKS[0]).unlink();(self.runtime/g.LOCKS[0]).symlink_to(self.config)
        with self.assertRaises(OSError):
            with self.hold():self.fail('entered mutation')

if __name__=='__main__':unittest.main()
