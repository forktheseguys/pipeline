"""Environment policy shared by Git callers and supervised checks.

Preserve project credentials/configuration; remove inherited Git routing and
use checkout-local scratch paths. Approved argv may explicitly override defaults.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

_GIT_LOCAL = {
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE',
    'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_CEILING_DIRECTORIES', 'GIT_DISCOVERY_ACROSS_FILESYSTEM',
    'GIT_NAMESPACE', 'GIT_PREFIX', 'GIT_SHALLOW_FILE', 'GIT_GRAFT_FILE',
    'GIT_IMPLICIT_WORK_TREE', 'GIT_INTERNAL_SUPER_PREFIX',
    'GIT_REPLACE_REF_BASE', 'GIT_NO_REPLACE_OBJECTS',
}


def git_env(source=None):
    """Return a new subprocess env; never mutate os.environ or log its values."""
    return {key: value for key, value in (os.environ if source is None else source).items()
            if key not in _GIT_LOCAL and not key.startswith('GIT_CONFIG')}


def memory_short():
    """macOS's own verdict for the whole machine, other runs and apps included. Unknown counts as enough."""
    if sys.platform != 'darwin':
        return False
    try:
        level = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level'],
                               capture_output=True, text=True, timeout=5).stdout
        return int(level) >= 2  # 1 normal, 2 warning, 4 critical
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _directory(root, relative):
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError('Isolation directory must not be a symlink: ' + str(path))
        path.mkdir(exist_ok=True)
    return path


def local_node_modules(worktree):
    """Replace a root dependency symlink with local directory/package links.

    Vite ignores TMPDIR for bundled config: it writes node_modules/.vite-temp.
    Keep package contents shared but cache directories local, without touching
    the source installation. Never call this on tracked node_modules paths.
    """
    modules = worktree / 'node_modules'
    if not modules.is_symlink():
        return
    target = modules.resolve(strict=True)
    if not target.is_dir():
        raise ValueError('node_modules must resolve to a directory')
    staging = worktree / ('.pipeline-modules-' + uuid.uuid4().hex)
    staging.mkdir()
    try:
        for entry in target.iterdir():
            if entry.name in {'.vite', '.vite-temp', '.cache', '.vitest', '.vitest-cache'}:
                continue
            (staging / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
        link = os.readlink(modules)
        modules.unlink()
        try:
            staging.rename(modules)
        except BaseException:
            modules.symlink_to(link, target_is_directory=True)
            raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def check_env(worktree, source=None):
    worktree = Path(worktree).resolve()
    root = _directory(worktree, '.pipeline-artifacts/environment')
    env = git_env(source)
    paths = {
        'TMPDIR': 'tmp', 'TMP': 'tmp', 'TEMP': 'tmp',
        'XDG_CACHE_HOME': 'cache', 'npm_config_cache': 'cache/npm',
        'YARN_CACHE_FOLDER': 'cache/yarn', 'PNPM_STORE_DIR': 'cache/pnpm',
        'PYTHONPYCACHEPREFIX': 'cache/python', 'PIP_CACHE_DIR': 'cache/pip',
        'NODE_COMPILE_CACHE': 'cache/node',
    }
    for key in list(env):
        if key.lower() in {'npm_config_cache', 'npm_config_production', 'npm_config_omit', 'npm_config_include'}:
            env.pop(key)
    for key, relative in paths.items():
        env[key] = str(_directory(root, relative))
    env['NODE_ENV'] = 'test'
    env['npm_config_include'] = 'dev'
    return env
