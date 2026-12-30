"""Bounded, transcript-free worker activity observation."""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import unicodedata

from environment import git_env

MAX_FILES = 2048
MAX_BYTES = 65536


def _safe(path):
    path = Path(path).absolute()
    return not any(p.is_symlink() for p in (path, *path.parents))


def _read(path, limit=MAX_BYTES):
    if not _safe(path):
        return None
    parent_fd = None
    try:
        absolute = Path(path).absolute()
        parent_fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        for part in absolute.parts[1:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        fd = os.open(absolute.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            return stream.read(limit)
    except OSError:
        return None
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


def _progress(task):
    report = task.get('report_path')
    return Path(report).parent / 'progress.txt' if report else None


def checkpoint(task):
    """Return untrusted checkpoint text, with controls removed and a strict bound."""
    path = _progress(task)
    data = _read(path, 4096) if path else None
    if not data:
        return ''
    text = data.decode('utf-8', errors='replace')
    return ''.join(c for c in text if c in '\n\t' or not unicodedata.category(c).startswith('C')).strip()[:4096]


def _stamp(path):
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            return info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except OSError:
        pass
    return None


def _tree(path, scope, skip=()):
    if not path or not _safe(path):
        return []
    root = Path(path)
    # Prioritize the approved paths even in a very large checkout. Metadata
    # covers edits anywhere in a file without reading its contents.
    if scope and scope != ['*']:
        return [(name, _stamp(root / name)) for name in scope[:MAX_FILES]
                if _safe(root / name)]
    result = []
    # Sorted traversal and fixed limits keep both cost and stored state bounded.
    pending = [root]
    visited = 0
    while pending and visited < MAX_FILES:
        directory = pending.pop()
        if not _safe(directory):
            continue
        try:
            with os.scandir(directory) as entries:
                batch = []
                for entry in entries:
                    visited += 1
                    batch.append(entry)
                    if visited >= MAX_FILES:
                        break
            for entry in sorted(batch, key=lambda e: e.name):
                if entry.name in skip or entry.name in {'.git', '.pipeline-artifacts', 'node_modules', '.venv', '__pycache__', 'dist', 'coverage', '.cache'}:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    result.append((str(Path(entry.path).relative_to(root)), _stamp(Path(entry.path))))
        except OSError:
            continue
    return sorted(result)


def observe(controller, task, metadata):
    """Refresh activity from local evidence and queue at most one nudge per spawn."""
    tree = task.get('review_worktree') or task.get('worktree')
    head = None
    if tree and _safe(tree):
        try:
            head = subprocess.run(['git', '-C', str(tree), 'rev-parse', 'HEAD'],
                                  env=git_env(), capture_output=True, text=True, timeout=2).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    report = task.get('report_path')
    try:
        mtime = Path(report).stat().st_mtime_ns if report and _safe(report) else None
    except OSError:
        mtime = None
    progress = _progress(task)
    data = _read(progress) if progress else None
    seen = _tree(tree, task.get('expected_files'))
    if report and Path(report).parent.name == '.pipeline-artifacts':
        # Probes and logs: a reviewer changes no approved file. Not the tools' own caches.
        seen = seen + _tree(Path(report).parent, None, skip={'environment'})
    fingerprint = [head, mtime, hashlib.sha256(repr(seen).encode()).hexdigest(),
                   hashlib.sha256(data).hexdigest() if data is not None else None]
    if fingerprint != task.get('activity_fingerprint'):
        task.update(activity_fingerprint=fingerprint, last_activity=controller.now)
    guard = task.setdefault('watchdog', {})
    idle = controller.now - task.get('last_activity', controller.now)
    stall = controller.limits['permission_stall_minutes'] * 60
    if (stall / 2 <= idle < stall
            and metadata.get('active', True) is not False
            and metadata.get('status') not in {'completed', 'failed', 'stopped', 'waiting_for_permission'}
            and not metadata.get('permissionRequired')
            and not metadata.get('failure_class')
            and task.get('thread_id') and not guard.get('nudged')):
        guard['nudged'] = True
        controller.save()  # Persist before delivery: uncertain sends must never repeat.
        try:
            controller.backend.tell(task['thread_id'],
                'Please write a concise progress.txt checkpoint beside your report: current work, '
                'checks, and remaining approved steps. Stay within the approved scope and permissions.')
        except Exception:
            pass  # Delivery cannot change the stall deadline or trigger another send.
