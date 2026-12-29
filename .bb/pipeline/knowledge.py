"""A deterministic committed-source index, not a semantic project summary."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from environment import git_env
import tempfile


_GENERATED_DIRS = {'.pipeline', '.git', '__pycache__', 'node_modules', 'dist', 'build',
                   '.venv', 'venv', '.pytest_cache', '.mypy_cache', 'htmlcov', 'coverage'}


def _source(path):
    parts = PurePosixPath(path).parts
    return not (set(parts) & _GENERATED_DIRS or path == 'docs/pipeline/knowledge.md'
                or path.startswith('docs/pipeline/proposals/')
                or path.endswith(('.pyc', '.pyo', '.tsbuildinfo'))
                or PurePosixPath(path).name in ('.coverage', 'coverage.xml'))


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], env=git_env(), check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30).stdout


def _single(value):
    return ' '.join(str(value).split()).replace('`', "'")[:240]


def refresh(repo: Path) -> bool:
    try:
        revision = _git(repo, 'rev-parse', '--verify', 'HEAD').decode().strip()
    except subprocess.CalledProcessError:
        return False
    entries = []
    for entry in _git(repo, 'ls-tree', '-r', '-z', revision).split(b'\0'):
        if entry:
            meta, path = entry.split(b'\t', 1)
            name = path.decode('utf-8', errors='replace')
            if _source(name):
                entries.append((name, meta.decode(), entry))
    entries.sort()
    fingerprint = hashlib.sha256(b'\0'.join(entry for _, _, entry in entries)).hexdigest()
    target = repo / 'docs/pipeline/knowledge.md'
    marker = '<!-- source-tree: ' + fingerprint + ' -->'
    if target.exists() and marker in target.read_text(encoding='utf-8').splitlines():
        return False
    checks = []
    for name, metadata, raw in entries:
        if (PurePosixPath(name).name.lower().startswith(('readme', 'contributing'))
                or name.endswith(('/package.json', '/pyproject.toml'))
                or name in ('package.json', 'pyproject.toml', 'Makefile')):
            # Read pinned Git objects, never follow worktree symlinks.
            if metadata.split()[1] != 'blob' or metadata.split()[0] == '120000':
                continue
            size = int(_git(repo, 'cat-file', '-s', metadata.split()[2]))
            if size > 200_000:
                continue
            content = _git(repo, 'cat-file', 'blob', metadata.split()[2]).decode('utf-8', errors='replace')
            for line in content.splitlines():
                if re.search(r'\b(test|tests|pytest|unittest|lint|check|ruff|eslint)\b', line, re.I):
                    checks.append('- ' + _single(name) + ': ' + _single(line))
                    if len(checks) >= 25:
                        break
        if len(checks) >= 25:
            break
    accepted = []
    for path in sorted((repo / '.pipeline/runs').glob('*/events.jsonl')):
        try:
            with path.open(encoding='utf-8') as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get('event') == 'task_result' and event.get('outcome') == 'accepted':
                        accepted.append('- ' + _single(path.parent.name) + '/' + _single(event.get('task', '?'))
                                        + ': ' + _single(event.get('commit', 'commit unavailable')))
                        accepted = accepted[-12:]
        except (OSError, UnicodeError):
            continue
    lines = ['# Pipeline knowledge', '', marker, 'Source revision: ' + revision, '',
             'Deterministic index of committed source; no semantic completeness is claimed.', '',
             '## Documented checks (excerpts; not executed)', '']
    lines += checks or ['- No documented check commands found.']
    lines += ['', '## Recent accepted changes (recorded pipeline events)', '']
    lines += accepted or ['- No accepted changes recorded.']
    lines += ['', '## Source files', '']
    available = 199 - len(lines)
    names = ['- ' + _single(name) for name, _, _ in entries]
    if len(names) > available:
        lines += names[:available - 1] + [f'- {len(names) - available + 1} additional files omitted.']
    else:
        lines += names
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent, delete=False) as stream:
            temporary = stream.name
            stream.write('\n'.join(lines) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
    return True
