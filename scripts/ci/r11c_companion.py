"""Bounded companion rollback evidence: Android owns CE/DE snapshots and restore.

Prefer native Android rollback. The explicit vault fallback restores only the
verified same-installation, app-owned persistent files with the app disabled in
all affected profiles. Keystore keys are never copied or modified.
"""
from __future__ import annotations
import os
import contextlib
from pathlib import Path
import re
import sqlite3
import tempfile

import r11a_readiness as q
import r11b_recovery as r
import r11c_device as c

need=q.need
AM='/system/bin/am'
DUMPSYS='/system/bin/dumpsys'
DATA_ROOTS=(Path('/data/user'),Path('/data/user_de'))
PERSISTENT=('databases','shared_prefs','files','no_backup')
MAX_DATA=64*1024*1024
MAX_NODES=2048


def user_ids(read):
    lines=read([c.PM,'list','users']).splitlines()
    need(lines and lines[0].strip()=='Users:', 'PM_USER_ROSTER_INVALID')
    rows=[]
    for line in lines[1:]:
        match=re.fullmatch(r'\s*UserInfo\{([0-9]+):.*:[0-9a-fA-F]+\}(?:\s+running)?\s*',line)
        need(match is not None,'PM_USER_ROSTER_INVALID')
        rows.append(str(int(match[1])))
    need('0' in rows and len(rows)==len(set(rows))<=128,'PM_USER_ROSTER_INVALID')
    return sorted(rows,key=int)


def listed(read,user,*,retained=False):
    out=read([c.PM,'list','packages']+(['-u'] if retained else [])+['--user',user,q.PKG])
    lines=out.splitlines()
    need(all(x.startswith('package:') and q.PACKAGE.fullmatch(x[8:]) for x in lines),'PM_PACKAGE_LIST_INVALID')
    need(lines.count('package:'+q.PKG)<=1,'PM_PACKAGE_DUPLICATE')
    return 'package:'+q.PKG in lines


def roster(read,verifier):
    users=user_ids(read); result={}
    for user in users:
        installed=listed(read,user)
        retained=listed(read,user,retained=True)
        # -u also lists globally known packages for uninstalled users; record
        # this fact but do not equate it with actual private-data presence.
        need(not installed or retained,'PM_PACKAGE_USER_DRIFT')
        identity=c.installed_package(q.PKG,verifier,run=read,monolithic=True,user=user) if installed else None
        uid=None; enabled=None
        if installed:
            uid_rows=read([c.PM,'list','packages','-U','--user',user,q.PKG]).splitlines()
            matches=[m for x in uid_rows if (m:=re.fullmatch(r'package:'+re.escape(q.PKG)+r' uid:([0-9]+)',x))]
            need(len(matches)==1,'COMPANION_USER_UID_UNVERIFIED')
            uid=int(matches[0][1]);need(uid//100000==int(user) and 10000<=uid%100000<20000,'COMPANION_USER_UID_INVALID')
            enabled_rows=read([c.PM,'list','packages','-e','--user',user,q.PKG]).splitlines()
            disabled_rows=read([c.PM,'list','packages','-d','--user',user,q.PKG]).splitlines()
            enabled='package:'+q.PKG in enabled_rows
            need(enabled!=('package:'+q.PKG in disabled_rows),'COMPANION_USER_ENABLE_STATE_UNVERIFIED')
        result[user]={'installed':installed,'known':retained,'apk':identity,'uid':uid,'enabled':enabled}
    need(user_ids(read)==users and all(listed(read,u)==v['installed'] and listed(read,u,retained=True)==v['known'] for u,v in result.items()),'PM_USER_ROSTER_DRIFT')
    identities=[v['apk'] for v in result.values() if v['installed']]
    need(not identities or all(x==identities[0] for x in identities),'CROSS_USER_APK_IDENTITY_DRIFT')
    return result


def installed_users(rows):
    return sorted((u for u,v in rows.items() if v['installed']),key=int)


def require_users(before,now,apk,*,frozen=False):
    need(set(before)==set(now),'ANDROID_USER_ROSTER_DRIFT')
    expected=installed_users(before)
    if not expected and apk is not None:expected=['0']
    need(installed_users(now)==expected,'ANDROID_PACKAGE_MEMBERSHIP_DRIFT')
    need(all(now[u]['apk']==apk for u in expected),'ANDROID_PACKAGE_CODE_DRIFT')
    need(all(now[u]['uid']==before[u]['uid'] and (now[u]['enabled']==before[u]['enabled'] or frozen and now[u]['enabled'] is False) for u in installed_users(before)),'ANDROID_PACKAGE_UID_OR_ENABLE_STATE_DRIFT')


def rollback_records(read):
    # Android 16's dumpsys rollback emits one numeric block per rollback;
    # reject XBS in any unrecognized, staged or multi-package record.
    out=read([DUMPSYS,'rollback'])
    # The service appends watchdog health diagnostics even when no rollback
    # exists. They are not rollback records and may mention this package.
    out=re.split(r'(?m)^Package Watchdog status\s*$',out,maxsplit=1)[0].strip()
    live,sep,history=out.partition('Historical rollbacks:')
    need(not live.strip() or re.match(r'\s*[0-9]+:',live),'ROLLBACK_SERVICE_UNAVAILABLE')
    out=live
    # Historical deleted records are never a live rollback selection. IDs
    # from committed live records remain bound to the transaction.

    records=[]
    blocks=re.split(r'(?m)^\s*([0-9]+):\s*$',out)
    need(q.PKG not in blocks[0],'ROLLBACK_OUTPUT_UNRECOGNIZED')
    for i in range(1,len(blocks),2):
        text=blocks[i+1]
        if q.PKG not in text:continue
        states=re.findall(r'(?m)^\s*-state:\s*(available|committed|enabling|deleted)\s*$',text)
        section=re.search(r'(?m)^\s*-packages:\s*$([\s\S]*?)(?=^\s*-[A-Za-z]|\Z)',text)
        members=section[1].strip().splitlines() if section else []
        rows=[re.fullmatch(r'\s*([A-Za-z][\w.]*)\s+(\d+)\s+->\s+(\d+)\s+\[(\d+)\]\s*',x) for x in members]
        staged=re.findall(r'(?m)^\s*-isStaged:\s*(true|false)\s*$',text)
        impact=re.findall(r'(?m)^\s*-rollbackImpactLevel:\s*(\d+)\s*$',text)
        need(len(states)==1 and len(rows)==1 and rows[0] and rows[0][1]==q.PKG and '-stagedSessionId:' not in text and staged==['false'] and len(impact)==1,'ROLLBACK_RECORD_UNSAFE')
        _,new,old,policy=rows[0].groups()
        records.append({'id':int(blocks[i]),'state':states[0],'from':int(new),'to':int(old),'policy':int(policy),'impact':int(impact[0])})
    need(len({x['id'] for x in records})==len(records),'ROLLBACK_RECORD_DUPLICATE')
    return sorted(records,key=lambda x:x['id'])


def exact_record(records,before_ids,new,old,*,state='available',rollback_id=None):
    matches=[x for x in records if x['id'] not in before_ids and x['state']==state and x['from']==new['version_code'] and x['to']==old['version_code'] and x['policy']==0 and x.get('impact')==2 and (rollback_id is None or x['id']==rollback_id)]
    need(len(matches)==1,'DATA_RESTORING_ROLLBACK_NOT_VERIFIED')
    if state=='available':
        need([x for x in records if x['state']=='available']==matches,'ROLLBACK_SELECTION_AMBIGUOUS')
    return matches[0]


def require_unlocked(read,users):
    for user in users:
        need(read([AM,'get-started-user-state',user])=='RUNNING_UNLOCKED','COMPANION_USER_NOT_UNLOCKED')


def package_root(base,user):
    # Android's owner CE path may be the platform-created /data/user/0 alias
    # for /data/data. Admit only that precise alias; never arbitrary symlinks.
    path=base/user
    if base==DATA_ROOTS[0] and user=='0' and path.is_symlink():
        need(path.resolve(strict=True)==Path('/data/data'),'OWNER_CE_ALIAS_DRIFT')
        path=Path('/data/data')
    return path/q.PKG


def check_uninstalled_data(rows,read,*,roots=DATA_ROOTS):
    for user,info in rows.items():
        if not info['installed'] and info['known']:
            require_unlocked(read,[user])
            need(all(r.capture(package_root(base,user))[0]['kind']=='absent' for base in roots),'COMPANION_RETAINED_PROFILE_DATA_REQUIRES_REVIEW')


def snapshot(users,read,*,roots=DATA_ROOTS,backup_fd=None,temp_root=None,raw_rows=False):
    """Hash persisted files, including SQLite WAL, never live database contents.

    Exclude only transient sqlite SHM and Android caches. Copy the Room DB and
    WAL into a private temporary directory to check integrity/schema offline.
    The original bytes are never modified or exported. Both passes must agree.
    """
    require_unlocked(read,users)
    def walk(store=False):
        rows={}; dbs={}; total=0; count=0
        for user in users:
            for kind,base in zip(('ce','de'),roots):
                top=package_root(base,user)
                top_state=r.capture(top)[0]
                need(top_state['kind'] in ('absent','dir'),'COMPANION_DATA_ROOT_UNSAFE')
                leaves=set(PERSISTENT)
                if top_state['kind']=='dir':
                    with r.directory(top) as fd:
                        leaves.update(set(os.listdir(fd))-{'cache','code_cache','lib'})
                for leaf in sorted(leaves):
                    need(leaf not in ('.','..') and not any(ord(ch)<32 for ch in leaf),'COMPANION_DATA_PATH_INVALID')
                    def scan(path,rel):
                        need(rel.count('/')<=32,'COMPANION_DATA_DEPTH_LIMIT')
                        nonlocal total,count
                        count+=1;need(count<=MAX_NODES,'COMPANION_DATA_ITEM_LIMIT')
                        state,raw=r.capture(path,bound=MAX_DATA)
                        key=f'{user}/{kind}/{rel}'
                        if state['kind']=='file':
                            total+=state['size'];need(total<=MAX_DATA,'COMPANION_DATA_SIZE_LIMIT')
                            # SQLite shared memory is a derived index, never a
                            # persisted database or a valid rollback identity.
                            if not raw_rows and leaf=='databases' and path.name.endswith('-shm'):return
                            if store:
                                name='companion-blob-'+state['sha256']
                                try:existing=r.read_at(backup_fd,name,MAX_DATA)
                                except FileNotFoundError:r.atomic_at(backup_fd,name,raw)
                                else:need(existing==raw,'COMPANION_BACKUP_BLOB_DRIFT')
                            if not raw_rows and leaf=='databases' and path.name in ('xbs_history.db','xbs_history.db-wal','xbs_history.db-journal'):
                                dbs.setdefault((user,kind),{})[path.name]=raw
                        rows[key]=state
                        if state['kind']=='dir':
                            with r.directory(path) as fd:
                                for name in sorted(os.listdir(fd)):
                                    need(name not in ('.','..') and not any(ord(ch)<32 for ch in name),'COMPANION_DATA_PATH_INVALID')
                                    scan(path/name,rel+'/'+name)
                    scan(top/leaf,leaf)
        # Verify Room's actual database (including WAL if present); don't
        # assume the currently installed APK's source schema is the old schema.
        schemas={}
        for (user,kind),files in dbs.items():
            need('xbs_history.db' in files,'COMPANION_DATABASE_ORPHAN_JOURNAL')
            try:
                with tempfile.TemporaryDirectory(prefix='xbs-room-check-',dir=temp_root) as d:
                    p=Path(d)/'xbs_history.db'
                    for name,data in files.items():
                        f=Path(d)/name;f.write_bytes(data);f.chmod(0o600)
                    with contextlib.closing(sqlite3.connect(str(p))) as db:
                        need(db.execute('PRAGMA quick_check').fetchall()==[('ok',)],'COMPANION_DATABASE_INTEGRITY_FAILED')
                        schemas[f'{user}/{kind}']=db.execute('PRAGMA user_version').fetchone()[0]
            except sqlite3.Error as exc:raise q.Refused('COMPANION_DATABASE_INTEGRITY_FAILED') from exc
        return rows,{'files':r.digest(rows),'room_schema_versions':schemas,'file_count':len(rows)}
    rows,first=walk(store=backup_fd is not None);need(walk()==(rows,first),'COMPANION_PRIVATE_DATA_CHANGED_DURING_READ')
    require_unlocked(read,users)
    if raw_rows:
        need(backup_fd is None,'RAW_COMPANION_BACKUP_REFUSED')
        return {key:value for key,value in rows.items() if value['kind']!='absent'}
    if backup_fd is not None:
        manifest={'schema':'xbs-companion-data/v1','users':users,'records':rows,'snapshot':first}
        raw=r.canonical(manifest);need(len(raw)<=r.MAX_MANIFEST,'COMPANION_BACKUP_MANIFEST_LIMIT')
        try:existing=r.read_at(backup_fd,'companion-data.json')
        except FileNotFoundError:r.atomic_at(backup_fd,'companion-data.json',raw)
        else:need(existing==raw,'COMPANION_BACKUP_MANIFEST_DRIFT')
        verify_backup(backup_fd,users,first)
    return first


def verify_backup(fd,users,expected):
    manifest=q.decode_json(r.read_at(fd,'companion-data.json'))
    need(manifest['schema']=='xbs-companion-data/v1' and manifest['users']==users and manifest['snapshot']==expected and r.digest(manifest['records'])==expected['files'] and len(manifest['records'])==expected['file_count']<=MAX_NODES,'COMPANION_BACKUP_MANIFEST_DRIFT')
    total=0
    for state in manifest['records'].values():
        need(state['kind'] in ('file','dir','absent'),'COMPANION_BACKUP_KIND_INVALID')
        if state['kind']=='file':
            need(q.hash_value(state['sha256']),'COMPANION_BACKUP_BLOB_DRIFT')
            data=r.read_at(fd,'companion-blob-'+state['sha256'],MAX_DATA)
            total+=len(data)
            need(q.digest(data)==state['sha256'] and len(data)==state['size'] and total<=MAX_DATA,'COMPANION_BACKUP_BLOB_DRIFT')
    return manifest


# Android PackageManager's per-user enabled setting distinguishes default,
# explicitly enabled, disabled, disabled-user and disabled-until-used.
ENABLE_COMMANDS={0:'default-state',1:'enable',2:'disable',3:'disable-user',4:'disable-until-used'}


def package_settings(read,users):
    output=read([DUMPSYS,'package',q.PKG]);rows={}
    for line in output.splitlines():
        m=re.match(r'\s*User (\d+):\s+(.*)$',line)
        if not m or m[1] not in users:continue
        fields={}
        for k in ('installed','stopped','enabled'):
            matches=re.findall(r'(?:^|\s)'+k+r'=([^\s]+)',m[2])
            need(len(matches)==1,'COMPANION_USER_SETTINGS_UNVERIFIED')
            fields[k]=matches[0]
        need(m[1] not in rows and fields['installed']=='true' and fields['stopped'] in ('true','false') and fields['enabled'] in ('0','1','2','3','4'),'COMPANION_USER_SETTINGS_UNVERIFIED')
        rows[m[1]]={'enabled':int(fields['enabled']),'stopped':fields['stopped']=='true'}
    need(set(rows)==set(users),'COMPANION_USER_SETTINGS_UNVERIFIED')
    return rows


def enabled_settings(read,users):
    return {u:v['enabled'] for u,v in package_settings(read,users).items()}


def set_enabled(mutate,read,user,setting):
    need(setting in ENABLE_COMMANDS,'COMPANION_ENABLE_SETTING_INVALID')
    # Exit status is not the postcondition. The next read verifies the exact
    # package setting; a killed command which already committed is reconciled.
    mutate([c.PM,ENABLE_COMMANDS[setting],'--user',user,q.PKG])
    need(enabled_settings(read,[user])[user]==setting,'COMPANION_ENABLE_SETTING_NOT_OBSERVED')


def require_frozen(read,users):
    require_unlocked(read,users)
    need(all(v=={'enabled':3,'stopped':True} for v in package_settings(read,users).values()),'COMPANION_NOT_FROZEN')


def data_path(key,users,roots):
    parts=key.split('/')
    need(len(parts)>=3 and parts[0] in users and parts[1] in ('ce','de') and parts[2] not in ('cache','code_cache','lib') and all(p not in ('','.','..') and not any(ord(ch)<32 for ch in p) for p in parts),'COMPANION_RESTORE_PATH_INVALID')
    return package_root(roots[('ce','de').index(parts[1])],parts[0]).joinpath(*parts[2:])


def root_identities(users,roots,uids):
    out={}
    for user in users:
        for kind,base in zip(('ce','de'),roots):
            top=package_root(base,user)
            try:
                with r.directory(top) as d:
                    st=os.fstat(d)
                    need(st.st_uid==uids[user],'COMPANION_SANDBOX_OWNER_DRIFT')
                    out[user+'/'+kind]={'device':st.st_dev,'inode':st.st_ino,'uid':st.st_uid}
            except FileNotFoundError:out[user+'/'+kind]=None
    return out


def owned_state(key,value,uids):
    user=key.split('/')[0]
    need(value['kind'] in ('file','dir') and value['uid']==uids[user] and not value['mode']&0o7000 and 'security.capability' not in (value['xattrs'] or {}),'COMPANION_RESTORE_UNOWNED_DATA')


def restore_plan(fd,users,expected,read,*,roots,uids,transaction):
    """An immutable, observation-bound plan; no sandbox writes here."""
    old=verify_backup(fd,users,expected)
    target={k:v for k,v in old['records'].items() if v['kind']!='absent'}
    before=snapshot(users,read,roots=roots,raw_rows=True)
    ids=root_identities(users,roots,uids)
    for rows in (target,before):
        for key,value in rows.items():
            data_path(key,users,roots);owned_state(key,value,uids)
            need(ids['/'.join(key.split('/')[:2])] is not None,'COMPANION_SANDBOX_ROOT_MISSING')
    # Delete children before parents; replace type-conflicting nodes explicitly.
    # Only the exact approved candidate-only nodes may be removed, never caches,
    # code, keystore data, another package or an unobserved child.
    absent={'kind':'absent'};ops=[];projected=dict(before)
    def add(key,want):
        previous=projected.get(key,absent)
        if previous==want:return
        op={'key':key,'before':previous,'target':want}
        op['temp']='.xbs-recovery-'+r.digest({'transaction':transaction,'key':key,'index':len(ops)})[:32]
        ops.append(op)
        if want==absent:projected.pop(key,None)
        else:projected[key]=want
    for key in sorted(before,key=lambda k:(-k.count('/'),k)):
        if key not in target or before[key]['kind']!=target[key]['kind']:add(key,absent)
    # Existing directory metadata last (children do not alter tracked metadata).
    for key in sorted(target,key=lambda k:(k.count('/'),k)):
        if target[key]['kind']=='dir' and key not in projected:add(key,target[key])
    for key in sorted(target):
        if target[key]['kind']=='file':add(key,target[key])
    for key in sorted(target,key=lambda k:(-k.count('/'),k)):
        if target[key]['kind']=='dir':add(key,target[key])
    need(projected==target and len(ops)<=2*MAX_NODES,'COMPANION_RESTORE_PLAN_INVALID')
    for op in ops:
        p=data_path(op['key'],users,roots)
        try:temp=r.capture(p.parent/op['temp'])[0]
        except NotADirectoryError:temp=absent
        need(temp==absent,'COMPANION_RESTORE_TEMP_COLLISION')
    plan={'schema':'xbs-companion-vault-restore/v1','transaction':transaction,'users':users,'uids':uids,'roots':ids,'before':before,'target':expected,'ops':ops,'enabled':enabled_settings(read,users)}
    need(len(r.canonical(plan))<=r.MAX_MANIFEST//2,'COMPANION_RESTORE_PLAN_LIMIT')
    return plan


def downgrade_allowed(read, current, previous):
    """Never try to bypass the platform's release downgrade policy."""
    if previous['version_code'] >= current['version_code']:
        return
    flags=re.findall(r'(?m)^\s*(?:pkgFlags|flags)=\[([^\]\n]*)\]\s*$',read([DUMPSYS,'package',q.PKG]))
    need(len(flags)>0 and all(('DEBUGGABLE' in x.split())==('DEBUGGABLE' in flags[0].split()) for x in flags),'COMPANION_DOWNGRADE_POLICY_UNVERIFIED')
    need('DEBUGGABLE' in flags[0].split() or read([c.GETPROP,'ro.debuggable'])=='1','COMPANION_PLATFORM_DOWNGRADE_RESTRICTED')


def internal_storage(read):
    """Do not mistake an adopted-volume sandbox for an absent internal one."""
    out=read([DUMPSYS,'package',q.PKG])
    # AOSP dumps codePath and per-user dataDir; volumeUuid is not reliably
    # printed. Only the internal /data/app package layout is admitted.
    paths=re.findall(r'(?m)^\s*codePath=([^\s]+)\s*$',out)
    values=re.findall(r'(?m)^\s*volumeUuid=([^\s]+)\s*$',out)
    dirs=re.findall(r'(?m)^\s*dataDir=([^\s]+)\s*$',out)
    need(len(paths)==1 and re.fullmatch(r'/data/app/(?:[^/\s]+/)*[^/\s]+',paths[0]) and all(p not in ('.','..') for p in paths[0].split('/')) and all(x=='null' for x in values) and all(re.fullmatch(r'/data/(?:data|user(?:_de)?/[0-9]+)/'+re.escape(q.PKG),d) or d=='null' for d in dirs),'COMPANION_STORAGE_VOLUME_UNVERIFIED_OR_UNSUPPORTED')


def resume_observation(fd,plan,read,*,roots):
    """Bind a renewed approval to the immutable cursor and current sandbox.

    No writes. Validate every persistent node against the projected cursor;
    only the active operation may be at its approved pre/postimage (or its
    recorded partial directory metadata). An owned temporary entry is
    inspected separately; actual cleanup remains in restore_private.
    """
    users=plan['users'];uids=plan['uids'];absent={'kind':'absent'}
    verify_backup(fd,users,plan['target']);require_frozen(read,users)
    ids=root_identities(users,roots,uids)
    need(set(ids)==set(plan['roots']) and all((ids[k] is None)==(plan['roots'][k] is None) for k in ids),'COMPANION_SANDBOX_ROOT_PRESENCE_DRIFT')
    try:progress=q.decode_json(r.read_at(fd,'companion-restore-progress.json'))
    except FileNotFoundError:progress={'plan':r.digest(plan),'cursor':0,'active':False}
    cursor=progress['cursor'];active=progress['active']
    need(progress['plan']==r.digest(plan) and type(cursor) is int and 0<=cursor<=len(plan['ops']) and type(active) is bool and (not active or cursor<len(plan['ops'])),'COMPANION_RESTORE_CURSOR_DRIFT')
    model=dict(plan['before'])
    for op in plan['ops'][:cursor]:
        need(model.get(op['key'],absent)==op['before'],'COMPANION_RESTORE_PLAN_INVALID')
        if op['target']==absent:model.pop(op['key'],None)
        else:model[op['key']]=op['target']
    observed=snapshot(users,read,roots=roots,raw_rows=True)
    if active:
        op=plan['ops'][cursor];key=op['key'];p=data_path(key,users,roots);now=observed.get(key,absent)
        need(now in (op['before'],op['target']) or r.partial_directory(fd,{'path':str(p),'before':op['before']},op['target'],now),'COMPANION_RESTORE_PREIMAGE_DRIFT')
        if now==absent:model.pop(key,None)
        else:model[key]=now
        tempkey=key.rsplit('/',1)[0]+'/'+op['temp']
        if tempkey in observed:
            temp=observed[tempkey]
            need(op['target']!=absent and temp['kind']==op['target']['kind'] and temp['uid'] in (os.geteuid(),uids[key.split('/')[0]]),'RESTORE_TEMP_IDENTITY_DRIFT')
            need(not any(k.startswith(tempkey+'/') for k in observed),'RESTORE_TEMP_NOT_EMPTY')
            model[tempkey]=temp
    need(observed==model,'COMPANION_RESTORE_PREIMAGE_DRIFT')
    return {'roots':ids,'cursor':progress,'state':r.digest(observed)}


def restore_private(fd,plan,read,*,roots,guard,approved_roots=None):
    """Resume exact file/directory mutations with a durable, bounded cursor.

    The caller owns the locked vault, frozen package and exact old APK checks.
    Each invocation replays completed operations in memory, checks actual state,
    then advances only from the approved preimage or its journaled postimage.
    """
    users=plan['users'];uids=plan['uids'];expected=plan['target'];absent={'kind':'absent'}
    manifest=verify_backup(fd,users,expected)
    wanted={k:v for k,v in manifest['records'].items() if v['kind']!='absent'}
    name='companion-restore-progress.json';identity=r.digest(plan)
    try:progress=q.decode_json(r.read_at(fd,name))
    except FileNotFoundError:progress={'plan':identity,'cursor':0,'active':False}
    need(progress['plan']==identity and type(progress['cursor']) is int and 0<=progress['cursor']<=len(plan['ops']) and type(progress['active']) is bool and (not progress['active'] or progress['cursor']<len(plan['ops'])),'COMPANION_RESTORE_CURSOR_DRIFT')
    def checkpoint():r.atomic_at(fd,name,r.canonical(progress))
    def safe():
        guard();require_frozen(read,users)
        need(root_identities(users,roots,uids)==(approved_roots if approved_roots is not None else plan['roots']),'COMPANION_SANDBOX_ROOT_DRIFT')
    def path(op):return data_path(op['key'],users,roots)
    def state(p):
        try:return r.capture(p,bound=MAX_DATA)[0]
        except NotADirectoryError:return absent
    def apply_model(model,op):
        need(model.get(op['key'],absent)==op['before'],'COMPANION_RESTORE_PLAN_INVALID')
        if op['target']==absent:model.pop(op['key'],None)
        else:model[op['key']]=op['target']
    safe();model=dict(plan['before'])
    for op in plan['ops'][:progress['cursor']]:apply_model(model,op)
    if progress['active']:
        op=plan['ops'][progress['cursor']];p=path(op);target=op['target']
        # Only the current journal-owned temp may survive a process death.
        if target!=absent:
            with r.parent(p) as (d,_):r.clean_temp(d,op,target,bound=MAX_DATA)
        now=state(p)
        if now==target:
            apply_model(model,op);progress['cursor']+=1;progress['active']=False;checkpoint()
        elif now!=op['before']:
            row={'path':str(p),'before':op['before']}
            need(r.partial_directory(fd,row,target,now),'COMPANION_RESTORE_PREIMAGE_DRIFT')
            model[op['key']]=now
    need(snapshot(users,read,roots=roots,raw_rows=True)==model,'COMPANION_RESTORE_PREIMAGE_DRIFT')
    while progress['cursor']<len(plan['ops']):
        op=plan['ops'][progress['cursor']];p=path(op);target=op['target'];before=op['before'];safe()
        now=state(p);row={'path':str(p),'before':before}
        need(now==before or progress['active'] and r.partial_directory(fd,row,target,now),'COMPANION_RESTORE_PREIMAGE_DRIFT')
        if target!=absent:owned_state(op['key'],target,uids)
        progress['active']=True;checkpoint()
        with r.parent(p) as (d,leaf):
            need(r.capture_at(d,leaf,bound=MAX_DATA)[0]==now,'COMPANION_RESTORE_PREIMAGE_DRIFT')
            if target==absent:
                if now['kind']=='dir':
                    child=os.open(leaf,r.DIR|os.O_RDONLY,dir_fd=d)
                    try:need(not os.listdir(child),'COMPANION_RESTORE_UNRECORDED_CHILD')
                    finally:os.close(child)
                    os.rmdir(leaf,dir_fd=d)
                else:
                    need(now['kind']=='file','COMPANION_RESTORE_KIND_DRIFT');os.unlink(leaf,dir_fd=d)
                os.fsync(d)
            elif target['kind']=='file':
                raw=r.read_at(fd,'companion-blob-'+target['sha256'],MAX_DATA)
                need(q.digest(raw)==target['sha256'] and len(raw)==target['size'],'COMPANION_BACKUP_BLOB_DRIFT')
                r.atomic_at(d,leaf,raw,attrs=target,expected=now,current=lambda:r.capture_at(d,leaf,bound=MAX_DATA)[0],temp_name=op['temp'])
            elif now==absent:
                os.mkdir(op['temp'],0o700,dir_fd=d)
                child=os.open(op['temp'],r.DIR|os.O_RDONLY,dir_fd=d)
                try:r.apply_metadata(child,target);os.fsync(child)
                finally:os.close(child)
                need(r.capture_at(d,leaf)[0]==absent,'COMPANION_RESTORE_PREIMAGE_DRIFT')
                os.rename(op['temp'],leaf,src_dir_fd=d,dst_dir_fd=d);os.fsync(d)
            else:
                child=os.open(leaf,r.DIR|os.O_RDONLY,dir_fd=d)
                try:
                    st=os.fstat(child);marker='directory-'+q.digest(str(p).encode());rec={'inode':st.st_ino,'device':st.st_dev,'before':before,'target':target}
                    try:prior=q.decode_json(r.read_at(fd,marker))
                    except FileNotFoundError:r.atomic_at(fd,marker,r.canonical(rec))
                    else:need(prior==rec,'COMPANION_RESTORE_DIRECTORY_DRIFT')
                    r.apply_metadata(child,target);os.fsync(child)
                finally:os.close(child)
                os.fsync(d)
        need(state(p)==target,'COMPANION_RESTORE_POSTIMAGE_DRIFT')
        progress['cursor']+=1;progress['active']=False;checkpoint()
    safe()
    need(snapshot(users,read,roots=roots,raw_rows=True)==wanted and snapshot(users,read,roots=roots)==expected,'COMPANION_PRIVATE_DATA_RESTORE_DRIFT')
