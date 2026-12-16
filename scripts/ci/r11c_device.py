#!/usr/bin/env python3
"""R11C: live read-only Android inventory and exact-candidate install rehearsal.

Only private recovery-vault files may be written. This is not an installer.
The separately approved transaction lives in r11c_install.py. Never run a
root manager command or reboot from this inventory module.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

import r11a_readiness as q
import r11b_recovery as r

need = q.need
GETPROP = '/system/bin/getprop'
PM = '/system/bin/pm'
USER = '0'
ACK = 'I_AUTHORIZE_READ_ONLY_XBS_DEVICE_INVENTORY'
MANAGER_BINS = {'kernelsu': Path('/data/adb/ksud'), 'magisk': Path('/data/adb/magisk/magisk')}
PROPERTIES = ('ro.build.version.sdk', 'ro.product.cpu.abi', 'ro.kernel.qemu', 'ro.boot.qemu')
MODULE_KEYS = ('module_id', 'module_version', 'module_version_code', 'module_prop_sha256', 'runtime_manifest_sha256', 'runtime_sha256')
RUNTIME_NAMES = ('xbs', 'XBSctl', 'XtremeBSd')


def run_read(argv):
    """No shell, no arbitrary Android command from user-controlled input."""
    try:
        p = subprocess.run(argv, capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise q.Refused('DEVICE_READ_UNAVAILABLE') from exc
    need(p.returncode == 0 and len(p.stdout) <= 2_000_000, 'DEVICE_READ_FAILED')
    return p.stdout.decode('utf-8', errors='strict').strip()


def require_package(package):
    need(isinstance(package, str) and q.PACKAGE.fullmatch(package), 'INVALID_PACKAGE')
    return package


def package_paths(package, run=run_read, *, user=USER):
    package = require_package(package)
    need(isinstance(user,str) and re.fullmatch(r"0|[1-9][0-9]{0,8}",user), "INVALID_ANDROID_USER")
    output = run([PM, 'list', 'packages', '--user', user, package])
    lines = output.splitlines()
    need(all(x.startswith('package:') and q.PACKAGE.fullmatch(x[8:]) for x in lines), 'PM_PACKAGE_LIST_INVALID')
    matches = [x for x in lines if x == 'package:' + package]
    need(len(matches) <= 1, 'PM_PACKAGE_DUPLICATE')
    if not matches:
        return []
    lines = run([PM, 'path', '--user', user, package]).splitlines()
    need(1 <= len(lines) <= 32 and all(x.startswith('package:') for x in lines), 'PM_APK_PATH_INVALID')
    paths = [r.path_value(x[8:]) for x in lines]
    need(len(set(paths)) == len(paths) and all(p.suffix == '.apk' for p in paths), 'PM_APK_PATH_INVALID')
    return sorted(paths)


def apk_identity(raw, package, signer, aapt, run=run_read):
    # Independent tools inspect the exact captured bytes, not a mutable device path.
    with tempfile.TemporaryDirectory(prefix='xbs-r11c-apk-') as d:
        p = Path(d)/'captured.apk'
        p.write_bytes(raw)
        sig = re.findall(r'(?m)^Signer #\d+ certificate SHA-256 digest:\s*([0-9a-fA-F]{64})\s*$',
                         run([str(signer), 'verify', '--print-certs', str(p)]))
        badging = run([str(aapt), 'dump', 'badging', str(p)])
        rows = re.findall(r"(?m)^package: name='([^']+)' versionCode='([0-9]+)' versionName='([^']*)'", badging)
        need(len(sig) == len(rows) == 1 and rows[0][0] == package, 'APK_IDENTITY_INVALID')
        _, code, version = rows[0]
        need(len(version)<=160 and not any(ord(c)<32 for c in version) and 0 < int(code) <= 2**63-1, 'APK_VERSION_INVALID')
        need(q.digest(q.regular_bytes(p, q.MAX_ARCHIVE)) == q.digest(raw), 'APK_VERIFIER_CHANGED_BYTES')
        return {'sha256': q.digest(raw), 'signer': sig[0].lower(), 'version': version, 'version_code': int(code)}


def installed_package(package, verifier, *, run=run_read, monolithic=False, user=USER):
    paths = package_paths(package, run, user=user)
    if not paths:
        return None
    need(not monolithic or len(paths) == 1, 'COMPANION_SPLIT_INSTALL_UNSUPPORTED')
    base = [p for p in paths if p.name == 'base.apk']
    need(len(paths) == 1 or len(base) == 1, 'BASE_APK_AMBIGUOUS')
    identities = {p: verifier(q.regular_bytes(p, q.MAX_ARCHIVE), package) for p in paths}
    first = identities[base[0] if base else paths[0]]
    need(all((i['signer'], i['version_code']) == (first['signer'], first['version_code']) for i in identities.values()), 'SPLIT_APK_IDENTITY_DRIFT')
    need(package_paths(package, run, user=user) == paths and all(q.digest(q.regular_bytes(p, q.MAX_ARCHIVE)) == i['sha256'] for p,i in identities.items()), 'INSTALLED_APK_CHANGED_DURING_READ')
    return first


def installed_module(root):
    slots = r.module_slots(root)
    need('modules_update' not in slots, 'PENDING_XBS_MODULE_UPDATE')
    if 'modules' not in slots:
        return dict.fromkeys(MODULE_KEYS), slots
    p = root/'modules'/'XtremeBS'
    need(all(r.capture(p/name)[0]['kind']=='absent' for name in ('remove','update')), 'PENDING_XBS_MODULE_TRANSITION')
    props_raw = q.regular_bytes(p/'module.prop', r.MAX_FILE)
    props = q.module_properties(props_raw)
    rt = p/'runtime'/'arm64-v8a'
    manifest_raw = q.regular_bytes(rt/'runtime-manifest.json', r.MAX_FILE)
    manifest = q.decode_json(manifest_raw)
    need(manifest['schema_version'] == 2 and manifest['module']['id'] == 'XtremeBS' and set(manifest['runtime']) == set(RUNTIME_NAMES), 'INSTALLED_MODULE_MANIFEST_INVALID')
    hashes = {}
    for name in RUNTIME_NAMES:
        raw = q.regular_bytes(rt/name, q.MAX_ARCHIVE)
        entry = manifest['runtime'][name]
        need(entry['path'] == 'runtime/arm64-v8a/'+name and entry['kind'] == 'go-native' and entry['goos'] == 'android' and entry['goarch'] == 'arm64' and entry['sha256'] == q.digest(raw), 'INSTALLED_RUNTIME_IDENTITY_DRIFT')
        hashes[name] = q.digest(raw)
    need(all(r.capture(p/name)[0]['kind']=='absent' for name in ('remove','update')) and slots == r.module_slots(root) and slots['modules']['module_prop'] == q.digest(props_raw) and q.digest(q.regular_bytes(rt/'runtime-manifest.json', r.MAX_FILE)) == q.digest(manifest_raw), 'INSTALLED_MODULE_CHANGED_DURING_READ')
    need(all(q.digest(q.regular_bytes(rt/n, q.MAX_ARCHIVE)) == h for n,h in hashes.items()), 'INSTALLED_RUNTIME_CHANGED_DURING_READ')
    return {'module_id': props['id'], 'module_version': props['version'], 'module_version_code': int(props['versionCode']), 'module_prop_sha256': q.digest(props_raw), 'runtime_manifest_sha256': q.digest(manifest_raw), 'runtime_sha256': hashes}, slots


def config_records(config, list_dir, essentials, roots, *, daemon_cwd=None):
    """The same canonical records consumed by the R11B backup."""
    roots = r.validate_roots(roots, Path('/data/adb/.xbs-r11c-reserved'))
    paths, cfg_sha = r.collect(config, list_dir, essentials, roots, daemon_cwd=daemon_cwd)
    rows = [{'path': str(p), 'state': r.capture(p)[0]} for p in paths]
    need(sum(x['state'].get('size', 0) for x in rows) <= r.MAX_TOTAL, 'CONFIG_SNAPSHOT_TOO_LARGE')
    need(r.collect(config, list_dir, essentials, roots, daemon_cwd=daemon_cwd) == (paths, cfg_sha) and all(r.capture(x['path'])[0] == x['state'] for x in rows), 'CONFIG_SNAPSHOT_DRIFT')
    return rows


def inventory(source, tree, manager, manager_package, disposable, config, list_dir, essentials, roots, verifier, *, daemon_cwd=None, run=run_read, module_root=r.MODULE_ROOT, manager_bins=MANAGER_BINS, boot=r.boot_digest):
    need(isinstance(source,str) and re.fullmatch('[0-9a-f]{40}',source) and isinstance(tree,str) and re.fullmatch('[0-9a-f]{40}',tree), 'SOURCE_IDENTITY_INVALID')
    need(type(disposable) is bool and manager in manager_bins and manager_package != q.PKG, 'MANAGER_IDENTITY_INVALID')
    start = boot()
    props = {k:run([GETPROP,k]) for k in PROPERTIES}
    need(props[PROPERTIES[0]] == '36' and props[PROPERTIES[1]] == 'arm64-v8a' and all(props[k] in ('','0') for k in PROPERTIES[2:]), 'PHYSICAL_API36_ARM64_REQUIRED')
    with r.parent(manager_bins[manager]) as (fd,name):
        st = os.stat(name,dir_fd=fd,follow_symlinks=False)
        need(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_mode & 0o111 and not st.st_mode & 0o022, 'ROOT_MANAGER_BINARY_UNSAFE')
    mgr = installed_package(manager_package, verifier, run=run)
    need(mgr is not None, 'ROOT_MANAGER_PACKAGE_MISSING')
    module, slots = installed_module(module_root)
    companion = installed_package(q.PKG, verifier, run=run, monolithic=True)
    rows = config_records(config,list_dir,essentials,roots,daemon_cwd=daemon_cwd)
    need(start == boot() and slots == r.module_slots(module_root), 'DEVICE_CHANGED_DURING_INVENTORY')
    result = {'schema':'xbs-r11a-inventory/v1','source_sha':source,'source_tree':tree,'api':36,'abi':'arm64-v8a','is_emulator':False,'device_is_disposable':disposable,'read_only_consent':True,
              'manager':manager,'manager_package':manager_package,'manager_version':str(mgr['version_code']),'manager_signer_sha256':mgr['signer'],'boot_nonce_sha256':start,'module_present':module['module_id'] is not None,'companion_present':companion is not None,**module,
              'installed_companion_sha256':companion['sha256'] if companion else None,'installed_companion_signer_sha256':companion['signer'] if companion else None,'state_snapshot_sha256':r.digest(rows)}
    need(set(result) == q.INVENTORY_KEYS, 'INVENTORY_CONTRACT_DRIFT')
    return result


def rehearsal(info, candidate, vault_path, backup_sha, module_raw, apk_raw, *, independent_recovery, approval=None):
    """Exact artifacts in a private vault; no manager or package install calls."""
    q.validate_inventory(info,candidate,allow_personal=True)
    need(candidate['scope'] == 'LIVE_PROVIDER_BYTES_ONLY' and independent_recovery is True, 'FRESH_PROVIDER_AND_RECOVERY_REQUIRED')
    need(q.digest(module_raw)==candidate['module_sha256'] and q.digest(apk_raw)==candidate['debug_apk_sha256'], 'INSTALL_PAYLOAD_DRIFT')
    need(not info['companion_present'] or info['installed_companion_signer_sha256'] == candidate['debug_signer_sha256'], 'COMPANION_UPGRADE_SIGNER_MISMATCH')
    with r.vault(vault_path) as fd:
        m=r.load_backup(fd,backup_sha)
        need(m['inventory']==info and info['boot_nonce_sha256']==r.boot_digest(),'PREINSTALL_INVENTORY_DRIFT')
        need(info['state_snapshot_sha256']==r.digest(m['records']) and r.same_config(m,require_roster=True), 'PREINSTALL_CONFIG_SNAPSHOT_DRIFT')
        plan={'schema':'xbs-r11c-install-rehearsal/v2','candidate':candidate,'source':candidate['source_sha'],'tree':candidate['source_tree'],'backup':backup_sha,'inventory':r.digest(info),'module':candidate['module_sha256'],'apk':candidate['debug_apk_sha256'],'manager':info['manager'],'boot':info['boot_nonce_sha256'],'independent_recovery_confirmed':True}
        identity=r.digest(plan)
        if approval is None:
            return {'approval_sha256':identity,'plan':plan,'payloads_staged':False,'installation_performed':False,'physical_qualified':False}
        need(approval==identity,'REHEARSAL_APPROVAL_DRIFT')
        for name,data in (('candidate-module',module_raw),('candidate-apk',apk_raw)):
            try: existing=r.read_at(fd,name,q.MAX_ARCHIVE)
            except FileNotFoundError:r.atomic_at(fd,name,data)
            else:need(existing==data,'STAGED_CANDIDATE_DRIFT')
            need(r.read_at(fd,name,q.MAX_ARCHIVE)==data,'STAGED_CANDIDATE_DRIFT')
        raw=r.canonical(plan)
        try: existing=r.read_at(fd,'install-rehearsal.json')
        except FileNotFoundError:r.atomic_at(fd,'install-rehearsal.json',raw)
        else:need(existing==raw,'STAGED_REHEARSAL_DRIFT')
        return {'approval_sha256':identity,'plan':plan,'payloads_staged':True,'installation_performed':False,'physical_qualified':False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--repo',type=Path,default=Path(__file__).resolve().parents[2]);p.add_argument('--source',required=True)
    p.add_argument('--ack',required=True);p.add_argument('--manager',choices=tuple(MANAGER_BINS),required=True);p.add_argument('--manager-package',required=True);p.add_argument('--disposable',action='store_true')
    p.add_argument('--config',type=Path,required=True);p.add_argument('--list-dir',type=Path,required=True);p.add_argument('--essentials',type=Path,required=True);p.add_argument('--root',action='append',required=True);p.add_argument('--daemon-cwd',type=Path)
    p.add_argument('--apksigner',type=Path,required=True);p.add_argument('--aapt',type=Path,required=True)
    p.add_argument('--vault',type=Path);p.add_argument('--backup-sha256');p.add_argument('--run',type=int,action='append',default=[]);p.add_argument('--module-artifact',type=Path);p.add_argument('--api36-artifact',type=Path);p.add_argument('--debug-artifact',type=Path);p.add_argument('--independent-recovery-confirmed',action='store_true');p.add_argument('--approve-rehearsal')
    args=p.parse_args()
    try:
        need(args.ack==ACK and os.geteuid()==0,'READ_ONLY_ROOT_CONSENT_REQUIRED')
        tree,_=q.verified_local_source(args.repo,args.source)
        signer,aapt=args.apksigner.resolve(strict=True),args.aapt.resolve(strict=True)
        need(signer.is_file() and aapt.is_file(),'APK_VERIFICATION_TOOLS_REQUIRED')
        info=inventory(args.source,tree,args.manager,args.manager_package,args.disposable,args.config,args.list_dir,args.essentials,args.root,lambda data,pkg:apk_identity(data,pkg,signer,aapt),daemon_cwd=args.daemon_cwd)
        if args.vault:
            need(args.backup_sha256 and args.run and all((args.module_artifact,args.api36_artifact,args.debug_artifact)),'REHEARSAL_INPUTS_REQUIRED')
            baseline=q.live_metadata(args.repo,args.source,args.run)
            candidate=q.candidate_from_archives(baseline,args.module_artifact,args.api36_artifact,args.debug_artifact,verify_tools=lambda *data:q.verify_candidate_tools(args.repo,*data,apk_tools=(signer,aapt)))
            records={x['role']:x for x in baseline['artifact_metadata']}
            module_raw=q.checksummed_member(q.checked_archive(args.module_artifact,records['module']),'XtremeBS-go.zip')
            apk_raw=q.checksummed_member(q.checked_archive(args.debug_artifact,records['debug']),'xbs-companion-r05c-api36-debug.apk')
            # Re-observe after potentially lengthy artifact verification.
            fresh=inventory(args.source,tree,args.manager,args.manager_package,args.disposable,args.config,args.list_dir,args.essentials,args.root,lambda data,pkg:apk_identity(data,pkg,signer,aapt),daemon_cwd=args.daemon_cwd)
            need(fresh==info,'PREINSTALL_INVENTORY_DRIFT')
            info=rehearsal(fresh,candidate,args.vault,args.backup_sha256,module_raw,apk_raw,independent_recovery=args.independent_recovery_confirmed,approval=args.approve_rehearsal)
        else:
            need(not any((args.backup_sha256,args.run,args.module_artifact,args.api36_artifact,args.debug_artifact,args.approve_rehearsal,args.independent_recovery_confirmed)),'REHEARSAL_VAULT_REQUIRED')
        print(r.canonical(info).decode())
        return 0
    except (q.Refused,OSError,ValueError,KeyError,TypeError,OverflowError) as exc:
        print('R11C_REFUSED '+(str(exc) if isinstance(exc,q.Refused) else 'INVALID_OR_UNAVAILABLE_INPUT'),file=sys.stderr)
        return 2


if __name__=='__main__':
    raise SystemExit(main())
