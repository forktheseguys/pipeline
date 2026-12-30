"""Read-only lineage replay and durable recovery facts. Callers hold controller locks.

See evidence/history.md for the version-one record and projection contracts.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re

from common import ValidationError, digest

KEY = ('root_run', 'origin', 'source_run', 'role', 'ordinal', 'phase')
PHASES = {'intent', 'launch', 'result', 'terminal', 'reuse', 'extension', 'failure'}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate evidence key')
        result[key] = value
    return result


def _rows(path, issues):
    if path.is_symlink():
        issues.append('unsafe evidence: ' + str(path)); return []
    if not path.exists():
        return []
    data = path.read_bytes()
    result = []
    for number, line in enumerate(data.splitlines(), 1):
        try:
            row = json.loads(line, object_pairs_hook=_unique_object)
            if not isinstance(row, dict): raise ValueError('not an object')
            result.append(row)
        except (ValueError, UnicodeError):
            issues.append('damaged log %s:%d' % (path, number))
    if data and not data.endswith(b'\n'):
        issues.append('partial tail: ' + str(path))
    return result


def _validate(record):
    if record.get('version') != 1 or any(k not in record for k in KEY):
        raise ValidationError('invalid recovery identity/version')
    if any(not isinstance(record[k], str) or not record[k] for k in KEY if k != 'ordinal'):
        raise ValidationError('invalid recovery key')
    if type(record['ordinal']) is not int or record['ordinal'] < 0:
        raise ValidationError('invalid launch ordinal')
    if record['role'] not in ('build','review','summary','clarify') or record['phase'] not in PHASES:
        raise ValidationError('invalid recovery role/phase')
    if record['phase'] == 'launch' and not record.get('thread_id'):
        raise ValidationError('confirmed launch requires thread ID')
    json.dumps(record, allow_nan=False)


def append(rd, record):
    """Append/fsync one v1 fact, idempotent for exact duplicates; never repair logs.

    Caller must own project.lock and control.lock. Conflicting facts are retained
    so replay quarantines instead of silently choosing a winner.
    """
    rd = Path(rd)
    _validate(record)
    if record['source_run'] != rd.name:
        raise ValidationError('record source differs from run')
    issues = []
    path = rd/'recovery.jsonl'
    rows = _rows(path, issues)
    if issues: raise ValidationError('; '.join(issues))
    for existing in rows: _validate(existing)
    if record in rows: return dict(record)
    data = (json.dumps(record, sort_keys=True, allow_nan=False)+'\n').encode()
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'ab') as stream:
        stream.write(data); stream.flush(); os.fsync(stream.fileno())
    parent = os.open(rd, os.O_RDONLY)
    try: os.fsync(parent)
    finally: os.close(parent)
    return dict(record)


def _json(path):
    if path.is_symlink(): raise ValidationError('unsafe evidence path: '+str(path))
    return json.loads(path.read_text())


def _mapping(old, new, origins):
    result = {t['id']: [] for t in new}
    signatures = [(t['goal'], t['acceptance'], tuple(sorted(t['expected_files']))) for t in old]
    if len(set(signatures)) != len(signatures) and {t['id'] for t in old} != {t['id'] for t in new}:
        raise ValidationError('ambiguous indistinguishable task mapping')
    for task in old:
        candidates = [t for t in new if all(
            ('\n\n'+task[k]+'\n\n') in ('\n\n'+t[k]+'\n\n') for k in ('goal','acceptance'))]
        if not candidates or not set(task['expected_files']) <= {f for t in candidates for f in t['expected_files']}:
            raise ValidationError('ambiguous or changed obligation: '+task['id'])
        if len(candidates)>1:
            scopes = [set(t['expected_files']) for t in candidates]
            if any(a & b for i,a in enumerate(scopes) for b in scopes[i+1:]):
                raise ValidationError('ambiguous overlapping decomposition')
        for candidate in candidates:
            result[candidate['id']].extend(origins[task['id']])
    if any(not v for v in result.values()):
        raise ValidationError('unmapped new task identity')
    return {k: sorted(set(v)) for k,v in result.items()}


def replay(repo, rd):
    """Verify project lineage, normalize durable/legacy facts, fail closed."""
    import resume
    repo, rd = Path(repo).resolve(), Path(rd)
    root = (repo/'.pipeline/runs').resolve()
    issues, chain, seen = [], [], set()
    current = rd
    verified = None
    try:
        while True:
            if current.is_symlink() or current.resolve().parent != root or current.name in seen:
                raise ValidationError('unsafe or cyclic lineage')
            seen.add(current.name)
            state, manifest, checkpoint, evidence = verified or resume.verify(repo, current)
            chain.append((current, state, manifest))
            link = state.get('resume')
            if not link: break
            if _json(current/'resume.json') != link:
                raise ValidationError('changed resume link')
            name = link.get('source_run_id', '')
            if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
                raise ValidationError('unsafe source run ID')
            source = root/name
            if Path(link.get('source_path', source)).resolve() != source.resolve():
                raise ValidationError('foreign source path')
            if source.is_symlink(): raise ValidationError('redirected source')
            old, tasks, base, reports = resume.verify(repo, source)
            expected = resume._fingerprint(old, tasks, base, reports, (source/'spec.md').read_text())
            if link.get('source_fingerprint') != expected:
                raise ValidationError('source snapshot changed')
            verified = (old, tasks, base, reports)
            current = source
    except (ValidationError, OSError, ValueError, KeyError, RuntimeError) as exc:
        issues.append(str(exc))
    chain.reverse()
    origins, previous, records, evidence_refs = {}, None, [], []
    root_run = chain[0][0].name if chain else rd.name
    for directory, state, manifest in chain:
        definitions = manifest['tasks']
        try:
            origins = ({t['id']:[t['id']] for t in definitions} if previous is None
                       else _mapping(previous, definitions, origins))
        except ValidationError as exc:
            issues.append(str(exc)); break
        previous = definitions
        by_id = {t['id']: t for t in definitions}
        local = []
        for row in _rows(directory/'recovery.jsonl', issues):
            try:
                _validate(row)
                if row['source_run'] != directory.name or row['root_run'] != root_run:
                    raise ValidationError('foreign recovery identity')
                if row['origin'] not in {o for group in origins.values() for o in group}:
                    raise ValidationError('unknown recovery origin')
                local.append(dict(row))
            except (ValidationError, ValueError) as exc: issues.append(str(exc))
        events = _rows(directory/'events.jsonl', issues)
        for row in events:
            task = row.get('task')
            if task not in origins: continue
            name = row.get('event')
            phase = {'spawn_intent':'intent', 'spawn_result':'launch', 'review_result':'result',
                     'attempt_result':'failure', 'task_result':'terminal'}.get(name)
            if phase is None: continue
            if type(row.get('attempt')) is not int or row['attempt'] < 0:
                issues.append('invalid legacy attempt: '+directory.name); continue
            if phase == 'launch' and (row.get('outcome') != 'started' or not row.get('thread_id')):
                issues.append('unconfirmed legacy spawn: '+directory.name); continue
            if phase == 'failure' and row.get('outcome') == 'accepted': continue
            if row.get('role') not in ('build','review','summary','clarify'):
                issues.append('missing legacy role: '+directory.name); continue
            for origin in origins[task]:
                local.append(dict(row, version=1, root_run=root_run, origin=origin,
                    source_run=directory.name, ordinal=row.get('recovery_ordinal',row.get('attempt',0)), phase=phase,
                    local_attempt=row.get('attempt',0), contract_digest=digest(by_id[task]), evidence=[str(directory/'events.jsonl')]))
        tasks = state['tasks']
        tasks = list(tasks.values()) if isinstance(tasks, dict) else tasks
        for task in tasks:
            name = task['id']
            if task.get('spawn_intent') or task.get('integration_intent') or task.get('quarantined'):
                issues.append('unresolved state effects: '+directory.name+'/'+name)
            if task.get('status') == 'accepted':
                for origin in origins[name]:
                    local.append(dict(version=1, root_run=root_run, origin=origin, source_run=directory.name,
                        task=name, role='review', ordinal=task.get('recovery_ordinals',{}).get('review',task.get('attempt',0)), phase='terminal',
                        outcome='accepted', candidate=task.get('commit'),
                        evidence=[str(directory/'validated'/('%s-%s-review.json' % (name, task['attempt'])))]))
            # State counters are not evidence of launches. Missing historical
            # slots stay unknown; they cannot replenish the lifetime budget.
            if task.get('previous_run_id') and task.get('status') == 'accepted': continue
            builds = {r.get('local_attempt',r['ordinal']) for r in local if r.get('task') == name and r['role'] in ('build','review') and r['phase']=='launch'}
            if task.get('thread_id') and task.get('status') == 'building':
                builds.add(task['attempt'])
            if task.get('attempt',0) > len(builds):
                issues.append('incomplete role history: '+directory.name+'/'+name)
            if task.get('thread_id') and task.get('status') in ('building','reviewing'):
                role = 'build' if task['status']=='building' else 'review'
                for origin in origins[name]:
                    local.append(dict(version=1, root_run=root_run, origin=origin, source_run=directory.name,
                        task=name, role=role, ordinal=task.get('recovery_ordinals',{}).get(role,task['attempt']), phase='launch', thread_id=task['thread_id'],
                        evidence=[str(directory/'state.json')]))
        for pattern in ('attempts/*/*/failure.json', 'checks/**/result.json', 'validated/*.json'):
            for path in sorted(directory.glob(pattern)):
                try:
                    if not path.resolve().is_relative_to(directory.resolve()) or any(
                            p.is_symlink() for p in (path, *path.parents) if p != directory):
                        raise ValidationError('unsafe evidence: '+str(path))
                    evidence_refs.append({'path':str(path), 'data':_json(path)})
                except (ValidationError, OSError, ValueError) as exc:
                    issues.append('unreadable evidence: '+str(path)+': '+str(exc))
        # Old controllers retained reports but did not write recovery observations.
        # Attach evidence to the confirmed review result; missing evidence remains
        # unknown and blocks admission instead of becoming an empty matrix.
        for row in local:
            if row['phase'] != 'result' or row.get('outcome') != 'rejected' or row.get('observation'):
                continue
            if any(r.get('observation') and all(r[k] == row[k] for k in KEY) for r in local):
                continue
            path = directory / 'attempts' / row['task'] / str(row['local_attempt']) / 'failure.json'
            evidence = next((e['data'] for e in evidence_refs if e['path'] == str(path)), {})
            report = evidence.get('report') or {}
            try:
                from common import validate_report
                report = validate_report(report, 'review')
                if report['status'] != 'rejected' or evidence.get('thread_id') != row.get('thread_id'):
                    raise ValueError('unbound rejection')
                problem = report['problem']
                row['observation'] = dict(version=1, independent=True, provenance={'path':str(path)}, cases=[dict(
                    criterion=(re.findall(r'\bK[0-9]+\b', problem) or [problem or 'review'])[0],
                    check='independent-review', path='', location='', input='', expected='accepted',
                    actual=problem, outcome='failed')])
            except (ValueError, KeyError, TypeError):
                issues.append('unresolved legacy rejection: '+str(path))
        for row in local:
            row.setdefault('contract_digest', digest(by_id[row['task']]) if row.get('task') in by_id else None)
            row.setdefault('local_attempt', row['ordinal'])
            row.setdefault('timestamp', None)
            row.setdefault('elapsed', None)
            row.setdefault('base', None)
            row.setdefault('candidate', None)
            row.setdefault('evidence', [str(directory/'recovery.jsonl')])
        records.extend(local)
    # Coalesce observations by causal identity; preserve every original fact.
    grouped = {}
    for row in records:
        key = tuple(row[k] for k in KEY)
        grouped.setdefault(key, []).append(row)
    canonical = []
    for key, rows in sorted(grouped.items()):
        for field in ('thread_id','outcome','candidate','base','contract_digest'):
            values = {json.dumps(r[field], sort_keys=True) for r in rows if r.get(field) is not None}
            if len(values)>1: issues.append('conflicting '+field+': '+repr(key))
        merged = dict(zip(KEY,key), version=1)
        for row in sorted(rows, key=lambda r: json.dumps(r,sort_keys=True)): merged.update(row)
        merged['observations'] = sorted({json.dumps(r,sort_keys=True) for r in rows})
        canonical.append(merged)
    launches = {tuple(r[k] for k in KEY[:-1]) for r in canonical if r['phase']=='launch'}
    for row in canonical:
        if row['phase']=='intent' and tuple(row[k] for k in KEY[:-1]) not in launches:
            issues.append('unresolved launch intent: '+repr(tuple(row[k] for k in KEY[:-1])))
    for row in canonical:
        if row['phase'] in ('failure','result') and tuple(row[k] for k in KEY[:-1]) not in launches:
            issues.append('result without confirmed launch: '+repr(tuple(row[k] for k in KEY[:-1])))
    threads = {}
    for row in canonical:
        if row['phase'] != 'launch': continue
        key = (row['source_run'], row['role'], row['ordinal'], row.get('task', row['origin']))
        tid = row.get('thread_id')
        if tid in threads and threads[tid] != key: issues.append('thread reused across launches: '+str(tid))
        threads[tid] = key
    run_order = {directory.name:i for i,(directory,_,_) in enumerate(chain)}
    cumulative, lifetime = {}, {}
    for row in sorted(canonical, key=lambda r:(run_order.get(r['source_run'],0), r['ordinal'],r['origin'])):
        if row['phase']=='launch' and row['role']=='build':
            cumulative[row['origin']] = cumulative.get(row['origin'],0)+1
            lifetime[(row['source_run'],row['origin'],row['ordinal'])] = cumulative[row['origin']]
    for row in canonical:
        row.setdefault('lifetime_attempt', lifetime.get((row['source_run'],row['origin'],row['ordinal'])))
    intents = {tuple(r[k] for k in KEY[:-1]) for r in canonical if r['phase']=='intent'}
    partial = ['confirmed launch lacks intent: '+repr(key) for key in sorted(launches-intents)]
    canonical.sort(key=lambda r:(run_order.get(r['source_run'],0), r['ordinal'],r['origin'],r['role'],r['phase']))
    consumed = {}
    for _, state, _ in chain:
        plan = state['settings'].get('recovery_plan', {})
        for origin, strategy in plan.get('strategies', {}).items():
            consumed.setdefault(origin, set()).add(strategy['id'])
        for origin, ids in plan.get('consumed_strategies', {}).items():
            consumed.setdefault(origin, set()).update(ids)
    projection = dict(consumed_strategies={o: sorted(ids) for o, ids in consumed.items()}, partial=partial, version=1, root_run=root_run, records=canonical, origins=origins,
                      evidence=evidence_refs, issues=sorted(set(issues)), quarantined=bool(issues))
    projection['confirmed_builds'] = diagnostics(projection)['overall']['confirmed_builds']
    return projection


def diagnostics(projection):
    """Counts are confirmed lower bounds; missing data never becomes zero capacity."""
    def count(rows):
        launches = {(r['source_run'],r['role'],r.get('thread_id')):r for r in rows if r['phase']=='launch'}
        spawn_count = len(launches)
        terminal = {}
        for r in rows:
            if r['phase']=='terminal' and terminal.get(r['origin']) != 'accepted':
                terminal[r['origin']] = r.get('outcome')
        accepted = sum(v=='accepted' for v in terminal.values())
        n = len(terminal)
        issues = projection.get('issues', [])
        return dict(confirmed_builds=sum(k[1]=='build' for k in launches),
            reviews=sum(k[1]=='review' for k in launches),
            replacements=sum(bool(r.get('replacement')) for r in launches.values()),
            failures_by_role={role:sum(r['phase']=='failure' and r['role']==role for r in rows)
                              for role in ('build','review','summary','clarify')},
            candidate_reuses=sum(r['phase']=='reuse' for r in rows),
            spawns={'value':None if issues else spawn_count, 'lower_bound':spawn_count,
                    'reason':'; '.join(issues) if issues else None},
            accepted=accepted, terminal=n,
            pending=len({o for group in projection.get('origins',{}).values() for o in group} - set(terminal)),
            acceptance_rate={'value':accepted/n if n else None, 'denominator':n},
            usage={'value':None, 'reason':'usage not aggregated; original references retained'})
    rows = projection.get('records',[])
    origins = {o for group in projection.get('origins',{}).values() for o in group}
    return {'overall':count(rows), 'per_origin':{o:count([r for r in rows if r['origin']==o]) for o in sorted(origins)}}
