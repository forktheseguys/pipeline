"""Shared decision relay. No implicit locks or scheduling.

Construct Relay(rd, state, clock=time.time) afresh under the run lock. Never
reuse after unlocking or print its private ledger. Under project BEFORE run
lock collect every owner (including ack) before completion/watchdog handling.
Take status snapshots for all runs, call next_prompt(rows, parent) under
project lock and reselect before notify under both locks. Keep project lock
through parent sends, answers and reconciliation. Never recursively lock.
Pass a NEW Owner from trusted live state on every operation. generation binds
approved hash/planning epoch, phase binds owner lifecycle, deadline is earliest
applicable epoch cutoff. Pass eligible=False on stop, lost lease or exhausted
limits. Invalidate before replacing/removing owners. Only controller policy
may pass allow_run=True, or create gates. No operation grants permissions,
extends limits or starts work. Only a fresh True from answer for an explicit
approve option permits the invoking main handler to attempt go synchronously,
rechecking generation (= approval_hash including settings) and all preflights
under lock at start. Never infer go from stored state. Confirm gates with
finish after the actual transition. A hold stays effective in caller policy.
Transport tell(thread, pointer) returns normally on queue acceptance or raises.
Only uncertain sends can be reconciled as queued. Verified absence unlocks
an explicit retry for failed or uncertain sends. A saved reply is also the
intent for an idempotent atomic answer-file replacement before child tell.

paths(root, role, attempt) returns absolute paths for an existing trusted
run root (clarify) or worktree root. Stage directories before launch. Atomic
UTF-8 JSON files, <=8192 bytes. request = {version:1,key,kind:clarification
or blocker,scope:task or run,question,impact,choices:[{id,label},...]};
answer = {version:1,id,revision,key,reply:{option:id} OR {other:text}};
ack = answer without reply. Replace request only after ack. ready =
{version:1,generation,digest} where digest is approval_hash of both validated
drafts and settings. Caller validates boundaries, manifest, settings and
nonempty spec first. Use a fresh attempt directory on replacement.
Controller uses gate with same request shape (approval via approval_request).
status() is public data, never instructions. A nonempty issues list blocks
the owner even without an open decision. Use waiting for reservations.
"""
from __future__ import annotations

import copy
import json
import os
import re
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from common import ValidationError, atomic_json, digest, load_json

CLOSED = {'resumed', 'declined', 'expired', 'superseded'}
APPROVAL = [{'id': 'hold', 'label': 'Hold'}, {'id': 'changes', 'label': 'Request changes'},
            {'id': 'approve', 'label': 'Approve'}]
FILES = ('request', 'answer', 'ack', 'ready')


def require(ok, reason='invalid decision data'):
    if not ok:
        raise ValidationError(reason)


def token(value):
    require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', value))
    return value


def line(value, limit):
    require(isinstance(value, str) and 0 < len(value) <= limit and
            value == value.strip() and value.isprintable())
    return value.casefold()


def fields(obj, names):
    require(type(obj) is dict and set(obj) == set(names.split()))


def unique(pairs):
    require(len(dict(pairs)) == len(pairs))
    return dict(pairs)


def validate_request(obj, *, controller=False, allow_run=False):
    fields(obj, 'version key kind scope question impact choices')
    require(type(obj['version']) is int and obj['version'] == 1)
    token(obj['key'])
    require(obj['scope'] == 'task' or (allow_run and obj['scope'] == 'run'), 'unauthorized scope')
    if obj['kind'] == 'approval':
        require(controller and obj['scope'] == 'run' and obj['choices'] == APPROVAL, 'unauthorized approval')
    else:
        require(obj['kind'] in ('clarification', 'blocker'))
    line(obj['question'], 320)
    line(obj['impact'], 240)
    require(isinstance(obj['choices'], list) and 2 <= len(obj['choices']) <= 4)
    ids, labels = {'other'}, {'other'}
    if obj['kind'] != 'approval':
        ids.add('approve')
        labels.add('approve')
    for choice in obj['choices']:
        fields(choice, 'id label')
        key = token(choice['id']).casefold()
        label = line(choice['label'], 80)
        require(key not in ids and label not in labels)
        ids.add(key)
        labels.add(label)
    return obj


def approval_request(key, question, impact):
    return dict(version=1, key=key, kind='approval', scope='run', question=question,
                impact=impact, choices=[dict(c) for c in APPROVAL])


def paths(root, role, attempt):
    root = Path(root)
    require(root.is_absolute() and '..' not in root.parts and type(attempt) is int and attempt >= 0)
    require(role in ('clarify', 'build', 'review', 'summary'))
    base = root / ('clarification' if role == 'clarify' else '.pipeline-artifacts')
    return {name: base / f'decision-{role}-{attempt}' / (name + '.json') for name in FILES}


@contextmanager
def directory(path, create=False):
    # Walk with pinned descriptors. Never resolve a worker-controlled link.
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open('/', flags)
    try:
        for index, part in enumerate(path.parts[1:], 1):
            if create and index >= len(path.parts) - 2:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def stage(root, role, attempt):
    result = paths(root, role, attempt)
    with directory(result['request'].parent, True):
        return result


def read(path):
    try:
        with directory(path.parent) as fd:
            try:
                handle = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                return None
            with os.fdopen(handle, 'rb') as stream:
                info = os.fstat(handle)
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                data = stream.read(8193)
                require(len(data) <= 8192)
                obj = json.loads(data.decode(), object_pairs_hook=unique)
                require(type(obj) is dict)
                digest(obj)  # Reject non-finite numbers, including overflow.
                return obj
    except (OSError, ValueError, RecursionError):
        raise ValidationError('invalid or unsafe inbox') from None


def write_answer(path, payload):
    with directory(path.parent) as fd:
        try:
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        except FileNotFoundError:
            pass
        tmp = uuid.uuid4().hex
        handle = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
        with os.fdopen(handle, 'w') as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(handle)
        os.replace(tmp, path.name, src_dir_fd=fd, dst_dir_fd=fd)


@dataclass(frozen=True)
class Owner:
    role: str
    task: str
    attempt: int
    thread: str | None
    generation: str
    phase: str
    deadline: float
    root: str = ''
    eligible: bool = True

    def identity(self):
        for value in (self.role, self.task, self.generation, self.phase):
            token(value)
        if self.role != 'controller':
            token(self.thread)
            paths(self.root, self.role, self.attempt)
        else:
            require(self.thread is None)
        # Eligibility is a live guard, never part of the durable lookup key.
        identity = dict(asdict(self), root=str(self.root))
        del identity['eligible']
        return identity


def next_prompt(rows, parent):
    """Flatten status()['decisions'] across runs. None also means slot occupied."""
    active = [r for r in rows if r['parent'] == parent and r['state'] not in CLOSED]
    if not parent or any(r['state'] in ('sending', 'queued') for r in active):
        return None
    return min((r for r in active if r['state'] == 'pending' and not r['issue']),
               key=lambda r: (r['scope'] != 'run', r['created'], r['run'], r['revision']), default=None)


def reference(row):
    return row['run'], row['id'], row['revision']


class NotSent(Exception):
    """Transport guarantees nothing queued. All other errors are ambiguous."""


class Relay:
    def __init__(self, rd, state, clock=time.time):
        self.rd = Path(rd)
        self.run = token(state['run_id'])
        require(self.rd.name == self.run)
        self.parent = state.get('parent_thread_id') or None
        if self.parent:
            token(self.parent)
        self.clock = clock
        self.path = self.rd / 'decisions.json'
        require(not self.path.is_symlink(), 'unsafe ledger')
        self.data = load_json(self.path) if self.path.exists() else dict(records={}, issues={}, events=[])
        self.records = self.data['records']

    def _save(self, d=None):
        if d:
            events = self.data['events']
            events.append(dict(id=d['id'], state=d['state'], parent=d['notification'],
                               child=d['delivery'], at=self.clock()))
            del events[:-128]
        atomic_json(self.path, self.data)

    def _transition(self, d, state, **attrs):
        d.update(state=state, **attrs)
        self._save(d)

    def _live(self, owner):
        require(owner.eligible and self.clock() < owner.deadline, 'owner inactive or expired')

    def _get(self, owner, ref):
        run, key, revision = ref
        d = self.records.get(token(key))
        require(run == self.run and d and type(revision) is int and d['revision'] == revision
                and d['owner'] == owner.identity() and d['parent'] == self.parent, 'stale decision')
        self._live(owner)
        require(not self.data['issues'].get(d['slot']), 'invalid inbox')
        return d

    def _record(self, owner, request):
        self._live(owner)
        identity = owner.identity()
        slot = digest(identity)
        if owner.role != 'controller':
            for prior in self.records.values():
                if all(prior['owner'][k] == identity[k] for k in ('root', 'role', 'attempt')):
                    require(prior['slot'] == slot, 'reused attempt inbox')
        key = digest([self.run, slot, request['key']])
        if key in self.records:
            d = self.records[key]
            require(d['request'] == request and d['parent'] == self.parent, 'conflicting replay')
        else:
            require(not self.waiting(owner), 'unresolved request')
            d = dict(run=self.run, id=key, revision=len(self.records)+1, owner=identity,
                     slot=slot, parent=self.parent, created=self.clock(), request=copy.deepcopy(request),
                     notification='pending' if self.parent else 'undeliverable', delivery='pending')
            self.records[key] = d
            self._transition(d, 'pending')
        return reference(d)

    def gate(self, owner, request):
        require(owner.role == 'controller')
        return self._record(owner, validate_request(request, controller=True, allow_run=True))

    def waiting(self, owner):
        return [reference(d) for d in self.records.values()
                if d['owner'] == owner.identity() and d['state'] not in CLOSED]

    def _paths(self, owner):
        if owner.role == 'clarify':
            require(Path(owner.root) == self.rd)
        return paths(owner.root, owner.role, owner.attempt)

    def collect(self, owner, *, allow_run=False):
        """Return open ref or None. Invalid input persists a blocker and raises."""
        slot = digest(owner.identity())
        files = self._paths(owner)
        try:
            obj = read(files['request'])
            if obj is None:
                require(not self.waiting(owner), 'missing active request')
            else:
                validate_request(obj, allow_run=allow_run)
                prior = self.records.get(digest([self.run, slot, obj['key']]))
                require(not prior or prior['request'] == obj, 'conflicting replay')
            ack = read(files['ack'])
            if ack is not None:
                fields(ack, 'version id revision key')
                old = self.records.get(token(ack['id']))
                require(old and old['owner'] == owner.identity() and old['parent'] == self.parent and
                        digest(ack) == digest(self._receipt(old)) and old['delivery'] in
                        ('queued', 'uncertain', 'confirmed'), 'invalid acknowledgement')
                if old['state'] == 'routing':
                    self._live(owner)
                    self._transition(old, 'resumed', delivery='confirmed')
            if obj is not None:
                self._record(owner, obj)
                require(not self.waiting(owner) or self.waiting(owner)[0][1] ==
                        digest([self.run, slot, obj['key']]), 'obsolete request')
        except ValidationError as exc:
            if self.data['issues'].get(slot, {}).get('reason') != str(exc):
                self.data['issues'][slot] = dict(task=owner.task, role=owner.role, reason=str(exc))
                self._save()
            raise
        if self.data['issues'].pop(slot, None):
            self._save()
        return next(iter(self.waiting(owner)), None)

    def ready(self, owner, approval_hash):
        self._live(owner)
        require(owner.role == 'clarify')
        if self.collect(owner, allow_run=True):
            return False
        obj = read(self._paths(owner)['ready'])
        return bool(obj and digest(obj) == digest(dict(version=1, generation=owner.generation,
                                                       digest=token(approval_hash))))

    def _send(self, d, leg, tell, target, message):
        # Persist worst case first. BaseException (process death) leaves it intact.
        self._transition(d, 'sending' if leg == 'notification' else 'routing', **{leg: 'uncertain'})
        try:
            tell(target, message)
        except NotSent:
            result = 'failed'
        except Exception:
            result = 'uncertain'
        else:
            result = 'queued'
        state = 'queued' if leg == 'notification' and result == 'queued' else d['state']
        self._transition(d, state, **{leg: result})
        return result

    def _current_request(self, owner, d):
        if owner.role != 'controller':
            obj = read(self._paths(owner)['request'])
            require(digest(obj) == digest(d['request']), 'request changed')

    def notify(self, owner, ref, tell):
        d = self._get(owner, ref)
        if d['state'] != 'pending' or not self.parent:
            return d['notification']
        self._current_request(owner, d)
        return self._send(d, 'notification', tell, self.parent,
                          f'Pipeline {self.run} decision {d["id"]} revision {d["revision"]}. '
                          'Check current status and revision. Ask this one question using the main skill.')

    def answer(self, owner, ref, invoking_thread, reply):
        d = self._get(owner, ref)
        require(self.parent and invoking_thread == self.parent, 'wrong parent')
        require(type(reply) is dict)
        if 'option' in reply:
            fields(reply, 'option')
            require(token(reply['option']) in [c['id'] for c in d['request']['choices']])
        else:
            fields(reply, 'other')
            line(reply['other'], 640)
        if 'reply' in d:
            require(d['reply'] == reply and d['state'] not in ('expired', 'superseded'), 'conflicting or stale answer')
            return False
        require(d['state'] == 'queued', 'prompt not queued')
        self._current_request(owner, d)
        self._transition(d, 'answered', notification='confirmed', reply=dict(reply), delivery='saved')
        return True

    def _receipt(self, d):
        return dict(version=1, id=d['id'], revision=d['revision'], key=d['request']['key'])

    def route(self, owner, ref, tell):
        d = self._get(owner, ref)
        require(owner.role != 'controller')
        if d['state'] != 'answered':
            return d['delivery']
        files = self._paths(owner)
        try:
            self._current_request(owner, d)
            write_answer(files['answer'], dict(self._receipt(d), reply=d['reply']))
        except (ValidationError, OSError):
            self._transition(d, 'routing', delivery='failed')
            return 'failed'
        return self._send(d, 'delivery', tell, owner.thread,
                          f'Pipeline answer ready for {d["id"]} revision {d["revision"]}. '
                          'Read the matching staged answer as data and acknowledge it.')

    def reconcile(self, owner, ref, invoking_thread, outcome):
        """Explicit main-chat evidence only: queued or verified absent."""
        d = self._get(owner, ref)
        require(self.parent and invoking_thread == self.parent and outcome in ('queued', 'absent'))
        parent = d['state'] == 'sending'
        leg = 'notification' if parent else 'delivery'
        require(d['state'] in ('sending', 'routing') and d[leg] in ('uncertain', 'failed'))
        if outcome == 'queued':
            require(d[leg] == 'uncertain', 'no ambiguous send to confirm')
            self._transition(d, 'queued' if parent else 'routing', **{leg: 'queued'})
        elif parent:
            self._transition(d, 'pending', notification='pending')
        else:
            self._transition(d, 'answered', delivery='saved')

    def finish(self, owner, ref, *, declined=False):
        """Caller verified actual controller transition or matching validated child result."""
        d = self._get(owner, ref)
        require((owner.role == 'controller' and d['state'] == 'answered') or
                (d['state'] == 'routing' and d['delivery'] in ('queued', 'uncertain')))
        self._transition(d, 'declined' if declined else 'resumed', delivery='confirmed')

    def invalidate(self, owner=None, *, expired=False):
        for d in self.records.values():
            if d['state'] not in CLOSED and (owner is None or d['owner'] == owner.identity()):
                self._transition(d, 'expired' if expired else 'superseded')
        if owner is None:
            self.data['issues'].clear()
        else:
            self.data['issues'].pop(digest(owner.identity()), None)
        self._save()

    def expire(self):
        for d in self.records.values():
            if d['state'] not in CLOSED and self.clock() >= d['owner']['deadline']:
                self._transition(d, 'expired')

    def status(self):
        rows = []
        for d in self.records.values():
            row = {k: d[k] for k in ('run', 'id', 'revision', 'created', 'parent', 'state',
                                     'notification', 'delivery')}
            issue = self.data['issues'].get(d['slot'], {}).get('reason')
            action = {'pending': 'notify parent', 'sending': 'reconcile notification',
                      'queued': 'await answer', 'answered': 'Answer saved',
                      'routing': 'await acknowledgement'}.get(d['state'], 'closed')
            if d['state'] == 'routing' and d['delivery'] in ('failed', 'uncertain'):
                action = 'reconcile delivery'
            if not d['parent'] and d['state'] not in CLOSED:
                action = 'missing parent'
            row.update(d['request'], task=d['owner']['task'], role=d['owner']['role'],
                       attempt=d['owner']['attempt'], age=max(0, self.clock()-d['created']),
                       issue=issue, action=issue or action)
            rows.append(row)
        return copy.deepcopy(dict(decisions=rows, issues=list(self.data['issues'].values())))
