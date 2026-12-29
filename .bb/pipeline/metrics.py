"""Deterministic KPIs. Rates are fractions; unknown denominators yield None.

Task cohorts use the latest terminal task_result per (run_id, task). Attempts
are deduplicated by attempt number. Pending-task attempts/spawns are excluded
from cohort ratios. Taskless execution spawns (including summary) are included
for runs with completed tasks. Role groups describe observed outcomes, including
pending tasks, and never infer a builder model from a review decision.
"""
from __future__ import annotations

from collections import defaultdict
import json
import os
from pathlib import Path
import tempfile


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            name = stream.name
            json.dump(value, stream, indent=2, sort_keys=True, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def compute(events: list[dict], _group=True) -> dict:
    events = [dict(e, task=None) if e.get('role') == 'summary' else e for e in events if isinstance(e, dict)]
    tasks, terminal, attempts, decisions = set(), {}, {}, {}
    spawns = []
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        kind, task = event.get('event'), event.get('task')
        key = (str(event.get('run_id', 'unknown')), str(task))
        if task is not None and kind in ('task_result', 'attempt_result', 'spawn_result', 'spawn_intent', 'review_result'):
            tasks.add(key)
        outcome = event.get('outcome')
        if kind == 'task_result' and task is not None and outcome in ('accepted', 'blocked'):
            terminal[key] = event
        if kind == 'attempt_result' and task is not None and outcome in ('accepted', 'failed', 'blocked'):
            attempts[(key, event.get('attempt', 1))] = event
        if kind == 'spawn_result' and event.get('role') in ('build', 'review', 'summary'):
            # A result with a confirmed thread counts even when it subsequently failed.
            if event.get('thread_id') or outcome not in ('failed', 'blocked', 'error', 'unknown'):
                spawns.append((key, task, event))
        role = event.get('role')
        if ((kind == 'review_result' and role == 'review') or
                (kind == 'attempt_result' and role in ('build', 'review'))):
            if outcome in ('accepted', 'rejected', 'failed', 'blocked'):
                decisions[(key, event.get('attempt', 1), role)] = event
    completed_runs = {key[0] for key in terminal}
    accepted = sum(event['outcome'] == 'accepted' for event in terminal.values())
    blocked = len(terminal) - accepted
    first = 0
    for key, result in terminal.items():
        recorded = [number for (task_key, number) in attempts if task_key == key and isinstance(number, int)]
        last_attempt = max(recorded + [result.get('attempt', 0) if isinstance(result.get('attempt', 0), int) else 0])
        if result['outcome'] == 'accepted' and last_attempt == 1:
            first += 1
    attempt_count = sum(key in terminal for key, number in attempts)
    spawn_count = sum(key in terminal or (task is None and key[0] in completed_runs) for key, task, event in spawns)
    grouped = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    for event in decisions.values():
        model = str(event.get('resolved_model') or event.get('model') or event.get('requested_model') or 'unknown')
        grouped[event['role']][model][event['outcome']] += 1
    by_role = {'build': {}, 'review': {}}
    for role, models in sorted(grouped.items()):
        for model, counts in sorted(models.items()):
            total = sum(counts.values())
            by_role[role][model] = dict(counts=dict(counts), denominator=total,
                                      acceptance_rate=_ratio(counts.get('accepted', 0), total))
    counts = dict(completed_tasks=len(terminal), accepted_tasks=accepted, blocked_tasks=blocked,
                  pending_tasks=len(tasks - terminal.keys()), first_attempt_accepted_tasks=first,
                  attempts=attempt_count, execution_spawns=spawn_count)
    result = dict(counts=counts,
                denominators=dict(first_attempt_acceptance_rate=len(terminal), attempts_per_accepted_task=accepted,
                                  spawns_per_accepted_task=accepted, terminal_blocked_rate=len(terminal)),
                first_attempt_acceptance_rate=_ratio(first, len(terminal)),
                attempts_per_accepted_task=_ratio(attempt_count, accepted),
                spawns_per_accepted_task=_ratio(spawn_count, accepted),
                terminal_blocked_rate=_ratio(blocked, len(terminal)), by_role=by_role,
                token_telemetry=dict(status='unavailable', reason='No supported cumulative-token telemetry aggregation.'))
    usage = {}
    for entry in events:
        if entry.get('event') == 'usage_result' and entry.get('thread_id'):
            usage[entry['thread_id']] = entry.get('tokens', {})
    actual = [value for value in usage.values() if value.get('available') is True]
    result['token_telemetry'] = {'status':'available' if actual else 'unavailable',
        'reported_threads':len(actual),'unavailable_threads':sum(not v.get('available') for v in usage.values()),
        'total_reported_tokens':sum(v.get('counts',{}).get('total',0) for v in actual) if actual else None,
        'source':'bb tokenomics threads; missing counts are not estimated'}
    if _group:
        owners = {}
        for entry in events:
            if entry.get('role') == 'build' and entry.get('task') is not None:
                key = (str(entry.get('run_id', 'unknown')), str(entry['task']))
                owners[key] = str(entry.get('resolved_model') or entry.get('model') or entry.get('requested_model') or 'unknown')
        result['by_model'] = {}
        for model in sorted(set(owners.values())):
            subset = [entry for entry in events if owners.get((str(entry.get('run_id', 'unknown')), str(entry.get('task')))) == model]
            result['by_model'][model] = compute(subset, _group=False)
        result['model_attribution'] = 'Task cohorts use the recorded builder model; taskless summary spawns are overall-only.'
    return result



def daily(root: Path) -> dict:
    events, errors = [], []
    for path in sorted((root / '.pipeline/runs').glob('*/events.jsonl')):
        try:
            with path.open(encoding='utf-8') as stream:
                for number, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                        if not isinstance(event, dict):
                            raise ValueError('event must be an object')
                        event.setdefault('run_id', path.parent.name)
                        events.append(event)
                    except (ValueError, TypeError) as error:
                        errors.append(dict(path=str(path.relative_to(root)), line=number, error=str(error)))
        except (OSError, UnicodeError) as error:
            errors.append(dict(path=str(path.relative_to(root)), error=str(error)))
    result = compute(events)
    result['input_errors'] = errors
    _atomic_json(root / '.pipeline/metrics.json', result)
    return result
