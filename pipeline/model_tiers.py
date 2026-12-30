"""Ordered approvals, independent of live provider availability."""
from datetime import datetime, timezone


def timestamp(value):
    if not isinstance(value, str) or 'T' not in value:
        raise ValueError('expected ISO datetime with offset')
    result = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
    if result.tzinfo is None:
        raise ValueError('expected ISO datetime with offset')
    return result


def validate_tiers(settings):
    if 'model_tiers' not in settings:
        return
    tiers = settings['model_tiers']
    if not isinstance(tiers, list) or not tiers:
        raise ValueError('model_tiers must be a nonempty list')
    seen = set()
    for i, tier in enumerate(tiers):
        if (not isinstance(tier, dict) or set(tier) - {'provider', 'model', 'not_before'}
                or any(not isinstance(tier.get(k), str) or not tier[k].strip()
                       or tier[k] != tier[k].strip() for k in ('provider', 'model'))):
            raise ValueError(f'invalid model_tiers[{i}]')
        key = tier['provider'], tier['model']
        if key in seen:
            raise ValueError(f'duplicate model_tiers[{i}]')
        seen.add(key)
        if 'not_before' in tier:
            timestamp(tier['not_before'])


def candidates(settings, role):
    validate_tiers(settings)
    base = settings['roles'][role]
    if 'model_tiers' not in settings:
        fallback = settings.get('fallbacks', {}).get(role)
        return [dict(base)] + ([dict(fallback)] if fallback else [])
    return [dict(provider=t['provider'], model=t['model'], reasoning=base['reasoning'])
            for t in settings['model_tiers']]


def eligible(settings, role, after):
    choices = candidates(settings, role)
    start = 0 if after is None else choices.index(after) + 1
    now = datetime.now(timezone.utc)
    for i in range(start, len(choices)):
        tier = settings['model_tiers'][i] if 'model_tiers' in settings else {}
        if 'not_before' not in tier or timestamp(tier['not_before']) <= now:
            yield choices[i]
