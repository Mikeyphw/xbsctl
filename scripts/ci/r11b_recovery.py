#!/usr/bin/env python3
"""Explicit, recovery-first configuration backup and restoration. No installer or tuning executor."""
from __future__ import annotations

import argparse
import base64
import contextlib
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys

import r11a_readiness as q

MAX_FILE = 8 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
MAX_ITEMS = 2048
MAX_MANIFEST = 8 * 1024 * 1024
DIR = os.O_DIRECTORY | os.O_NOFOLLOW
SEARCH = DIR | getattr(os, 'O_PATH', getattr(os, 'O_SEARCH', os.O_RDONLY))
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
MODULE_ROOT = Path('/data/adb')
BOOT = Path('/proc/sys/kernel/random/boot_id')
need = q.need
Refused = q.Refused


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def digest(value):
    return q.digest(canonical(value))


def path_value(path):
    s = os.fspath(path)
    need(s.startswith('/') and s == os.path.normpath(s) and not s.startswith('//') and s != '/' and
         not any(ord(c) < 32 for c in s), 'INVALID_ABSOLUTE_PATH')
    return Path(s)


@contextlib.contextmanager
def directory(path, *, searchable=False):
    path = Path(path)
    fd = os.open('/', SEARCH if path != Path('/') or searchable else DIR | os.O_RDONLY)
    try:
        for i, part in enumerate(path.parts[1:]):
            nxt = os.open(part, SEARCH if searchable or i < len(path.parts)-2 else DIR | os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = nxt
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def parent(path):
    path = path_value(path)
    with directory(path.parent) as fd:
        yield fd, path.name


def boot_digest():
    raw = BOOT.read_bytes().strip()
    need(len(raw) == 36 and all(c in b'0123456789abcdef-' for c in raw), 'BOOT_ID_INVALID')
    return q.digest(raw)


# Android Python may omit the xattr wrappers even though libc provides them.
# Use the fd APIs in either case; never follow a pathname to recover metadata.
class Xattrs:
    def __init__(self, force_libc=False):
        self.lib = None
        if force_libc or not all(hasattr(os, n) for n in ('listxattr', 'getxattr', 'setxattr', 'removexattr')):
            self.lib = ctypes.CDLL(None, use_errno=True)
            for name, args in {
                'flistxattr': [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t],
                'fgetxattr': [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t],
                'fsetxattr': [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int],
                'fremovexattr': [ctypes.c_int, ctypes.c_char_p],
            }.items():
                fn = getattr(self.lib, name)
                fn.argtypes = args
                fn.restype = ctypes.c_ssize_t if name in ('flistxattr', 'fgetxattr') else ctypes.c_int

    def checked(self, fn, *args):
        n = fn(*args)
        if n < 0:
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        return n

    def read(self, fd):
        try:
            if not self.lib:
                names = os.listxattr(fd)
                values = [(os.fsencode(n), os.getxattr(fd, n)) for n in names]
            else:
                n = self.checked(self.lib.flistxattr, fd, None, 0)
                need(n <= 65536, 'XATTR_NAMES_TOO_LARGE')
                buf = ctypes.create_string_buffer(n)
                actual = self.checked(self.lib.flistxattr, fd, buf, n) if n else 0
                names = buf.raw[:actual].split(b'\0') if actual else []
                values = []
                for name in filter(None, names):
                    size = self.checked(self.lib.fgetxattr, fd, name, None, 0)
                    need(size <= 65536, 'XATTR_TOO_LARGE')
                    b = ctypes.create_string_buffer(size)
                    actual = self.checked(self.lib.fgetxattr, fd, name, b, size)
                    values.append((name, b.raw[:actual]))
            need(sum(len(n)+len(v) for n,v in values) <= 262144, 'XATTR_TOTAL_TOO_LARGE')
            return {os.fsdecode(n): base64.b64encode(v).decode() for n,v in values}
        except OSError as e:
            if e.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                return None  # distinguish unsupported from no attributes
            raise

    def restore(self, fd, attrs):
        current = self.read(fd)
        need((current is None) == (attrs is None), 'XATTR_SUPPORT_DRIFT')
        if attrs is None:
            return
        for name in current.keys() - attrs.keys():
            if self.lib:
                self.checked(self.lib.fremovexattr, fd, os.fsencode(name))
            else:
                os.removexattr(fd, name)
        for name, encoded in attrs.items():
            if current.get(name) == encoded:
                continue
            data = base64.b64decode(encoded, validate=True)
            if self.lib:
                self.checked(self.lib.fsetxattr, fd, os.fsencode(name), data, len(data), 0)
            else:
                os.setxattr(fd, name, data)
        need(self.read(fd) == attrs, 'XATTR_RESTORE_DRIFT')


X = Xattrs()


def metadata(fd, st):
    return {'mode': stat.S_IMODE(st.st_mode), 'uid': st.st_uid, 'gid': st.st_gid, 'xattrs': X.read(fd)}


def capture_fd(fd, *, bound=MAX_FILE):
    before = os.fstat(fd)
    need(stat.S_ISREG(before.st_mode) or stat.S_ISDIR(before.st_mode), 'NOT_REGULAR_OR_DIRECTORY')
    m = metadata(fd, before)
    if stat.S_ISDIR(before.st_mode):
        return {'kind': 'dir', **m}, None
    need(before.st_nlink == 1 and before.st_size <= bound, 'FILE_LINK_OR_SIZE_REFUSED')
    with os.fdopen(os.dup(fd), 'rb') as f:
        data = f.read(bound+1)
    after = os.fstat(fd)
    need(len(data) == before.st_size <= bound and (before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
         (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'SOURCE_CHANGED_DURING_READ')
    return {'kind': 'file', 'sha256': q.digest(data), 'size': len(data), **m}, data


def capture_at(fd, name, *, bound=MAX_FILE):
    try:
        f = os.open(name, READ, dir_fd=fd)
    except FileNotFoundError:
        return {'kind': 'absent'}, None
    try:
        return capture_fd(f, bound=bound)
    finally:
        os.close(f)


def capture(path, *, bound=MAX_FILE):
    try:
        with parent(path) as (fd, name):
            return capture_at(fd,name,bound=bound)
    except FileNotFoundError:
        return {'kind': 'absent'}, None


def apply_metadata(fd, value):
    st = os.fstat(fd)
    if (st.st_uid, st.st_gid) != (value['uid'], value['gid']):
        os.fchown(fd, value['uid'], value['gid'])
    if stat.S_IMODE(os.fstat(fd).st_mode) != value['mode']:
        os.fchmod(fd, value['mode'])
    X.restore(fd, value['xattrs'])
    need(metadata(fd, os.fstat(fd)) == {k:value[k] for k in ('mode','uid','gid','xattrs')}, 'METADATA_RESTORE_DRIFT')


def read_at(fd, name, bound=MAX_MANIFEST):
    need(isinstance(name,str) and name not in ('','.','..') and '/' not in name and '\x00' not in name,'VAULT_MEMBER_NAME_INVALID')
    f = os.open(name, READ, dir_fd=fd)
    try:
        st = os.fstat(f)
        need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.geteuid() and not st.st_mode & 0o077 and st.st_size <= bound, 'VAULT_FILE_UNSAFE')
        with os.fdopen(os.dup(f), 'rb') as handle:
            raw = handle.read(bound+1)
        need(len(raw) == st.st_size <= bound, 'VAULT_READ_DRIFT')
        return raw
    finally:
        os.close(f)


def atomic_at(fd, name, data, *, attrs=None, expected=None, current=None, temp_name=None):
    # Atomic replacement in the opened parent, with fsync before and after rename.
    tmp = temp_name or '.xbs-recovery-' + secrets.token_hex(12)
    f = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(os.dup(f), 'wb') as h:
            h.write(data); h.flush()
        if attrs is not None:
            apply_metadata(f, attrs)
        os.fsync(f)
        if current is not None:
            need(current() == expected, 'RESTORE_PREIMAGE_DRIFT')
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(f)
        try:
            os.unlink(tmp, dir_fd=fd)
        except FileNotFoundError:
            pass


@contextlib.contextmanager
def vault(path, *, create=False):
    path = path_value(path)
    if create:
        with parent(path) as (fd, name):
            os.mkdir(name, 0o700, dir_fd=fd)
            os.fsync(fd)
    with directory(path) as fd:
        s = os.fstat(fd)
        need(s.st_uid == os.geteuid() and stat.S_IMODE(s.st_mode) == 0o700, 'PRIVATE_VAULT_REQUIRED')
        lock = os.open('lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
        try:
            st = os.fstat(lock)
            need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.geteuid() and not st.st_mode & 0o077, 'VAULT_LOCK_UNSAFE')
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield fd
        finally:
            os.close(lock)


def under(path, root):
    return path == root or root in path.parents


def validate_roots(roots, vault_path):
    roots = sorted(set(map(path_value, roots)))
    need(roots and len(roots) <= 32, 'APPROVED_CONFIG_ROOTS_REQUIRED')
    for r in roots:
        need(not under(vault_path, r) and not under(r, vault_path), 'VAULT_OVERLAPS_CONFIGURATION')
        # Do not use a system, root-manager or runtime tree as a config root.
        need(len(r.parts) >= 3 and not any(under(r, Path(p)) for p in ('/proc','/sys','/dev','/system','/vendor','/product','/odm','/data/adb','/data/local/tmp/XtremeBS')), 'PROTECTED_CONFIG_ROOT')
        with directory(r):
            pass
    return roots


def collect(config, list_dir, essentials, roots, *, daemon_cwd=None):
    config, list_dir, essentials = map(path_value, (config, list_dir, essentials))
    paths = set()
    def add(path):
        p = path_value(path)
        need(any(under(p, r) for r in roots), 'CONFIG_PATH_OUTSIDE_APPROVED_ROOT')
        paths.add(p)
        need(len(paths) <= MAX_ITEMS, 'BACKUP_ITEM_LIMIT')
        return p
    add(config); add(essentials)
    state, raw = capture(config)
    need(state['kind'] in ('file','absent'), 'CONFIG_FILE_REQUIRED')
    # An absent configuration is a valid preinstall observation. No defaults
    # are created by recovery inventory or staging.
    cfg = q.decode_json(raw) if state['kind']=='file' else {'header':{},'events':{}}
    need(type(cfg) is dict and type(cfg.get('header')) is dict and type(cfg.get('events')) is dict, 'CONFIG_SCHEMA_INVALID')
    def ref(v):
        if v is not None and v != '':
            need(isinstance(v,str), 'CONFIG_PATH_TYPE')
            if not os.path.isabs(v):
                need(daemon_cwd is not None, 'RELATIVE_RULE_REQUIRES_ACTUAL_DAEMON_CWD')
                v=os.path.normpath(str(path_value(daemon_cwd)/v))
            add(v)
    ref(cfg['header'].get('essentials_allowlist'))
    for event in cfg['events'].values():
        need(type(event) is dict, 'EVENT_SCHEMA_INVALID')
        for k in ('allowlist','denylist','proc_file'):
            ref(event.get(k))
    def walk(p, depth=0):
        need(depth <= 32, 'BACKUP_DEPTH_LIMIT')
        add(p)
        try:
            with parent(p) as (fd,name):
                st=os.stat(name,dir_fd=fd,follow_symlinks=False)
        except FileNotFoundError:
            need(depth==0,'LIST_TREE_CHANGED')
            return
        if stat.S_ISDIR(st.st_mode):
            with directory(p) as fd:
                for name in sorted(os.listdir(fd)):
                    walk(p/name,depth+1)
        else:
            need(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and st.st_size<=MAX_FILE,'LIST_TREE_MEMBER_UNSAFE')
    walk(list_dir)
    # Include intermediate directories below approved roots for recreation.
    for p in list(paths):
        for a in p.parents:
            if any(under(a,r) and a != r for r in roots):
                add(a)
    return sorted(paths, key=lambda p:(len(p.parts),str(p))), q.digest(raw) if raw is not None else None


def stage(vault_path, config, list_dir, essentials, roots, *, inventory, previous_module=None, previous_apk=None, verify_apk=None, previous_module_sha=None, verify_module=None, daemon_cwd=None):
    vp = path_value(vault_path)
    roots = validate_roots(roots,vp)
    paths, config_sha = collect(config,list_dir,essentials,roots,daemon_cwd=daemon_cwd)
    records = []
    total = 0
    with vault(vp,create=True) as fd:
        for p in paths:
            s, data = capture(p)
            if s['kind'] == 'file':
                total += len(data)
                need(total <= MAX_TOTAL,'BACKUP_TOTAL_LIMIT')
                blob = 'blob-'+s['sha256']
                if blob not in os.listdir(fd):
                    atomic_at(fd,blob,data)
            records.append({'path':str(p),'state':s})
        need(capture(config)[0].get('sha256') == config_sha, 'CONFIG_CHANGED_DURING_BACKUP')
        need(collect(config,list_dir,essentials,roots,daemon_cwd=daemon_cwd)[0] == paths and all(capture(r['path'])[0]==r['state'] for r in records), 'BACKUP_SOURCE_DRIFT')
        assets = stage_previous(fd,inventory,previous_module,previous_apk,verify_apk,previous_module_sha,verify_module)
        need(inventory['boot_nonce_sha256'] == boot_digest(), 'INVENTORY_BOOT_DRIFT')
        manifest = {'schema':'xbs-r11b-backup/v1','boot':boot_digest(),'inventory':inventory,'roots':[str(r) for r in roots],
                    'records':records,'previous':assets,'config':str(config),
                    'roster':{'list_dir':str(list_dir),'essentials':str(essentials),'daemon_cwd':str(daemon_cwd) if daemon_cwd is not None else None}}
        raw = canonical(manifest)
        need(len(raw)<=MAX_MANIFEST,'MANIFEST_LIMIT')
        atomic_at(fd,'manifest.json',raw)
        return q.digest(raw)


def stage_previous(fd, inventory, module, apk, verify_apk, module_sha=None, verify_module=None):
    result = {}
    need(type(inventory.get('module_present')) is bool and type(inventory.get('companion_present')) is bool,'INVENTORY_PRESENCE_INVALID')
    for key, present, path in [('module',inventory['module_present'],module),('apk',inventory['companion_present'],apk)]:
        need(bool(path)==present,'PREVIOUS_ASSET_REQUIRED_IF_PRESENT')
        if not present:
            continue
        raw = q.regular_bytes(path,q.MAX_ARCHIVE)
        if key == 'module':
            need(q.hash_value(module_sha) and q.digest(raw)==module_sha and verify_module is not None, 'PREVIOUS_MODULE_ARCHIVE_PROOF_REQUIRED')
            verify_module(raw,module_sha)
            members = q.zip_members(raw)
            props = q.module_properties(members['module.prop'])
            need(props['id']=='XtremeBS' and props['version']==inventory['module_version'] and int(props['versionCode'])==inventory['module_version_code'] and
                 q.digest(members['module.prop'])==inventory['module_prop_sha256'] and
                 q.digest(members['runtime/arm64-v8a/runtime-manifest.json'])==inventory['runtime_manifest_sha256'] and
                 all(q.digest(members['runtime/arm64-v8a/'+name])==inventory['runtime_sha256'][name] for name in ('xbs','XBSctl','XtremeBSd')), 'PREVIOUS_MODULE_IDENTITY_DRIFT')
        else:
            need(q.digest(raw)==inventory['installed_companion_sha256'] and verify_apk is not None and
                 verify_apk(raw)==inventory['installed_companion_signer_sha256'],'PREVIOUS_APK_IDENTITY_DRIFT')
        atomic_at(fd,'previous-'+key,raw)
        result[key]=q.digest(raw)
    return result


def load_backup(fd, expected):
    raw = read_at(fd,'manifest.json')
    need(q.hash_value(expected) and q.digest(raw)==expected,'BACKUP_DIGEST_DRIFT')
    m = q.decode_json(raw)
    need(m['schema']=='xbs-r11b-backup/v1' and type(m['records']) is list and 0<len(m['records'])<=MAX_ITEMS and
         len({r['path'] for r in m['records']})==len(m['records']) and type(m['roots']) is list and 0<len(m['roots'])<=32 and
         type(m['previous']) is dict and q.hash_value(m['boot']),'BACKUP_SCHEMA_DRIFT')
    for r in m['records']:
        s = r['state']
        need(any(under(path_value(r['path']),path_value(root)) for root in m['roots']),'BACKUP_PATH_DRIFT')
        need(s['kind'] in ('file','dir','absent'),'BACKUP_KIND_DRIFT')
        if s['kind']=='file':
            need(q.hash_value(s['sha256']) and type(s['size']) is int and 0<=s['size']<=MAX_FILE,'BACKUP_BLOB_IDENTITY_DRIFT')
            raw = read_at(fd,'blob-'+s['sha256'],MAX_FILE)
            need(q.digest(raw)==s['sha256'] and len(raw)==s['size'],'BACKUP_BLOB_DRIFT')
    for k,h in m['previous'].items():
        need(k in ('module','apk') and q.hash_value(h) and q.digest(read_at(fd,'previous-'+k,q.MAX_ARCHIVE))==h,'PREVIOUS_ASSET_DRIFT')
    return m


def same_config(m, *, require_roster=False):
    """Verify both backed bytes/metadata and the complete managed path roster."""
    if not all(capture(x['path'])[0]==x['state'] for x in m['records']):
        return False
    roster=m.get('roster')
    if roster is None:
        return not require_roster
    paths,_=collect(m['config'],roster['list_dir'],roster['essentials'],
                    [path_value(x) for x in m['roots']],daemon_cwd=roster['daemon_cwd'])
    return set(map(str,paths))=={x['path'] for x in m['records']} and all(capture(x['path'])[0]==x['state'] for x in m['records'])


def module_slots(root=MODULE_ROOT):
    rows = {}
    for slot in ('modules','modules_update'):
        path = root/slot/'XtremeBS'
        state,_ = capture(path)
        if state['kind']=='absent':
            continue
        need(state['kind']=='dir','MODULE_SLOT_NOT_DIRECTORY')
        prop,data = capture(path/'module.prop')
        need(prop['kind']=='file' and q.module_properties(data)['id']=='XtremeBS','MODULE_IDENTITY_DRIFT')
        marker,_ = capture(path/'disable')
        need(marker['kind'] in ('absent','file'),'DISABLE_MARKER_UNSAFE')
        rows[slot]={'module_prop':prop['sha256'],'disabled':marker['kind']=='file'}
    return rows


def emergency_disable(vault_path, backup_sha, *, root=MODULE_ROOT):
    with vault(vault_path) as fd:
        load_backup(fd,backup_sha)
        before = module_slots(root)
        need(before,'NO_XBS_MODULE_FOUND')
        boot = boot_digest()
        try:
            old = q.decode_json(read_at(fd,'disable.json'))
        except FileNotFoundError:
            old = None
        if old is not None:
            need(old['backup']==backup_sha and old['boot']==boot and {k:v['module_prop'] for k,v in old['slots'].items()}=={k:v['module_prop'] for k,v in before.items()}, 'DISABLE_RECEIPT_DRIFT')
        else:
            old={'backup':backup_sha,'boot':boot,'slots':before}
            atomic_at(fd,'disable.json',canonical(old))  # durable intent before any write
        for slot in before:
            path=root/slot/'XtremeBS'
            with directory(path) as d:
                need(module_slots(root)[slot]['module_prop']==before[slot]['module_prop'],'MODULE_IDENTITY_DRIFT')
                try:
                    f=os.open('disable',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=d)
                except FileExistsError:
                    need(module_slots(root)[slot]['disabled'],'DISABLE_MARKER_UNSAFE')
                else:
                    os.fsync(f);os.close(f);os.fsync(d)
        after=module_slots(root)
        need(set(after)==set(before) and all(v['disabled'] and v['module_prop']==before[k]['module_prop'] for k,v in after.items()),'DISABLE_NOT_VERIFIED')
        atomic_at(fd,'disabled.json',canonical(old))
        return {'boot':boot,'disabled':True,'reboot_required':True}


def postboot(fd, backup_sha, root):
    rec=q.decode_json(read_at(fd,'disabled.json'))
    need(rec['backup']==backup_sha and rec['boot']!=boot_digest(),'REBOOT_AFTER_DISABLE_REQUIRED')
    now=module_slots(root)
    previous={v['module_prop'] for v in rec['slots'].values()}
    need(all(v['disabled'] and v['module_prop'] in previous for v in now.values()),'MODULE_NOT_DISABLED_OR_IDENTITY_DRIFT')
    return rec


def check_absent_directories(records):
    """Only remove directories which were absent and contain only backed absent paths.

    No recursive deletion. Newly created, unrecorded children block the entire
    restore before writes, and each directory is rechecked before rmdir.
    """
    absent={Path(x['path']) for x in records if x['state']['kind']=='absent'}
    for path in absent:
        if capture(path)[0]['kind']!='dir':
            continue
        with directory(path) as fd:
            need(all(path/name in absent for name in os.listdir(fd)), 'UNRECORDED_CHILD_IN_NEW_DIRECTORY')


def check_managed_list_roster(m, allowed_temps=()):
    if 'roster' not in m:
        return
    root=path_value(m['roster']['list_dir'])
    known={path_value(x['path']) for x in m['records']}
    # Exact active-plan temp paths are handled by the per-resource recovery.
    allowed_temps=set(allowed_temps)
    count=0
    def walk(p,depth=0):
        nonlocal count
        count+=1
        need(count<=MAX_ITEMS and depth<=32,'RESTORE_LIST_ROSTER_LIMIT')
        state,_=capture(p)
        if state['kind']=='absent' or p in allowed_temps:return
        need(p in known,'UNRECORDED_MANAGED_LIST_MEMBER')
        if state['kind']=='dir':
            with directory(p) as fd:
                for name in os.listdir(fd):walk(p/name,depth+1)
    walk(root)


def plan(vault_path, backup_sha, *, root=MODULE_ROOT):
    with vault(vault_path) as fd:
        m=load_backup(fd,backup_sha); postboot(fd,backup_sha,root)
        rows=[{'path':r['path'],'before':capture(r['path'])[0], 'temp':'.xbs-recovery-'+secrets.token_hex(16)} for r in m['records']]
        for row in rows:
            need(capture(Path(row['path']).parent/row['temp'])[0]['kind']=='absent','RESTORE_TEMP_COLLISION')
        for r, row in zip(m['records'],rows):
            need(row['before']['kind'] in ('absent',r['state']['kind']) or r['state']['kind']=='absent' and row['before']['kind'] in ('file','dir'),'RESTORE_KIND_CONFLICT')
        check_absent_directories(m['records'])
        p={'schema':'xbs-r11b-restore/v1','backup':backup_sha,'boot':boot_digest(),'rows':rows}
        raw=canonical(p); need(len(raw)<=MAX_MANIFEST,'PLAN_LIMIT')
        # Immutable plan once restore has started; resume with original digest.
        try:
            active=read_at(fd,'restore-active')
        except FileNotFoundError:
            atomic_at(fd,'restore-plan.json',raw)
        else:
            raw=read_at(fd,'restore-plan.json')
            need(active.decode()==q.digest(raw),'ACTIVE_PLAN_DRIFT')
        saved=q.decode_json(raw)
        base_approval=q.digest(raw)
        approval=base_approval if saved['boot']==boot_digest() else resume_approval(base_approval,backup_sha)
        return approval,saved


def resume_approval(base_approval,backup_sha):
    return digest({'resume_plan':base_approval,'backup':backup_sha,'boot':boot_digest()})


def partial_directory(fd, row, target, now):
    """Only resume metadata on the same directory inode after durable intent."""
    name='directory-'+q.digest(row['path'].encode())
    try:
        record=q.decode_json(read_at(fd,name))
    except FileNotFoundError:
        return False
    if now['kind']!='dir' or row['before']['kind']!='dir':
        return False
    with directory(row['path']) as child:
        st=os.fstat(child)
        if record!={'inode':st.st_ino,'device':st.st_dev,'before':row['before'],'target':target}:
            return False
    before=row['before']
    if not all(now[k] in (before[k],target[k]) for k in ('mode','uid','gid')):
        return False
    a,b,c=before['xattrs'],target['xattrs'],now['xattrs']
    if any(x is None for x in (a,b,c)):
        return a==b==c
    return all(c.get(k) in (a.get(k),b.get(k)) for k in a.keys()|b.keys()|c.keys())


def clean_temp(d,row,target,*,bound=MAX_FILE):
    temp=row['temp']
    need(temp.startswith('.xbs-recovery-') and len(temp)==46 and all(c in '0123456789abcdef' for c in temp[14:]),'RESTORE_TEMP_NAME_INVALID')
    state,_=capture_at(d,temp,bound=bound)
    if state['kind']=='absent':
        return
    # This randomly named private entry is part of the approved plan, was absent
    # when planned, and can only exist after an active restore was recorded.
    need(state['kind']==target['kind'] and state['uid'] in (os.geteuid(),target.get('uid')),'RESTORE_TEMP_IDENTITY_DRIFT')
    if state['kind']=='dir':
        child=os.open(temp,DIR|os.O_RDONLY,dir_fd=d)
        try:need(not os.listdir(child),'RESTORE_TEMP_NOT_EMPTY')
        finally:os.close(child)
        os.rmdir(temp,dir_fd=d)
    else:
        os.unlink(temp,dir_fd=d)
    os.fsync(d)


def restore(vault_path, backup_sha, approval, *, root=MODULE_ROOT):
    with vault(vault_path) as fd:
        m=load_backup(fd,backup_sha); postboot(fd,backup_sha,root)
        raw=read_at(fd,'restore-plan.json')
        base_approval=q.digest(raw)
        p=q.decode_json(raw)
        need(p['backup']==backup_sha and [x['path'] for x in p['rows']]==[x['path'] for x in m['records']],'RESTORE_PLAN_DRIFT')
        try:
            active=read_at(fd,'restore-active')
        except FileNotFoundError:
            active=None
        need(active is None or active.decode()==base_approval,'ACTIVE_PLAN_DRIFT')
        if p['boot']!=boot_digest():
            need(active is not None,'STALE_UNSTARTED_PLAN')
            need(q.hash_value(approval) and approval==resume_approval(base_approval,backup_sha),'RENEWED_BOOT_APPROVAL_REQUIRED')
        else:
            need(q.hash_value(approval) and approval==base_approval,'EXPLICIT_RESTORE_PLAN_APPROVAL_REQUIRED')
        try:
            completed=q.decode_json(read_at(fd,'restored.json'))
        except FileNotFoundError:
            completed=None
        if completed is not None:
            need(completed['approval']==base_approval and same_config(m),'COMPLETED_RESTORE_DRIFT')
            return {'restored':True,'physical_qualified':False}
        # Validate every preimage before modifying any target. Existing directory
        # metadata can be resumed only on the recorded inode and known values.
        for r,row in zip(m['records'],p['rows']):
            now=capture(r['path'])[0]
            need(now==row['before'] or active is not None and (now==r['state'] or partial_directory(fd,row,r['state'],now)),'RESTORE_PREIMAGE_DRIFT')
            if active is None:
                need(capture(Path(row['path']).parent/row['temp'])[0]['kind']=='absent','RESTORE_TEMP_COLLISION')
        check_absent_directories(m['records'])
        check_managed_list_roster(m,[Path(row['path']).parent/row['temp'] for row in p['rows']] if active is not None else ())
        if active is None:
            atomic_at(fd,'restore-active',base_approval.encode())
        pairs=list(zip(m['records'],p['rows']))
        # Create parents before children, but remove newly created recorded
        # children before their originally absent parents.
        ordered=[x for x in pairs if x[0]['state']['kind']!='absent']+[x for x in reversed(pairs) if x[0]['state']['kind']=='absent']
        for r,row in ordered:
            path=Path(r['path']); target=r['state']; before=row['before']
            now=capture(path)[0]
            if now==target:
                continue
            need(now==before or partial_directory(fd,row,target,now),'RESTORE_PREIMAGE_DRIFT')
            postboot(fd,backup_sha,root)
            with parent(path) as (d,name):
                need(capture_at(d,name)[0]==now,'RESTORE_PREIMAGE_DRIFT')
                if target['kind']=='dir':
                    if now['kind']=='absent':
                        clean_temp(d,row,target)
                        os.mkdir(row['temp'],0o700,dir_fd=d)
                        child=os.open(row['temp'],DIR|os.O_RDONLY,dir_fd=d)
                        try:apply_metadata(child,target);os.fsync(child)
                        finally:os.close(child)
                        need(capture_at(d,name)[0]==now,'RESTORE_PREIMAGE_DRIFT')
                        os.rename(row['temp'],name,src_dir_fd=d,dst_dir_fd=d)
                    else:
                        child=os.open(name,DIR|os.O_RDONLY,dir_fd=d)
                        try:
                            st=os.fstat(child)
                            record={'inode':st.st_ino,'device':st.st_dev,'before':before,'target':target}
                            marker='directory-'+q.digest(row['path'].encode())
                            try:prior=q.decode_json(read_at(fd,marker))
                            except FileNotFoundError:atomic_at(fd,marker,canonical(record))
                            else:need(prior==record,'DIRECTORY_RESTORE_INODE_DRIFT')
                            apply_metadata(child,target);os.fsync(child)
                        finally:os.close(child)
                    os.fsync(d)
                elif target['kind']=='file':
                    clean_temp(d,row,target)
                    data=read_at(fd,'blob-'+target['sha256'],MAX_FILE)
                    atomic_at(d,name,data,attrs=target,expected=now,current=lambda:capture_at(d,name)[0],temp_name=row['temp'])
                else:
                    if now['kind']=='dir':
                        child=os.open(name,DIR|os.O_RDONLY,dir_fd=d)
                        try:need(not os.listdir(child),'UNRECORDED_CHILD_IN_NEW_DIRECTORY')
                        finally:os.close(child)
                        os.rmdir(name,dir_fd=d)
                    else:
                        need(now['kind']=='file','REFUSE_UNAPPROVED_DIRECTORY_REMOVAL')
                        os.unlink(name,dir_fd=d)
                    os.fsync(d)
            need(capture(path)[0]==target,'RESTORE_POSTIMAGE_DRIFT')
        need(same_config(m),'RESTORE_FINAL_DRIFT')
        atomic_at(fd,'restored.json',canonical({'backup':backup_sha,'approval':base_approval,'last_approval':approval,'boot':boot_digest(),'restored':True,'physical_qualified':False}))
        return {'restored':True,'physical_qualified':False}


def eligibility(info,candidate,case,vault_path,backup_sha,approval, *, independent_recovery=False,effect_family=None):
    """R11A supplies independently verified candidate; personal policy is narrower."""
    result=q.validate_inventory(info,candidate,allow_personal=True)
    need(case in q.CASES and case!='RD-012','CASE_NOT_SUPPORTED')
    if info['device_is_disposable'] is False and case!='RD-001':
        need(candidate['scope']=='LIVE_PROVIDER_BYTES_ONLY','FRESH_PROVIDER_EVIDENCE_REQUIRED')
        need(independent_recovery is True,'INDEPENDENT_RECOVERY_CONFIRMATION_REQUIRED')
        need((case=='RD-011' and effect_family in ('owned-process','owned-doze','read-only')) or (case!='RD-011' and effect_family is None),'BOUNDED_EFFECT_FAMILY_REQUIRED')
        with vault(vault_path) as fd:
            m=load_backup(fd,backup_sha)
            need(info['boot_nonce_sha256']==boot_digest(),'RECOVERY_BOOT_DRIFT')
            old=m['inventory']
            need(all(old[k]==info[k] for k in ('manager','manager_package','manager_signer_sha256','api','abi')),'RECOVERY_DEVICE_DRIFT')
            need(old['source_sha']==candidate['source_sha'] and old['source_tree']==candidate['source_tree'],'RECOVERY_CANDIDATE_DRIFT')
            need(case!='RD-002' or old==info,'PREINSTALL_INVENTORY_DRIFT')
            need(same_config(m),'RECOVERY_CONFIG_DRIFT')
        expected=digest({'case':case,'inventory':result['inventory_sha256'],'backup':backup_sha,'source':candidate['source_sha'],'tree':candidate['source_tree'],'effect_family':effect_family,'independent_recovery_confirmed':True})
        need(approval==expected,'CASE_SPECIFIC_APPROVAL_REQUIRED '+expected)
    plan=q.plan_case(case,result)
    if info['device_is_disposable'] is False and case!='RD-001':
        plan.update(recovery_backup_sha256=backup_sha,case_approval_sha256=approval,effect_family=effect_family,independent_recovery_confirmed=True)
    return plan


def verify_previous_module(raw,expected):
    import tempfile
    root=Path(__file__).resolve().parents[2]
    from gx06_stack_gate import reviewed_stage,git
    need(reviewed_stage(root) in ('R11B','R11B_MAIN') and not git(root,'status','--porcelain','--untracked-files=all'),'UNREVIEWED_VALIDATOR_SOURCE')
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp)/'previous.zip';p.write_bytes(raw)
        run=subprocess.run(['go','run','./cmd/xbsrepo','verify-module-zip','--zip',str(p),'--sha256',expected],cwd=root,capture_output=True,timeout=180,env={**os.environ,'GOPROXY':'off','GOSUMDB':'off','GOTOOLCHAIN':'local','GOFLAGS':'','GOWORK':'off'})
        need(run.returncode==0 and q.digest(q.regular_bytes(p,q.MAX_ARCHIVE))==expected,'PREVIOUS_MODULE_NATIVE_VALIDATION_REFUSED')


def verify_previous_apk(raw):
    import tempfile
    sdk=Path(os.environ.get('ANDROID_HOME') or os.environ.get('ANDROID_SDK_ROOT') or '')
    tool=sdk/'build-tools/36.0.0/apksigner'; aapt=sdk/'build-tools/36.0.0/aapt'
    need(tool.is_file() and aapt.is_file(),'SDK_VERIFICATION_TOOLS_REQUIRED')
    import re
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp)/'previous.apk'; p.write_bytes(raw)
        package=subprocess.run([str(aapt),'dump','badging',str(p)],capture_output=True,text=True,check=True,timeout=30).stdout
        need(package.splitlines()[0].startswith("package: name='"+q.PKG+"'"),'PREVIOUS_APK_PACKAGE_DRIFT')
        out=subprocess.run([str(tool),'verify','--print-certs',str(p)],capture_output=True,text=True,check=True,timeout=30).stdout
        hashes=re.findall(r'^Signer #\d+ certificate SHA-256 digest: ([0-9a-f]{64})$',out,re.M)
        need(len(hashes)==1,'PREVIOUS_APK_SIGNER_INVALID');return hashes[0]


def main():
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest='command',required=True)
    s=sub.add_parser('stage');s.add_argument('--vault',type=Path,required=True);s.add_argument('--config',type=Path,required=True);s.add_argument('--list-dir',type=Path,required=True);s.add_argument('--essentials',type=Path,required=True);s.add_argument('--root',action='append',required=True);s.add_argument('--inventory',type=Path,required=True);s.add_argument('--previous-module',type=Path);s.add_argument('--previous-apk',type=Path);s.add_argument('--previous-module-sha256');s.add_argument('--daemon-cwd',type=Path)
    for cmd in ('inspect','disable','plan','restore'):
        a=sub.add_parser(cmd);a.add_argument('--vault',type=Path,required=True);a.add_argument('--backup-sha256',required=True)
        if cmd=='restore':a.add_argument('--approve-plan',required=True)
        if cmd=='disable':a.add_argument('--confirm-disable-xbs',action='store_true')
    a=p.parse_args()
    try:
        need(a.command=='inspect' or os.geteuid()==0,'ROOT_RECOVERY_REQUIRED')
        if a.command=='stage':
            info=q.decode_json(q.regular_bytes(a.inventory,8192))
            need(set(info)==q.INVENTORY_KEYS and info['schema']=='xbs-r11a-inventory/v1' and info['read_only_consent'] is True,'INVENTORY_SCHEMA_OR_CONSENT_INVALID')
            out={'backup_sha256':stage(a.vault,a.config,a.list_dir,a.essentials,a.root,inventory=info,previous_module=a.previous_module,previous_apk=a.previous_apk,verify_apk=verify_previous_apk,previous_module_sha=a.previous_module_sha256,verify_module=verify_previous_module,daemon_cwd=a.daemon_cwd)}
        elif a.command=='inspect':
            with vault(a.vault) as fd:
                m=load_backup(fd,a.backup_sha256);out={'verified':True,'items':len(m['records']),'previous_assets':list(m['previous'])}
        elif a.command=='disable':
            need(a.confirm_disable_xbs and os.geteuid()==0,'EXPLICIT_ROOT_DISABLE_APPROVAL_REQUIRED');out=emergency_disable(a.vault,a.backup_sha256)
        elif a.command=='plan':
            h, value=plan(a.vault,a.backup_sha256);out={'approval_sha256':h,'changes':sum(x['before']!=r['state'] for x,r in zip(value['rows'],_records(a.vault,a.backup_sha256)))}
        else:out=restore(a.vault,a.backup_sha256,a.approve_plan)
        print(json.dumps(out,sort_keys=True));return 0
    except (Refused,OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as e:
        print('R11B_REFUSED '+(str(e) if isinstance(e,Refused) else 'INVALID_OR_UNAVAILABLE_INPUT'),file=sys.stderr);return 2


def _records(vp,h):
    with vault(vp) as fd:return load_backup(fd,h)['records']


if __name__=='__main__':raise SystemExit(main())
