#!/usr/bin/env python3
"""One entry point for a file-backed, approval-gated bb pipeline."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
from environment import git_env
import sys
import time
import uuid
from common import (ValidationError, load_json, atomic_json, event, lock,
                    validate_manifest, validate_settings, approval_hash, digest)

HERE = Path(__file__).resolve().parent

def command(argv, cwd=None):
    p = subprocess.run(argv, cwd=cwd, env=git_env(), text=True, capture_output=True, timeout=60)
    if p.returncode: raise RuntimeError(p.stderr.strip() or p.stdout.strip() or f'command failed: {argv[0]}')
    return p.stdout.strip()

def git(repo,*args): return command(['git','-C',str(repo),*args])

SKILLS = HERE.parent / 'skills'

def settings_for(repo):
    settings = _base_settings(repo)
    # Only the invoking coordinator may opt in. Never trust a checkout
    # to request elevated permissions through its own settings file.
    settings.pop('full_access_workers', None)
    settings.pop('verification', None)
    settings.pop('autonomy', None)
    if os.environ.get('BB_PIPELINE_FULL_ACCESS_ROOT') == str(Path(repo).resolve()):
        settings['full_access_workers'] = True
    return settings


def _base_settings(repo):
    repo = Path(repo)
    local = repo/'.bb/pipeline/settings.json'
    roam = bool(os.environ.get('PIPELINE_ROAM_BRIDGE'))
    if roam and local.exists():
        raise ValidationError('this checkout is installed for bb; use a separate clone in Roam')
    if not local.exists():
        # A global invocation borrows defaults, never the runner checkout's identity.
        # The binding below keeps bb and Roam from driving each other's runs.
        project = 'roam' if roam else os.environ.get('BB_PROJECT_ID')
        binding = repo/'.pipeline/project.json'
        if binding.exists():
            bound = load_json(binding)['project_id']
            if project and project != bound:
                raise ValidationError('pipeline state belongs to another bb project')
            project = bound
        if not project or project == 'proj_personal':
            raise ValidationError('Open this Git repository in a standard bb project first')
        settings = load_json(HERE/'settings.json')
        for key in ('control_project_id', 'control_environment_id', 'state_root'):
            settings.pop(key, None)
        settings['project_id'] = project
        return validate_settings(settings)
    settings = validate_settings(load_json(local))
    # Apply shared routing before approval, including projects with older copies.
    defaults = load_json(HERE/'settings.json')
    if 'model_tiers' in defaults:
        settings['model_tiers'] = defaults['model_tiers']
    shared = defaults['roles']
    for role in ('review', 'summary'):
        settings['roles'][role] = shared[role]
    # Older project installations still select Fable. Resolve before approval.
    for role, selection in settings['roles'].items():
        if selection['provider'] == 'claude-code' and 'fable' in selection['model'].lower():
            if 'model_tiers' not in settings:
                print(f'{role}: legacy Fable setting replaced by claude-sonnet-5-5', file=sys.stderr)
            selection['model'] = 'claude-sonnet-5-5'
    return validate_settings(settings)

def ensure_state_root(repo, settings):
    repo=Path(repo).resolve(); link=repo/'.pipeline/runs'
    configured=settings.get('state_root')
    if not configured:
        link.mkdir(parents=True,exist_ok=True);return link.resolve()
    root=Path(configured)
    if not root.is_absolute(): raise ValidationError('state_root must be absolute')
    target=root/'runs';target.mkdir(parents=True,exist_ok=True)
    link.parent.mkdir(parents=True,exist_ok=True)
    if link.is_symlink():
        if link.resolve()!=target.resolve(): raise ValidationError('state_root differs from existing runs link')
    else:
        if link.exists():
            for entry in link.iterdir():
                dest=target/entry.name
                if dest.exists(): raise ValidationError('state migration would overwrite '+str(dest))
                shutil.move(str(entry),str(dest))
            link.rmdir()
        link.symlink_to(target,target_is_directory=True)
    return target.resolve()


def get_run(repo, run_id):
    root = (Path(repo).resolve()/'.pipeline/runs').resolve()
    result = (root/run_id).resolve()
    if result.parent != root or not result.is_dir(): raise ValidationError('unknown run ID')
    return result

def _launch_control(repo, path, record, backend, role, selected=None):
    """Caller owns the run or weekly lock. Publish intent before any spawn."""
    settings = record['settings']
    if selected is None:
        selected = backend.select_role(settings, role)
    planning = role == 'clarify'
    root = path.parent
    attempt = record.get('control_attempts', 0) + 1
    fields = dict(role=role, task=None if planning else 'weekly', attempt=attempt, **selected)
    if planning:
        prompt, title = root/'clarify-prompt.md', 'Clarification · ' + root.name
        record.pop('clarify_thread_id', None)
        record['clarify_spawn_intent'] = True
    else:
        prompt, title = root/(path.stem+'-prompt.md'), 'Pipeline weekly ' + path.stem
        record.pop('thread_id', None)
        record.update(status='spawn_intent', spawn_intent=True)
    record.update(control_selection=selected, control_attempts=attempt)
    record.setdefault('control_started_at', time.time())
    atomic_json(path, record)
    event(root, event='spawn_intent', outcome='pending', **fields)
    control = dict(settings, project_id=settings.get('control_project_id', settings['project_id']),
                   roles={**settings['roles'], role: selected})
    try:
        tid = backend.spawn(role, control, settings.get('control_environment_id') or repo,
                            prompt, title, parent_thread=record.get('parent_thread_id'))
        if not isinstance(tid, str) or not tid.strip():
            raise RuntimeError('missing thread ID')
    except Exception:
        record.update(status='quarantined', reason=role+' spawn result unknown')
        atomic_json(path, record)
        event(root, event='spawn_result', outcome='unknown', reason=record['reason'], **fields)
        raise
    if planning:
        record.update(clarify_thread_id=tid, clarify_spawn_intent=False)
    else:
        record.update(status='started', thread_id=tid, started_at=time.time(), spawn_intent=False)
    atomic_json(path, record)
    event(root, event='spawn_result', outcome='started', thread_id=tid, **fields)


def _retry_control(repo, path, record, backend, role, info):
    # Only a terminal error with no queued or background work confirms inactivity.
    if info.get('status') != 'error' or info.get('active') is not False or info.get('failure_class') != 'provider_limit':
        return False
    settings = record['settings']
    limits = settings['limits']
    prior = record['control_selection']
    if any(info.get(k) and info[k] != prior[k] for k in ('provider', 'model')):
        return False
    if (record['control_attempts'] >= min(limits['max_attempts'], limits['max_spawns'])
            or time.time() >= record['control_started_at'] + limits['run_hours']*3600):
        return False
    try:
        selected = backend.select_role(settings, role, after=prior)
    except ValueError:
        return False
    if time.time() >= record['control_started_at'] + limits['run_hours']*3600:
        return False
    _launch_control(repo, path, record, backend, role, selected)
    return True


def poll_clarification(repo, rd, backend=None):
    from backend import default_backend
    with lock(rd/'control.lock'):
        path = rd/'state.json'
        state = load_json(path)
        if (state['status'] != 'clarifying' or state.get('resume') or state.get('clarify_spawn_intent')
                or not state.get('clarify_thread_id') or not state.get('control_selection')
                or not state['settings'].get('model_tiers') or state.get('clarify_exhausted')):
            return
        backend = backend or default_backend()
        if time.time() >= state['control_started_at'] + state['settings']['limits']['run_hours'] * 3600:
            return
        info = backend.inspect(state['clarify_thread_id'])
        if info.get('status') == 'error' and info.get('active') is False and info.get('failure_class') == 'provider_limit':
            if not _retry_control(repo, path, state, backend, 'clarify', info):
                state['clarify_exhausted'] = True
                atomic_json(path, state)


def request(repo, text, backend=None, launch=True, *, autonomous=False):
    from backend import default_backend
    repo = Path(repo).resolve(); settings = settings_for(repo)
    if Path(git(repo,'rev-parse','--show-toplevel')).resolve() != repo:
        raise ValidationError('Run the pipeline at the Git checkout root')
    git(repo, 'rev-parse', 'HEAD')
    if not (repo/'.bb/pipeline/settings.json').exists():
        root = repo/'.pipeline'
        if root.is_symlink() or (root/'runs').is_symlink() or git(repo, 'ls-files', '--', '.pipeline'):
            raise ValidationError('Global pipeline needs an untracked .pipeline directory in this checkout')
        root.mkdir(exist_ok=True)
        with lock(root/'install.lock'):
            if not (root/'.gitignore').exists():
                (root/'.gitignore').write_text('*\n')
            if not (root/'project.json').exists():
                atomic_json(root/'project.json', {'project_id':settings['project_id']})
    backend = backend or default_backend()
    if launch:
        backend.validate_roles(settings, roles=('clarify',))
        if settings.get('model_tiers') and getattr(backend, 'scheduler', False):
            # The first planner can hit a provider limit before go.
            install(repo, tick_only=True)
    run_id = time.strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8]
    rd = ensure_state_root(repo,settings)/run_id; rd.mkdir(parents=True)
    (rd/'request.md').write_text(text+'\n')
    state = {'version':1,'run_id':run_id,'repo':str(repo),'project_id':settings['project_id'],
             'status':'clarifying','created_at':time.time(),'started_at':None,'deadline':None,
             'base_commit':git(repo,'rev-parse','HEAD'),'integration_branch':'pipeline/'+run_id,
             'parent_thread_id':os.environ.get('BB_THREAD_ID') or None,
             'settings':settings,'spawns':0,'tasks':[],'summary':None}
    if autonomous:
        settings['autonomy'] = dict(builds=30, until=state['created_at'] + 24*3600)
    prompt = rd/'clarify-prompt.md'
    guide = rd/'clarification'
    guide.mkdir()
    shutil.copyfile(SKILLS/'pipeline-clarify/SKILL.md', guide/'SKILL.md')
    shutil.copyfile(HERE/'README.md', guide/'README.md')
    atomic_json(guide/'settings.json', {k: settings[k] for k in ('roles','limits','fallbacks','model_tiers') if k in settings})
    prompt.write_text(f'Read {guide}/SKILL.md and {guide}/settings.json. Request: {rd}/request.md. '
        f'Write spec to {rd}/spec.md and manifest to {rd}/tasks.json. Read {guide}/README.md for the manifest contract. '
        f'Keep a short handoff (80 words plus file paths) in {rd}/planning.md. '
        'If present, consult this note and partial drafts for decisions already made. '
        'Ask only about missing requirements. '
        'Do not implement or approve your own work. When ready, summarize the plan, model tiers and limits in at most 80 words. '
        'Describe independent replay cases and report readiness in plain language without requesting approval. '
        'Never read another conversation. Do not start workers.')
    with lock(rd/'control.lock'):
        atomic_json(rd/'state.json',state)
        if launch:
            _launch_control(repo, rd/'state.json', state, backend, 'clarify')
    return {'run_id':run_id,'path':str(rd),'thread_id':state.get('clarify_thread_id')}

def go(repo, run_id, backend=None):
    from backend import default_backend
    rd=get_run(repo,run_id)
    import checks
    with lock(Path(repo)/'.pipeline/project.lock'), lock(rd/'control.lock'):
        state=load_json(rd/'state.json')
        for other in (Path(repo)/'.pipeline/runs').glob('*/state.json'):
            if other.parent.resolve() != rd and (load_json(other).get('status') in ('running','summarizing','quarantined') or not checks.processes_stopped(other.parent)):
                raise ValidationError('another run is active in this repository; finish or stop it first')
        if state.get('clarify_spawn_intent'):
            raise ValidationError('unresolved planner launch; reconcile before approval')
        if state['status']!='clarifying': raise ValidationError('go requires a clarifying run; cannot reapprove an active run')
        for weekly_state in (Path(repo)/'.pipeline/weekly').glob('*.json'):
            if load_json(weekly_state).get('status') in ('started','spawn_intent','quarantined'):
                raise ValidationError('weekly thread is active or unresolved; finish or reconcile it first')
        settings=settings_for(repo); manifest=validate_manifest(load_json(rd/'tasks.json'))
        import common
        planned = state['settings']
        if state.get('resume') and planned.get('verification'):
            settings['verification'] = planned['verification']
            settings['limits']['check_timeout_seconds'] = max(600, settings['limits']['check_timeout_seconds'])
        if 'autonomy' in planned:
            policy = planned['autonomy']
            if not state.get('resume') and policy != dict(builds=30, until=state['created_at'] + 24*3600):
                raise ValidationError('invalid autonomous request limits')
            if time.time() >= policy['until']:
                raise ValidationError('autonomous goal deadline reached')
            settings['autonomy'] = policy
        if state.get('resume') and planned.get('recovery_plan'):
            settings['recovery_plan'] = planned['recovery_plan']
        if (settings.get('model_tiers') != planned.get('model_tiers')
                or (settings.get('model_tiers') and settings['roles'] != planned['roles'])):
            raise ValidationError('model tiers or roles changed since planning; prepare a new request or continuation')
        if settings.get('fallbacks', {}) != state['settings'].get('fallbacks', {}):
            raise ValidationError('fallbacks changed since planning; prepare a new request or continuation before approval')
        if not state.get('resume'):
            common.validate_boundaries(repo, manifest, state['base_commit'])
        spec_text=(rd/'spec.md').read_text()
        if not spec_text.strip(): raise ValidationError('spec is empty')
        snapshot_hash=digest({'spec':spec_text,'tasks':manifest,'settings':settings})
        backend=backend or default_backend(); backend.validate_roles(settings, roles=('build', 'review'))
        if not state.get('resume') and state.get('clarify_thread_id') and not backend.stop(state['clarify_thread_id']):
            raise ValidationError('cannot confirm clarifier stopped; approval not recorded')
        if approval_hash(rd,settings)!=snapshot_hash:
            raise ValidationError('spec or tasks changed while stopping clarification; review the new files and run go again')
        from permissions import inspect_permissions
        permission_report=inspect_permissions(Path(repo),settings)
        atomic_json(rd/'permission-preflight.json',permission_report)
        now=time.time()
        resumed_tasks = None
        if state.get('resume'):
            from resume import approval_tasks
            resumed_tasks = approval_tasks(repo, rd, state, settings, backend)
            # The chat starting the continuation owns its terminal handoff.
            # Keep the source run untouched and retain its parent for headless go.
            if os.environ.get('BB_THREAD_ID'):
                state['parent_thread_id'] = os.environ['BB_THREAD_ID'].strip() or state.get('parent_thread_id')
            state['execution_parent_thread_id'] = state.get('parent_thread_id')
        state.update(settings=settings,status='running',started_at=now,deadline=now+settings['limits']['run_hours']*3600,
            tasks=[dict(t,status='pending',attempt=0,thread_id=None,worktree=None,base_commit=None,commit=None,heartbeat=None,
                attempt_started_at=None,report_path=None,reason=None) for t in manifest['tasks']],integration_checks=manifest['integration_checks'])
        if 'autonomy' in settings:
            state['deadline'] = min(state['deadline'], settings['autonomy']['until'])
        if resumed_tasks is not None:
            state['tasks'] = resumed_tasks
        # Freeze executable controller and role instructions for this run.
        runtime=rd/'runtime'; shutil.copytree(HERE,runtime,ignore=shutil.ignore_patterns('__pycache__'),dirs_exist_ok=True)
        for role in ('build','review','summary'):
            name = 'pipeline-' + role
            shutil.copytree(SKILLS/name, rd/'skills'/name, dirs_exist_ok=True)
        if (Path(repo)/'.pipeline/project.json').exists() and getattr(backend, 'scheduler', False):
            install(repo, tick_only=True)
        if approval_hash(rd,settings)!=snapshot_hash:
            raise ValidationError('approval inputs changed during preparation; review and run go again')
        approval={'approved_at':now,'hash':snapshot_hash,'source':'explicit go command'}
        if state.get('resume'):
            approval['resume'] = state['resume']
            if settings.get('recovery_plan'):
                approval['recovery_assessment'] = {
                    'source':'explicit go confirms coordinator assessment of changed strategy',
                    'strategies':settings['recovery_plan']['strategies'],
                    'disclosure':settings['recovery_plan']['disclosure']}
        atomic_json(rd/'approval.json',approval); state['approval_hash']=approval['hash']
        atomic_json(rd/'state.json',state)
        event(rd,event='approved',outcome='running')
    return {'run_id':run_id,'status':'running','deadline':state['deadline'],'permissions':permission_report}

def reconcile_seed(repo, run_id, backend=None, *, apply=False):
    """Diagnose a legacy unchanged-seed quarantine. Never start, clean or promote work."""
    import candidates
    import checks
    import controller
    import resume
    from backend import default_backend
    repo = Path(repo).resolve()
    rd = get_run(repo, run_id)
    backend = backend or default_backend()
    with lock(repo/'.pipeline/project.lock'), lock(rd/'control.lock'):
        state, _, checkpoint, _ = resume.verify(repo, rd)
        tasks = state['tasks']
        flagged = [t for t in tasks if t.get('quarantined')]
        if (state['status'] != 'quarantined' or len(flagged) != 1 or state.get('summary')
                or state.get('stop_unconfirmed') or state.get('clarify_spawn_intent')
                or not state['settings'].get('recovery_plan', {}).get('enabled')
                or any(t.get('spawn_intent') or t.get('integration_intent')
                       or t['status'] not in ('accepted','blocked','pending') for t in tasks)
                or not checks.processes_stopped(rd)):
            raise ValidationError('Unresolved effects or unsupported quarantine')
        task = flagged[0]
        tid = task.get('thread_id')
        if (task.get('reason') != 'candidate quarantine: Worker checkout is dirty'
                or not tid or task.get('commit') or not task.get('repair_seed')
                or task['base_commit'] != checkpoint or task['status'] != 'blocked'
                or state['project_id'] != settings_for(repo)['project_id']):
            raise ValidationError('Not a staged seed failure at the current checkpoint')
        report = task.get('worker_report') or {}
        evidence = candidates._read(rd/'attempts'/task['id']/str(task['attempt'])/'failure.json')
        if (report.get('status') != 'failed' or report.get('commit') != checkpoint
                or evidence.get('report') != report or evidence.get('thread_id') != tid):
            raise ValidationError('Missing matching failure report')
        events = [json.loads(line) for line in (rd/'events.jsonl').read_text().splitlines()]
        for kind, outcome in [('spawn_result','started'), ('candidate_reuse','seeded')]:
            rows = [e for e in events if e.get('event') == kind and e.get('task') == task['id']
                    and e.get('attempt') == task['attempt'] and e.get('role') == 'build']
            if (len(rows) != 1 or rows[0].get('thread_id') != tid or rows[0].get('outcome') != outcome
                    or rows[0].get('run_id') != run_id or (kind == 'candidate_reuse'
                    and rows[0].get('receipt') != task['repair_seed']['receipt'])):
                raise ValidationError('Unconfirmed repair launch')
        import history
        projection = history.replay(repo, rd)
        if projection['issues'] != ['unresolved state effects: '+run_id+'/'+task['id']]:
            raise ValidationError('Additional unresolved recovery history')
        tick = controller._Tick(rd, backend, time.time())
        if not tick.approved():
            raise ValidationError('Approval invalid')
        candidate = tick.verify_unchanged_seed(task)
        for t in tasks:
            if t.get('thread_id') and backend.inspect(t['thread_id']).get('active') is not False:
                raise ValidationError('Worker not confirmed idle')
        if not checks.processes_stopped(rd):
            raise ValidationError('Unconfirmed process')
        record = dict(run_id=run_id, task=task['id'], thread_id=tid,
                      checkpoint=checkpoint, candidate=candidate, previous=task['reason'])
        if apply:
            # Preserve the frozen approval and evidence. Only reconcile this one
            # task, and keep the run terminal so the scheduler cannot launch it.
            task.update(quarantined=False, unchanged_seed=candidate, reason=evidence['reason'],
                        next_action='supply missing replay evidence before retry')
            state.update(status='blocked', reason='unchanged seed verified; repair incomplete',
                         seed_reconciliation=record)
            atomic_json(rd/'state.json', state)
            event(rd, event='unchanged_seed_reconciled', outcome='blocked', **record)
        return dict(record, status='blocked' if apply else 'verified')


REPORT_QUARANTINE = ('candidate quarantine: Scope requires literal relative file paths',
                     'candidate quarantine: Report scope mismatch')
HISTORY_QUARANTINE = 'uncertain_recovery_history'
# The run ended before the history check: every other task was already blocked or accepted.
WORKER_QUARANTINE = 'unconfirmed worker; recovery requires reconciliation'

def reconcile_report(repo, run_id, backend=None, *, apply=False):
    """Release a run quarantined only over file names: a shortened list in a build
    report, or a project that tracks names like [slug].astro.

    An older controller could not preserve that candidate, then quarantined every
    unfinished task. Verify each one again. Never start, accept or clean up work.
    """
    import checks
    import controller
    import history
    import resume
    from backend import default_backend
    repo = Path(repo).resolve()
    rd = get_run(repo, run_id)
    backend = backend or default_backend()
    with lock(repo/'.pipeline/project.lock'), lock(rd/'control.lock'):
        _, _, checkpoint, _ = resume.verify(repo, rd)
        tick = controller._Tick(rd, backend, time.time())
        state, tasks = tick.s, tick.tasks
        flagged = [t for t in tasks if t.get('quarantined')]
        causes = [t for t in flagged if t.get('reason') in REPORT_QUARANTINE]
        unlaunched = [t for t in flagged if not any(t.get(k) for k in controller.NEVER_LAUNCHED)]
        launched = [t for t in flagged if t not in unlaunched]
        if (state['status'] != 'quarantined' or state.get('reason') not in (HISTORY_QUARANTINE, WORKER_QUARANTINE)
                or not causes or state.get('summary') or state.get('clarify_spawn_intent')
                or not state['settings'].get('recovery_plan', {}).get('enabled')
                or state['project_id'] != settings_for(repo)['project_id']
                or not set(state.get('stop_unconfirmed') or []) <= {'unresolved:'+t['id'] for t in unlaunched}
                or any(t.get('spawn_intent') or t.get('integration_intent')
                       or t['status'] not in ('accepted','blocked','pending') for t in tasks)
                or any(t['status'] != 'blocked' or t.get('reason') not in (*REPORT_QUARANTINE, HISTORY_QUARANTINE)
                       for t in flagged)
                or not checks.processes_stopped(rd)):
            raise ValidationError('Unresolved effects or unsupported quarantine')
        if sorted(history.replay(repo, rd)['issues']) != sorted(
                'unresolved state effects: '+run_id+'/'+t['id'] for t in flagged):
            raise ValidationError('Additional unresolved recovery history')
        if not tick.approved():
            raise ValidationError('Approval invalid')
        events = [json.loads(line) for line in (rd/'events.jsonl').read_text().splitlines()]
        def spawns(task):
            return [e for e in events if e.get('event') in ('spawn_intent','spawn_result') and e.get('task') == task['id']]
        if any(spawns(t) or (rd/'attempts'/t['id']).exists() for t in unlaunched):
            raise ValidationError('Task marked unlaunched has launch evidence')
        for t in launched:
            started = [e for e in spawns(t) if e['event'] == 'spawn_result' and e.get('attempt') == t['attempt']
                       and e.get('outcome') == 'started' and e.get('run_id') == run_id]
            if (not t.get('thread_id') or not t.get('commit') or not t.get('worktree')
                    or t['base_commit'] != checkpoint
                    or not any(e.get('thread_id') == t['thread_id'] for e in started)):
                raise ValidationError('Unconfirmed launch: '+t['id'])
            for tid in {e.get('thread_id') for e in started} | {t['thread_id']}:
                if not tid or backend.inspect(tid).get('active') is not False:
                    raise ValidationError('Worker not confirmed idle')
            tree = Path(t['worktree'])
            checks._owned(repo, tree, rd, checkpoint)
            if checks.pin_commit(tree, checkpoint, t['expected_files']) != t['commit']:
                raise ValidationError('Candidate checkout changed: '+t['id'])
        record = dict(run_id=run_id, checkpoint=checkpoint,
                      candidates={t['id']: t['commit'] for t in launched},
                      never_launched=[t['id'] for t in unlaunched])
        if apply:
            # The run stays quarantined on disk until every candidate is preserved.
            for t in launched:
                evidence = rd/'attempts'/t['id']/str(t['attempt'])
                for field in ('worktree', 'review_worktree'):
                    if t.get(field):
                        controller.copy_artifacts(Path(t[field])/'.pipeline-artifacts', evidence/field)
                if not (evidence/'failure.json').exists():
                    atomic_json(evidence/'failure.json', dict(reason='review interrupted by run quarantine',
                                failure_class='infrastructure', thread_id=t['thread_id'],
                                report=t.get('worker_report'), checks=t.get('check_evidence')))
                tick.preserve_candidate(t)
            for t in launched:
                t.update(quarantined=False, next_action='repair preserved candidate',
                         reason='candidate preserved; '+('review rejected' if t in causes else 'review interrupted by run quarantine'))
            for t in unlaunched:
                t.update(quarantined=False, status='pending', reason=None, next_action=None)
            state.update(status='blocked', reason='report quarantine reconciled; repair incomplete',
                         stop_unconfirmed=[], report_reconciliation=record)
            atomic_json(rd/'state.json', state)
            event(rd, event='report_quarantine_reconciled', outcome='blocked', **record)
        return dict(record, status='blocked' if apply else 'verified')

def rejected_review(rd, state, task, backend):
    """Require a definitive BB refusal, corroborating journal and archived parent."""
    reason = 'ambiguous_spawn: bb command failed: Error: Failed to create thread: HTTP 400: Parent thread is invalid'
    intent = task.get('spawn_intent') or {}
    parent = state.get('clarify_thread_id')
    if not (state.get('status') == 'quarantined' and task.get('quarantined')
            and task.get('status') == 'blocked' and task.get('reason') == reason
            and not task.get('thread_id') and not task.get('integration_intent')
            and intent.get('role') == 'review' and intent.get('at') and parent
            and state.get('project_id') and (rd/'events.jsonl').is_file()):
        return False
    events = [json.loads(line) for line in (rd/'events.jsonl').read_text().splitlines()]
    launches = [e for e in events if e.get('event') in ('spawn_intent','spawn_result')
                and e.get('task') == task['id'] and e.get('attempt') == task['attempt']
                and e.get('role') == 'review']
    if ([e['event'] for e in launches] != ['spawn_intent','spawn_result']
            or any(e.get('run_id') != rd.name or e.get('timestamp') != intent['at']
                   or e.get('thread_id') for e in launches)
            or launches[1].get('outcome') != 'blocked' or launches[1].get('reason') != reason):
        return False
    flags = ('--include-hidden','--include-archived','--limit','200')
    rows = backend._call('thread','list','--thread',parent,*flags)
    if (len(rows) != 1 or rows[0]['id'] != parent or rows[0]['projectId'] != state['project_id']
            or not rows[0]['archivedAt'] or rows[0]['archivedAt'] > intent['at'] * 1000):
        return False
    children = backend._call('thread','list','--parent-thread',parent,*flags)
    # Refuse incomplete listings or any child around or after the rejected request.
    return (isinstance(children,list) and 0 < len(children) < 200
            and all(c['parentThreadId'] == parent and c['createdAt'] < intent['at'] * 1000 - 60000
                    and c['title'] != f"Review · {task['id']} · {rd.name} · {task['attempt']}"
                    for c in children))

def incompatible_seed(rd, state, task):
    """An older controller quarantined a known mismatch before creating a checkout or worker."""
    if not (state.get('status') == 'quarantined' and task.get('quarantined')
            and task.get('status') == 'blocked'
            and task.get('reason') == 'candidate quarantine: Current contract or checkpoint differs'
            and not any(task.get(k) for k in ('thread_id', 'spawn_intent', 'integration_intent',
                                              'worktree', 'review_worktree', 'commit'))
            and task.get('attempt', 0) > 0 and (rd/'events.jsonl').is_file()):
        return False
    launched = any(e.get('event') in ('spawn_intent', 'spawn_result')
                   and e.get('task') == task['id'] and e.get('attempt') == task['attempt']
                   for e in map(json.loads, (rd/'events.jsonl').read_text().splitlines()))
    return not launched and not (rd/'attempts'/task['id']/str(task['attempt'])).exists()

def stop(repo, run_id, backend=None):
    from backend import default_backend
    rd=get_run(repo,run_id); backend=backend or default_backend()
    with lock(rd/'control.lock'):
        state=load_json(rd/'state.json'); uncertain=[]
        if state.get('clarify_spawn_intent'): uncertain.append('unresolved:clarify')
        tasks=list(state['tasks'].values()) if isinstance(state['tasks'],dict) else list(state['tasks'])
        if isinstance(state.get('summary'),dict): tasks.append(state['summary'])
        rejected = []; unlaunched = []
        for task in tasks:
            if rejected_review(rd, state, task, backend):
                rejected.append(task)
                continue
            if incompatible_seed(rd, state, task):
                unlaunched.append(task)
                continue
            if task.get('spawn_intent') or task.get('integration_intent') or (task.get('quarantined') and not task.get('thread_id')):
                uncertain.append('unresolved:'+task.get('id','summary'))
        ids=[t.get('thread_id') for t in tasks]
        if isinstance(state.get('summary'),dict): ids.append(state['summary'].get('thread_id'))
        if not state.get('resume') and not state.get('approval_hash') and state.get('status') != 'stopped':
            ids.append(state.get('clarify_thread_id'))
        for tid in filter(None,ids):
            if not backend.stop(tid): uncertain.append(tid)
        import checks
        if not checks.processes_stopped(rd): uncertain.append('unresolved:check-processes')
        # A permission stall can leave a known worker queued after the first
        # stop. Only reconcile that failure after all stops and checks confirm.
        if not uncertain:
            for task in rejected:
                task.update(rejected_spawn=task['spawn_intent'], spawn_intent=None, quarantined=False)
                event(rd,event='review_spawn_reconciled',task=task['id'],outcome='parent_rejected')
            for task in unlaunched:
                import candidates
                task.update(quarantined=False, attempt=task['attempt']-1, next_action='clarify',
                            reason=candidates.INCOMPATIBLE)
                event(rd,event='seed_reconciled',task=task['id'],outcome='never_launched')
            for task in tasks:
                if (task.get('quarantined') and task.get('thread_id')
                        and task.get('status') == 'blocked'
                        and task.get('reason') == 'permission_stall'):
                    task['quarantined'] = False
        state['status']='quarantined' if uncertain else 'stopped'
        state['stop_unconfirmed']=uncertain; atomic_json(rd/'state.json',state)
        event(rd,event='run_stopped',outcome=state['status'],unconfirmed=uncertain)
    return {'status':state['status'],'unconfirmed':uncertain}

def held_workers(repo):
    """Workers a run may still need. The results of every other worker are in its run folder.

    Only roam_bridge.js asks. Reads state, changes nothing. A run with unresolved
    effects, or a state that cannot be read, holds every worker in its folder.
    """
    from controller import ACTIVE
    from resume import TERMINAL
    names, folders = set(), []
    for path in sorted((Path(repo)/'.pipeline/runs').glob('*/state.json')):
        try:
            state = load_json(path)
            tasks = state.get('tasks') or []
            records = list(tasks.values() if isinstance(tasks, dict) else tasks) + [state.get('summary') or {}]
            unresolved = (state['status'] == 'quarantined' or state.get('stop_unconfirmed') or state.get('clarify_spawn_intent')
                          or any(r.get(k) for r in records for k in ('spawn_intent', 'integration_intent', 'quarantined')))
        except (OSError, ValueError, KeyError, AttributeError):
            folders.append(str(path.parent))
            continue
        if unresolved:
            folders.append(str(path.parent))
        elif state['status'] in TERMINAL:
            continue
        names.update(r.get('thread_id') for r in records if unresolved or r.get('status') in (*ACTIVE, 'running'))
        if unresolved or state['status'] not in ('running', 'summarizing'):
            names.add(state.get('clarify_thread_id'))
    return {'repo': str(Path(repo).resolve()), 'names': sorted(filter(None, names)), 'folders': folders}

def tick_all(repo):
    results=[]
    reap_weekly(repo)
    if any(load_json(p).get('status')=='deferred' for p in (Path(repo)/'.pipeline/weekly').glob('*.json')):
        weekly(repo)
    # Project lock prevents concurrent runs from exceeding the project thread cap.
    with lock(Path(repo)/'.pipeline/project.lock'):
        for rd in sorted((Path(repo)/'.pipeline/runs').glob('*')):
            if not (rd/'state.json').exists(): continue
            state=load_json(rd/'state.json')
            if state['status'] == 'clarifying':
                try:
                    poll_clarification(repo, rd)
                except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as exc:
                    results.append({'run_id':rd.name,'error':type(exc).__name__})
                continue
            if state['status'] == 'stopped': continue
            if state['status'] in ('quarantined','completed','failed','blocked'):
                # Only recover a dispatch explicitly marked by this generation.
                if not state.get('handoff_pending') or state.get('handoff'): continue
            runtime=rd/'runtime'
            entry=runtime/'pipeline.py' if runtime.exists() else HERE/'pipeline.py'
            p=subprocess.run([sys.executable,str(entry),'--repo',str(repo),'tick',rd.name],env=git_env(),capture_output=True,text=True,timeout=840)
            if p.returncode: results.append({'run_id':rd.name,'error':p.stderr[-1000:]})
    return results

def install(repo, tick_only=False):
    repo=Path(repo).resolve(); settings=settings_for(repo)
    ensure_state_root(repo,settings)
    root=repo/'.pipeline'; root.mkdir(exist_ok=True)
    with lock(root/'install.lock'):
        registry=root/'automations.json'; saved=load_json(registry) if registry.exists() else {}
        if tick_only and saved.get('tick'):
            return saved
        minutes=settings['limits']['tick_seconds']//60
        tick_cron='0 * * * *' if minutes==60 else ('* * * * *' if minutes==1 else f'*/{minutes} * * * *')
        for name,cron,args in [('tick',tick_cron,['tick-all']),('daily','0 9 * * *',['daily']),('weekly','15 9 * * 1',['weekly'])]:
            if tick_only and name != 'tick':
                continue
            script=root/(name+'-automation.py')
            script.write_text('import subprocess, sys\nr = subprocess.run('+repr([sys.executable,str(HERE/'pipeline.py'),'--repo',str(repo),*args])+', timeout=850)\nsys.exit(r.returncode)\n')
            base=['bb','automation']
            if name in saved:
                argv=base+['update',saved[name],'--project',settings['project_id'],'--script-file',str(script),'--cron',cron,'--timezone',settings.get('timezone','Europe/Berlin')]
            else:
                argv=base+['create','--project',settings['project_id'],'--name','Pipeline '+name+' '+str(repo),
                    '--cron',cron,'--timezone',settings.get('timezone','Europe/Berlin'),'--script-file',str(script),
                    '--interpreter','python3','--timeout','15m','--working-directory',str(repo)]
            result=json.loads(command(argv+['--json']))
            aid=result.get('id') or result.get('automation',{}).get('id')
            if aid: saved[name]=aid
            elif name not in saved: raise RuntimeError('automation result missing ID; reconcile before rerunning install')
            atomic_json(registry,saved)
        if not tick_only:
            command(['bb','keep-awake','enable'])
    return saved

def daily(repo):
    import metrics,knowledge
    return {'metrics':metrics.daily(Path(repo)), 'knowledge_changed':knowledge.refresh(Path(repo))}

def reap_weekly(repo,backend=None):
    from backend import default_backend
    root=Path(repo)/'.pipeline/weekly'
    if not root.exists(): return
    backend=backend or default_backend()
    with lock(Path(repo)/'.pipeline/project.lock'), lock(root/'lock'):
        for path in root.glob('*.json'):
            record=load_json(path)
            if record.get('status')!='started': continue
            try:
                info=backend.inspect(record['thread_id'])
                expected = record.get('control_selection')
                if expected and any(info.get(k) and info[k] != expected[k] for k in ('provider', 'model')):
                    record.update(status='quarantined', reason='weekly worker identity mismatch')
                elif not info.get('active',True):
                    report_path=Path(record['report'])
                    if (record.get('control_selection') and record['settings'].get('model_tiers')
                            and not report_path.exists()
                            and _retry_control(repo, path, record, backend, 'summary', info)):
                        continue
                    try:
                        proposals=load_json(report_path)['proposals']
                        if not isinstance(proposals,list) or len(proposals)>3: raise ValidationError('weekly maximum is three proposals')
                        for item in proposals:
                            if not isinstance(item,dict) or any(not isinstance(item.get(k),str) or not item[k].strip() for k in ('title','change','reason')):
                                raise ValidationError('weekly proposals require title, change and reason')
                        report_path.with_suffix('.md').write_text('# Weekly proposals — approval required\n\n'+'\n\n'.join('## '+item['title']+'\n\n'+item['change']+'\n\nReason: '+item['reason'] for item in proposals))
                        record['status']='completed'
                    except (OSError,ValueError,KeyError): record['status']='failed'
                elif time.time()-record['started_at']>(record.get('settings') or settings_for(repo))['limits']['attempt_max_minutes']*60:
                    record['status']='timeout' if backend.stop(record['thread_id']) else 'quarantined'
                else: continue
                atomic_json(path,record)
                event(root,event='weekly_result',role='summary',task='weekly',attempt=record.get('control_attempts',1),outcome=record['status'], **record.get('control_selection',{}))
            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
                continue


def weekly(repo,backend=None):
    from backend import default_backend
    repo=Path(repo); settings=settings_for(repo); root=repo/'.pipeline/weekly'; root.mkdir(parents=True,exist_ok=True)
    week=time.strftime('%G-W%V'); state_path=root/(week+'.json')
    with lock(repo/'.pipeline/project.lock'), lock(root/'lock'):
        if state_path.exists() and load_json(state_path).get('status')!='deferred': return load_json(state_path)
        if not (repo/'.pipeline/metrics.json').exists(): daily(repo)
        for active in (repo/'.pipeline/runs').glob('*/state.json'):
            if load_json(active).get('status') in ('running','summarizing','quarantined'):
                record={'status':'deferred','reason':'execution run active'}
                atomic_json(state_path,record);return record
        backend=backend or default_backend(); backend.validate_roles(settings, roles=('summary',))
        report=repo/'docs/pipeline/proposals'/(week+'.json'); report.parent.mkdir(parents=True,exist_ok=True)
        prompt=root/(week+'-prompt.md')
        prompt.write_text(f'Read {SKILLS}/pipeline-summary/SKILL.md in weekly proposal mode. '
            f'Read only {repo}/.pipeline/metrics.json and {SKILLS}/pipeline-*/SKILL.md and settings at {HERE}/settings.json. '
            f'Write JSON to {report} with a proposals array of at most three objects, each with string title, change, reason. Apply nothing. Final report <=80 words with file path. No conversations.')
        record = {'report': str(report), 'settings': settings}
        _launch_control(repo, state_path, record, backend, 'summary')
        return record

def brief_status(state, run_dir):
    """Read-only diagnostic view. Historical attempt failures never change the verdict."""
    tasks = state.get('tasks') or []
    blocked = {t['id']: t for t in tasks if t['status'] == 'blocked' or t.get('quarantined')}
    roots = {key: t for key, t in blocked.items() if t.get('reason') != 'dependency_blocked'}
    last = {}
    events = run_dir / 'events.jsonl'
    if roots and events.is_file():
        with events.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # An append may still be in progress.
                if (isinstance(event, dict) and event.get('run_id') == state['run_id']
                        and event.get('event') == 'attempt_result' and event.get('task') in roots):
                    last[event['task']] = event

    blockers = []
    for key, task in roots.items():
        affected = {key}
        while True:
            more = {name for name, child in blocked.items() if name not in roots
                    and affected.intersection(child['dependencies'])} - affected
            if not more:
                break
            affected.update(more)
        item = {field: task[field] for field in ('id', 'reason', 'failure_class', 'commit',
                'report_path', 'next_action', 'quarantined') if task.get(field)}
        event = last.get(key, {})
        if event.get('outcome') == 'failed':
            item['last_failed_attempt'] = {field: event.get(field) for field in ('role', 'attempt', 'reason')}
        item['dependents'] = sorted(affected - {key})
        blockers.append(item)

    cap = state.get('settings', {}).get('limits', {}).get('max_spawns')
    checks = state.get('final_checks') or {}
    return dict(run_id=state['run_id'], status=state['status'], reason=state.get('reason'),
                accepted_tasks=sum(t['status'] == 'accepted' for t in tasks), total_tasks=len(tasks),
                checkpoint=state.get('accepted_checkpoint') or state.get('base_commit'),
                remaining_run_spawns=max(0, cap-state['spawns']) if cap is not None and 'spawns' in state else None,
                blockers=blockers, final_checks={k: checks[k] for k in ('status','passed','reason','evidence') if k in checks})


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',type=Path,default=HERE.parent.parent)
    sub=parser.add_subparsers(dest='cmd',required=True)
    p=sub.add_parser('request'); p.add_argument('text'); p.add_argument('--prepare-only',action='store_true')
    p.add_argument('--autonomous', action='store_true')
    for name in ('go','status','stop','resume'):
        sub.add_parser(name).add_argument('run_id')
    sub.choices['status'].add_argument('--brief', action='store_true')
    sub.choices['resume'].add_argument('--tasks', type=Path)
    sub.choices['resume'].add_argument('--verify-only', nargs=2, metavar=('TASK','PROBE'))
    flags = sub.choices['resume'].add_mutually_exclusive_group()
    flags.add_argument('--incremental-repair', dest='incremental_repair', action='store_true', default=None)
    flags.add_argument('--no-incremental-repair', dest='incremental_repair', action='store_false')
    p=sub.add_parser('reconcile-review')
    p.add_argument('run_id')
    p.add_argument('--apply', action='store_true')
    p=sub.add_parser('reconcile-seed')
    p.add_argument('run_id')
    p.add_argument('--apply', action='store_true')
    p=sub.add_parser('reconcile-report')
    p.add_argument('run_id')
    p.add_argument('--apply', action='store_true')
    p=sub.add_parser('tick'); p.add_argument('run_id')
    for name in ('tick-all','install','daily','weekly','dry-run','preflight','held-workers'): sub.add_parser(name)
    args=parser.parse_args(argv); repo=args.repo.resolve()
    try:
        if args.cmd=='request': result=request(repo,args.text,launch=not args.prepare_only,autonomous=args.autonomous)
        elif args.cmd=='go': result=go(repo,args.run_id)
        elif args.cmd=='resume':
            from resume import prepare
            options = {}
            if args.verify_only: options['verify_only'] = args.verify_only
            if args.tasks: options['tasks'] = args.tasks
            if args.incremental_repair is not None: options['incremental_repair'] = args.incremental_repair
            result=prepare(repo,args.run_id, **options)
        elif args.cmd=='status':
            rd = get_run(repo,args.run_id)
            result = load_json(rd/'state.json')
            if args.brief:
                result = brief_status(result, rd)
        elif args.cmd=='reconcile-review':
            import verification
            result=verification.reconcile_review(repo,args.run_id,apply=args.apply)
        elif args.cmd=='reconcile-seed': result=reconcile_seed(repo,args.run_id,apply=args.apply)
        elif args.cmd=='reconcile-report': result=reconcile_report(repo,args.run_id,apply=args.apply)
        elif args.cmd=='stop': result=stop(repo,args.run_id)
        elif args.cmd=='tick':
            from controller import tick
            result=tick(get_run(repo,args.run_id))
            from telemetry import collect_usage
            collect_usage(get_run(repo,args.run_id))
        elif args.cmd=='tick-all': result=tick_all(repo)
        elif args.cmd=='held-workers': result=held_workers(repo)
        elif args.cmd=='install': result=install(repo)
        elif args.cmd=='daily': result=daily(repo)
        elif args.cmd=='weekly': result=weekly(repo)
        elif args.cmd=='dry-run':
            from dry_run import run
            result=run()
        elif args.cmd=='preflight':
            from backend import default_backend
            from permissions import inspect_permissions
            default_backend().validate_roles(settings_for(repo)); result={'roles':'available','permissions':inspect_permissions(repo,settings_for(repo)),'keep_awake':None if os.environ.get('PIPELINE_ROAM_BRIDGE') else command(['bb','keep-awake','status'])}
        if result: print(json.dumps(result,indent=2,default=str))
        return 0
    except (ValueError,RuntimeError,OSError,subprocess.SubprocessError) as exc:
        print(str(exc),file=sys.stderr); return 1

if __name__=='__main__': sys.exit(main())
