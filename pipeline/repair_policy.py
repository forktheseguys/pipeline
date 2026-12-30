"""Pure recovery decisions. Finding content is untrusted data, never commands."""
from __future__ import annotations
import copy
import re
from pathlib import PurePosixPath
from common import digest, ValidationError


def fingerprint(finding):
    """Stable criterion/check/path/symbol identity, independent of result prose."""
    path = str(finding.get('path','')).replace('\\','/')
    # Only known ephemeral roots are stripped. Repository directories remain
    # significant (src/value.py and tests/value.py are different cases).
    path = re.sub(r'^/(?:private/)?(?:tmp|var/tmp)/[^/]+/', '', path)
    location = re.sub(r'(?::\d+(?:-\d+)?|\s+lines?\s+\d+(?:-\d+)?)$', '', str(finding.get('location','')))
    return digest({'version':1, 'criterion':finding.get('criterion'), 'check':finding.get('check'),
                   'path':str(PurePosixPath(path)), 'location':location})


def matrix(observations):
    """Fold ordered v1 finding batches; omit != pass, conflict != resolution.

    A batch is {cases:[...], independent:bool, provenance:any}. Only a later
    independent pass resolves an earlier failure; contradictory same-batch
    outcomes remain outstanding. Advisory is a test-hardening note that an
    independent reviewer judged outside the product contract; it stays visible. All snapshots/provenance are retained.
    """
    cases = {}
    for index, observation in enumerate(observations):
        if observation.get('version',1) != 1: raise ValidationError('unsupported findings version')
        batch = {}
        for finding in observation.get('cases',[]):
            if finding.get('outcome') not in ('failed','passed','unknown','advisory'):
                raise ValidationError('invalid finding outcome')
            if any(k not in finding for k in ('criterion','check','path','location','input','expected','actual')):
                raise ValidationError('incomplete finding')
            key = fingerprint(finding)
            item = cases.setdefault(key, {'fingerprint':key, 'status':'unknown', 'history':[], 'ever_failed':False})
            entry = {'observation':index, 'independent':observation.get('independent') is True,
                     'provenance':copy.deepcopy(observation.get('provenance')), 'case':copy.deepcopy(finding)}
            if entry not in item['history']: item['history'].append(entry)
            batch.setdefault(key, []).append(entry)
        for key, entries in batch.items():
            item = cases[key]
            outcomes = {e['case']['outcome'] for e in entries}
            if 'failed' in outcomes:
                item['ever_failed'] = True
                item['status'] = 'conflict' if 'passed' in outcomes else 'failed'
            elif outcomes == {'passed'} and all(e['independent'] for e in entries):
                item['status'] = 'passed'
            elif 'advisory' in outcomes and outcomes <= {'passed','advisory'} and all(e['independent'] for e in entries):
                # A reviewer's scoped judgement: recorded and reported, never blocking.
                item['status'] = 'advisory'
            elif item['status'] in ('passed','advisory') and 'unknown' in outcomes:
                item['status'] = 'unknown'
    ordered = [cases[k] for k in sorted(cases)]
    return {'version':1, 'cases':ordered,
            'outstanding':[c['fingerprint'] for c in ordered if c['status'] not in ('passed','advisory')]}


def _integer(value, name):
    if type(value) is not int or value < 0: raise ValidationError('invalid '+name)
    return value


def decide(projection, limits):
    """Return action/reason/remaining/audit; no side effects or implicit retries.

    See evidence/history.md for required caller trust boundaries and fields.
    """
    if 'confirmed_builds' not in projection:
        return {'action':'quarantine', 'reason':'missing lifetime history', 'remaining':0, 'audit':{}}
    builds = _integer(projection['confirmed_builds'], 'confirmed_builds')
    cap = min(3, _integer(limits.get('max_attempts',3), 'max_attempts'),
              _integer(limits.get('max_builds',3), 'max_builds'))
    # Grants must already be verified by continuation admission, one per origin.
    grants = projection.get('extensions',[])
    ids = set()
    for grant in grants:
        if not (grant.get('verified') is True and grant.get('strategy_changed') is True and
                grant.get('approval') and grant.get('id') and grant['id'] not in ids):
            return {'action':'quarantine','reason':'unverified or duplicate extension', 'remaining':0,'audit':{}}
        ids.add(grant['id'])
        allowance = _integer(grant.get('extra_builds'), 'extra_builds')
        if allowance > min(3, limits.get('max_attempts',3)):
            raise ValidationError('extension exceeds bounded allowance')
        cap = max(cap, _integer(grant.get('baseline'), 'extension baseline')) + allowance
    remaining = max(0, cap-builds)
    observations = projection.get('observations',[])
    m = matrix(observations)
    failures = [o for o in observations if any(c.get('outcome')=='failed' for c in o.get('cases',[]))]
    audit = {'reproduce':bool(failures), 'complete':len(failures)>=2, 'matrix':m,
             'strategy_required':False}
    def result(action, reason):
        return {'action':action, 'reason':reason, 'remaining':remaining, 'audit':audit}
    if projection.get('quarantined') or projection.get('issues') or projection.get('uncertain_effects'):
        return result('quarantine','uncertain history or effects')
    cause = projection.get('cause','defect')
    if cause in ('uncertain','ambiguous_spawn','ambiguous_stop','ambiguous_integration'):
        return result('quarantine','reconcile effects before execution')
    if cause in ('permission','environment','provider_retry'):
        return result('pause','resolve prerequisites; no free retry')
    if cause in ('scope_conflict','conflicting_requirements'):
        return result('clarify','approval required for changed scope')
    if cause in ('invalid_review','reviewer_infrastructure'):
        slots = _integer(projection.get('review_slots',0), 'review_slots')
        if slots >= min(3, limits.get('max_attempts',3), limits.get('max_review_slots',3)):
            return result('stop','review slot limit exhausted')
        action, required_spawns = 'replace_review', 2
    else:
        if remaining == 0: return result('stop','lifetime implementation limit exhausted')
        action, required_spawns = 'repair', 3
    spawns = _integer(projection.get('spawns',0), 'spawns')
    reserved = _integer(projection.get('reserved_spawns',0), 'reserved_spawns')
    if spawns+reserved+required_spawns > limits.get('max_spawns',30):
        return result('stop','reserve required review and summary capacity')
    if projection.get('hard_limit_reached'):
        return result('stop','run time, lease or hard ceiling reached')
    if action == 'replace_review': return result(action,'invalid review; preserve candidate')
    strategy = projection.get('strategy',{})
    reset = 0
    if (strategy.get('approved') is True and strategy.get('changed') is True and strategy.get('id')
            and strategy['id'] != strategy.get('previous_id')):
        reset = _integer(strategy.get('after_observation',0),'strategy boundary')
        if reset > len(observations): return result('quarantine','future strategy boundary')
    recent = observations[reset:]
    prior, repeated, stale = set(), False, 0
    previous_count = None
    for n, observation in enumerate(recent):
        before = matrix(recent[:n])
        after = matrix(recent[:n+1])
        prior_failures = {c['fingerprint'] for c in before['cases'] if c['ever_failed'] and c['status'] not in ('passed','advisory')}
        resolved = prior_failures - set(after['outstanding'])
        current = {fingerprint(c) for c in observation.get('cases',[]) if c['outcome']=='failed'}
        if current & prior and not resolved: repeated = True
        if resolved: repeated = False
        count = len(after['outstanding'])
        if previous_count is not None:
            stale = stale+1 if count >= previous_count else 0
        previous_count = count
        prior |= current
    if repeated or stale >= 2:
        audit['strategy_required'] = True
        return result('change_strategy','repeated failure or two repairs without fewer blockers')
    if cause in ('context_loss','context_exhaustion'):
        return result('reuse' if projection.get('candidate_verified') else 'pause',
                      'context recovery requires verified candidate')
    if cause in ('unsuitable','unsuitable_approach'):
        return result('rebuild' if projection.get('rebuild_authorized') else 'clarify',
                      'checkpoint rebuild requires authorization')
    if cause not in ('defect','rejection','check_failure'):
        return result('pause','unclassified failure requires assessment')
    return result('repair','reproduce outstanding findings and repair')


def checkpoint_matrix(rows, task_id, tasks, plan):
    """Only explicitly assigned unknowns can wait for a dependent checkpoint."""
    result = matrix(rows)
    owner = plan.get('finding_owners', {})
    deferred = {}
    for case in result['cases']:
        key = case['fingerprint']
        target = owner.get(key)
        if not target or target == task_id or case['status'] != 'unknown':
            continue
        successor = next((t for t in tasks if t['id'] == target), None)
        if (successor and successor['status'] == 'pending'
                and task_id in successor['dependencies']
                and plan['origins'][task_id] == plan['origins'][target]):
            deferred[key] = target
    result['deferred'] = deferred
    result['outstanding'] = [key for key in result['outstanding'] if key not in deferred]
    return result
