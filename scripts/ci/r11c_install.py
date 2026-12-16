#!/usr/bin/env python3
"""Explicit, source-bound R11C installation transaction. Never reboots the phone.

Only a separately approved, rehearsed candidate can reach the fixed manager/PM
commands. A durable intent is recorded before each external mutation. Unknown
intermediate states are not replayed, and no output of a manager is a receipt.
"""
from __future__ import annotations
import argparse
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys

import r11a_readiness as q
import r11b_recovery as r
import r11c_device as c
import r11c_companion as companion
import r11g_maintenance as maintenance

need = q.need
JOURNAL = 'installation.json'
ACK = 'I_AUTHORIZE_EXACT_XBS_INSTALL_TRANSACTION'
RUNTIME = ('module.prop', 'runtime/arm64-v8a/runtime-manifest.json',
           *('runtime/arm64-v8a/'+n for n in c.RUNTIME_NAMES))


def optional(fd, name):
    try:
        return q.decode_json(r.read_at(fd, name))
    except FileNotFoundError:
        return None


def save(fd, journal):
    r.atomic_at(fd, JOURNAL, r.canonical(journal))


def module_identity(raw):
    members = q.zip_members(raw)
    q.module_properties(members['module.prop'])
    # Installer metadata is not necessarily retained by the root manager.
    files = {p:q.digest(data) for p,data in members.items()
             if not p.startswith(('META-INF/','.git')) and p not in
             ('customize.sh','README.md','system/placeholder')}
    need(set(RUNTIME) <= set(files), 'MODULE_RUNTIME_INCOMPLETE')
    return files


def partial_members(path, allowed):
    """Prove every staged member is a subset of the reviewed ZIP, not just runtime files."""
    observed={}; count=0
    def walk(directory,prefix=''):
        nonlocal count
        with r.directory(directory) as fd:
            for name in sorted(os.listdir(fd)):
                count+=1;need(count<=2048,'PARTIAL_MODULE_MEMBER_LIMIT')
                rel=prefix+name
                state,_=r.capture_at(fd,name,bound=q.MAX_ARCHIVE)
                if state['kind']=='dir':
                    need(any(x.startswith(rel+'/') for x in allowed),'PARTIAL_MODULE_UNKNOWN_DIRECTORY')
                    walk(directory/name,rel+'/')
                else:
                    need(state['kind']=='file' and rel in allowed and state['sha256']==allowed[rel],'PARTIAL_MODULE_UNKNOWN_MEMBER')
                    observed[rel]=state['sha256']
    walk(path)
    need(observed,'PARTIAL_MODULE_EMPTY_UNOWNED')
    return observed


def slot_observation(root, known, *, partial_target=None, archives=None):
    """Read exact slots or, only for a journal-owned step, a bounded staged subset."""
    result={}; props={}; paths=set().union(*(set(v) for v in known.values()))
    for slot in ('modules','modules_update'):
        p=root/slot/'XtremeBS'
        state,_=r.capture(p)
        if state['kind']=='absent':continue
        need(state['kind']=='dir','MODULE_SLOT_NOT_DIRECTORY')
        prop,_=r.capture(p/'module.prop')
        prop_hash=prop.get('sha256');props[slot]=prop_hash
        markers={}
        for marker in ('update','remove','disable'):
            state=r.capture(p/marker)[0]
            need(state['kind'] in ('absent','file'),'UNSAFE_MODULE_MARKER')
            markers['disabled' if marker=='disable' else marker]=state['kind']=='file'
        observed={}
        for name in sorted(paths):
            state,_=r.capture(p/name,bound=q.MAX_ARCHIVE)
            need(state['kind'] in ('absent','file'),'MODULE_MEMBER_NOT_REGULAR')
            observed[name]=state.get('sha256')
        matches=sorted(k for k,files in known.items() if all(observed[n]==h for n,h in files.items()) and all(observed[n] is None for n in paths-set(files)))
        for unexpected in ('post-fs-data.sh','uninstall.sh','system.prop','sepolicy.rule','skip_mount','.ksu_hot_install'):
            if unexpected not in paths:
                need(r.capture(p/unexpected)[0]['kind']=='absent','UNEXPECTED_MODULE_CONTROL_FILE')
        partial=False; detail=None
        prop_known=any(prop_hash==v['module.prop'] for v in known.values())
        # A normal active placeholder retains all old payload bytes (or only
        # module.prop on a fresh install). Missing old runtime is NOT safe.
        previous=known.get('previous')
        old_payload=previous and all(observed[n]==previous.get(n) for n in paths if n!='module.prop')
        candidate_payload=all(observed[n]==known['candidate'].get(n) for n in paths if n!='module.prop')
        empty_payload=all(observed[n] is None for n in paths if n!='module.prop')
        placeholder=not matches and slot=='modules' and markers['update'] and prop_known and (old_payload or candidate_payload or (previous is None and empty_payload))
        if not matches and slot=='modules_update' and partial_target is not None:
            need(partial_target in known and archives is not None,'PARTIAL_MODULE_CONTEXT_REQUIRED')
            # Manager marker files are excluded only if empty and recognized.
            allowed=dict(archives[partial_target]);allowed.update({name:q.digest(b'') for name in ('disable','update')})
            need(not markers['remove'] and prop_hash in (None,known[partial_target]['module.prop']),'PARTIAL_MODULE_TARGET_DRIFT')
            detail=partial_members(p,allowed)
            # Require a target-owned identity-bearing member; shared script
            # bytes or a marker alone cannot establish ownership of a partial slot.
            others=[v for k,v in known.items() if k!=partial_target]
            need(any(n in known[partial_target] and all(v.get(n)!=h for v in others) for n,h in detail.items()),'PARTIAL_MODULE_IDENTITY_UNPROVEN')
            need(partial_members(p,allowed)==detail,'MODULE_SLOT_CHANGED_DURING_READ')
            partial=True
        else:
            need(prop_known,'UNRECOGNIZED_MODULE_SLOT')
        need(matches or placeholder or partial,'UNRECOGNIZED_MODULE_PAYLOAD')
        # A known runtime digest is not permission to ignore extra executable
        # payloads or foreign overlay files. Verify the complete slot, including
        # manager-retained installer-only members and empty control markers.
        if archives is not None and not partial:
            options=matches or ([k for k,ok in (('previous',old_payload),('candidate',candidate_payload)) if ok] or ['candidate'])
            proved=False
            for k in options:
                allowed=dict(archives[k])
                if placeholder and empty_payload:allowed={'module.prop':prop_hash}
                allowed.update({'module.prop':prop_hash,**{name:q.digest(b'') for name in ('disable','update','remove')}})
                try:members=partial_members(p,allowed)
                except q.Refused:continue
                need(partial_members(p,allowed)==members,'MODULE_SLOT_CHANGED_DURING_READ')
                proved=True;break
            need(proved,'MODULE_SLOT_UNREVIEWED_MEMBER')
        result[slot]={'matches':matches,'placeholder':bool(placeholder),**markers,'files':r.digest(observed)}
        if partial:result[slot]['partial']=partial_target;result[slot]['partial_files']=r.digest(detail)
    if any(v['placeholder'] for v in result.values()):
        staged=result.get('modules_update',{})
        need((staged.get('matches') and props['modules']==props['modules_update']) or
             (partial_target is not None and staged.get('partial')==partial_target and props['modules']==known[partial_target]['module.prop']), 'ORPHAN_MODULE_UPDATE_PLACEHOLDER')
    staged=result.get('modules_update')
    if staged and staged['matches']:
        target=partial_target if partial_target in staged['matches'] else staged['matches'][0]
        active=result.get('modules')
        if not active or not active['update'] or active['remove'] or props['modules']!=known[target]['module.prop']:
            need(partial_target==target and not staged['remove'] and (not active or not active['remove']),'MODULE_UPDATE_HANDOFF_INCOMPLETE')
            # Exact staged bytes alone do not prove the manager committed its
            # update intent. The same reviewed manager command can be retried.
            staged['partial']=target;staged['partial_files']=r.digest(partial_members(root/'modules_update'/'XtremeBS',archives[target] | {name:q.digest(b'') for name in ('disable','update')}))
            staged['matches']=[]
    if result.get('modules_update',{}).get('partial') and 'modules' in result:
        active=result['modules']
        need(not active['remove'],'PARTIAL_ACTIVE_SLOT_DRIFT')
        # One coherent reviewed payload (not arbitrary mixtures), with the
        # manager's rewritten module.prop and empty transition markers only.
        allowed_targets=active['matches'] or list(known)
        active_dir=root/'modules'/'XtremeBS'
        proved=False
        for k in allowed_targets:
            allowed=archives[k] | {'module.prop':props['modules']} | {name:q.digest(b'') for name in ('disable','update')}
            try: members=partial_members(active_dir,allowed)
            except q.Refused:continue
            if partial_members(active_dir,allowed)==members:
                active['partial_files']=r.digest(members);proved=True;break
        need(proved,'PARTIAL_ACTIVE_SLOT_DRIFT')
    # Verify slot roster and identity controls a second time; hash-checked
    # member reads above refuse concurrent byte replacement.
    for slot in ('modules','modules_update'):
        p=root/slot/'XtremeBS'
        need((r.capture(p)[0]['kind']=='dir')==(slot in result),'MODULE_SLOT_CHANGED_DURING_READ')
        if slot in result:
            need(r.capture(p/'module.prop')[0].get('sha256')==props[slot],'MODULE_SLOT_CHANGED_DURING_READ')
            for marker,key in (('disable','disabled'),('update','update'),('remove','remove')):
                need((r.capture(p/marker)[0]['kind']=='file')==result[slot][key],'MODULE_SLOT_CHANGED_DURING_READ')
    return result


def run_mutation(argv, *, data=None, timeout=120):
    """Bounded process group, no shell, no raw logs/arguments in receipts."""
    try:
        p = subprocess.Popen(argv,stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        try:
            p.communicate(data,timeout=timeout)
        except subprocess.TimeoutExpired:
            try:os.killpg(p.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            finally:p.wait()
            return 'timeout'
        except BaseException:
            try:os.killpg(p.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            finally:p.wait()
            raise
        return 'returned-zero' if p.returncode==0 else 'returned-nonzero'
    except OSError:
        return 'unavailable'


class Device:
    def __init__(self, info, verifier, *, root=r.MODULE_ROOT, manager_bins=c.MANAGER_BINS,
                 read=c.run_read, mutate=run_mutation, boot=r.boot_digest, data_roots=companion.DATA_ROOTS, runtime=maintenance.RUNTIME):
        self.info=info;self.verifier=verifier;self.root=root;self.bins=manager_bins
        self.read=read;self.mutate=mutate;self.boot=boot;self.data_roots=data_roots;self.runtime=runtime

    def manager(self):
        props={k:self.read([c.GETPROP,k]) for k in c.PROPERTIES}
        need(props[c.PROPERTIES[0]]=='36' and props[c.PROPERTIES[1]]=='arm64-v8a' and
             all(props[k] in ('','0') for k in c.PROPERTIES[2:]),'PHYSICAL_API36_ARM64_REQUIRED')
        path=self.bins[self.info['manager']]
        with r.parent(path) as (fd,name):
            s=os.stat(name,dir_fd=fd,follow_symlinks=False)
            need(stat.S_ISREG(s.st_mode) and s.st_uid==0 and s.st_mode&0o111 and not s.st_mode&0o022,'ROOT_MANAGER_BINARY_UNSAFE')
        mgr=c.installed_package(self.info['manager_package'],self.verifier,run=self.read)
        need(mgr and mgr['signer']==self.info['manager_signer_sha256'] and str(mgr['version_code'])==self.info['manager_version'],'ROOT_MANAGER_IDENTITY_DRIFT')
        return path

    def observe(self, known, *, partial_target=None, archives=None):
        boot=self.boot(); self.manager()
        slots=slot_observation(self.root,known,partial_target=partial_target,archives=archives)
        users=companion.roster(self.read,self.verifier)
        app=users["0"]["apk"]
        need(boot==self.boot(),'BOOT_CHANGED_DURING_TRANSACTION')
        manager_bytes=q.digest(q.regular_bytes(self.manager(),q.MAX_ARCHIVE))
        need(boot==self.boot(),'BOOT_CHANGED_DURING_TRANSACTION')
        return {'boot':boot,'slots':slots,'apk':app,'manager_binary':manager_bytes,'users':users}

    def guarded_module_mutation(self, manifest, invoke, *, existing_module):
        with maintenance.hold(self.runtime,manifest['config'],self.boot,existing_module=existing_module):
            need(same_config(manifest),'MAINTENANCE_CONFIGURATION_DRIFT')
            result=invoke()
            need(same_config(manifest),'MAINTENANCE_CONFIGURATION_DRIFT')
            return result

    def install_module(self, vault_path, fd, name, raw):
        # The manager requires a ZIP pathname. Its exact bytes are privately
        # staged and re-read under the same locked vault before invocation.
        leaf=name+'.zip'
        try: existing=r.read_at(fd,leaf,q.MAX_ARCHIVE)
        except FileNotFoundError:r.atomic_at(fd,leaf,raw)
        else:need(existing==raw,'INSTALL_COMMAND_PAYLOAD_DRIFT')
        need(r.read_at(fd,leaf,q.MAX_ARCHIVE)==raw,'INSTALL_COMMAND_PAYLOAD_DRIFT')
        mgr=str(self.manager()); path=str(vault_path/leaf)
        args=[mgr,'module','install',path] if self.info['manager']=='kernelsu' else [mgr,'--install-module',path]
        return self.mutate(args)

    def install_apk(self, raw, *, protect_data=False, rollback=False):
        self.manager()
        # Streaming avoids granting system_server access to the root vault.
        args=[c.PM,'install','-r']+(['--enable-rollback','0','--rollback-impact-level','2'] if protect_data else [])+(['-d'] if rollback else [])+(['--skip-enable'] if protect_data or rollback else [])+['--user',c.USER,'-S',str(len(raw)),'-']
        return self.mutate(args,data=raw)

    def rollback_records(self):
        return companion.rollback_records(self.read)

    def private_snapshot(self, users, *, backup_fd=None, temp_root=None):
        return companion.snapshot(users,self.read,roots=self.data_roots,backup_fd=backup_fd,temp_root=temp_root)

    def quiesce(self,users):
        companion.require_unlocked(self.read,users)
        for user in users:
            need(self.mutate([companion.AM,'force-stop','--user',user,q.PKG])=='returned-zero','COMPANION_FORCE_STOP_FAILED')

    def platform_rollback(self):
        self.manager()
        return self.mutate([c.PM,'rollback-app',q.PKG])

    def uninstall_new_apk(self):
        self.manager()
        return self.mutate([c.PM,'uninstall','--user',c.USER,q.PKG])

    def set_disabled(self, slot, disabled):
        need(slot in ('modules','modules_update'),'INVALID_MODULE_SLOT')
        p=self.root/slot/'XtremeBS'
        with r.directory(p) as fd:
            before=r.capture_at(fd,'disable')[0]
            need(before['kind'] in ('absent','file'),'DISABLE_MARKER_UNSAFE')
            if disabled and before['kind']=='absent':
                f=os.open('disable',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
                os.fsync(f);os.close(f);os.fsync(fd)
            elif not disabled and before['kind']=='file':
                need(r.capture_at(fd,'disable')[0]==before,'DISABLE_MARKER_DRIFT')
                os.unlink('disable',dir_fd=fd);os.fsync(fd)
        return 'returned-zero'

    def mark_remove(self):
        # Fresh-install rollback only, after a verified disable/reboot.
        p=self.root/'modules'/'XtremeBS'
        with r.directory(p) as fd:
            need(r.capture_at(fd,'disable')[0]['kind']=='file','ROLLBACK_MODULE_NOT_DISABLED')
            try: f=os.open('remove',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
            except FileExistsError:need(r.capture_at(fd,'remove')[0]['kind']=='file','UNSAFE_MODULE_MARKER')
            else:os.fsync(f);os.close(f);os.fsync(fd)
        return 'returned-zero'


def context(fd, backup, rehearsal_sha, verifier, source, tree):
    m=r.load_backup(fd,backup); raw=r.read_at(fd,'install-rehearsal.json'); plan=q.decode_json(raw)
    need(q.hash_value(rehearsal_sha) and q.digest(raw)==rehearsal_sha,'REHEARSAL_DIGEST_DRIFT')
    info=m['inventory']; cand=plan['candidate']
    need(plan['schema']=='xbs-r11c-install-rehearsal/v2' and plan['backup']==backup and
         plan['inventory']==r.digest(info) and plan['source']==source==cand['source_sha'] and
         plan['tree']==tree==cand['source_tree'] and plan['independent_recovery_confirmed'] is True and
         cand['scope']=='LIVE_PROVIDER_BYTES_ONLY','INSTALL_REHEARSAL_DRIFT')
    q.validate_inventory(info,cand,allow_personal=True)
    payloads={k:r.read_at(fd,'candidate-'+k,q.MAX_ARCHIVE) for k in ('module','apk')}
    need(q.digest(payloads['module'])==plan['module']==cand['module_sha256'] and
         q.digest(payloads['apk'])==plan['apk']==cand['debug_apk_sha256'],'INSTALL_PAYLOAD_DRIFT')
    known={'candidate':module_identity(payloads['module'])}
    def matches_identity(files, identity):
        return (files['module.prop']==identity['module_prop_sha256'] and
                files['runtime/arm64-v8a/runtime-manifest.json']==identity['runtime_manifest_sha256'] and
                all(files['runtime/arm64-v8a/'+n]==identity['runtime_sha256'][n] for n in c.RUNTIME_NAMES))
    need(matches_identity(known['candidate'],cand),'CANDIDATE_MODULE_IDENTITY_DRIFT')
    ca=verifier(payloads['apk'],q.PKG)
    need(ca['sha256']==cand['debug_apk_sha256'] and ca['signer']==cand['debug_signer_sha256'],'CANDIDATE_APK_IDENTITY_DRIFT')
    old=None
    if info['module_present']:
        payloads['previous-module']=r.read_at(fd,'previous-module',q.MAX_ARCHIVE)
        known['previous']=module_identity(payloads['previous-module'])
        need(matches_identity(known['previous'],info),'PREVIOUS_MODULE_IDENTITY_DRIFT')
        need(cand['module_version_code']>=info['module_version_code'],'CANDIDATE_MODULE_DOWNGRADE_REFUSED')
    if info['companion_present']:
        payloads['previous-apk']=r.read_at(fd,'previous-apk',q.MAX_ARCHIVE)
        old=verifier(payloads['previous-apk'],q.PKG)
        need(old['sha256']==info['installed_companion_sha256'] and old['signer']==info['installed_companion_signer_sha256']==ca['signer'],'PREVIOUS_APK_IDENTITY_DRIFT')
        need(ca['version_code']>=old['version_code'],'CANDIDATE_VERSION_DOWNGRADE_REFUSED')
    return m,plan,known,payloads,ca,old


def exact_slot(obs, slot, target):
    s=obs['slots'].get(slot)
    return bool(s and target in s['matches'] and not s['remove'] and not s['placeholder'])


def staged_or_active(obs,target):
    return exact_slot(obs,'modules_update',target) or ('modules_update' not in obs['slots'] and exact_slot(obs,'modules',target) and not obs['slots']['modules']['update'])


def booted(obs,target):
    return set(obs['slots'])=={'modules'} and exact_slot(obs,'modules',target) and not obs['slots']['modules']['update']


def same_config(m):
    return r.same_config(m,require_roster=True)


def initial(obs,m,old):
    need(obs['boot']==m['boot'] and obs['apk']==old and same_config(m),'PREINSTALL_OBSERVATION_DRIFT')
    if m['inventory']['module_present']:
        need(booted(obs,'previous'),'PREINSTALL_MODULE_DRIFT')
    else:need(not obs['slots'],'PREINSTALL_MODULE_DRIFT')


def step(fd,journal,name,observe,target,precondition,invoke,*,retry=None,partial_precondition=None,reconcile=None):
    """Reconcile an already executed step; no blind external-command replay."""
    obs=observe(); steps=journal['steps']; rec=steps.get(name)
    if rec and rec['state']=='done':
        need(target(obs),'COMPLETED_STEP_POSTIMAGE_DRIFT '+name)
        return obs
    if target(obs):
        if rec is not None and reconcile is not None:
            reconcile(obs)
        steps[name]={'state':'done','observation':r.digest(obs),'result':'observed'};save(fd,journal);return obs
    if rec and partial_precondition is not None and obs['slots'].get('modules_update',{}).get('partial'):
        need(rec['state']=='intent','INTERRUPTED_STEP_STATE_DRIFT')
        partial_precondition(obs)
        expected=r.digest({'partial-retry':name,'transaction':journal['approval'],'original':rec['before'],'observed':r.digest(obs),'boot':obs['boot']})
        need(retry==expected,'PARTIAL_MODULE_RETRY_REQUIRES_REVIEW '+expected)
    else:
        precondition(obs)
        if rec:
            need(rec['state']=='intent' and rec['before']==r.digest(obs),'INTERRUPTED_STEP_STATE_DRIFT')
            expected=r.digest({'retry':name,'transaction':journal['approval'],'before':rec['before'],'boot':obs['boot']})
            need(retry==expected,'INTERRUPTED_STEP_RETRY_REQUIRES_REVIEW '+expected)
    steps[name]={'state':'intent','before':r.digest(obs),'original_before':rec.get('original_before',rec['before']) if rec else r.digest(obs)};save(fd,journal)
    result=invoke()
    obs=observe()
    if not target(obs):
        steps[name]['result']=result;save(fd,journal)
        raise q.Refused('STEP_TARGET_NOT_OBSERVED '+name)
    steps[name]={'state':'done','observation':r.digest(obs),'result':result};save(fd,journal)
    return obs


def execute(vault_path, backup, rehearsal_sha, source, tree, device, *, action, approval=None, retry=None):
    vp=r.path_value(vault_path)
    with r.vault(vp) as fd:
        m,plan,known,data,ca,old=context(fd,backup,rehearsal_sha,device.verifier,source,tree)
        need(device.info==m['inventory'],'INSTALL_DEVICE_CONTEXT_DRIFT')
        j=optional(fd,JOURNAL)
        archives={'candidate':{p:q.digest(v) for p,v in q.zip_members(data['module']).items()}}
        if 'previous-module' in data:archives['previous']={p:q.digest(v) for p,v in q.zip_members(data['previous-module']).items()}
        def raw_observe():
            partial_target=None
            if j is not None:
                if j['phase']=='install' and j['steps'].get('module',{}).get('state')=='intent' and device.boot()==j['intent']['before']['boot']:
                    partial_target='candidate'
                elif j['phase']=='rollback' and j['steps'].get('rollback-module',{}).get('state')=='intent' and device.boot()==j.get('rollback_boot') and 'previous' in known:
                    partial_target='previous'
            return device.observe(known,partial_target=partial_target,archives=archives)
        observe=raw_observe
        obs=observe()
        if j is None:
            initial(obs,m,old)
            users=companion.installed_users(obs['users'])
            need((old is not None and '0' in users) or (old is None and not users and not any(v['known'] for v in obs['users'].values())), 'COMPANION_NONOWNER_OR_RETAINED_INSTALLATION')
            companion.require_unlocked(device.read,users or ['0'])
            companion.check_uninstalled_data(obs['users'],device.read,roots=device.data_roots)
            prior_rollbacks=device.rollback_records() if old else []
            need(not any(x['state'] in ('available','enabling') for x in prior_rollbacks),'EXISTING_COMPANION_ROLLBACK_CONFLICT')
            intent={'schema':'xbs-r11c-transaction/v1','backup':backup,'rehearsal':rehearsal_sha,'before':obs,'source':source,'tree':tree,'rollback_ids':[x['id'] for x in prior_rollbacks],'companion_data_policy':'platform-restore' if old else 'fresh-owner-only', 'enabled_settings':companion.enabled_settings(device.read,users) if old else {}}
            expected=r.digest(intent)
            if action=='status':return {'phase':'not-started','steps':{},'approval_sha256':expected,'physical_qualified':False}
            if action=='plan':return {'approval_sha256':expected,'installation_performed':False,'physical_qualified':False,'affected_android_users':users or ['0'],'companion_data_policy':intent['companion_data_policy']}
            need(action=='install' and approval==expected,'INSTALL_APPROVAL_REQUIRED')
            j={'intent':intent,'approval':expected,'steps':{},'phase':'install'};save(fd,j)
        else:
            need(j['intent']['backup']==backup and j['intent']['rehearsal']==rehearsal_sha and j['intent']['source']==source and j['intent']['tree']==tree and j['approval']==r.digest(j['intent']),'INSTALL_JOURNAL_DRIFT')
        need('users' in j['intent']['before'] and 'rollback_ids' in j['intent'],'LEGACY_INSTALL_JOURNAL_REQUIRES_REVIEW')
        before_users=j['intent']['before']['users']
        users=companion.installed_users(before_users)
        def user_check(o):
            companion.require_users(before_users,o['users'],o['apk'],frozen=bool(j.get('vault_freeze_started') and not j.get('vault_freeze_finished')))
            if users and o['apk'] is not None and (j.get('vault_freeze_started') or 'enabled_settings' in j['intent']):
                settings=companion.enabled_settings(device.read,users)
                wanted=j['vault_restore_plan']['enabled'] if j.get('vault_freeze_started') else j['intent']['enabled_settings']
                need(all(settings[u]==wanted[u] or j.get('vault_freeze_started') and not j.get('vault_freeze_finished') and settings[u]==3 for u in users),'COMPANION_ENABLE_SETTING_DRIFT')
            need(o['apk'] in (ca,old),'COMPANION_APK_UNEXPECTED')
        user_check(obs)
        pin_users=[]
        if 'companion_preimage' in j:
            saved_data=companion.verify_backup(fd,users,j['companion_preimage'])
            pin_users=[u for u in users if any(saved_data['records'].get(u+'/'+kind+'/shared_prefs/tasker_host_pin_v2.xml',{}).get('kind')=='file' for kind in ('ce','de'))]
        # A private file/UID match is not evidence that a non-exportable key
        # still verifies a genuine previously signed Tasker configuration.
        tasker_evidence={'tasker_pinned_users':pin_users,'tasker_continuity':'device-verification-required' if pin_users else 'no-saved-pin-observed','tasker_authorization_continuity_verified':False}
        expected_manager=j['intent']['before']['manager_binary']
        need(obs['manager_binary']==expected_manager,'ROOT_MANAGER_BINARY_DRIFT')
        def checked_observe():
            o=raw_observe()
            need(o['manager_binary']==expected_manager,'ROOT_MANAGER_BINARY_DRIFT')
            user_check(o)
            return o
        observe=checked_observe
        if action=='status':
            return {'phase':j['phase'],'steps':j['steps'],'approval_sha256':j['approval'],'boot_changed':obs['boot']!=j['intent']['before']['boot'],'companion_backup_verified':'companion_preimage' in j,'companion_rollback_id':j.get('companion_rollback_id'),'companion_data_restored':j.get('companion_data_restored',False),**tasker_evidence,'physical_qualified':False}
        if action=='verify':
            need(j['phase'] in ('awaiting-reboot','installed'),'INSTALL_NOT_READY_FOR_VERIFICATION')
            need(obs['boot']!=j['intent']['before']['boot'] and device.read([c.GETPROP,'sys.boot_completed'])=='1','REAL_COMPLETED_REBOOT_REQUIRED')
            need(booted(obs,'candidate') and obs['apk']==ca,'POSTBOOT_INSTALL_IDENTITY_DRIFT')
            # Existing user configuration must survive the boot. Fresh defaults
            # are not equivalent to preservation of a prior configuration.
            if m['inventory']['module_present']:
                need(same_config(m),'UPGRADE_CONFIGURATION_DRIFT')
            if old and ca!=old:
                record=companion.exact_record(device.rollback_records(),j['intent']['rollback_ids'],ca,old,rollback_id=j.get('companion_rollback_id'))
                need(j.get('companion_rollback_id')==record['id'],'COMPANION_ROLLBACK_ID_DRIFT')
            j['phase']='installed';j['postboot']=r.digest(obs);save(fd,j)
            return {'installed_exact_candidate':True,'module_enabled':not obs['slots']['modules']['disabled'],'physical_qualified':False}
        if action=='install':
            need(approval==j['approval'] and j['phase'] in ('install','awaiting-reboot'),'INSTALL_APPROVAL_OR_PHASE_DRIFT')
            # Reconcile a reboot which occurred between the manager step and APK step.
            def pre_module(o):
                initial(o,m,old)
                need(o==j['intent']['before'],'INSTALL_PREIMAGE_DRIFT')
            def pre_apk(o):
                need(staged_or_active(o,'candidate') and o['apk']==old and
                     (o['boot']!=j['intent']['before']['boot'] or same_config(m)),'APK_PREIMAGE_DRIFT')
                if old and ca!=old:
                    device.quiesce(users)
                    need(device.private_snapshot(users,temp_root=vp)==j['companion_preimage'],'COMPANION_PREUPGRADE_DATA_DRIFT')
                    need(not any(x['state'] in ('available','enabling') for x in device.rollback_records()),'EXISTING_COMPANION_ROLLBACK_CONFLICT')
            # Capture the exact old durable-data/schema state before *any* module
            # or package mutation. Force-stop only approved installed profiles.
            if old and ca!=old and 'companion_preimage' not in j:
                companion.internal_storage(device.read)
                need(obs['apk']==old and obs==j['intent']['before'],'COMPANION_BACKUP_PREIMAGE_DRIFT')
                j['companion_snapshot_intent']=True;save(fd,j)
                device.quiesce(users)
                j['companion_preimage']=device.private_snapshot(users,backup_fd=fd,temp_root=vp);save(fd,j)
            def partial_install(o):
                need(o['boot']==j['intent']['before']['boot'] and o['apk']==old and same_config(m) and
                     o['slots'].get('modules_update',{}).get('partial')=='candidate','PARTIAL_MODULE_PREIMAGE_DRIFT')
                active=o['slots'].get('modules')
                need(not active or (not active['remove'] and (active['placeholder'] or 'previous' in active['matches'])),'PARTIAL_ACTIVE_SLOT_DRIFT')
            step(fd,j,'module',observe,lambda o:staged_or_active(o,'candidate'),pre_module,
                 lambda:device.guarded_module_mutation(m,lambda:device.install_module(vp,fd,'candidate-module',data['module']),existing_module=m['inventory']['module_present']),retry=retry,partial_precondition=partial_install,
                 reconcile=lambda o:device.guarded_module_mutation(m,lambda:None,existing_module=True))
            step(fd,j,'apk',observe,lambda o:o['apk']==ca,pre_apk,lambda:device.install_apk(data['apk'],protect_data=bool(old and ca!=old)),retry=retry)
            obs=observe();need(staged_or_active(obs,'candidate') and obs['apk']==ca,'INSTALL_FINAL_IDENTITY_DRIFT')
            if old and ca!=old:
                record=companion.exact_record(device.rollback_records(),j['intent']['rollback_ids'],ca,old,rollback_id=j.get('companion_rollback_id'))
                j['companion_rollback_id']=record['id']
            j['phase']='awaiting-reboot';save(fd,j)
            return {'candidate_staged':True,'reboot_required':obs['boot']==j['intent']['before']['boot'],'physical_qualified':False}
        # Rollback is separately authorized after the R11B emergency-disable,
        # reboot and configuration restore. Never delete an old companion app.
        need(action in ('rollback-plan','rollback','verify-rollback','activation-plan','activation'),'UNKNOWN_INSTALL_ACTION')
        if action in ('activation-plan','activation'):
            need(j['phase']=='rollback-activation-pending' and booted(obs,'previous') and obs['apk']==old and same_config(m),'ACTIVATION_PREIMAGE_DRIFT')
            wanted=j['intent']['before']['slots']['modules']['disabled']
            pending=j.get('activation_intent')
            if pending is not None:
                need(pending['disabled']==wanted,'ACTIVATION_INTENT_DRIFT')
                expected=pending['approval']
                need(obs['slots']['modules']['disabled']==wanted or (obs['boot']==pending['boot'] and r.digest(obs)==pending['before']),'ACTIVATION_PREIMAGE_DRIFT')
            else:
                expected=r.digest({'transaction':j['approval'],'activation':obs,'disabled':wanted})
            if action=='activation-plan':return {'approval_sha256':expected,'restore_disabled':wanted,'physical_qualified':False}
            need(approval==expected,'ACTIVATION_APPROVAL_REQUIRED')
            if pending is None:
                pending={'approval':expected,'boot':obs['boot'],'disabled':wanted,'before':r.digest(obs)}
                j['activation_intent']=pending;save(fd,j)
            if obs['slots']['modules']['disabled']!=wanted:device.set_disabled('modules',wanted)
            now=observe();need(booted(now,'previous') and now['slots']['modules']['disabled']==wanted,'ACTIVATION_POSTIMAGE_DRIFT')
            j['rollback_boot']=pending['boot'];j['phase']='rollback-awaiting-reboot';save(fd,j)
            return {'activation_marker_restored':True,'reboot_required':now['boot']==pending['boot'],'physical_qualified':False}
        if action=='verify-rollback':
            need(j['phase'] in ('rollback-awaiting-reboot','rolled-back','rollback-activation-pending'),'ROLLBACK_NOT_READY')
            required_boot=j.get('activation_intent',{}).get('boot',j['rollback_boot'])
            need(obs['boot']!=required_boot and device.read([c.GETPROP,'sys.boot_completed'])=='1','REAL_COMPLETED_REBOOT_REQUIRED')
            if old and ca!=old:
                need(j.get('companion_data_restored') is True and device.private_snapshot(users,temp_root=vp)==j['companion_preimage'],'COMPANION_PRIVATE_DATA_RESTORE_DRIFT')
            module_ok=booted(obs,'previous') if m['inventory']['module_present'] else not obs['slots']
            need(module_ok and obs['apk']==old and same_config(m),'ROLLBACK_POSTBOOT_DRIFT')
            disabled=bool(obs['slots'] and obs['slots']['modules']['disabled'])
            wanted=bool(j['intent']['before']['slots'] and j['intent']['before']['slots']['modules']['disabled'])
            j['phase']='rolled-back' if disabled==wanted else 'rollback-activation-pending';save(fd,j)
            return {'previous_payload_restored':True,'previous_installation_restored':disabled==wanted,'previous_module_disabled':disabled,'activation_restoration_pending':disabled!=wanted,**tasker_evidence,'physical_qualified':False}
        need(j['phase'] in ('install','awaiting-reboot','installed','rollback','rollback-awaiting-reboot'),'ROLLBACK_PHASE_DRIFT')
        if 'rollback_approval' not in j:
            r.postboot(fd,backup,device.root)
        need(optional(fd,'restored.json') is not None and same_config(m),'CONFIG_RESTORE_REQUIRED_BEFORE_ROLLBACK')
        need('modules_update' not in obs['slots'] or j['phase'] in ('rollback','rollback-awaiting-reboot'),'PENDING_UPDATE_AFTER_RECOVERY_REBOOT')
        if 'rollback_approval' not in j:
            need(all(s['disabled'] for s in obs['slots'].values()) and obs['apk'] in (ca,old),'ROLLBACK_PREIMAGE_DRIFT')
            vault_plan=None
            if old and ca!=old and obs['apk']==ca:
                companion.internal_storage(device.read)
                records=device.rollback_records()
                if any(x['state']=='available' for x in records):
                    companion.exact_record(records,j['intent']['rollback_ids'],ca,old,rollback_id=j.get('companion_rollback_id'))
                else:
                    companion.downgrade_allowed(device.read,ca,old)
                    # An unavailable native snapshot must not force a destructive
                    # uninstall or a blind schema downgrade. Bind the independent
                    # backup and the exact trial data to this rollback approval.
                    try:unchanged=device.private_snapshot(users,temp_root=vp)==j['companion_preimage']
                    except q.Refused as exc:
                        if str(exc) not in ('COMPANION_DATABASE_INTEGRITY_FAILED','COMPANION_DATABASE_ORPHAN_JOURNAL'):raise
                        unchanged=False
                    if not unchanged:
                        vault_plan=companion.restore_plan(fd,users,j['companion_preimage'],device.read,roots=device.data_roots,uids={u:before_users[u]['uid'] for u in users},transaction=j['approval'])
                        need(vault_plan['enabled']==j['intent'].get('enabled_settings',vault_plan['enabled']),'COMPANION_ENABLE_SETTING_DRIFT')
            binding={'transaction':j['approval'],'rollback':obs,'backup':backup}
            if vault_plan is not None:binding['vault_restore']=r.digest(vault_plan)
            expected=r.digest(binding)
            if action=='rollback-plan':return {'approval_sha256':expected,'fresh_app_removal':old is None and obs['apk'] is not None,'affected_android_users':users or ['0'],'companion_data_policy':'vault-restore-discard-trial-data' if vault_plan is not None else j['intent']['companion_data_policy'],'companion_restore_operations':len(vault_plan['ops']) if vault_plan is not None else 0,'physical_qualified':False}
            need(approval==expected,'ROLLBACK_APPROVAL_REQUIRED')
            j.update(rollback_approval=expected,rollback_boot=obs['boot'],phase='rollback')
            if vault_plan is not None:j['vault_restore_plan']=vault_plan;j['companion_rollback_mode']='vault'
            save(fd,j)
        # A second boot or a PackageManager sandbox inode replacement must
        # not invalidate an already committed restore cursor. Rebind the
        # execution context, never the immutable operation plan, with a new
        # explicit approval and a read-only projection of every current node.
        saved_plan=j.get('vault_restore_plan')
        if saved_plan is not None and j['phase']=='rollback' and j.get('vault_freeze_started') and obs['apk']==old:
            companion.internal_storage(device.read)
            ids=companion.root_identities(users,device.data_roots,saved_plan['uids'])
            expected_roots=j.get('vault_resume_roots',saved_plan['roots'])
            if obs['boot']!=j['rollback_boot'] or ids!=expected_roots:
                need(device.read([c.GETPROP,'sys.boot_completed'])=='1' and staged_or_active(obs,'previous') and (all(v['disabled'] for v in obs['slots'].values()) or j.get('companion_data_restored') is True) and same_config(m),'COMPANION_RESTORE_CONTEXT_DRIFT')
                if j.get('vault_data_restored'):
                    need(device.private_snapshot(users,temp_root=vp)==j['companion_preimage'],'COMPANION_PRIVATE_DATA_RESTORE_DRIFT')
                    progress=optional(fd,'companion-restore-progress.json')
                    need(progress is not None and progress['plan']==r.digest(saved_plan) and progress['cursor']==len(saved_plan['ops']) and progress['active'] is False,'COMPANION_RESTORE_CURSOR_DRIFT')
                    need(set(ids)==set(saved_plan['roots']) and all((ids[k] is None)==(saved_plan['roots'][k] is None) for k in ids),'COMPANION_SANDBOX_ROOT_PRESENCE_DRIFT')
                    settings=companion.enabled_settings(device.read,users)
                    if j.get('companion_data_restored'):need(settings==saved_plan['enabled'],'COMPANION_ENABLE_SETTING_DRIFT')
                    evidence={'roots':ids,'cursor':progress,'state':j['companion_preimage'],'enabled':settings}
                else:
                    evidence=companion.resume_observation(fd,saved_plan,device.read,roots=device.data_roots)
                token=r.digest({'transaction':j['approval'],'prior_rollback':j['rollback_approval'],'observation':obs,'resume':evidence})
                if action=='rollback-plan':return {'approval_sha256':token,'companion_data_policy':'vault-resume','restore_cursor':evidence['cursor']['cursor'],'sandbox_rebound':ids!=expected_roots,'physical_qualified':False}
                need(action=='rollback' and approval==token,'COMPANION_RESTORE_RESUME_APPROVAL_REQUIRED '+token)
                j.update(rollback_approval=token,rollback_boot=obs['boot'],vault_resume_roots=evidence['roots']);save(fd,j)
            elif action=='rollback-plan' and optional(fd,'companion-restore-progress.json') is not None:
                if j.get('vault_data_restored'):
                    need(device.private_snapshot(users,temp_root=vp)==j['companion_preimage'],'COMPANION_PRIVATE_DATA_RESTORE_DRIFT')
                else:companion.resume_observation(fd,saved_plan,device.read,roots=device.data_roots)
                return {'approval_sha256':j['rollback_approval'],'companion_data_policy':'vault-resume','physical_qualified':False}
        # If native rollback expires after a journal was created, or commits
        # code without restoring data, permit a fresh explicit recovery approval
        # from the observed state. Never replace an in-flight filesystem cursor.
        if (action=='rollback-plan' or action=='rollback' and approval!=j['rollback_approval']) and j['phase']=='rollback' and old and ca!=old and not j.get('companion_data_restored') and optional(fd,'companion-restore-progress.json') is None:
            records=device.rollback_records()
            need(not any(x['state'] in ('available','enabling') for x in records),'COMPANION_NATIVE_ROLLBACK_STILL_AVAILABLE')
            need(obs['apk'] in (ca,old),'ROLLBACK_PREIMAGE_DRIFT')
            companion.internal_storage(device.read)
            if obs['apk']==ca:companion.downgrade_allowed(device.read,ca,old)
            # The APK intent may have failed without changing the installed code.
            # Reapproval may only replace that intent when the observation is
            # unchanged except for the journal-owned freeze or a completed APK.
            prior=j['steps'].get('rollback-apk')
            need(prior is None or obs['apk']==old or prior['state']=='intent' and prior['before']==r.digest(obs),'ROLLBACK_APK_INTENT_DRIFT')
            revised=companion.restore_plan(fd,users,j['companion_preimage'],device.read,roots=device.data_roots,uids={u:before_users[u]['uid'] for u in users},transaction=j['approval'])
            wanted=j['intent'].get('enabled_settings',j.get('vault_restore_plan',{}).get('enabled',revised['enabled']))
            need(all(revised['enabled'][u]==wanted[u] or j.get('vault_freeze_started') and revised['enabled'][u]==3 for u in users),'COMPANION_ENABLE_SETTING_DRIFT')
            revised['enabled']=wanted
            replacement=r.digest({'transaction':j['approval'],'prior_rollback':j['rollback_approval'],'rollback':obs,'vault_restore':r.digest(revised)})
            if action=='rollback-plan':return {'approval_sha256':replacement,'affected_android_users':users,'companion_data_policy':'vault-restore-discard-trial-data','companion_restore_operations':len(revised['ops']),'physical_qualified':False}
            need(approval==replacement,'ROLLBACK_APPROVAL_REQUIRED')
            j.update(rollback_approval=replacement,rollback_boot=obs['boot'],vault_restore_plan=revised,companion_rollback_mode='vault');save(fd,j)
        need(action=='rollback' and approval==j['rollback_approval'],'ROLLBACK_APPROVAL_REQUIRED')
        vault_plan=j.get('vault_restore_plan')
        if vault_plan is not None:
            need(vault_plan['transaction']==j['approval'] and vault_plan['users']==users and vault_plan['target']==j['companion_preimage'],'COMPANION_RESTORE_PLAN_DRIFT')
            need(device.boot()==j['rollback_boot'] and same_config(m),'COMPANION_RESTORE_CONTEXT_DRIFT')
            if not j.get('vault_data_restored'):
                # Freeze all affected profiles before changing code or data.
                # PM default/explicit states are preserved, not collapsed to a
                # boolean. Intent is durable before the first settings change.
                if not j.get('vault_freeze_started'):
                    need(companion.enabled_settings(device.read,users)==vault_plan['enabled'] and companion.snapshot(users,device.read,roots=device.data_roots,raw_rows=True)==vault_plan['before'],'COMPANION_RESTORE_PREIMAGE_DRIFT')
                    j['vault_freeze_started']=True;save(fd,j)
                for user in users:
                    current=companion.enabled_settings(device.read,[user])[user]
                    need(current in (3,vault_plan['enabled'][user]),'COMPANION_ENABLE_SETTING_DRIFT')
                    if current!=3:companion.set_enabled(device.mutate,device.read,user,3)
                device.quiesce(users);companion.require_frozen(device.read,users)
                need(companion.root_identities(users,device.data_roots,vault_plan['uids'])==j.get('vault_resume_roots',vault_plan['roots']),'COMPANION_SANDBOX_ROOT_DRIFT')
                if obs['apk']==ca:
                    need(not any(x['state'] in ('available','enabling') for x in device.rollback_records()) and companion.snapshot(users,device.read,roots=device.data_roots,raw_rows=True)==vault_plan['before'],'COMPANION_RESTORE_PREIMAGE_DRIFT')
            obs=observe()
        elif old and ca!=old and obs['apk']==ca:
            records=device.rollback_records()
            if any(x['state']=='available' for x in records):
                companion.exact_record(records,j['intent']['rollback_ids'],ca,old,rollback_id=j.get('companion_rollback_id'))
            else:
                device.quiesce(users)
                need(device.private_snapshot(users,temp_root=vp)==j['companion_preimage'],'COMPANION_DATA_CHANGED_WITHOUT_PLATFORM_ROLLBACK')
        def pre_rollback(o):
            need(o['boot']==j['rollback_boot'] and same_config(m) and all(s['disabled'] for s in o['slots'].values()),'ROLLBACK_PREIMAGE_DRIFT')
        def rollback_module_target(o):
            return staged_or_active(o,'previous') if m['inventory']['module_present'] else (not o['slots'] or set(o['slots'])=={'modules'} and o['slots']['modules']['remove'])
        if m['inventory']['module_present']:
            def partial_rollback(o):
                active=o['slots'].get('modules')
                need(o['boot']==j['rollback_boot'] and same_config(m) and o['apk'] in (ca,old) and
                     o['slots'].get('modules_update',{}).get('partial')=='previous' and active and not active['remove'] and
                     (active['placeholder'] or 'candidate' in active['matches'] or 'previous' in active['matches']), 'PARTIAL_ROLLBACK_PREIMAGE_DRIFT')
            step(fd,j,'rollback-module',observe,rollback_module_target,pre_rollback,
                 lambda:device.guarded_module_mutation(m,lambda:device.install_module(vp,fd,'previous-module',data['previous-module']),existing_module=True),retry=retry,partial_precondition=partial_rollback,
                 reconcile=lambda o:device.guarded_module_mutation(m,lambda:None,existing_module=True))
        else:
            step(fd,j,'rollback-module',observe,rollback_module_target,pre_rollback,lambda:device.guarded_module_mutation(m,device.mark_remove,existing_module=True),retry=retry,
                 reconcile=lambda o:device.guarded_module_mutation(m,lambda:None,existing_module=True))
        obs=observe()
        if m['inventory']['module_present'] and (j['intent']['before']['slots']['modules']['disabled'] or vault_plan is not None and not j.get('companion_data_restored')):
            # Both managers may clear the active disable marker while staging an
            # update. A previously disabled module must remain disabled.
            for slot in obs['slots']:
                if not obs['slots'][slot]['disabled']:
                    device.set_disabled(slot,True)
            obs=observe();need(all(s['disabled'] for s in obs['slots'].values()),'ROLLBACK_DISABLE_MARKER_DRIFT')
        def pre_rollback_apk(o):
            need(o['apk']==ca and same_config(m) and rollback_module_target(o),'ROLLBACK_APK_PREIMAGE_DRIFT')
            if old and ca!=old:
                companion.internal_storage(device.read)
                device.quiesce(users)
                records=device.rollback_records()
                # Native rollback is the primary path, even when the candidate
                # has performed a forward-only Room migration. If the platform
                # snapshot is unavailable, use the separately approved vault
                # plan, or require byte-identical old persistent data.
                available=[x for x in records if x['state']=='available']
                need(not any(x['state']=='enabling' for x in records),'COMPANION_ROLLBACK_STILL_ENABLING')
                if vault_plan is not None:
                    companion.downgrade_allowed(device.read,ca,old)
                    need(not available,'COMPANION_ROLLBACK_AVAILABILITY_DRIFT')
                    companion.require_frozen(device.read,users)
                    need(companion.snapshot(users,device.read,roots=device.data_roots,raw_rows=True)==vault_plan['before'],'COMPANION_RESTORE_PREIMAGE_DRIFT')
                    j['companion_rollback_mode']='vault'
                elif available:
                    rec=companion.exact_record(records,j['intent']['rollback_ids'],ca,old,rollback_id=j.get('companion_rollback_id'))
                    j['companion_rollback_id']=rec['id'];j['companion_rollback_mode']='platform'
                else:
                    companion.downgrade_allowed(device.read,ca,old)
                    need(device.private_snapshot(users,temp_root=vp)==j['companion_preimage'],'COMPANION_DATA_CHANGED_WITHOUT_PLATFORM_ROLLBACK')
                    j['companion_rollback_mode']='unchanged-data'
                save(fd,j)
        def rollback_apk():
            if not old:return device.uninstall_new_apk()
            if j.get('companion_rollback_mode')=='platform':return device.platform_rollback()
            need(j.get('companion_rollback_mode') in ('unchanged-data','vault'),'COMPANION_ROLLBACK_MODE_REQUIRED')
            return device.install_apk(data['previous-apk'],rollback=True)
        step(fd,j,'rollback-apk',observe,lambda o:o['apk']==old,pre_rollback_apk,rollback_apk,retry=retry)
        if old and ca!=old:
            device.quiesce(users)
            if j.get('companion_data_restored') and vault_plan is not None:
                need(device.private_snapshot(users,temp_root=vp)==j['companion_preimage'] and companion.enabled_settings(device.read,users)==vault_plan['enabled'],'COMPANION_PRIVATE_DATA_RESTORE_DRIFT')
            if j.get('companion_rollback_mode')=='platform':
                companion.exact_record(device.rollback_records(),j['intent']['rollback_ids'],ca,old,state='committed',rollback_id=j['companion_rollback_id'])
            if vault_plan is not None and not j.get('companion_data_restored'):
                def restore_guard():
                    o=observe()
                    need(o['boot']==j['rollback_boot'] and o['apk']==old and rollback_module_target(o) and same_config(m) and all(x['disabled'] for x in o['slots'].values()) and companion.root_identities(users,device.data_roots,vault_plan['uids'])==j.get('vault_resume_roots',vault_plan['roots']),'COMPANION_RESTORE_CONTEXT_DRIFT')
                if not j.get('vault_data_restored'):
                    companion.restore_private(fd,vault_plan,device.read,roots=device.data_roots,guard=restore_guard,approved_roots=j.get('vault_resume_roots'))
                    j['vault_data_restored']=True;save(fd,j)
                need(device.private_snapshot(users,temp_root=vp)==j['companion_preimage'],'COMPANION_PRIVATE_DATA_RESTORE_DRIFT')
                for user in users:
                    restore_guard()
                    current=companion.enabled_settings(device.read,[user])[user]
                    need(current in (3,vault_plan['enabled'][user]),'COMPANION_ENABLE_SETTING_DRIFT')
                    if current!=vault_plan['enabled'][user]:companion.set_enabled(device.mutate,device.read,user,vault_plan['enabled'][user])
                need(companion.enabled_settings(device.read,users)==vault_plan['enabled'],'COMPANION_ENABLE_SETTING_DRIFT')
                j['vault_freeze_finished']=True;save(fd,j)
            need(device.private_snapshot(users,temp_root=vp)==j['companion_preimage'],'COMPANION_PRIVATE_DATA_RESTORE_DRIFT')
            j['companion_data_restored']=True;save(fd,j)
        obs=observe()
        if vault_plan is not None and j.get('companion_data_restored') and not j['intent']['before']['slots']['modules']['disabled'] and 'modules_update' in obs['slots'] and obs['slots']['modules_update']['disabled']:
            device.set_disabled('modules_update',False);obs=observe()
        need(rollback_module_target(obs) and obs['apk']==old,'ROLLBACK_FINAL_IDENTITY_DRIFT')
        j['phase']='rollback-awaiting-reboot';save(fd,j)
        return {'rollback_staged':True,'reboot_required':True,'physical_qualified':False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=('plan','install','status','verify','rollback-plan','rollback','verify-rollback','activation-plan','activation'))
    p.add_argument('--repo',type=Path,default=Path(__file__).resolve().parents[2]);p.add_argument('--source',required=True)
    p.add_argument('--vault',type=Path,required=True);p.add_argument('--backup-sha256',required=True);p.add_argument('--rehearsal-sha256',required=True)
    p.add_argument('--apksigner',type=Path,required=True);p.add_argument('--aapt',type=Path,required=True)
    p.add_argument('--ack',required=True);p.add_argument('--approve');p.add_argument('--retry-step')
    args=p.parse_args()
    try:
        need(os.geteuid()==0 and args.ack==ACK,'EXPLICIT_ROOT_TRANSACTION_CONSENT_REQUIRED')
        tree,_=q.verified_local_source(args.repo,args.source)
        signer=args.apksigner.resolve(strict=True);aapt=args.aapt.resolve(strict=True)
        verifier=lambda raw,pkg:c.apk_identity(raw,pkg,signer,aapt)
        with r.vault(args.vault) as fd:info=r.load_backup(fd,args.backup_sha256)['inventory']
        device=Device(info,verifier)
        result=execute(args.vault,args.backup_sha256,args.rehearsal_sha256,args.source,tree,device,action=args.action,approval=args.approve,retry=args.retry_step)
        print(r.canonical(result).decode());return 0
    except (q.Refused,OSError,ValueError,KeyError,TypeError,OverflowError,subprocess.SubprocessError) as exc:
        print('R11C_INSTALL_REFUSED '+(str(exc) if isinstance(exc,q.Refused) else 'INVALID_OR_UNAVAILABLE_INPUT'),file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
