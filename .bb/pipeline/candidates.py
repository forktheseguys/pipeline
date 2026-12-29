"""Controller-owned rejected revisions. Call only with verified controller facts.

No function authorizes dispatch, cleanup, rebuild or integration. ValueError
means quarantine; Incompatible permits a separately authorized rebuild only.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

import checks
from environment import git_env


class Incompatible(ValueError):
    """Known contract/checkpoint mismatch; never implicit rebuild permission."""


INCOMPATIBLE = 'candidate incompatible; explicit checkpoint strategy required'


def _git(repo, *args, check=True):
    env = git_env()
    env['GIT_NO_REPLACE_OBJECTS'] = '1'
    result = subprocess.run(['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
                             '-c', 'core.fsmonitor=false', *args], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    if check and result.returncode:
        raise ValueError(result.stderr.decode(errors='replace').strip() or 'Git failed')
    return result


def _text(repo, *args):
    return _git(repo, *args).stdout.decode('utf-8').strip()


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True).encode()).hexdigest()


def contract_digest(task):
    """Hash spec, verbatim obligations, exact scope, dependencies and ordered argv."""
    keys = ('spec_digest', 'goal', 'acceptance', 'expected_files', 'dependencies',
            'lint', 'tests', 'check')
    if any(key not in task for key in keys):
        raise ValueError('Incomplete approved contract')
    if not re.fullmatch(r'[0-9a-f]{64}', task['spec_digest']):
        raise ValueError('Invalid approved spec digest')
    for key in ('goal', 'acceptance'):
        if not isinstance(task[key], str) or not task[key].strip():
            raise ValueError('Empty obligation')
    scope = checks._scope(task['expected_files'])
    if scope == ['*'] or len(set(scope)) != len(scope):
        raise ValueError('Candidate requires unambiguous literal scope')
    for name in scope:
        _literal(name)
    checks._commands([task[k] for k in ('lint', 'tests', 'check')])
    return _digest({key: task[key] for key in keys})


def _literal(name):
    checks._scope([name])
    _unreserved(name)


def _unreserved(name):
    if name == '*' or any(p.lower() in ('.git', '.pipeline-artifacts') for p in name.split('/')) or name == '.claude/settings.local.json':
        raise ValueError('Reserved or ambiguous candidate path')


def diff_digest(repo, base, candidate):
    """SHA-256 of Git's complete binary diff, with external diff/textconv disabled."""
    _oid(base)
    _oid(candidate)
    return hashlib.sha256(_git(repo, 'diff', '--binary', '--full-index', '--no-ext-diff',
                               '--no-textconv', '--no-renames', base, candidate, '--').stdout).hexdigest()


def _check_reported(files, expected):
    """Refuse a report that names a path outside the approved files.

    Reports are capped at 80 words, so workers shorten this list to folders,
    globs or phrases ("14 more unchanged"). Those are descriptions and prove
    nothing: every path actually changed is checked against Git separately.
    """
    if not isinstance(files, list) or not files or any(not isinstance(n, str) for n in files):
        raise ValueError('Expected files must be a nonempty array')
    for name in files:
        if re.search(r'[\s*?\[\]{}]', name):
            continue
        # The worker's own evidence. Git never tracks it, so it cannot reach the candidate.
        if name.startswith('.pipeline-artifacts/') and '..' not in name.split('/'):
            continue
        folder = name if name.endswith('/') else name + '/'
        if name not in expected and (name == '/' or not any(e.startswith(folder) for e in expected)):
            raise ValueError('Report scope mismatch')


def _oid(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', value):
        raise ValueError('Full object ID required')


def _safe(path):
    path = Path(os.path.abspath(path))
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError('Symlink in controller evidence path')
    return path


def _relative(rd, name):
    checks._scope([name])
    if name == '*':
        raise ValueError('Literal evidence path required')
    return _safe(rd / name)


def _read(path):
    path = _safe(path)
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ValueError('Missing or malformed controller evidence') from None


@contextmanager
def _lock(rd):
    rd = _safe(rd)
    rd.mkdir(parents=True, exist_ok=True)
    path = _safe(rd / 'candidates.lock')
    with path.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield rd


def _validate(repo, rd, binding, require_worktree):
    b = binding
    for key in ('base', 'candidate', 'tree', 'head'):
        _oid(b[key])
    if b['head'] != b['candidate'] or b['contract_digest'] != contract_digest(b['task']):
        raise ValueError('Recorded HEAD or contract mismatch')
    checks._key(b['task']['id'])
    if (b['run'] != rd.name or not isinstance(b['origin'], str) or not b['origin'] or
            type(b['attempt']) is not int or b['attempt'] < 1):
        raise ValueError('Invalid run/origin/attempt binding')
    if _text(repo, 'for-each-ref', '--format=%(refname)', 'refs/replace/'):
        raise ValueError('Replacement objects are forbidden')
    common = Path(_text(repo, 'rev-parse', '--git-common-dir'))
    if not common.is_absolute():
        common = repo / common
    if (common / 'info/grafts').exists() or (common / 'shallow').exists():
        raise ValueError('Incomplete or rewritten ancestry')
    stop = _read(_relative(rd, b['stop']))
    if (not b['thread'] or stop != dict(thread=b['thread'], worker='terminated',
                                      subprocesses='terminated', worktree=b['worktree']) or
            not checks.processes_stopped(rd, b['worktree'])):
        raise ValueError('Unconfirmed termination')
    work = _safe(b['worktree'])
    if str(work) != b['worktree'] or work.parent != rd / 'worktrees':
        raise ValueError('Invalid owned path')
    expected_owner = dict(repo=str(repo), path=str(work), run_dir=str(rd), base=b['base'])
    if b['owner'] != expected_owner:
        raise ValueError('Owner binding mismatch')
    owner_path = _safe(checks._record_path(rd, work))
    if require_worktree or work.exists():
        if _read(owner_path) != b['owner'] or checks._owned(repo, work, rd, b['base']) != b['owner']:
            raise ValueError('Uncertain worktree ownership')
        if _text(work, 'rev-parse', 'HEAD') != b['candidate'] or _text(work, 'status', '--porcelain', '--untracked-files=all', '--ignore-submodules=none'):
            raise ValueError('Candidate checkout changed')
    elif owner_path.exists() or checks._registered(repo, work):
        raise ValueError('Incomplete original cleanup')
    reports = []
    if 'report' in b:
        reports.append(_relative(rd, b['report']))
    validated = _relative(rd, 'validated/{}-{}-build.json'.format(b['task']['id'], b['attempt']))
    if validated.exists():
        reports.append(validated)
    for path in reports:
        report = _read(path)
        if report.get('commit') != b['candidate']:
            raise ValueError('Report revision mismatch')
        _check_reported(report.get('files'), b['task']['expected_files'])
    if _text(repo, 'rev-parse', b['candidate'] + '^{tree}') != b['tree']:
        raise ValueError('Tree mismatch')
    if _git(repo, 'merge-base', '--is-ancestor', b['base'], b['candidate'], check=False).returncode:
        raise ValueError('Candidate is not a descendant')
    commits = _text(repo, 'rev-list', '--reverse', b['base'] + '..' + b['candidate']).splitlines()
    if not commits:
        raise ValueError('Empty candidate')
    parent = b['base']
    for commit in commits:
        parents = _text(repo, 'rev-list', '--parents', '-n', '1', commit).split()[1:]
        if parents != [parent]:
            raise ValueError('Merge or unverified history')
        names = _git(repo, 'diff', '--name-only', '--no-renames', '-z', parent, commit, '--').stdout.decode('utf-8').split('\0')
        for name in filter(None, names):
            _literal(name)
            if name not in b['task']['expected_files']:
                raise ValueError('Intermediate commit escapes scope')
        parent = commit
    # Reject unsafe tree entries even when unchanged from the base. This avoids
    # importing submodules, links or reserved artifacts into a new checkout.
    for entry in _git(repo, 'ls-tree', '-r', '-z', b['candidate']).stdout.decode('utf-8').split('\0'):
        if not entry:
            continue
        metadata, name = entry.split('\t', 1)
        # Git lists real names here, never patterns: routes like [slug].astro are ordinary files.
        checks._scope([re.sub(r'[*?\[\]]', '_', name)])
        _unreserved(name)
        if metadata.split()[0] not in ('100644', '100755'):
            raise ValueError('Unsafe candidate tree mode')
    if not _git(repo, 'diff', '--name-only', b['base'], b['candidate'], '--').stdout:
        raise ValueError('Empty cumulative candidate')
    if diff_digest(repo, b['base'], b['candidate']) != b['diff_digest']:
        raise ValueError('Binary diff mismatch')


def _paths(rd, binding):
    root = 'attempts/{}/{}/'.format(checks._key(binding['task']['id']), binding['attempt'])
    return (_relative(rd, root + 'candidate-intent.json'),
            _relative(rd, root + 'candidate-receipt.json'))


def _ref(repo, ref):
    if _git(repo, 'symbolic-ref', '--quiet', ref, check=False).returncode == 0:
        raise ValueError('Symbolic private ref is forbidden')
    result = _git(repo, 'rev-parse', '--verify', '--quiet', ref, check=False)
    if result.returncode not in (0, 1):
        raise ValueError('Cannot inspect private ref')
    return result


def _create_ref(repo, ref, candidate):
    _git(repo, 'update-ref', '--no-deref', ref, candidate, '0' * len(candidate))


def preserve(repo, rd, binding):
    """Validate stopped committed work, persist intent, create private ref, receipt."""
    repo = Path(repo).resolve()
    binding = json.loads(json.dumps(binding))
    with _lock(rd) as rd:
        _validate(repo, rd, binding, True)
        intent_path, receipt_path = _paths(rd, binding)
        digest = _digest(binding)
        ref = 'refs/pipeline/rejected/' + digest
        intent = dict(version=1, binding=binding, ref=ref)
        receipt = dict(intent, receipt=str(receipt_path.relative_to(rd)))
        current = _ref(repo, ref)
        if intent_path.exists():
            if _read(intent_path) != intent:
                raise ValueError('Conflicting preservation intent')
        else:
            if current.returncode == 0 or receipt_path.exists():
                raise ValueError('Unexpected ref or receipt without intent')
            checks._atomic(intent_path, intent)
        if receipt_path.exists() and _read(receipt_path) != receipt:
            raise ValueError('Conflicting preservation receipt')
        if current.returncode == 0:
            if current.stdout.decode().strip() != binding['candidate']:
                raise ValueError('Private ref changed')
        else:
            if receipt_path.exists():
                raise ValueError('Completed private ref disappeared')
            _create_ref(repo, ref, binding['candidate'])
        if not receipt_path.exists():
            checks._atomic(receipt_path, receipt)
        return receipt


def verify_receipt(repo, rd, receipt, task, base):
    b = receipt['binding']
    intent_path, receipt_path = _paths(rd, b)
    expected = dict(version=1, binding=b, ref='refs/pipeline/rejected/' + _digest(b),
                    receipt=str(receipt_path.relative_to(rd)))
    if receipt != expected or _read(receipt_path) != expected or _read(intent_path) != {k: v for k, v in expected.items() if k != 'receipt'}:
        raise ValueError('Untrusted receipt')
    _validate(repo, rd, b, False)
    if _ref(repo, receipt['ref']).stdout.decode().strip() != b['candidate']:
        raise ValueError('Private ref changed')
    if base != b['base'] or contract_digest(task) != b['contract_digest']:
        raise Incompatible('Current contract or checkpoint differs')
    return b


def verify_staged(repo, source, rd, work, receipt, task, base):
    """Recognize only the exact, unchanged seed. Never restore or commit it."""
    with _lock(source) as source:
        b = verify_receipt(repo, source, receipt, task, base)
        checks._owned(repo, work, rd, base)
        if (_text(work, 'rev-parse', 'HEAD') != base or
                _git(work, 'symbolic-ref', '-q', 'HEAD', check=False).returncode != 1 or
                _git(work, 'diff-index', '--cached', '--quiet', b['candidate'], '--',
                     check=False).returncode != 0 or
                _git(work, 'ls-files', '--others', '--exclude-standard', '-z').stdout):
            raise ValueError('Repair checkout differs from the staged seed')
        # Compare actual bytes even if the worker changed Git index flags.
        for entry in _git(repo, 'ls-tree', '-r', '-z', b['tree']).stdout.decode().split('\0'):
            if not entry:
                continue
            meta, name = entry.split('\t', 1)
            mode, _, oid = meta.split()
            file = _safe(work / name)
            if (not file.is_file() or bool(file.stat().st_mode & 0o100) != (mode == '100755')
                    or file.read_bytes() != _git(repo, 'cat-file', 'blob', oid).stdout):
                raise ValueError('Repair seed bytes or mode changed')
        return b['candidate']


def seed(repo, rd, receipt, task, base, destination_rd=None):
    """Return a fresh detached Path at B, with exactly validated C staged."""
    repo = Path(repo).resolve()
    with _lock(rd) as rd:
        b = verify_receipt(repo, rd, receipt, task, base)
        destination = _safe(destination_rd) if destination_rd is not None else rd
        if destination.parent != rd.parent:
            raise ValueError('Seed destination outside verified run collection')
        work = _safe(destination / 'worktrees' / ('repair-' + uuid.uuid4().hex))
        work.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, 'worktree', 'add', '--detach', '--no-checkout', str(work), base)
        checks._atomic(_safe(checks._record_path(destination, work)),
                       dict(repo=str(repo), path=str(work), run_dir=str(destination), base=base))
        checks._owned(repo, work, destination, base)
        _git(work, 'read-tree', '--reset', b['tree'])
        # Materialize blobs directly: checkout filters, old hooks and old
        # untracked files cannot run or enter the new working tree.
        for entry in _git(repo, 'ls-tree', '-r', '-z', b['tree']).stdout.decode('utf-8').split('\0'):
            if not entry:
                continue
            metadata, name = entry.split('\t', 1)
            mode, kind, oid = metadata.split()
            destination = _safe(work / name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            content = _git(repo, 'cat-file', 'blob', oid).stdout
            with destination.open('xb') as stream:
                stream.write(content)
            destination.chmod(0o755 if mode == '100755' else 0o644)
            if destination.read_bytes() != content:
                raise ValueError('Seed working bytes mismatch')
        if (_text(work, 'write-tree') != b['tree'] or
                _text(work, 'rev-parse', 'HEAD') != base):
            raise ValueError('Seed verification failed; checkout quarantined')
        return work
