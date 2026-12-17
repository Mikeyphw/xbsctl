#!/usr/bin/env python3
"""Quiescent runtime barrier for reviewed module replacement/removal.

No tuning, daemon termination, recovery clearing or module deletion. Locks are
held only during explicitly approved transaction steps. External managers and
noncooperative control writers remain outside the lock protocol.
"""
from __future__ import annotations
import contextlib
import fcntl
import os
from pathlib import Path
import re
import stat

import r11a_readiness as q
import r11b_recovery as r

RUNTIME = Path('/data/local/tmp/XtremeBS')
LOCKS = ('xbs-supervisor.lock', 'xbs-daemon.lock')
need = q.need


def private_dir(fd):
    s = os.fstat(fd)
    need(s.st_uid == os.geteuid() and not s.st_mode & 0o022, 'MAINTENANCE_RUNTIME_UNSAFE')
    return s.st_dev, s.st_ino


def optional(fd, name, limit=8<<20):
    try:
        return r.read_at(fd, name, limit)
    except FileNotFoundError:
        return None


def control_roster(fd, name):
    try:
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        return {}
    try:
        private_dir(child)
        need(stat.S_IMODE(os.fstat(child).st_mode)==0o700,'MAINTENANCE_CONTROL_DIRECTORY_UNSAFE')
        names = sorted(os.listdir(child))
        need(len(names) <= 10000, 'MAINTENANCE_CONTROL_ROSTER_LIMIT')
        return {n:r.read_at(child,n,4096) for n in names}
    finally:
        os.close(child)


def inspect(fd):
    wal = optional(fd,'daemon_state_v1.json')
    if wal is not None:
        state = q.decode_json(wal)
        need(type(state.get('version')) is int and state['version'] == 1 and state.get('mode') in ('normal','safe','paused','recovery_required')
             and isinstance(state.get('original'),dict) and isinstance(state.get('active'),list), 'MAINTENANCE_WAL_INVALID')
        need(not state['original'] and not state['active'] and state['mode']!='recovery_required'
             and not state.get('resource_leases') and not state.get('automatic_owned')
             and not state.get('automatic_pending') and not state.get('automatic_blocked'), 'MAINTENANCE_RECOVERY_REQUIRED')
    need(optional(fd,'safe_restore_v1.json') is None,'MAINTENANCE_INTERRUPTED_RESTORE')
    # Atomic-write temp records may contain ownership not yet committed.
    need(not any(n.startswith(('.daemon_state_v1.json-','.safe_restore_v1.json-')) for n in os.listdir(fd)), 'MAINTENANCE_INTERRUPTED_JOURNAL_WRITE')
    # A legacy nonempty control command is also pending work. Its older file
    # mode is not private, so use bounded no-follow capture instead of read_at.
    legacy,raw=r.capture_at(fd,'xbs.ctl',bound=4096)
    need(legacy['kind']=='absent' or legacy['kind']=='file' and not raw.strip(),'MAINTENANCE_PENDING_LEGACY_COMMAND')
    queued=control_roster(fd,'xbs.ctl.d')
    # Only a proven cancelled request with terminal failed receipt is safe.
    cancelled=set()
    for name,data in queued.items():
        need(re.fullmatch(r'[0-9-]{3,96}\.cancelled',name) is not None,'MAINTENANCE_PENDING_COMMAND')
        ident=name[:-10]
        need(q.decode_json(data).get('id')==ident,'MAINTENANCE_CANCELLED_REQUEST_INVALID')
        cancelled.add(ident)
    phases=control_roster(fd,'xbs.ctl.phase');acks=control_roster(fd,'xbs.ctl.ack')
    terminal=set()
    for name,data in acks.items():
        need(re.fullmatch(r'[0-9-]{3,96}\.json',name) is not None,'MAINTENANCE_ACK_INVALID')
        ack=q.decode_json(data);ident=name[:-5]
        need(ack.get('id')==ident and ack.get('state') in ('applied','failed'),'MAINTENANCE_UNKNOWN_COMMAND')
        terminal.add(ident)
        if ident in cancelled:
            need(ack['state']=='failed' and ack.get('error')=='request cancelled before claim; no privileged effects executed','MAINTENANCE_CANCELLED_REQUEST_INVALID')
    need(cancelled<=terminal,'MAINTENANCE_PENDING_COMMAND')
    for name,data in phases.items():
        match=re.fullmatch(r'([0-9-]{3,96})\.(claimed|applying|committed)',name)
        need(match is not None,'MAINTENANCE_INTERRUPTED_COMMAND_RECORD')
        ident,phase=match.groups()
        # Do not infer execution from an unacknowledged completion witness.
        need(ident in terminal,'MAINTENANCE_UNKNOWN_COMMAND')
        record=q.decode_json(data)
        # Committed witnesses nest the request, unlike ordinary phase markers.
        if phase!='committed':
            need(record.get('id')==ident and record.get('phase')==phase and record.get('version')==1,'MAINTENANCE_PHASE_INVALID')
        else:
            need(record.get('version')==1 and record.get('request',{}).get('id')==ident,'MAINTENANCE_PHASE_INVALID')
    return r.digest({'wal':q.digest(wal) if wal is not None else None,
                     'legacy':q.digest(raw) if raw is not None else None,
                     'queued':{n:q.digest(b) for n,b in queued.items()},'phases':{n:q.digest(b) for n,b in phases.items()},'acks':{n:q.digest(b) for n,b in acks.items()}})


@contextlib.contextmanager
def hold(runtime, config_path, boot, *, existing_module):
    runtime=r.path_value(runtime)
    state,raw=r.capture(config_path)
    if state['kind']=='file':
        config=q.decode_json(raw)
        ctl=config.get('header',{}).get('ctl_file',str(runtime/'xbs.ctl'))
        need(ctl==str(runtime/'xbs.ctl'),'MAINTENANCE_CUSTOM_CONTROL_PATH_REQUIRES_REVIEW')
    else:
        need(state['kind']=='absent' and not existing_module,'MAINTENANCE_CONFIG_UNAVAILABLE')
    before=boot()
    # An existing installation without its canonical runtime cannot prove
    # that ownership records are absent. Fresh installs may initialize it.
    with r.parent(runtime) as (parent,name):
        try:
            fd=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
        except FileNotFoundError:
            need(not existing_module,'MAINTENANCE_RUNTIME_MISSING')
            try: os.mkdir(name,0o700,dir_fd=parent)
            except FileExistsError: pass
            os.fsync(parent)
            fd=os.open(name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
        locks=[]
        try:
            identity=private_dir(fd)
            for lock in LOCKS:
                f=os.open(lock,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=fd)
                locks.append((lock,f))
                s=os.fstat(f)
                need(stat.S_ISREG(s.st_mode) and s.st_uid==os.geteuid() and s.st_nlink==1 and stat.S_IMODE(s.st_mode)==0o600,'MAINTENANCE_LOCK_UNSAFE')
                try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError as exc: raise q.Refused('MAINTENANCE_RUNTIME_BUSY') from exc
            def check():
                s=os.stat(name,dir_fd=parent,follow_symlinks=False)
                need(stat.S_ISDIR(s.st_mode) and (s.st_dev,s.st_ino)==identity and boot()==before,'MAINTENANCE_RUNTIME_OR_BOOT_DRIFT')
                for lock,f in locks:
                    observed=os.stat(lock,dir_fd=fd,follow_symlinks=False);held=os.fstat(f)
                    need((observed.st_dev,observed.st_ino)==(held.st_dev,held.st_ino) and held.st_nlink==1,'MAINTENANCE_LOCK_DRIFT')
                need(r.capture(config_path)[0]==state,'MAINTENANCE_CONFIG_DRIFT')
                return inspect(fd)
            initial=check()
            need(check()==initial,'MAINTENANCE_EVIDENCE_CHANGED')
            yield
            need(check()==initial,'MAINTENANCE_EVIDENCE_CHANGED')
        finally:
            for _,f in reversed(locks):os.close(f)
            os.close(fd)
