"""Approval-gated continuations; never execute an older frozen controller."""
from __future__ import annotations
from pathlib import Path
import re
import shlex
import time

from common import (ValidationError, atomic_json, load_json, lock, event, digest,
                    approval_hash, validate_manifest, validate_report)

TERMINAL = {'blocked', 'failed', 'stopped', 'completed'}


def _tasks(state):
    value = state['tasks']
    return list(value.values()) if isinstance(value, dict) else value


def _safe(state, rd, backend):
    import checks
    records = _tasks(state) + [state.get('summary') or {}]
    if state.get('clarify_spawn_intent') or state.get('stop_unconfirmed'):
        raise ValidationError('resume blocked by unresolved stop or clarify intent')
    if any(t.get('spawn_intent') or t.get('integration_intent') or t.get('quarantined') for t in records):
        raise ValidationError('resume blocked by unresolved worker or integration intent; reconcile first')
    if not checks.processes_stopped(rd):
        raise ValidationError('resume blocked by unconfirmed check processes')
    ids = {t['thread_id'] for t in records if t.get('thread_id')}
    if state.get('clarify_thread_id'):
        ids.add(state['clarify_thread_id'])
    # Never stop a conversation reused after a terminal run. Confirm idle
    # workers from lifecycle metadata, stopping only active execution roles.
    active = {t['thread_id'] for t in records if t.get('thread_id')
              and t.get('status') in ('building', 'reviewing', 'running')}
    for tid in ids - active:
        try:
            idle = backend.inspect(tid).get('active') is False
        except KeyError:
            idle = False
        if not idle:
            raise ValidationError('cannot confirm prior thread inactive: ' + tid)
    ids = active
    if ids:
        # Frozen controllers understand quarantine. Persist it before external
        # stops so a crash cannot leave a runnable source or admit another run.
        atomic_json(rd/'state.json', dict(state, status='quarantined',
                                         stop_unconfirmed=sorted(ids)))
    for tid in sorted(ids):
        if not backend.stop(tid):
            raise ValidationError('resume cannot confirm thread stopped: ' + tid)
    if ids:
        if state['status'] in ('running', 'summarizing'):
            state.update(status='stopped', stop_unconfirmed=[])
            event(rd, event='resume_source_stopped', outcome='stopped')
        atomic_json(rd/'state.json', state)


def verify(repo, rd):
    """Verify approved task definitions and the entire accepted integration DAG."""
    from pipeline import git
    state = load_json(rd/'state.json')
    if Path(state['repo']).resolve() != Path(repo).resolve():
        raise ValidationError('source run belongs to another repository')
    manifest = validate_manifest(load_json(rd/'tasks.json'))
    expected = approval_hash(rd, state['settings'])
    if load_json(rd/'approval.json')['hash'] != expected or state.get('approval_hash') != expected:
        raise ValidationError('source approval invalidated; changed scope requires a new request')
    tasks = _tasks(state)
    if len(tasks) != len(manifest['tasks']) or {t['id'] for t in tasks} != {t['id'] for t in manifest['tasks']}:
        raise ValidationError('source task state differs from approved manifest')
    by_id = {t['id']: t for t in tasks}
    for definition in manifest['tasks']:
        if any(by_id[definition['id']].get(k) != v for k, v in definition.items()):
            raise ValidationError('source task definition changed')
    if any(t.get('status') not in ('accepted', 'pending', 'building', 'reviewing', 'blocked', 'failed') for t in tasks):
        raise ValidationError('unknown source task status')
    accepted = [t for t in tasks if t['status'] == 'accepted']
    for t in accepted:
        if any(by_id[d]['status'] != 'accepted' for d in t['dependencies']):
            raise ValidationError('accepted dependency is missing')
    def revision(value):
        if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40,64}', value):
            raise ValidationError('checkpoint requires full commit IDs')
        return git(repo, 'rev-parse', '--verify', value + '^{commit}')
    base = revision(state['base_commit'])
    branch = state['integration_branch']
    if state['run_id'] != rd.name or branch != 'pipeline/' + rd.name:
        raise ValidationError('invalid integration branch')
    git(repo, 'check-ref-format', 'refs/heads/' + branch)
    try:
        checkpoint = git(repo, 'rev-parse', '--verify', 'refs/heads/' + branch)
    except RuntimeError:
        if accepted:
            raise ValidationError('accepted integration branch is missing')
        checkpoint = base
    if checkpoint != state.get('accepted_checkpoint', checkpoint):
        raise ValidationError('integration branch no longer matches accepted checkpoint')
    git(repo, 'merge-base', '--is-ancestor', base, checkpoint)
    commits = []
    evidence = {}
    for task in accepted:
        commit = revision(task['commit'])
        if not task.get('previous_run_id'):
            git(repo, 'merge-base', '--is-ancestor', base, commit)
        git(repo, 'merge-base', '--is-ancestor', commit, checkpoint)
        name = f"{task['id']}-{task['attempt']}-review.json"
        report = validate_report(load_json(rd/'validated'/name), 'review', commit)
        if report['status'] != 'accepted':
            raise ValidationError('accepted task lacks accepted review')
        evidence[name] = report
        build_name = f"{task['id']}-{task['attempt']}-build.json"
        if (rd/'validated'/build_name).is_file():
            evidence[build_name] = validate_report(load_json(rd/'validated'/build_name), 'build', commit)
        commits.append(commit)
    # The checkpoint may include automatic integration merges, but no unreviewed
    # commits or hand-edited merge trees beyond the approved base/accepted work.
    extra = git(repo, 'rev-list', checkpoint, '--not', base, *commits).splitlines()
    for commit in extra:
        parents = git(repo, 'rev-list', '--parents', '-n', '1', commit).split()[1:]
        if len(parents) != 2:
            raise ValidationError('checkpoint contains unaccepted work')
        tree = git(repo, 'merge-tree', '--write-tree', *parents).splitlines()[0]
        if tree != git(repo, 'rev-parse', commit + '^{tree}'):
            raise ValidationError('checkpoint contains an unverified merge tree')
    if not accepted and checkpoint != base:
        raise ValidationError('checkpoint contains no verified accepted work')
    return state, manifest, checkpoint, evidence


def _fingerprint(state, manifest, checkpoint, evidence, spec):
    return digest({'state': state, 'manifest': manifest, 'checkpoint': checkpoint,
                   'evidence': evidence, 'spec': spec})


def correction(original, replacement, state):
    """Keep accepted definitions exact and carry every unfinished obligation."""
    replacement = validate_manifest(replacement)
    accepted = {t['id'] for t in _tasks(state) if t['status'] == 'accepted'}
    by_id = {t['id']: t for t in replacement['tasks']}
    if any(t['id']=='goal-verification' for t in original['tasks']) and 'goal-verification' not in by_id:
        raise ValidationError('final verification task must be preserved')
    groups = {t['id']: [] for t in replacement['tasks'] if t['id'] not in accepted}
    mapping = {tid: [tid] for tid in accepted}
    for old in original['tasks']:
        if old['id'] in accepted:
            if by_id.get(old['id']) != old:
                raise ValidationError('accepted task definition changed')
            continue
        matches = [t for t in replacement['tasks'] if t['id'] not in accepted
                   and all(('\n\n'+old[k]+'\n\n') in ('\n\n'+t[k]+'\n\n')
                           for k in ('goal', 'acceptance'))]
        if not matches:
            raise ValidationError('unfinished obligation removed: '+old['id'])
        mapping[old['id']] = [t['id'] for t in matches]
        for t in matches:
            groups[t['id']].append(old)
        if not set(old['expected_files']) <= {f for t in matches for f in t['expected_files']}:
            raise ValidationError('orphan file obligation')
    for tid, group in groups.items():
        if not group:
            raise ValidationError('unexplained task: '+tid)
        allowed = {f for old in group for f in old['expected_files']}
        if not set(by_id[tid]['expected_files']) <= allowed:
            raise ValidationError('wider scope: '+tid)
        required_deps = {d for old in group for dep in old['dependencies'] for d in mapping[dep]} - {tid}
        # Internal ordering in a decomposition may strengthen the original DAG.
        if not required_deps <= set(by_id[tid]['dependencies']):
            raise ValidationError('dependency removed: '+tid)
        for key in ('lint', 'tests', 'check'):
            commands = []
            for old in group:
                if old[key] not in commands:
                    commands.append(old[key])
            required = commands[0] if len(commands) == 1 else [
                'sh', '-c', ' && '.join(shlex.join(c) for c in commands)]
            if by_id[tid][key] != required:
                raise ValidationError(f'{tid}: preserve original {key} commands in manifest order')
    if replacement['integration_checks'] != original['integration_checks']:
        raise ValidationError('preserve ordered integration checks')
    return replacement


def prepare(repo, run_id, backend=None, tasks=None, incremental_repair=None, verify_only=None):
    import pipeline
    from backend import default_backend
    repo = Path(repo).resolve()
    rd = pipeline.get_run(repo, run_id)
    backend = backend or default_backend()
    with lock(repo/'.pipeline/project.lock'), lock(rd/'control.lock'):
        state, manifest, checkpoint, evidence = verify(repo, rd)
        if state['status'] not in TERMINAL | {'running', 'summarizing'}:
            raise ValidationError('run is not eligible for resume; reconcile quarantine first')
        # Admission precedes any stops or durable continuation creation.
        for path in rd.parent.glob('*/state.json'):
            if path.parent != rd:
                other = load_json(path)
                if other.get('status') in ('running', 'summarizing', 'quarantined'):
                    raise ValidationError('another run is active; finish or stop it first')
                import checks
                if not checks.processes_stopped(path.parent):
                    raise ValidationError('another run has unresolved check processes')
        for path in (repo/'.pipeline/weekly').glob('*.json'):
            if load_json(path).get('status') in ('started', 'spawn_intent', 'quarantined'):
                raise ValidationError('weekly thread is active or unresolved')
        settings = pipeline.settings_for(repo)
        if settings['project_id'] != state['project_id']:
            raise ValidationError('continuation project differs from source')
        if verify_only:
            import verification
            if tasks or incremental_repair is not True:
                raise ValidationError('verify-only requires incremental repair and unchanged inputs')
            settings['verification'] = verification.pin(repo, rd, verify_only[0], checkpoint, verify_only[1])
            settings['limits']['check_timeout_seconds'] = max(600, settings['limits']['check_timeout_seconds'])
        proposed = correction(manifest, load_json(Path(tasks)), state) if tasks else dict(manifest)
        if not tasks: proposed.pop('repair_strategy', None)
        import common
        common.validate_boundaries(repo, proposed, checkpoint,
                                   {t['id'] for t in _tasks(state) if t['status'] == 'accepted'})
        _safe(state, rd, backend)
        if state['status'] not in TERMINAL:
            # Old frozen controllers understand stopped and cannot dispatch again.
            state.update(status='stopped', stop_unconfirmed=[])
            atomic_json(rd/'state.json', state)
            event(rd, event='resume_source_stopped', outcome='stopped')
        if 'autonomy' in state['settings']:
            settings['autonomy'] = state['settings']['autonomy']
            if time.time() >= settings['autonomy']['until']:
                raise ValidationError('autonomous goal deadline reached')
            if incremental_repair is None:
                incremental_repair = True
        inherited = state['settings'].get('recovery_plan')
        if incremental_repair is not None or inherited:
            settings['recovery_plan'] = recovery_plan(repo, rd, state, manifest, proposed,
                settings, inherited.get('enabled', False) if incremental_repair is None else incremental_repair)
        elif proposed.get('repair_strategy'):
            raise ValidationError('repair_strategy requires --incremental-repair')
        spec = (rd/'spec.md').read_text()
        fingerprint = _fingerprint(state, manifest, checkpoint, evidence, spec)
        # Deterministic identity makes crashes and repeated requests idempotent.
        identity = {'source': run_id, 'snapshot': fingerprint, 'settings': settings}
        if proposed != manifest:
            identity['tasks'] = proposed
        new_id = 'resume-' + digest(identity)[:24]
        target = rd.parent/new_id
        if target.is_symlink():
            raise ValidationError('unsafe continuation path')
        routing = {'fallbacks': settings.get('fallbacks', {})}
        if 'model_tiers' in settings:
            routing['model_tiers'] = settings['model_tiers']
        if (target/'state.json').exists():
            existing = load_json(target/'state.json')
            return {'run_id': new_id, 'path': str(target), 'status': existing['status'],
                    'source_run_id': run_id, 'source_path': str(rd), 'checkpoint': checkpoint,
                    'accepted_tasks': existing['resume']['accepted_tasks'], 'renewed_limits': settings['limits'],
                    **routing, 'approval_required': existing['status'] == 'clarifying'}
        # No worker sees partial preparation: state.json is published last.
        target.mkdir(exist_ok=True)
        (target/'spec.md').write_text(spec)
        atomic_json(target/'tasks.json', proposed)
        (target/'request.md').write_text(f'Continue {run_id} at verified checkpoint {checkpoint}.\n')
        record = {'source_run_id': run_id, 'source_path': str(rd), 'source_fingerprint': fingerprint,
                  'checkpoint': checkpoint, 'accepted_tasks': [t['id'] for t in _tasks(state) if t['status'] == 'accepted'],
                  'previous_spawns': state.get('spawns'), 'previous_attempts': {t['id']: t['attempt'] for t in _tasks(state)},
                  'renewed_limits': settings['limits'], 'prepared_hash': digest({'spec': spec, 'tasks': proposed, 'settings': settings})}
        atomic_json(target/'resume.json', record)
        for name, report in evidence.items():
            atomic_json(target/'validated'/name, report)
        next_state = {'version': 1, 'run_id': new_id, 'repo': str(repo), 'project_id': state['project_id'],
                      'status': 'clarifying', 'created_at': time.time(), 'started_at': None, 'deadline': None,
                      'base_commit': checkpoint, 'integration_branch': 'pipeline/' + new_id,
                      'parent_thread_id': state.get('parent_thread_id'),
                      'clarify_thread_id': None,
                      'settings': settings, 'spawns': 0, 'tasks': [], 'summary': None,
                      'resume': record}
        event(target, event='resume_prepared', source_run_id=run_id, checkpoint=checkpoint, outcome='awaiting_approval')
        atomic_json(target/'state.json', next_state)
        return {'run_id': new_id, 'path': str(target), 'status': 'clarifying', 'source_run_id': run_id,
                'source_path': str(rd), 'checkpoint': checkpoint, 'accepted_tasks': record['accepted_tasks'],
                'renewed_limits': settings['limits'], **routing, 'approval_required': True}


def approval_tasks(repo, rd, state, settings, backend):
    """Called under project/continuation locks immediately before go preparation."""
    import pipeline
    record = state['resume']
    source = pipeline.get_run(repo, record['source_run_id'])
    with lock(source/'control.lock'):
        old, manifest, checkpoint, evidence = verify(repo, source)
        if old['settings'].get('autonomy') != settings.get('autonomy'):
            raise ValidationError('autonomous goal limits changed')
        for sibling in rd.parent.glob('*/state.json'):
            other = load_json(sibling)
            if (sibling.parent != rd and other.get('resume', {}).get('source_run_id') == source.name
                    and other.get('started_at') is not None):
                raise ValidationError('source already has an authorized successor')
        if old['status'] not in TERMINAL:
            raise ValidationError('resume source is active again')
        if old['project_id'] != settings['project_id'] or state['project_id'] != old['project_id']:
            raise ValidationError('continuation project changed')
        _safe(old, source, backend)
        fingerprint = _fingerprint(old, manifest, checkpoint, evidence, (source/'spec.md').read_text())
        if fingerprint != record['source_fingerprint']:
            raise ValidationError('resume source changed; prepare resume again')
        if approval_hash(rd, settings) != record['prepared_hash']:
            raise ValidationError('resume scope or budgets changed; prepare a new request or restore reviewed inputs')
        if state['base_commit'] != checkpoint or state['integration_branch'] != 'pipeline/' + rd.name:
            raise ValidationError('continuation checkpoint changed')
        if load_json(rd/'resume.json') != record:
            raise ValidationError('resume proposal changed')
        proposed = correction(manifest, load_json(rd/'tasks.json'), old)
        if settings.get('recovery_plan'):
            expected = recovery_plan(repo, source, old, manifest, proposed, settings,
                                     settings['recovery_plan']['enabled'])
            if expected != settings['recovery_plan']:
                raise ValidationError('recovery evidence or plan changed')
        import common
        common.validate_boundaries(repo, proposed, checkpoint,
                                   {t['id'] for t in _tasks(old) if t['status'] == 'accepted'})
        for name, report in evidence.items():
            if load_json(rd/'validated'/name) != report:
                raise ValidationError('continuation evidence changed')
        result = []
        previous = {t['id']: t for t in _tasks(old)}
        for definition in proposed['tasks']:
            old_task = previous.get(definition['id'], dict(status='pending', attempt=0))
            task = dict(definition, status='pending', attempt=0, thread_id=None, worktree=None,
                        base_commit=None, commit=None, heartbeat=None, attempt_started_at=None,
                        report_path=None, reason=None)
            if old_task['status'] == 'accepted':
                task.update(status='accepted', attempt=old_task['attempt'], commit=old_task['commit'],
                            base_commit=old_task.get('base_commit'))
            if old_task['status'] != 'accepted':
                prior = old_task.get('feedback') or {}
                task['feedback'] = {
                    'problem': ' '.join(str(prior.get('problem') or old_task.get('reason') or 'Interrupted prior attempt').split()[:60]),
                    'failure_class': old_task.get('failure_class'),
                    'source_run_id': old['run_id'], 'evidence_path': str(source),
                }
            task['previous_run_id'] = old['run_id']
            task['previous_attempts'] = old_task['attempt']
            result.append(task)
        # The scheduled controller creates the ref. Chat sandboxes commonly
        # permit reading Git metadata but require approval to write .git.
        return result


def recovery_plan(repo, rd, state, original, proposed, settings, enabled):
    """Freeze source evidence and bounded, explicit per-origin continuation grants."""
    import history
    import repair_policy
    projection = history.replay(repo, rd)
    if projection['issues']:
        raise ValidationError('uncertain recovery history: '+ '; '.join(projection['issues']))
    origins = history._mapping(original['tasks'], proposed['tasks'], projection['origins'])
    previous = state['settings'].get('recovery_plan', {})
    grants = list(previous.get('grants', []))
    strategies = dict(previous.get('strategies', {}))
    consumed = {origin: set(ids) for origin, ids in projection['consumed_strategies'].items()}
    previously_consumed = {origin: frozenset(ids) for origin, ids in consumed.items()}
    supplied = proposed.get('repair_strategy', {})
    if not isinstance(supplied, dict):
        raise ValidationError('repair_strategy must be a map')
    pending = {t['id'] for t in proposed['tasks']} - {t['id'] for t in _tasks(state) if t['status']=='accepted'}
    pin = settings.get('verification')
    if pin:
        import verification
        tid = pin['task']
        if (not enabled or supplied or tid not in pending or pin['source'] != rd.name
                or proposed != {k:v for k,v in original.items() if k != 'repair_strategy'}
                or pin != verification.pin(repo, rd, tid, state.get('accepted_checkpoint', state['base_commit']), pin['probe'])):
            raise ValidationError('verification inputs changed')
        # No build will be dispatched for this task, even on rejection.
        pending.remove(tid)
    if set(supplied) - pending:
        raise ValidationError('strategy must name a pending task')
    diagnostics = history.diagnostics(projection)
    observations = recovery_observations(projection)
    owners = proposed.get('finding_owners', {})
    if not isinstance(owners, dict) or (owners and not enabled):
        raise ValidationError('finding owners require enabled repair')
    for key, target in owners.items():
        if not isinstance(target, str) or target not in pending:
            raise ValidationError('finding owner must be pending')
        group = origins[target]
        entries = [r for o in group for r in observations.get(o, [])]
        if not any(c['fingerprint'] == key and c['status'] == 'unknown'
                   for c in repair_policy.matrix(entries)['cases']):
            raise ValidationError('only unverified findings can be assigned downstream')
        deps = next(t['dependencies'] for t in proposed['tasks'] if t['id'] == target)
        if not any(origins[d] == group for d in deps):
            raise ValidationError('finding owner needs a same-origin predecessor')
    granted_origins = set()
    for tid in sorted(pending):
        raw = supplied.get(tid)
        strategy = None
        if raw is not None:
            if not isinstance(raw, dict): raise ValidationError('invalid strategy')
            approach = ' '.join(str(raw.get('approach', '')).split())
            extra = raw.get('extra_builds')
            if 'autonomy' in settings and 'extra_builds' not in raw:
                # Allocate only when existing capacity cannot cover the pending
                # checkpoints. A merged task shares the smallest available room.
                room = []
                needs_batch = False
                for origin in origins[tid]:
                    used = diagnostics['per_origin'][origin]['confirmed_builds']
                    left = repair_policy.decide(dict(confirmed_builds=used,
                        extensions=[g for g in grants if g['origin']==origin]), settings['limits'])['remaining']
                    room.append(settings['autonomy']['builds'] - used - left)
                    needs_batch |= left < sum(origin in origins[t] for t in pending)
                extra = max(0, min(3, settings['limits']['max_attempts'], *room)) if needs_batch else 0
            regressions = raw.get('regressions')
            if (len(approach.split()) < 4 or type(extra) is not int
                    or not 0 <= extra <= min(3, settings['limits']['max_attempts'])
                    or raw.get('start') not in ('candidate', 'checkpoint')
                    or not isinstance(regressions, list) or not regressions
                    or any(not isinstance(x,str) or not x.strip() for x in regressions)):
                raise ValidationError('strategy needs concrete approach, regressions, extra_builds and start')
            strategy = dict(raw, approach=approach, extra_builds=extra)
            sid = digest({'approach':approach, 'regressions':sorted(regressions), 'start':raw['start']})
            if any(sid in previously_consumed.get(origin, set()) for origin in origins[tid]):
                # Copied metadata cannot renew a grant; omit it on the next proposal.
                raise ValidationError('stale or repeated strategy')
            strategy.update(id=sid, approved=True, changed=True)
        for origin in origins[tid]:
            builds = diagnostics['per_origin'][origin]['confirmed_builds']
            obs = observations.get(origin, [])
            outstanding = repair_policy.matrix(obs)['cases']
            known = {entry['case']['criterion'] for c in outstanding if c['status'] not in ('passed','advisory')
                     for entry in c['history']}
            if strategy and known and not known <= set(strategy['regressions']):
                raise ValidationError('strategy omits outstanding regressions')
            decision = repair_policy.decide(dict(confirmed_builds=builds, observations=obs,
                extensions=[g for g in grants if g['origin']==origin],
                strategy=strategies.get(origin, {})), settings['limits'])
            if decision['action'] in ('stop','change_strategy') and strategy is None:
                raise ValidationError('changed strategy and explicit allowance required: '+origin)
            if decision['remaining']==0 and (strategy is None or strategy['extra_builds']==0):
                raise ValidationError('positive extra_builds required for exhausted origin')
            if strategy and origin in granted_origins and strategies[origin]['id'] != strategy['id']:
                raise ValidationError('conflicting strategies for shared origin')
            if strategy and origin not in granted_origins:
                granted_origins.add(origin)
                strategies[origin] = dict(strategy, after_observation=len(obs))
                consumed.setdefault(origin, set()).add(strategy['id'])
                if strategy['extra_builds']:
                    grants.append(dict(id=digest([rd.name,origin,strategy['id']]), origin=origin,
                        baseline=builds, extra_builds=strategy['extra_builds'], verified=True,
                        strategy_changed=True, approval='fresh continuation go'))
    for origin in {o for tid in pending for o in origins[tid]}:
        required = sum(origin in origins[tid] for tid in pending)
        builds = diagnostics['per_origin'][origin]['confirmed_builds']
        remaining = repair_policy.decide(dict(confirmed_builds=builds,
            extensions=[g for g in grants if g['origin']==origin]), settings['limits'])['remaining']
        if 'autonomy' in settings and builds + remaining > settings['autonomy']['builds']:
            raise ValidationError('autonomous lifetime build limit exceeded: '+origin)
        if remaining < required:
            raise ValidationError('insufficient shared builds for pending checkpoints: '+origin)
    plan = dict(version=1, enabled=bool(enabled), root_run=projection['root_run'],
        source_digest=digest(projection), origins=origins, grants=grants, strategies=strategies,
        consumed_strategies={o: sorted(ids) for o, ids in consumed.items()},
        disclosure=diagnostics, assessment_required=bool(supplied))
    # Preserve the frozen shape of prepared plans without assignments.
    if owners:
        plan['finding_owners'] = owners
    return plan


def recovery_observations(projection):
    """Only controller-recorded independent observations can establish progress."""
    result = {}
    for row in projection['records']:
        if row.get('observation'):
            result.setdefault(row['origin'], []).append(row['observation'])
    return result
