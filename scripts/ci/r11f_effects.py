#!/usr/bin/env python3
"""Read-only RD-011 evidence for one owned process or forced Doze transition."""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import re
import sys
import time

import r11a_readiness as q
import r11b_recovery as r
import r11c_device as c
import r11d_lifecycle as d

need = q.need
ACK = 'I_AUTHORIZE_READ_ONLY_XBS_EFFECT_OBSERVATION'
SCHEMA = 'xbs-r11f-effect-observation/v1'


def read_wal(runtime):
    with r.directory(r.path_value(runtime)) as fd:
        st = os.fstat(fd)
        need(st.st_uid == os.geteuid() and not st.st_mode & 0o022, 'RUNTIME_DIRECTORY_UNSAFE')
        try:
            raw = r.read_at(fd, 'daemon_state_v1.json', 8 << 20)
        except FileNotFoundError:
            return None, {}
        data = q.decode_json(raw)
        need(data['version'] == 1 and isinstance(data['original'], dict) and all(type(k) is str and type(v) is str for k, v in data['original'].items()), 'WAL_SCHEMA_INVALID')
        return q.digest(raw), data['original']


def proc_nice(pid, expected, boot, *, proc=Path('/proc')):
    first = d.process_identity(pid, expected, boot, proc=proc)
    before = d.process_stat(pid, proc=proc)
    raw = d.read_small(proc/str(pid)/'stat', 8192).decode('ascii')
    fields = raw[raw.rfind(')')+2:].split()
    need(raw.startswith(str(pid)+' (') and len(fields) >= 20 and re.fullmatch(r'-?(?:0|[1-9][0-9]*)', fields[16]) and -20 <= int(fields[16]) <= 19 and int(fields[19]) == before['start'], 'NICE_OBSERVATION_INVALID')
    need(d.process_identity(pid, expected, boot, proc=proc) == first and d.process_stat(pid, proc=proc) == before, 'PROCESS_CHANGED_DURING_SAMPLE')
    return first['identity_sha256'], before['start'], int(fields[16])


def sample(identity, runtime, family, *, pid=None, executable=None, boot=r.boot_digest, wal=read_wal, process=proc_nice, run=c.run_read, clock=time.time):
    need(family in ('owned-process','owned-doze'), 'EFFECT_FAMILY_INVALID')
    start=boot(); need(q.hash_value(start), 'BOOT_ID_INVALID')
    digest, original=wal(runtime)
    if family=='owned-process':
        need(type(pid) is int and 0<pid<=2**31-1 and q.hash_value(executable), 'OWNED_FIXTURE_IDENTITY_REQUIRED')
        subject,ticks,value=process(pid,executable,start)
        key=f'nice:{pid}@{ticks}'
        record=original.get(key)
        if record is not None:
            parts=record.split(':')
            need(len(parts)==3 and parts[2]==start and all(re.fullmatch(r'-?(?:0|[1-9][0-9]*)',x) and -20<=int(x)<=19 for x in parts[:2]), 'NICE_JOURNAL_UNVERIFIED')
            owned={'preimage':int(parts[0]),'target':int(parts[1])}
        else: owned=None
        need(process(pid,executable,start)==(subject,ticks,value),'PROCESS_CHANGED_DURING_SAMPLE')
    else:
        need(pid is None and executable is None,'UNEXPECTED_FIXTURE_IDENTITY')
        subject=None;key='doze:owned'
        raw=run(['/system/bin/dumpsys','deviceidle','get','force']).strip()
        need(raw in ('true','false'),'DOZE_OBSERVATION_INVALID')
        value=raw=='true';record=original.get(key)
        need(record is None or record=='unforce:'+start,'DOZE_JOURNAL_UNVERIFIED')
        owned={'preimage':False,'target':True} if record is not None else None
        need(run(['/system/bin/dumpsys','deviceidle','get','force']).strip()==raw,'DOZE_CHANGED_DURING_SAMPLE')
    need(wal(runtime)==(digest,original) and boot()==start,'STATE_CHANGED_DURING_SAMPLE')
    body={'schema':SCHEMA,'candidate':identity,'family':family,'subject_sha256':subject,'boot_sha256':start,'utc_unix_ms':int(clock()*1000),'value':value,'owned':owned,'journal_sha256':digest,'other_journal_sha256':r.digest({k:v for k,v in original.items() if k!=key}),'read_only':True,'physical_qualified':False}
    return body|{'report_sha256':r.digest(body)}


def compare(reports):
    need(len(reports)==3,'EXACTLY_THREE_OBSERVATIONS_REQUIRED')
    bodies=[]
    for report in reports:
        body={k:v for k,v in report.items() if k!='report_sha256'}
        need(body['schema']==SCHEMA and r.digest(body)==report['report_sha256'] and body['read_only'] is True and body['physical_qualified'] is False,'REPORT_INTEGRITY_INVALID')
        need(q.hash_value(body['boot_sha256']) and q.hash_value(body['other_journal_sha256']) and body['family'] in ('owned-process','owned-doze') and type(body['utc_unix_ms']) is int,'REPORT_SCHEMA_INVALID')
        if body['family']=='owned-process':need(q.hash_value(body['subject_sha256']) and type(body['value']) is int and -20<=body['value']<=19,'PROCESS_REPORT_INVALID')
        else:need(body['subject_sha256'] is None and type(body['value']) is bool,'DOZE_REPORT_INVALID')
        bodies.append(body)
    before,active,restored=bodies
    for key in ('candidate','family','subject_sha256','boot_sha256','other_journal_sha256'):
        need(before[key]==active[key]==restored[key],'OBSERVATION_IDENTITY_OR_PEER_JOURNAL_DRIFT')
    need(before['utc_unix_ms']<active['utc_unix_ms']<restored['utc_unix_ms'] and restored['utc_unix_ms']-before['utc_unix_ms']<=120000,'OBSERVATION_WINDOW_INVALID')
    need(before['owned'] is None and restored['owned'] is None and active['owned']=={'preimage':before['value'],'target':active['value']} and active['value']!=before['value'] and restored['value']==before['value'],'RESTORATION_NOT_OBSERVED')
    return {'schema':'xbs-r11f-effect-comparison/v1','candidate':before['candidate'],'family':before['family'],'report_sha256':[x['report_sha256'] for x in reports],'owned_transition_observed':True,'original_value_restored':True,'peer_journal_unchanged':True,'physical_qualified':False,'causal_effects_verified':False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--compare',type=Path,nargs=3);p.add_argument('--repo',type=Path,default=Path(__file__).resolve().parents[2]);p.add_argument('--source');p.add_argument('--ack');p.add_argument('--vault',type=Path);p.add_argument('--backup-sha256');p.add_argument('--rehearsal-sha256');p.add_argument('--runtime',type=Path,default=Path('/data/local/tmp/XtremeBS'));p.add_argument('--family',choices=('owned-process','owned-doze'));p.add_argument('--pid',type=int);p.add_argument('--executable-sha256')
    a=p.parse_args()
    try:
        if a.compare: result=compare([q.decode_json(q.regular_bytes(x,65536)) for x in a.compare])
        else:
            need(a.ack==ACK and os.geteuid()==0 and all((a.source,a.vault,a.backup_sha256,a.rehearsal_sha256,a.family)),'EXPLICIT_READ_ONLY_EFFECT_CONSENT_REQUIRED')
            tree,_=q.verified_local_source(a.repo,a.source)
            props={k:c.run_read([c.GETPROP,k]) for k in c.PROPERTIES}
            need(props[c.PROPERTIES[0]]=='36' and props[c.PROPERTIES[1]]=='arm64-v8a' and all(props[k] in ('','0') for k in c.PROPERTIES[2:]) and c.run_read([c.GETPROP,'sys.boot_completed'])=='1','PHYSICAL_COMPLETED_BOOT_REQUIRED')
            ident,files,archive=d.candidate_context(a.vault,a.backup_sha256,a.rehearsal_sha256,a.source,tree)
            d.verify_module(ident,files,archive)
            result=sample(ident,a.runtime,a.family,pid=a.pid,executable=a.executable_sha256)
            d.verify_module(ident,files,archive)
            need(result['boot_sha256']==r.boot_digest() and d.candidate_context(a.vault,a.backup_sha256,a.rehearsal_sha256,a.source,tree)[0]==ident,'INSTALLATION_CHANGED_DURING_CAPTURE')
        print(r.canonical(result).decode());return 0
    except (q.Refused,OSError,ValueError,KeyError,TypeError,OverflowError) as exc:
        print('R11F_REFUSED '+(str(exc) if isinstance(exc,q.Refused) else 'INVALID_OR_UNAVAILABLE_INPUT'),file=sys.stderr);return 2

if __name__=='__main__':raise SystemExit(main())
