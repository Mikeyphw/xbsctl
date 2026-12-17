#!/usr/bin/env python3
"""Read-only, source-bound physical lifecycle samples. Never installs, reboots or signals a device."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import os
from pathlib import Path
import re
import stat
import sys
import time

import r11a_readiness as q
import r11b_recovery as r
import r11c_device as c
import r11c_install as install

need = q.need
ACK = 'I_AUTHORIZE_READ_ONLY_XBS_LIFECYCLE_OBSERVATION'
SCHEMA = 'xbs-r11d-lifecycle/v1'
BUILTINS = ('boot', 'charging', 'screen_off', 'low_power', 'manual')
MODES = ('normal', 'paused', 'safe', 'recovery_required')
SUPERVISOR_STATES = ('starting', 'running', 'backoff', 'stopped', 'recovery_required', 'exhausted')
MAX_SAMPLES = 120


@contextlib.contextmanager
def readonly_vault(path):
    # Unlike recovery.vault(), never creates a lock or changes files.
    with r.directory(r.path_value(path)) as fd:
        st = os.fstat(fd)
        need(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700, 'PRIVATE_VAULT_REQUIRED')
        lock = os.open('lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            st = os.fstat(lock)
            need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.geteuid() and not st.st_mode & 0o077, 'VAULT_LOCK_UNSAFE')
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield fd
        finally:
            os.close(lock)


def candidate_context(path, backup, rehearsal, source, tree):
    with readonly_vault(path) as fd:
        m = r.load_backup(fd, backup)
        raw = r.read_at(fd, 'install-rehearsal.json')
        need(q.digest(raw) == rehearsal, 'REHEARSAL_DIGEST_DRIFT')
        plan = q.decode_json(raw)
        cand = plan['candidate']
        j = q.decode_json(r.read_at(fd, install.JOURNAL))
        need(plan['schema'] == 'xbs-r11c-install-rehearsal/v2' and plan['source'] == source == cand['source_sha'] and
             plan['tree'] == tree == cand['source_tree'] and plan['backup'] == backup and
             plan['inventory'] == r.digest(m['inventory']) and cand['scope'] == 'LIVE_PROVIDER_BYTES_ONLY' and
             cand['local_native_and_apk_tools_verified'] is True and plan['independent_recovery_confirmed'] is True,
             'CANDIDATE_CONTEXT_DRIFT')
        need(j['phase'] == 'installed' and j['intent']['source'] == source and j['intent']['tree'] == tree and
             j['intent']['backup'] == backup and j['intent']['rehearsal'] == rehearsal and
             j['approval'] == r.digest(j['intent']) and q.hash_value(j.get('postboot')), 'VERIFIED_INSTALLATION_REQUIRED')
        module = r.read_at(fd, 'candidate-module', q.MAX_ARCHIVE)
        need(q.digest(module) == plan['module'] == cand['module_sha256'], 'CANDIDATE_MODULE_DRIFT')
        files = install.module_identity(module)
        need(files['module.prop'] == cand['module_prop_sha256'] and
             files['runtime/arm64-v8a/runtime-manifest.json'] == cand['runtime_manifest_sha256'] and
             all(files['runtime/arm64-v8a/'+name] == cand['runtime_sha256'][name] for name in c.RUNTIME_NAMES), 'CANDIDATE_RUNTIME_DRIFT')
        return {'source': source, 'tree': tree, 'module_sha256': cand['module_sha256'],
                'daemon_sha256': cand['runtime_sha256']['XtremeBSd'], 'manager': m['inventory']['manager'],
                'manager_binary_sha256': j['intent']['before']['manager_binary'],
                'installation_approval_sha256': j['approval']}, files, {p:q.digest(b) for p,b in q.zip_members(module).items()}


def verify_module(identity, files, archive, *, root=r.MODULE_ROOT, manager_bins=c.MANAGER_BINS):
    obs = install.slot_observation(root, {'candidate': files}, archives={'candidate': archive})
    need(set(obs) == {'modules'} and install.booted({'slots':obs}, 'candidate') and not obs['modules']['disabled'], 'CANDIDATE_NOT_ACTIVE')
    binary = manager_bins[identity['manager']]
    st = r.capture(binary, bound=q.MAX_ARCHIVE)[0]
    need(st['kind'] == 'file' and st['uid'] == 0 and st['sha256'] == identity['manager_binary_sha256'], 'MANAGER_BINARY_DRIFT')


def read_small(path, limit=65536):
    # proc/sysfs can have a reported size of zero; bound actual read bytes.
    with open(path, 'rb') as handle:
        raw = handle.read(limit + 1)
    need(len(raw) <= limit, 'OBSERVATION_TOO_LARGE')
    return raw


def process_stat(pid, *, proc=Path('/proc')):
    need(type(pid) is int and 0 < pid <= 2**31-1, 'PROCESS_ID_INVALID')
    path = proc/str(pid)
    st = os.stat(path, follow_symlinks=False)
    need(stat.S_ISDIR(st.st_mode) and st.st_uid == 0, 'PROCESS_OWNER_DRIFT')
    raw = read_small(path/'stat', 8192).decode('ascii')
    end = raw.rfind(')')
    need(end > 0 and raw.startswith(str(pid)+' ('), 'PROCESS_STAT_INVALID')
    fields = raw[end+2:].split()  # field 3 onwards, comm may contain spaces/parentheses
    need(len(fields) >= 20 and fields[0] in ('R','S','D','T','t','I','Z','X','x') and fields[1].isdigit() and fields[19].isdigit(), 'PROCESS_STAT_INVALID')
    return {'parent':int(fields[1]), 'start':int(fields[19]), 'alive':fields[0] not in ('Z','X','x')}


def process_identity(pid, expected, boot, *, proc=Path('/proc'), cache=None):
    before = process_stat(pid, proc=proc)
    need(before['alive'], 'PROCESS_NOT_LIVE')
    # The only followed symlink is the kernel's /proc/<pid>/exe, checked
    # against the verified candidate bytes, never an arbitrary supplied path.
    with open(proc/str(pid)/'exe', 'rb') as handle:
        st = os.fstat(handle.fileno())
        need(stat.S_ISREG(st.st_mode) and 0 < st.st_size <= q.MAX_ARCHIVE, 'PROCESS_EXECUTABLE_UNSAFE')
        key = (boot,pid,before['start'],st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,expected)
        if cache is None or key not in cache:
            raw = handle.read(q.MAX_ARCHIVE+1)
            need(len(raw) == st.st_size and q.digest(raw) == expected, 'PROCESS_EXECUTABLE_DRIFT')
            after = os.fstat(handle.fileno())
            need((after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns) == key[3:8], 'PROCESS_EXECUTABLE_CHANGED')
            if cache is not None: cache.add(key)
    need(process_stat(pid, proc=proc) == before, 'PROCESS_CHANGED_DURING_SAMPLE')
    return {'identity_sha256':r.digest([boot,pid,before['start'],expected]), 'parent':before['parent']}


def sensors(*, read=read_small, run=c.run_read):
    battery = read('/sys/class/power_supply/battery/status',128).decode('ascii').strip().lower()
    level = read('/sys/class/power_supply/battery/capacity',128).decode('ascii').strip()
    wake = re.findall(r'(?m)^\s*mWakefulness=([^\r\n]+)$', run(['/system/bin/dumpsys','power']))
    need(battery in ('charging','full','discharging','not charging') and re.fullmatch(r'[0-9]{1,3}',level) and 0<=int(level)<=100 and len(wake)==1 and wake[0].strip() in ('Awake','Asleep'), 'SENSOR_OBSERVATION_UNKNOWN')
    return {'charging':battery in ('charging','full'), 'screen_off':wake[0].strip()=='Asleep', 'battery_percent':int(level)}


def runtime_snapshot(runtime, boot, expected, *, process=process_identity, cache=None):
    with r.directory(r.path_value(runtime)) as fd:
        st = os.fstat(fd)
        need(st.st_uid == os.geteuid() and not st.st_mode & 0o022, 'RUNTIME_DIRECTORY_UNSAFE')
        def get(name, bound):
            try: return r.read_at(fd,name,bound)
            except FileNotFoundError: return None
        raw = get('supervisor_v1.json',4096)
        wal = get('daemon_state_v1.json',8<<20)
        boot_raw = get('boot_once_v1.json',4096)
        result = {'supervisor_state':'not_observed','launch_attempts':0,'daemon_identity_sha256':None,'supervisor_identity_sha256':None,
                  'runtime_mode':None,'journal_sha256':q.digest(wal) if wal else None,'journal_entries':0,
                  'active_builtins':[], 'custom_active_count':0, 'automatic_owned':[], 'boot_receipt_state':None}
        if raw:
            data = q.decode_json(raw)
            need(data['version']==1 and q.hash_value(data['boot_sha256']) and data['state'] in SUPERVISOR_STATES and type(data['attempts']) is int and 1<=data['attempts']<=5,
                 'SUPERVISOR_RECEIPT_INVALID')
            if data['boot_sha256']==boot:
                result.update(supervisor_state=data['state'],launch_attempts=data['attempts'])
                if data['state']=='running':
                    try:
                        parent=process(data['supervisor_pid'],expected,boot,cache=cache)
                        child=process(data['child_pid'],expected,boot,cache=cache)
                        need(child['parent']==data['supervisor_pid'] and data['child_pid']!=data['supervisor_pid'],'DAEMON_PARENT_DRIFT')
                        result.update(daemon_identity_sha256=child['identity_sha256'],supervisor_identity_sha256=parent['identity_sha256'])
                    except (FileNotFoundError,ProcessLookupError):
                        result['supervisor_state']='child_not_observed'
            else: result['supervisor_state']='prior_boot_receipt'
        if wal:
            data=q.decode_json(wal)
            active=data['active'];original=data['original'];owned=data.get('automatic_owned',[])
            need(data['version']==1 and data['mode'] in MODES and isinstance(active,list) and all(isinstance(x,str) for x in active) and len(set(active))==len(active) and isinstance(original,dict) and isinstance(owned,list) and set(owned)<=set(active) & set(BUILTINS),'WAL_SCHEMA_INVALID')
            result.update(runtime_mode=data['mode'],journal_entries=len(original),active_builtins=sorted(set(active)&set(BUILTINS)),custom_active_count=len(set(active)-set(BUILTINS)),automatic_owned=sorted(set(owned)))
        if boot_raw:
            data=q.decode_json(boot_raw)
            need(data['version']==1 and isinstance(data['boot_id'],str) and data['state'] in ('intended','applied'),'BOOT_RECEIPT_INVALID')
            if q.digest(data['boot_id'].encode())==boot:result['boot_receipt_state']=data['state']
        need((raw,wal,boot_raw)==(get('supervisor_v1.json',4096),get('daemon_state_v1.json',8<<20),get('boot_once_v1.json',4096)),'RUNTIME_CHANGED_DURING_SAMPLE')
        return result


def collect(identity, runtime, count, interval, *, boot=r.boot_digest, observe=sensors, snapshot=runtime_snapshot, clock=time.time, sleep=time.sleep):
    need(type(count) is int and 1<=count<=MAX_SAMPLES and type(interval) is int and 2<=interval<=30,'OBSERVATION_BOUNDS_INVALID')
    start=boot();rows=[];cache=set()
    for i in range(count):
        need(boot()==start,'BOOT_CHANGED_DURING_CAPTURE')
        row={'sequence':i,'utc_unix_ms':int(clock()*1000)}
        try:row['sensors']=observe()
        except (q.Refused,OSError,ValueError):row['sensors']=None
        try:row['runtime']=snapshot(runtime,start,identity['daemon_sha256'],cache=cache)
        except (q.Refused,OSError,ValueError,KeyError,TypeError):row['runtime']=None
        need(boot()==start,'BOOT_CHANGED_DURING_CAPTURE')
        rows.append(row)
        if i+1<count:sleep(interval)
    report={'schema':SCHEMA,'identity':identity,'boot_sha256':start,'samples':rows,'read_only':True,'physical_qualified':False}
    return report|{'report_sha256':r.digest(report)}


def compare(reports):
    need(1<=len(reports)<=32,'REPORT_COUNT_INVALID')
    prev=None; previous_boot=None; identity=None; changes=[]; last_time=-1; unknown=0
    for report in reports:
        body={k:v for k,v in report.items() if k!='report_sha256'}
        need(body['schema']==SCHEMA and body['read_only'] is True and body['physical_qualified'] is False and r.digest(body)==report['report_sha256'] and q.hash_value(body['boot_sha256']),'REPORT_IDENTITY_INVALID')
        need(identity is None or identity==body['identity'],'REPORT_CANDIDATE_DRIFT');identity=body['identity']
        rows=body['samples'];need(isinstance(rows,list) and 1<=len(rows)<=MAX_SAMPLES,'REPORT_SAMPLE_ROSTER_INVALID')
        for i,row in enumerate(rows):
            need(row['sequence']==i and type(row['utc_unix_ms']) is int and row['utc_unix_ms']>last_time,'REPORT_TIME_ORDER_INVALID');last_time=row['utc_unix_ms']
            s=row['sensors'];rt=row['runtime'];b=body['boot_sha256']
            if previous_boot is not None and b!=previous_boot:
                changes.append({'kind':'boot_identity_changed','utc_unix_ms':last_time});prev=None
            previous_boot=b
            if s is None or rt is None:unknown+=1;prev=None;continue
            need(type(s['charging']) is bool and type(s['screen_off']) is bool and type(s['battery_percent']) is int and 0<=s['battery_percent']<=100,'REPORT_SENSOR_INVALID')
            need(rt['daemon_identity_sha256'] is None or q.hash_value(rt['daemon_identity_sha256']),'REPORT_PROCESS_INVALID')
            if prev is not None:
                for key in ('charging','screen_off'):
                    if prev['sensors'][key]!=s[key]:changes.append({'kind':key+'_changed','utc_unix_ms':last_time,'observed':s[key]})
                old=prev['runtime']['daemon_identity_sha256'];new=rt['daemon_identity_sha256']
                if old!=new:changes.append({'kind':'daemon_identity_changed','utc_unix_ms':last_time,'present':new is not None})
            prev=row
    return {'schema':'xbs-r11d-observation-comparison/v1','identity':identity,'observed_transitions':changes,'incomplete_samples':unknown,'physical_qualified':False,'causal_effects_verified':False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--compare',type=Path,action='append',default=[])
    p.add_argument('--repo',type=Path,default=Path(__file__).resolve().parents[2]);p.add_argument('--source');p.add_argument('--ack');p.add_argument('--vault',type=Path);p.add_argument('--backup-sha256');p.add_argument('--rehearsal-sha256');p.add_argument('--runtime',type=Path,default=Path('/data/local/tmp/XtremeBS'));p.add_argument('--samples',type=int,default=1);p.add_argument('--interval',type=int,default=3)
    args=p.parse_args()
    try:
        if args.compare:result=compare([q.decode_json(q.regular_bytes(f,8<<20)) for f in args.compare])
        else:
            need(args.ack==ACK and os.geteuid()==0 and all((args.source,args.vault,args.backup_sha256,args.rehearsal_sha256)),'EXPLICIT_READ_ONLY_DEVICE_CONSENT_REQUIRED')
            tree,_=q.verified_local_source(args.repo,args.source)
            props={k:c.run_read([c.GETPROP,k]) for k in c.PROPERTIES}
            need(props[c.PROPERTIES[0]]=='36' and props[c.PROPERTIES[1]]=='arm64-v8a' and all(props[k] in ('','0') for k in c.PROPERTIES[2:]) and c.run_read([c.GETPROP,'sys.boot_completed'])=='1','PHYSICAL_COMPLETED_BOOT_REQUIRED')
            identity,files,archive=candidate_context(args.vault,args.backup_sha256,args.rehearsal_sha256,args.source,tree)
            verify_module(identity,files,archive)
            result=collect(identity,args.runtime,args.samples,args.interval)
            verify_module(identity,files,archive)
            need(result['boot_sha256']==r.boot_digest(),'BOOT_CHANGED_DURING_CAPTURE')
            need(candidate_context(args.vault,args.backup_sha256,args.rehearsal_sha256,args.source,tree)[0]==identity,'INSTALLATION_CHANGED_DURING_CAPTURE')
        print(r.canonical(result).decode());return 0
    except (q.Refused,OSError,ValueError,KeyError,TypeError,OverflowError) as exc:
        print('R11D_REFUSED '+(str(exc) if isinstance(exc,q.Refused) else 'INVALID_OR_UNAVAILABLE_INPUT'),file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
