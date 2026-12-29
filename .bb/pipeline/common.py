"""Validated file contracts for the bb pipeline (Python standard library only)."""
from __future__ import annotations
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from datetime import datetime, timezone

class ValidationError(ValueError):
    pass

def load_json(path):
    with Path(path).open(encoding='utf-8') as stream:
        return json.load(stream)

def atomic_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(obj, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name): os.unlink(name)

@contextlib.contextmanager
def lock(path):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        try: fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise ValidationError('another controller owns the lock')
        try: yield
        finally: fcntl.flock(stream, fcntl.LOCK_UN)

def event(run_dir, **fields):
    run_dir = Path(run_dir); run_dir.mkdir(parents=True, exist_ok=True)
    fields.setdefault('run_id', run_dir.name)
    fields.setdefault('timestamp', time.time())
    fields.setdefault('time', datetime.fromtimestamp(fields['timestamp'], timezone.utc).isoformat())
    fields.setdefault('tokens', {'available': False, 'reason': 'provider telemetry not collected'})
    data = (json.dumps(fields, sort_keys=True, allow_nan=False) + '\n').encode()
    fd = os.open(run_dir / 'events.jsonl', os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try: os.write(fd, data); os.fsync(fd)
    finally: os.close(fd)
    return fields

def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()

def approval_hash(run_dir, settings):
    run_dir = Path(run_dir)
    return digest({'spec': (run_dir / 'spec.md').read_text(), 'tasks': load_json(run_dir / 'tasks.json'), 'settings': settings})

def validate_fallbacks(settings):
    fallbacks = settings.get('fallbacks', {})
    if not isinstance(fallbacks, dict) or set(fallbacks) - {'build', 'review'}:
        raise ValidationError('fallbacks must map build/review to one selection')
    for role, value in fallbacks.items():
        if not isinstance(value, dict) or set(value) != {'provider', 'model', 'reasoning'}:
            raise ValidationError(f'fallbacks.{role} requires exactly provider/model/reasoning')
        if any(not isinstance(v, str) or not v.strip() for v in value.values()):
            raise ValidationError(f'fallbacks.{role} fields must be nonempty strings')
    return fallbacks

def validate_settings(settings):
    from model_tiers import validate_tiers
    try:
        validate_tiers(settings)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    validate_fallbacks(settings)
    roles = settings.get('roles', {})
    for role in ('clarify','build','review','summary'):
        value = roles.get(role, {})
        for field in ('provider','model','reasoning'):
            if not isinstance(value.get(field), str) or not value[field].strip():
                raise ValidationError(f'roles.{role}.{field} is required')
    limits = settings.get('limits', {})
    for field in ('parallel','max_spawns','max_attempts','run_hours','attempt_max_minutes','permission_stall_minutes','lease_ttl_ticks','tick_seconds','check_timeout_seconds'):
        value = limits.get(field)
        if isinstance(value,bool) or not isinstance(value,(int,float)) or value <= 0:
            raise ValidationError(f'limits.{field} must be positive')
    for field in ('parallel','max_spawns','max_attempts','lease_ttl_ticks','tick_seconds','check_timeout_seconds'):
        if not isinstance(limits[field],int): raise ValidationError(f'limits.{field} must be an integer')
    if limits['tick_seconds'] < 60 or limits['tick_seconds'] > 3600 or limits['tick_seconds'] % 60:
        raise ValidationError('tick_seconds must be a whole minute from 60 through 3600 for bb cron')
    if limits['max_attempts'] > 3 or limits['run_hours'] > 24:
        raise ValidationError('hard ceilings: 3 attempts and 24 hours')
    if limits['max_spawns'] < 3: raise ValidationError('at least 3 spawns required for build, review, summary')
    if not isinstance(settings.get('project_id'),str) or not settings['project_id']:
        raise ValidationError('project_id required')
    return settings

def validate_command(command):
    if not isinstance(command,list) or not command or any(not isinstance(x,str) or '\x00' in x for x in command) or not command[0]:
        raise ValidationError('commands must be nonempty argv arrays of strings')
    return command

def validate_manifest(manifest):
    tasks = manifest.get('tasks')
    if not isinstance(tasks,list) or not tasks: raise ValidationError('nonempty tasks required')
    ids = set()
    for task in tasks:
        tid = task.get('id','')
        if not isinstance(tid,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}',tid) or tid in ids:
            raise ValidationError('task IDs must be unique safe identifiers')
        ids.add(tid)
        for field in ('goal','acceptance'):
            if not isinstance(task.get(field),str) or not task[field].strip(): raise ValidationError(f'{tid}: {field} required')
        deps = task.get('dependencies')
        if not isinstance(deps,list) or any(not isinstance(x,str) for x in deps) or len(deps)!=len(set(deps)):
            raise ValidationError('dependencies must be unique task IDs')
        files = task.get('expected_files')
        if not isinstance(files,list) or not files: raise ValidationError('expected_files required; use ["*"] for unknown scope')
        if files != ['*']:
            for name in files:
                if not isinstance(name,str) or not name or Path(name).is_absolute() or any(p in ('','..','.') for p in name.split('/')) or any(x in name for x in ('*','?','[','\\')) or name.startswith('.git/') or name=='.git':
                    raise ValidationError('expected_files must be literal safe relative files')
        for field in ('lint','tests','check'): validate_command(task.get(field))
    by_id = {t['id']:t for t in tasks}
    visiting, done = set(),set()
    def visit(tid):
        if tid not in ids: raise ValidationError('unknown dependency '+tid)
        if tid in visiting: raise ValidationError('dependency cycle')
        if tid in done: return
        visiting.add(tid)
        for dep in by_id[tid]['dependencies']: visit(dep)
        visiting.remove(tid); done.add(tid)
    for tid in ids: visit(tid)
    if 'goal-verification' in ids and set(by_id['goal-verification']['dependencies']) != ids - {'goal-verification'}:
        raise ValidationError('goal-verification must depend on every other task')
    if not isinstance(manifest.get('integration_checks'),list) or not manifest['integration_checks']:
        raise ValidationError('integration_checks must contain at least one approved command')
    for cmd in manifest['integration_checks']: validate_command(cmd)
    return manifest

def validate_report(obj, role, commit=None):
    if not isinstance(obj,dict): raise ValidationError('report must be an object')
    allowed = {'build':('done','failed'), 'review':('accepted','rejected')}.get(role)
    if allowed and obj.get('status') not in allowed: raise ValidationError('invalid report status')
    if not isinstance(obj.get('files'),list) or any(not isinstance(x,str) for x in obj['files']): raise ValidationError('report files must be strings')
    for key in ('check_result','problem'):
        if not isinstance(obj.get(key),str): raise ValidationError('missing report '+key)
    words = ' '.join(str(v) for v in obj.values()).split()
    if len(words)>80: raise ValidationError('report exceeds 80 words')
    if role in ('build','review') and not re.fullmatch('[a-f0-9]{40,64}',obj.get('commit','')):
        raise ValidationError('report requires full commit SHA')
    if commit is not None and obj.get('commit')!=commit: raise ValidationError('report commit mismatch')
    return obj


def validate_boundaries(repo, manifest, checkpoint, accepted=()):
    """Reject likely non-atomic TypeScript contract changes at a Git checkpoint."""
    validate_manifest(manifest)
    from boundaries import validate_boundaries as validate
    return validate(repo, manifest, checkpoint, accepted)
