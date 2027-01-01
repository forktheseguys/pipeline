"""Disposable Git worktrees and argv-only checks.

Hooks and Claude allowlists are defense in depth, not a sandbox. Inherited
provider permissions still need preflight inspection. Review checks are the gate.
The caller must confirm a worker is stopped before calling cleanup_worktree.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid

from environment import check_env, git_env, local_node_modules


def _git(repo, *args, check=True):
    result = subprocess.run(['git', '-C', str(repo), *args], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, env=git_env())
    if check and result.returncode:
        raise ValueError(result.stderr.strip() or 'Git command failed')
    return result


def _revision(repo, revision):
    if not isinstance(revision, str) or not revision or revision.startswith('-'):
        raise ValueError('Invalid revision')
    return _git(repo, 'rev-parse', '--verify', revision + '^{commit}').stdout.strip()


def _key(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value):
        raise ValueError('Invalid task identifier')
    return value


def _scope(files):
    if not isinstance(files, list) or not files:
        raise ValueError('Expected files must be a nonempty array')
    if files == ['*']:
        return files
    for name in files:
        if (not isinstance(name, str) or not name or name.startswith('/') or
                any(part in ('', '.', '..') for part in name.split('/')) or
                any(c in name for c in '*?[]\\\x00\n\r')):
            raise ValueError('Scope requires literal relative file paths')
    return files


def _commands(commands):
    if not isinstance(commands, list):
        raise ValueError('Commands must be argv arrays')
    for cmd in commands:
        if (not isinstance(cmd, list) or not cmd or
                any(not isinstance(arg, str) or '\x00' in arg for arg in cmd) or not cmd[0]):
            raise ValueError('Commands must be nonempty argv arrays')
    return commands


def _atomic(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with tmp.open('w', encoding='utf-8') as stream:
        stream.write(json.dumps(obj, indent=2) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _record_path(run_dir, worktree):
    digest = hashlib.sha256(str(worktree.resolve()).encode()).hexdigest()
    return run_dir.resolve() / 'ownership' / (digest + '.json')


def _registered(repo, path):
    lines = _git(repo, 'worktree', 'list', '--porcelain').stdout.splitlines()
    return any(line == 'worktree ' + str(path.resolve()) for line in lines)


def _owned(repo, worktree, run_dir, base=None):
    repo, worktree, run_dir = Path(repo).resolve(), Path(worktree).resolve(), Path(run_dir).resolve()
    root = run_dir / 'worktrees'
    if worktree == repo or not worktree.is_relative_to(root) or worktree == root:
        raise ValueError('Refusing operation outside owned disposable worktree')
    record_file = _record_path(run_dir, worktree)
    try:
        record = json.loads(record_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ValueError('Missing ownership record') from None
    if (record.get('repo') != str(repo) or record.get('path') != str(worktree) or
            record.get('run_dir') != str(run_dir) or
            (base is not None and record.get('base') != base) or
            not _registered(repo, worktree) or not (worktree / '.git').is_file()):
        raise ValueError('Worktree ownership mismatch')
    common = Path(_git(worktree, 'rev-parse', '--git-common-dir').stdout.strip())
    if not common.is_absolute():
        common = worktree / common
    expected = Path(_git(repo, 'rev-parse', '--git-common-dir').stdout.strip())
    if not expected.is_absolute():
        expected = repo / expected
    if common.resolve() != expected.resolve():
        raise ValueError('Worktree repository mismatch')
    return record


def _create(repo, run_dir, name, revision):
    repo, run_dir = Path(repo).resolve(), Path(run_dir).resolve()
    commit = _revision(repo, revision)
    worktree = run_dir / 'worktrees' / name
    if worktree.exists() or worktree.is_symlink():
        _owned(repo, worktree, run_dir, commit)
        return worktree
    worktree.parent.mkdir(parents=True, exist_ok=True)
    if worktree.parent.resolve() != run_dir / 'worktrees':
        raise ValueError('Worktree parent is a symlink')
    _git(repo, 'worktree', 'add', '--detach', str(worktree), commit)
    _atomic(_record_path(run_dir, worktree), {'repo': str(repo), 'run_dir': str(run_dir),
                                           'path': str(worktree), 'base': commit})
    return worktree


def preflight(repo, task):
    _scope(task['expected_files'])
    _commands([task['lint'], task['tests'], task['check']])
    if _git(repo, 'ls-files', '--', '.pipeline-artifacts', '.claude/settings.local.json').stdout:
        raise ValueError('Agent artifacts and local permissions must not be tracked')
    for command in (task['lint'], task['tests'], task['check']):
        if '/' not in command[0] and shutil.which(command[0]) is None:
            raise ValueError('Check executable unavailable: ' + command[0])


def create_worktree(repo: Path, run_dir: Path, task_id: str, attempt: int, base: str) -> Path:
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise ValueError('Attempt must be positive')
    return _create(repo, run_dir, 'build-' + _key(task_id) + '-' + str(attempt), base)


def _clean(worktree):
    return not _git(worktree, 'status', '--porcelain', '--untracked-files=all',
                    '--ignore-submodules=none').stdout


def processes_stopped(run_dir, worktree=None, controller_only=False, *, receipts=None):
    """Only a supervisor's durable confirmation permits destructive recovery.

    Never signal a PID loaded from disk: it may have been reused. Missing or
    ambiguous identity remains quarantined for explicit reconciliation.
    """
    for path in Path(run_dir).rglob('*.process.json'):
        try:
            if path.is_symlink() or not path.is_file():
                return False
            record = json.loads(path.read_text())
            if not isinstance(record, dict):
                return False
            if controller_only and record.get('controller_owned') is False:
                continue
            if worktree is not None and record.get('worktree') != str(Path(worktree).resolve()):
                continue
            if record.get('state') != 'terminated':
                from common import digest
                if receipts is None:
                    state = json.loads((Path(run_dir)/'state.json').read_text())
                    receipts = state.get('review_interruptions', {})
                # By content, which names the exact process and checkout: preserved evidence is a copy elsewhere.
                if (not isinstance(receipts, dict)
                        or digest(record) not in receipts.values()
                        or not interrupted_review_process(record)):
                    return False
        except (OSError, ValueError):
            return False
    return True


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _supervise(record_path):
    record = json.loads(record_path.read_text())
    process = None
    started = time.monotonic()
    record.update(supervisor_pid=os.getpid(), state='starting')
    _atomic(record_path, record)
    try:
        # stdin is a dedicated parent-liveness pipe, never inherited by checks.
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                                    '--group', str(record_path)], cwd=record['worktree'],
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        record.update(state='running', pid=process.pid, pgid=process.pid)
        _atomic(record_path, record)
        result_path = record_path.with_suffix('.result.json')
        while process.poll() is None:
            if result_path.exists():
                record.update(json.loads(result_path.read_text()))
                break
            if time.monotonic() - started >= record['timeout']:
                record['timed_out'] = True
                break
            if select.select([sys.stdin.buffer], [], [], .05)[0]:
                if not os.read(sys.stdin.fileno(), 1):
                    record['parent_died'] = True
                    break
    except OSError as exc:
        record['error'] = str(exc)
    finally:
        if process is not None:
            # Even a successful command may have background children. Kill the
            # session's group before releasing its leader PID and confirming.
            code = process.poll()
            if code is not None:
                # Unexpected anchor death releases its PID. Never signal that
                # identity from a record: it may now name an unrelated group.
                record.update(state='unknown', error='process group anchor died')
                _atomic(record_path, record)
                return
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=3)
            until = time.monotonic() + 3
            while _group_alive(process.pid) and time.monotonic() < until:
                time.sleep(.05)
            if _group_alive(process.pid):
                record['state'] = 'unknown'
                _atomic(record_path, record)
                return
            record.setdefault('returncode', code if code is not None else process.returncode)
        else:
            record['returncode'] = -1
        record['state'] = 'terminated'
        _atomic(record_path, record)


def _dependency_roots(worktree):
    # Include nested npm workspaces without walking installed dependencies.
    root = Path(worktree).resolve()
    roots = {root}
    manifests = _git(root, 'ls-files', '-z', '--', '*/package.json', check=False)
    if not manifests.returncode:
        for name in manifests.stdout.split('\0'):
            if name and 'node_modules' not in Path(name).parts:
                roots.add((root / name).parent)
    return roots


def _prepare_dependencies(roots):
    for root in roots:
        if not (root / 'node_modules').is_symlink():
            continue
        if root.resolve() != root:
            raise ValueError('Refusing to modify dependencies through a workspace symlink')
        tracked = _git(root, 'ls-files', '--', 'node_modules', check=False)
        if tracked.returncode or tracked.stdout:
            raise ValueError('Cannot isolate node_modules outside an untracked Git dependency directory')
        local_node_modules(root)


def _execute(worktree, commands, log_dir, timeout, progress=None):
    _commands(commands)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        raise ValueError('Timeout must be positive')
    log_dir = Path(log_dir).resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    roots = _dependency_roots(worktree)
    environment = check_env(worktree)
    results = []
    # timeout is a total batch budget, never multiplied by command count.
    deadline = time.monotonic() + min(timeout, 600)
    for index, command in enumerate(commands):
        # Approved setup commands can introduce a dependency symlink mid-batch.
        _prepare_dependencies(roots)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {'passed': False, 'results': results, 'reason': 'check budget exhausted'}
        log = log_dir / ('%03d-%s.log' % (index, uuid.uuid4().hex))
        record_path = log.with_suffix('.process.json')
        started, expired = time.monotonic(), False
        record = dict(state='intent', controller_owned=progress is not None, worktree=str(Path(worktree).resolve()),
                      command=command, timeout=remaining, timed_out=False, error=None)
        _atomic(record_path, record)  # Intent precedes any process creation.
        with log.open('wb') as stream:
            supervisor = subprocess.Popen([sys.executable, str(Path(__file__).resolve()),
                                           '--supervise', str(record_path)],
                                          stdin=subprocess.PIPE, stdout=stream,
                                          stderr=subprocess.STDOUT, start_new_session=True, env=environment)
            try:
                while supervisor.poll() is None:
                    if progress:
                        progress()
                    if time.monotonic() >= deadline:
                        expired = True  # Usually ahead of the supervisor's own, later clock.
                        supervisor.stdin.close()  # EOF requests supervised termination.
                        supervisor.wait(timeout=8)
                        break
                    time.sleep(.05)
            finally:
                if not supervisor.stdin.closed:
                    supervisor.stdin.close()
                supervisor.wait(timeout=8)
        record = json.loads(record_path.read_text())
        passed = (record.get('state') == 'terminated' and record.get('returncode') == 0
                  and not record.get('timed_out') and not record.get('parent_died'))
        results.append(dict(command=command, returncode=record.get('returncode', -1),
                            timed_out=not passed and (expired or record.get('timed_out', False)), passed=passed,
                            log=str(log), process_record=str(record_path),
                            duration_seconds=time.monotonic()-started, error=record.get('error')))
        if not passed:
            break
    return {'passed': len(results) == len(commands) and all(r['passed'] for r in results), 'results': results}


def run_checks(worktree: Path, commands: list[list[str]], log_dir: Path, timeout: int, progress=None) -> dict:
    _commands(commands)
    worktree = Path(worktree).resolve()
    install_artifact_access(worktree, Path(log_dir).resolve())
    _prepare_dependencies(_dependency_roots(worktree))
    if not _clean(worktree):
        return {'passed': False, 'results': [], 'reason': 'Checkout is dirty before checks'}
    head = _revision(worktree, 'HEAD')
    result = _execute(worktree, commands, log_dir, timeout, progress)
    if not _clean(worktree) or _revision(worktree, 'HEAD') != head:
        result.update(passed=False, reason='Checkout changed during checks')
    return result


def pin_commit(worktree: Path, base: str, expected_files: list[str]) -> str:
    scope = _scope(expected_files)
    if _git(worktree, 'ls-files', '--', '.pipeline-artifacts', '.claude/settings.local.json').stdout:
        raise ValueError('Agent artifacts and local permissions must not be tracked')
    base, commit = _revision(worktree, base), _revision(worktree, 'HEAD')
    if not _clean(worktree):
        raise ValueError('Worker checkout is dirty')
    if _git(worktree, 'merge-base', '--is-ancestor', base, commit, check=False).returncode:
        raise ValueError('Commit does not descend from recorded base')
    changed = _git(worktree, 'diff', '--name-only', '--no-renames', '-z', base, commit).stdout.split('\x00')
    if scope != ['*'] and any(name and name not in scope for name in changed):
        raise ValueError('Commit changes files outside approved scope')
    return commit


def prepare_review(repo: Path, run_dir: Path, task_id: str, attempt: int, commit: str) -> Path:
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 0:
        raise ValueError('Review attempt must be nonnegative')
    commit = _revision(repo, commit)
    worktree = _create(repo, run_dir, 'review-' + _key(task_id) + '-' + str(attempt), commit)
    if not _clean(worktree) or _revision(worktree, 'HEAD') != commit:
        raise ValueError('Review checkout is not clean at pinned commit')
    return worktree


def integrate(repo: Path, run_dir: Path, branch: str, commit: str) -> dict:
    repo, run_dir = Path(repo).resolve(), Path(run_dir).resolve()
    if not isinstance(branch, str) or branch.startswith('-') or _git(repo, 'check-ref-format', '--branch', branch, check=False).returncode:
        raise ValueError('Invalid integration branch')
    commit = _revision(repo, commit)
    ref = 'refs/heads/' + branch
    # The controller creates the branch at its approved base. Never implicitly
    # choose a new base or attach a branch already checked out elsewhere.
    base = _revision(repo, ref)
    name = 'integration-' + hashlib.sha256(branch.encode()).hexdigest()[:16]
    path = run_dir / 'worktrees' / name
    if not path.exists():
        path = _create(repo, run_dir, name, base)
        _git(path, 'checkout', branch)
    else:
        _owned(repo, path, run_dir)
    if _git(path, 'symbolic-ref', 'HEAD').stdout.strip() != ref or not _clean(path):
        raise ValueError('Integration checkout is dirty or on wrong branch')
    result = _git(path, 'merge', '--no-edit', commit, check=False)
    if result.returncode:
        conflicts = _git(path, 'diff', '--name-only', '--diff-filter=U').stdout.splitlines()
        _git(path, 'merge', '--abort', check=False)
        return {'passed': False, 'status': 'blocked', 'reason': result.stderr.strip() or result.stdout.strip(),
                'conflicts': conflicts, 'worktree': str(path)}
    return {'passed': True, 'status': 'accepted', 'commit': _revision(path, 'HEAD'), 'worktree': str(path)}


def cleanup_worktree(repo: Path, worktree: Path, run_dir: Path, base: str) -> None:
    _owned(repo, worktree, run_dir, base)
    if not processes_stopped(run_dir, worktree):
        raise ValueError('Unconfirmed check processes; cleanup quarantined')
    # Detach first so cleanup cannot rewind the run's accepted integration branch.
    _git(worktree, 'checkout', '--detach', '--force', base)
    _git(worktree, 'reset', '--hard', base)
    _git(worktree, 'clean', '-fd')
    _git(repo, 'worktree', 'remove', '--force', str(Path(worktree).resolve()))
    _record_path(Path(run_dir), Path(worktree)).unlink()


def install_artifact_access(worktree, run_dir, commands=None):
    """Keep agent writes inside its checkout and outside source/check diffs."""
    worktree, run_dir = Path(worktree).resolve(), Path(run_dir).resolve()
    if _git(worktree, 'ls-files', '--', '.pipeline-artifacts', '.claude/settings.local.json').stdout:
        raise ValueError('Agent artifacts and local permissions must not be tracked')
    artifacts = worktree / '.pipeline-artifacts'
    if artifacts.is_symlink():
        raise ValueError('Artifact directory must not be a symlink')
    artifacts.mkdir(exist_ok=True)
    directory = run_dir / 'hooks' / worktree.name
    directory.mkdir(parents=True, exist_ok=True)
    excludes = directory / 'excludes'
    existing = _git(worktree, 'config', '--path', '--get', 'core.excludesFile', check=False).stdout.strip()
    prior = Path(existing).read_text() if existing and Path(existing).is_file() else ''
    excludes.write_text(prior + '\n/.pipeline-artifacts/\n/.claude/settings.local.json\n')
    _git(worktree, 'config', 'extensions.worktreeConfig', 'true')
    _git(worktree, 'config', '--worktree', 'core.excludesFile', str(excludes))
    if commands is not None:
        claude = worktree / '.claude' / 'settings.local.json'
        if claude.is_symlink() or claude.parent.is_symlink():
            raise ValueError('Provider settings must not be symlinks')
        allow = ['Edit(/.pipeline-artifacts/**)', 'Write(/.pipeline-artifacts/**)',
                 'Bash(git status)', 'Bash(git diff:*)']
        allow += ['Bash(' + shlex.join(cmd) + ')' for cmd in _commands(commands)]
        _atomic(claude, {'permissions': {'allow': allow}})
    return artifacts


def prepare_worker(tree, run_dir, scope):
    """Probe the exact local destinations before dispatch. Never change project npm policy."""
    import tempfile
    tree = Path(tree).resolve()
    env = check_env(tree)
    logs = tree / '.pipeline-artifacts/checks'
    for path in (logs, logs / 'hooks', Path(env['npm_config_cache']), Path(env['TMPDIR'])):
        if path.is_symlink() or not path.resolve().is_relative_to(tree):
            raise ValueError('Unsafe worker directory: ' + str(path))
        path.mkdir(exist_ok=True)
        with tempfile.TemporaryFile(dir=path):
            pass
    # Workers do not inherit the controller process environment. Provide a
    # fallback for bare npm invocations as well as the general argv launcher.
    npmrc = tree / '.npmrc'
    if ((tree / 'package.json').is_file() and not npmrc.exists() and not npmrc.is_symlink()
            and '.npmrc' not in scope and '*' not in scope):
        with npmrc.open('x') as out:
            out.write('cache=' + env['npm_config_cache'] + '\n')
        with (Path(run_dir) / 'hooks' / tree.name / 'excludes').open('a') as out:
            out.write('/.npmrc\n')


def collect_checks(tree, destination, commands):
    """Archive diagnostic data only. Never import worker PIDs into controller checks."""
    tree = Path(tree)
    root = tree / '.pipeline-artifacts'
    for directory in (root, root / 'checks', root / 'checks/hooks'):
        if directory.is_symlink():
            raise ValueError('Unsafe worker evidence directory')
    for folder in (root / 'checks', root / 'checks/hooks'):
        for path in folder.glob('*.process.json'):
            if not re.fullmatch(r'\d{3,}-[0-9a-f]{32}\.process\.json', path.name):
                continue
            log = path.with_name(path.name[:-13] + '.log')
            for item in (path, log):
                if item.is_symlink() or not item.is_file() or item.stat().st_nlink != 1:
                    raise ValueError('Unsafe worker evidence file')
            record = json.loads(path.read_text())
            if (not isinstance(record, dict) or record.get('controller_owned') is not False
                    or record.get('worktree') != str(tree) or record.get('command') not in commands
                    or record.get('state') != 'terminated' or type(record.get('returncode')) is not int):
                raise ValueError('Invalid worker check evidence')
            dest = Path(destination) / folder.relative_to(root)
            dest.mkdir(parents=True, exist_ok=True)
            _atomic(dest / path.name.replace('.process.json', '.json'),
                    {k: record[k] for k in ('command', 'returncode', 'state', 'worktree')})
            shutil.copyfile(log, dest / log.name)


def stage_check_command(worktree, inputs, commands, timeout):
    """Provide the same supervised check batch inside the agent's allowed tree."""
    worktree = Path(worktree).resolve()
    for name in ('checks.py', 'environment.py'):
        shutil.copyfile(Path(__file__).with_name(name), inputs / name)
    config = inputs / 'commands.json'
    _atomic(config, {'worktree': str(worktree), 'lint': _commands(commands), 'tests': [],
                     'timeout': timeout, 'logs': str(inputs.parent / 'checks')})
    argv = [sys.executable, str((inputs / 'checks.py').relative_to(worktree)),
            '--hook', str(config.relative_to(worktree)), 'commit']
    local = worktree / '.claude/settings.local.json'
    if local.is_file() and not local.is_symlink() and not local.parent.is_symlink():
        settings = json.loads(local.read_text())
        settings['permissions']['allow'].append('Bash(' + shlex.join(argv) + ')')
        _atomic(local, settings)
    return argv


def install_hooks(worktree: Path, task: dict, settings: dict, run_dir: Path) -> None:
    worktree, run_dir = Path(worktree).resolve(), Path(run_dir).resolve()
    record = json.loads(_record_path(run_dir, worktree).read_text(encoding='utf-8'))
    _owned(Path(record['repo']), worktree, run_dir)
    install_artifact_access(worktree, run_dir)
    scope = _scope(task['expected_files'])
    lint = _commands([task['lint']])
    tests = _commands([task['tests']])
    timeout = settings.get('limits', {}).get('check_timeout_seconds', 300)
    hook_dir = run_dir / 'hooks' / worktree.name
    if hook_dir.is_symlink():
        raise ValueError('Hook directory must not be a symlink')
    hook_dir.mkdir(parents=True, exist_ok=True)
    runner = hook_dir / 'checks_runner.py'
    shutil.copyfile(Path(__file__), runner)
    shutil.copyfile(Path(__file__).with_name('environment.py'), hook_dir / 'environment.py')
    config = hook_dir / 'commands.json'
    _atomic(config, {'worktree': str(worktree), 'lint': lint, 'tests': tests,
                     'timeout': timeout, 'logs': str(worktree / '.pipeline-artifacts' / 'checks' / 'hooks')})
    prefix = [sys.executable, '-B', str(runner), '--hook', str(config)]
    precommit = hook_dir / 'pre-commit'
    precommit.write_text('#!/bin/sh\nexec ' + shlex.join(prefix + ['commit']) + '\n', encoding='utf-8')
    precommit.chmod(0o755)
    _git(worktree, 'config', 'extensions.worktreeConfig', 'true')
    _git(worktree, 'config', '--worktree', 'core.hooksPath', str(hook_dir))
    claude = worktree / '.claude' / 'settings.local.json'
    if claude.exists() or claude.is_symlink() or claude.parent.is_symlink():
        raise ValueError('Refusing to overwrite existing Claude settings')
    if _git(worktree, 'ls-files', '--', '.claude/settings.local.json').stdout:
        raise ValueError('Claude local settings must not be tracked')
    allow = ['Edit(/**)', 'Write(/**)'] if scope == ['*'] else [verb + '(/' + name + ')' for name in scope for verb in ('Edit', 'Write')]
    allow += ['Edit(/.pipeline-artifacts/**)', 'Write(/.pipeline-artifacts/**)']
    allow += ['Bash(' + shlex.join(cmd) + ')' for cmd in lint + tests + _commands([task['check']])]
    allow += ['Bash(git status)', 'Bash(git diff:*)', 'Bash(git add:*)', 'Bash(git commit:*)']
    _atomic(claude, {'permissions': {'allow': allow}, 'hooks': {'PostToolUse': [
        {'matcher': 'Edit|Write|MultiEdit', 'hooks': [{'type': 'command', 'command': shlex.join(prefix + ['lint'])}]}]}})
    # Preserve the existing global ignore file while adding our generated local
    # provider settings; tracked files always remain visible to status/diff.
    excludes = hook_dir / 'excludes'
    existing = _git(worktree, 'config', '--path', '--get', 'core.excludesFile', check=False).stdout.strip()
    prior = Path(existing).read_text(encoding='utf-8') if existing and Path(existing).is_file() else ''
    excludes.write_text(prior + '\n/.claude/settings.local.json\n', encoding='utf-8')
    _git(worktree, 'config', '--worktree', 'core.excludesFile', str(excludes))
    (hook_dir / 'LIMITATIONS.md').write_text(
        'Hooks and allowlists can be bypassed and are not a security sandbox.\n'
        'Inspect inherited Claude permissions before dispatch. PostToolUse runs approved lint after edits.\n'
        'Provider settings are untracked; committed-tree review must rerun all approved checks.\n', encoding='utf-8')


if __name__ == '__main__':
    if len(sys.argv) >= 4 and sys.argv[1] == '--launch':
        tree = Path(sys.argv[2]).resolve()
        _prepare_dependencies(_dependency_roots(tree))
        os.chdir(tree)
        os.execvpe(sys.argv[3], sys.argv[3:], check_env(tree))
    if len(sys.argv) == 3 and sys.argv[1] == '--group':
        path = Path(sys.argv[2])
        record = json.loads(path.read_text())
        try:
            result = {'returncode': subprocess.call(record['command'], stdin=subprocess.DEVNULL)}
        except OSError as exc:
            result = {'returncode': -1, 'error': str(exc)}
        _atomic(path.with_suffix('.result.json'), result)
        # Keep the group identity reserved until the supervisor kills it.
        while True:
            time.sleep(60)
    if len(sys.argv) == 3 and sys.argv[1] == '--supervise':
        _supervise(Path(sys.argv[2]))
        raise SystemExit(0)
    if len(sys.argv) != 4 or sys.argv[1] != '--hook':
        raise SystemExit('Internal hook invocation only')
    config = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
    commands = config['lint'] + (config['tests'] if sys.argv[3] == 'commit' else [])
    tree = Path(config['worktree'])
    logs = Path(config['logs'])
    root = tree / '.pipeline-artifacts/checks'
    if (tree.resolve() != tree or logs not in (root, root / 'hooks') or logs.resolve() != logs):
        raise SystemExit('Unsafe worker log directory')
    result = _execute(tree, commands, logs, config['timeout'])
    print(json.dumps(result))
    raise SystemExit(0 if result['passed'] else 1)


def interrupted_review_process(record):
    """Probe only. Never terminate a process using a worker-provided identifier."""
    pid, supervisor = record.get('pid'), record.get('supervisor_pid')
    if (record.get('state') != 'running' or record.get('controller_owned') is not False
            or any(type(n) is not int or not 1 < n < 2**31 for n in (pid, supervisor))
            or record.get('pgid') != pid or supervisor == pid):
        return False
    for probe, ident in ((os.kill, supervisor), (os.kill, pid), (os.killpg, pid)):
        try:
            probe(ident, 0)
        except ProcessLookupError:
            continue
        except OSError:
            return False
        return False
    return True


class ReviewStillRunning(ValueError):
    """The review supervisor or its process group may still be exiting."""


def review_interruptions(rd, task):
    """Called after confirmed reviewer stop. Bind evidence to this exact slot.

    Notes the reviewer saved early prove nothing about its processes: what its report is worth, the caller decides.
    """
    import candidates
    from common import digest
    tree = candidates._safe(task['review_worktree'])
    stem = f"{task['id']}-{task['attempt']}"
    artifacts = candidates._safe(tree/'.pipeline-artifacts')
    report = candidates._safe(artifacts/f'{stem}-review.json')
    if tree != rd/'worktrees'/('review-'+stem) or str(report) != task['report_path']:
        raise ValueError('unexpected reviewer path')
    receipts = {}
    for path in tree.rglob('*.process.json'):
        record = candidates._read(path)
        if record.get('state') == 'terminated':
            continue
        if (path.parent != artifacts/'checks' or record.get('worktree') != str(tree)
                or record.get('command') not in [task[k] for k in ('lint','tests','check')]):
            raise ValueError('unconfirmed reviewer process')
        if not interrupted_review_process(record):
            raise ReviewStillRunning('review process stop not confirmed')
        receipts[str(path.relative_to(rd))] = digest(record)
    return receipts
