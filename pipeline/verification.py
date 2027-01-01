"""One fresh review of a pinned candidate interrupted before reviewer dispatch."""
import hashlib
from pathlib import Path
import candidates
from common import ValidationError, digest, validate_report


def pin(repo, source, task_id, checkpoint, probe):
    import resume
    state, manifest, current, _ = resume.verify(repo, source)
    task = next((t for t in resume._tasks(state) if t['id'] == task_id), None)
    recovered = state.get('review_reconciliation')
    if recovered:
        if (not task or state['status'] != 'blocked' or current != checkpoint or task.get('quarantined')
                or not isinstance(probe, str) or not probe.strip() or len(probe) > 2000
                or recovered != _timeout_evidence(repo, source, task, checkpoint)):
            raise ValidationError('interrupted review evidence changed')
        return dict(task=task_id, source=source.name, commit=task['commit'], probe=probe,
                    prior_slots=task['attempt'], evidence=recovered['evidence'])
    if (state['status'] != 'blocked' or current != checkpoint or not task
            or task['status'] != 'blocked' or task.get('quarantined')
            or task.get('thread_id') or task.get('integration_intent') or task.get('spawn_intent')
            or not (task.get('reason') or '').startswith('authoritative checks failed')
            or not isinstance(probe, str) or not probe.strip() or len(probe) > 2000):
        raise ValidationError('expected a stopped pre-review check and a bounded review probe')
    n = task['attempt']
    stem = f'{task_id}-{n}'
    folder = source / 'attempts' / task_id / str(n)
    receipt = candidates._read(folder / 'candidate-receipt.json')
    definition = next(t for t in manifest['tasks'] if t['id'] == task_id)
    contract = dict(definition, spec_digest=hashlib.sha256((source/'spec.md').read_bytes()).hexdigest())
    binding = candidates.verify_receipt(repo, source, receipt, contract, checkpoint)
    commit = binding['candidate']
    report = validate_report(candidates._read(source/'validated'/f'{stem}-build.json'), 'build', commit)
    failure = candidates._read(folder/'failure.json')
    checks = candidates._read(source/'checks'/f'{stem}-pre-review'/'result.json')
    results = checks['results']
    if (binding['run'] != source.name or binding['attempt'] != n or binding['task'] != contract
            or commit != task['commit'] or report['status'] != 'done' or report != task['worker_report']
            or failure['thread_id'] != binding['thread'] or failure['report'] != report
            or failure['checks'] != checks or checks != task['check_evidence'] or checks['passed'] is not False
            or not results or any(r['passed'] is not True for r in results[:-1])
            or [r['command'] for r in results] != [task[k] for k in ('lint','tests','check')][:len(results)]
            or results[-1]['passed'] is not False or results[-1]['returncode'] != -9):
        raise ValidationError('not an interrupted pre-review batch')
    path = source/'checks'/f'{stem}-pre-review'
    record = Path(results[-1]['process_record'])
    if record.parent != path:
        raise ValidationError('foreign check evidence')
    process = candidates._read(record)
    if (process['state'] != 'terminated' or process['controller_owned'] is not True
            or process['returncode'] != -9 or process['command'] != results[-1]['command']
            or not (process.get('parent_died') is True or process.get('timed_out') is True)):
        raise ValidationError('unconfirmed interruption')
    return dict(task=task_id, source=source.name, commit=commit, probe=probe,
                evidence=digest([receipt, report, checks, process]))


def _timeout_evidence(repo, rd, task, checkpoint):
    import checks
    import json
    tid, n = task['id'], task['attempt']
    stem = f'{tid}-{n}'
    commit = task['commit']
    if (task['status'] != 'blocked' or task.get('reason') != 'attempt_timeout'
            or task['base_commit'] != checkpoint or not task.get('thread_id')
            or task.get('spawn_intent') or task.get('integration_intent')
            or (rd/'validated'/f'{stem}-review.json').exists()):
        raise ValidationError('not an interrupted review')
    for field, base in [('worktree', checkpoint), ('review_worktree', commit)]:
        tree = candidates._safe(task[field])
        checks._owned(repo, tree, rd, base)
        if checks.pin_commit(tree, checkpoint, task['expected_files']) != commit:
            raise ValidationError('review checkout moved')
    report = validate_report(candidates._read(rd/'validated'/f'{stem}-build.json'), 'build', commit)
    batch = candidates._read(rd/'checks'/f'{stem}-pre-review'/'result.json')
    failure = candidates._read(rd/'attempts'/tid/str(n)/'failure.json')
    rows = [json.loads(line) for line in (rd/'events.jsonl').read_text().splitlines()]
    events = [e for e in rows if e.get('task') == tid and e.get('attempt') == n
              and e.get('event') in ('spawn_result','attempt_result','review_result')]
    if ([(e['event'],e['role'],e['outcome']) for e in events] != [
            ('spawn_result','build','started'), ('spawn_result','review','started'),
            ('attempt_result','review','blocked')]
            or any(e['run_id'] != rd.name for e in events)
            or any(e['thread_id'] != task['thread_id'] for e in events[1:])
            or events[-1]['reason'] != 'attempt_timeout'
            or failure['thread_id'] != task['thread_id'] or failure['reason'] != 'attempt_timeout'
            or report['status'] != 'done' or report != task['worker_report'] or failure['report'] != report
            or batch != task['check_evidence'] or batch != failure['checks'] or batch['passed'] is not True
            or any(r['passed'] is not True for r in batch['results'])
            or [r['command'] for r in batch['results']] != [task[k] for k in ('lint','tests','check')]):
        raise ValidationError('missing or conflicting timeout evidence')
    if candidates._safe(task['report_path']).exists():
        raise ValidationError('review result exists')
    receipts = checks.review_interruptions(rd, task)
    return dict(task=tid, commit=commit, checkpoint=checkpoint, prior_slots=n,
                workers=[e['thread_id'] for e in events[:2]], processes=receipts,
                evidence=digest([events, report, batch, failure, receipts]))


def reconcile_review(repo, run_id, backend=None, *, apply=False):
    """Diagnose a legacy timed-out reviewer, preserving every process record."""
    import checks, controller, history, pipeline, resume, time
    from backend import default_backend
    from common import atomic_json, event, lock
    rd = pipeline.get_run(repo, run_id)
    backend = backend or default_backend()
    with lock(repo/'.pipeline/project.lock'), lock(rd/'control.lock'):
        state, _, base, _ = resume.verify(repo, rd)
        flagged = [t for t in state['tasks'] if t.get('quarantined')]
        if (state['status'] != 'quarantined' or len(flagged) != 1 or state.get('summary')
                or state.get('stop_unconfirmed') or state.get('clarify_spawn_intent')
                or state.get('review_reconciliation') or state.get('review_interruptions')
                or state['project_id'] != pipeline.settings_for(repo)['project_id']
                or any(t.get('spawn_intent') or t.get('integration_intent')
                       or t['status'] not in ('accepted','blocked','pending') for t in state['tasks'])
                or not controller._Tick(rd, backend, time.time()).approved()):
            raise ValidationError('unsupported quarantine')
        task = flagged[0]
        if (task['attempt'] >= min(3,state['settings']['limits']['max_attempts'])
                or history.replay(repo, rd)['issues'] != ['unresolved state effects: '+run_id+'/'+task['id']]):
            raise ValidationError('no review slot or other unresolved history')
        record = _timeout_evidence(repo, rd, task, base)
        workers = set(record['workers']) | {t['thread_id'] for t in state['tasks'] if t.get('thread_id')}
        if any(backend.inspect(t).get('active') is not False for t in workers):
            raise ValidationError('worker not confirmed idle')
        if record != _timeout_evidence(repo, rd, task, base):
            raise ValidationError('review evidence changed')
        if not checks.processes_stopped(rd, receipts=record['processes']):
            raise ValidationError('additional unresolved process')
        if apply:
            task.update(quarantined=False, next_action='verify-only')
            state.update(status='blocked', reason='interrupted review verified; fresh review required',
                         review_reconciliation=record, review_interruptions=record['processes'])
            atomic_json(rd/'state.json', state)
            event(rd, event='review_timeout_reconciled', outcome='blocked', task=task['id'],
                  commit=task['commit'], evidence=record['evidence'])
        return dict(record, status='blocked' if apply else 'verified')


def reviewed_seed(repo, rd, state, task, contract, base):
    """Resolve a rejected verification to its own build, never an earlier receipt."""
    import checks, json, resume
    from common import atomic_json
    proof = state['settings']['verification']
    tid = task['id']
    link = state['resume']
    source = rd.parent / link['source_run_id']
    if (source.parent != rd.parent or str(source) != link['source_path']
            or proof['source'] != source.name or proof['task'] != tid
            or proof['commit'] != task['commit'] or task['base_commit'] != base
            or task.get('quarantined') or task.get('thread_id') or task['status'] != 'blocked'
            or not checks.processes_stopped(rd)):
        raise ValidationError('unverified review-only lineage')
    folder = candidates._safe(rd/'attempts'/tid/str(task['attempt']))
    failure = candidates._read(folder/'failure.json')
    report = validate_report(failure['report'], 'review', proof['commit'])
    journal = candidates._safe(rd/'recovery.jsonl')
    results = [r for r in map(json.loads, journal.read_text().splitlines())
               if r.get('phase') == 'result' and r.get('task') == tid
               and r.get('local_attempt') == task['attempt'] and r.get('role') == 'review']
    if (not results or any(r.get('candidate') != proof['commit'] or r.get('outcome') != 'rejected'
                           or r.get('source_run') != rd.name or r.get('thread_id') != failure['thread_id']
                           for r in results)
            or report != task['worker_report'] or report['status'] != 'rejected'
            or not failure['thread_id'] or (task.get('review_findings') and
                candidates._read(folder/'findings.json') != task['review_findings'])):
        raise ValidationError('review-only rejection evidence mismatch')
    if pin(repo, source, tid, base, proof['probe']) != proof:
        raise ValidationError('review-only pin changed')
    old, manifest, _, _ = resume.verify(repo, source)
    built = next(t for t in resume._tasks(old) if t['id'] == tid)
    n = built['attempt']
    original = candidates._safe(source/'attempts'/tid/str(n))
    path = original/'candidate-receipt.json'
    recovery = old.get('review_reconciliation')
    if recovery and not path.exists():
        # A timed-out review retained its original clean builder checkout.
        # The verified reconciliation proves both workers and checks stopped.
        tree = candidates._safe(built['worktree'])
        commit = proof['commit']
        definition = next(t for t in manifest['tasks'] if t['id'] == tid)
        approved = dict(definition, spec_digest=hashlib.sha256((source/'spec.md').read_bytes()).hexdigest())
        stop = candidates._safe(original/'candidate-stop.json')
        worker = recovery['workers'][0]
        record = dict(thread=worker, worker='terminated', subprocesses='terminated', worktree=str(tree))
        if stop.exists():
            if candidates._read(stop) != record:
                raise ValidationError('conflicting candidate stop')
        else:
            atomic_json(stop, record)
        binding = dict(task=approved, contract_digest=candidates.contract_digest(approved),
            origin=old['settings']['recovery_plan']['origins'][tid][0], run=source.name,
            attempt=n, base=base, candidate=commit, head=commit,
            tree=candidates._text(repo,'rev-parse',commit+'^{tree}'),
            diff_digest=candidates.diff_digest(repo,base,commit), thread=worker,
            worktree=str(tree), stop=str(stop.relative_to(source)),
            owner=checks._owned(repo,tree,source,base))
        candidates.preserve(repo, source, binding)
    receipt = candidates._read(path)
    binding = candidates.verify_receipt(repo, source, receipt, contract, base)
    if (binding['candidate'] != proof['commit'] or binding['task']['id'] != tid
            or binding['attempt'] != n or binding['origin'] not in state['settings']['recovery_plan']['origins'][tid]):
        raise ValidationError('reviewed candidate receipt mismatch')
    return source, receipt, folder
