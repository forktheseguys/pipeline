"""Metadata-only bb adapter. Unknown lifecycle states always remain active."""
import json
import math
import os
import re
import subprocess
from datetime import datetime, timezone

from common import validate_fallbacks
from permissions import worker_mode
from model_tiers import eligible, timestamp


def _exhausted(usage):
    """Retain only exhausted provider and family names from the usage response."""
    now = datetime.now(timezone.utc)
    for provider, data in usage.items() if isinstance(usage, dict) else ():
        if isinstance(data, dict) and data.get('status') in ('unauthenticated', 'not_installed', 'signed_out'):
            yield provider, ''
            continue
        if not isinstance(data, dict) or not isinstance(data.get('windows'), list):
            continue
        for window in data['windows']:
            percent = window.get('usedPercent') if isinstance(window, dict) else None
            if not isinstance(percent, (float, int)) or percent < 100:
                continue
            try:
                if timestamp(window.get('resetsAt')) <= now:
                    continue
            except ValueError:
                pass  # An unknown reset doesn't establish renewed capacity.
            family = window.get('model')
            yield provider, family.lower() if isinstance(family, str) else ''


class _Availability:
    """One snapshot per selection or preflight. Never cache account metadata."""
    def __init__(self, backend, settings):
        self.backend = backend
        self.settings = settings
        self.project = settings['project_id']
        self.catalogs = {}
        providers = self.read('provider', 'list')
        self.providers = {p.get('id'): p for p in providers if isinstance(p, dict)}
        self.exhausted = set(_exhausted(self.read('settings', 'usage')))

    def read(self, *args):
        try:
            return self.backend._call(*args) or []
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return []

    def efforts(self, provider, model, selected=False):
        args = ('--selected-model', model) if selected else ()
        key = provider, args
        if key not in self.catalogs:
            self.catalogs[key] = self.read('provider', 'models', provider,
                                           '--project', self.project, *args)
        for entry in self.catalogs[key]:
            if isinstance(entry, dict) and model in (entry.get('id'), entry.get('model')):
                efforts = entry.get('supportedReasoningEfforts')
                if not efforts and not selected:
                    return self.efforts(provider, model, True)
                return [e.get('reasoningEffort') if isinstance(e, dict) else e
                        for e in efforts or []]
        return []

    def supports(self, choice):
        provider, model = choice['provider'], choice['model']
        info = self.providers.get(provider, {})
        mode = worker_mode(self.settings, provider)
        modes = (info.get('capabilities') or {}).get('permissionModes') or []
        if not info.get('available') or mode not in modes:
            return False
        for owner, family in self.exhausted:
            if owner == provider and (not family or re.search(
                    r'(?<![a-z0-9])' + re.escape(family) + r'(?![a-z0-9])', model.lower())):
                return False
        return choice['reasoning'] in self.efforts(provider, model)


def _select(settings, role, after=None, availability=None):
    for choice in eligible(settings, role, after):
        if availability is None or availability.supports(choice):
            return choice
    raise ValueError(f'{role}: no available approved model')


class BBBackend:
    scheduler = True  # bb automations run the minute tick

    def __init__(self, executable='bb', timeout=30):
        self.executable, self.timeout = executable, timeout

    def _call(self, *args):
        result = subprocess.run([self.executable, *map(str, args), '--json'],
                                capture_output=True, text=True, timeout=self.timeout)
        if result.returncode:
            raise RuntimeError('bb command failed: ' + (result.stderr or result.stdout).strip()[:1200])
        value = json.loads(result.stdout)
        if isinstance(value, dict) and value.get('ok') is False:
            raise RuntimeError('bb rejected command: ' + str(value.get('error')))
        return value

    def select_role(self, settings, role, after=None):
        availability = _Availability(self, settings) if 'model_tiers' in settings else None
        return _select(settings, role, after, availability)

    def validate_roles(self, settings, roles=None):
        if settings.get('project_id') == 'proj_personal':
            raise ValueError('Worktrees require a standard bb project; use bb project create --root <repo> and set project_id')
        fallbacks = validate_fallbacks(settings)
        if 'model_tiers' in settings:
            availability = _Availability(self, settings)
            for role in roles or settings['roles']:
                _select(settings, role, availability=availability)
            return
        providers = {p['id']: p for p in self._call('provider', 'list')}
        catalogs = {}
        selections = list(settings['roles'].items()) + [(f'fallbacks.{r}', v) for r, v in fallbacks.items()]
        for role, selection in selections:
            provider = selection['provider']
            expected_mode = worker_mode(settings, provider)
            capabilities = providers.get(provider, {})
            if not capabilities.get('available') or expected_mode not in capabilities.get('capabilities', {}).get('permissionModes', []):
                raise ValueError(f'{role}: provider unavailable or lacks required {expected_mode} permissions')
            if provider not in catalogs:
                catalogs[provider] = self._call('provider', 'models', provider,
                                               '--project', settings['project_id'])
            catalog = catalogs[provider]
            model = next((m for m in catalog if selection['model'] in (m.get('id'), m.get('model'))), None)
            if model is None:
                raise ValueError(f'{role}: unavailable model {selection["model"]}')
            efforts = [e.get('reasoningEffort') if isinstance(e, dict) else e
                       for e in model.get('supportedReasoningEfforts', [])]
            if selection['reasoning'] not in efforts:
                raise ValueError(f'{role}: unsupported reasoning {selection["reasoning"]}')

    def spawn(self, role, settings, worktree, prompt_path, title, parent_thread=None):
        selection = settings['roles'][role]
        value = self._call('thread', 'spawn', '--project', settings['project_id'],
                           '--provider', selection['provider'], '--model', selection['model'],
                           '--reasoning-level', selection['reasoning'], '--environment', worktree,
                           '--prompt-file', prompt_path, '--title', title,
                           '--permission-mode', worker_mode(settings, selection['provider']),
                           '--parent-notifications', 'off',
                           *(['--parent-thread', parent_thread] if parent_thread else []))
        thread_id = value.get('thread', value).get('id')
        if not isinstance(thread_id, str) or not thread_id:
            raise RuntimeError('spawn returned no thread ID; reconcile manually')
        return thread_id

    def tell(self, thread_id, message):
        self._call('thread', 'tell', thread_id, message, '--mode', 'queue')

    def inspect(self, thread_id):
        value = self._call('thread', 'show', thread_id)
        thread = value['thread']
        status = thread.get('status', 'unknown')
        active = (status not in ('idle', 'error') or
                  thread.get('activeBackgroundAgentCount', 1) != 0 or
                  thread.get('queuedMessageCount', 1) != 0)
        # Read lifecycle metadata only. Never fetch transcripts to infer a stall.
        runtime = thread.get('runtime') or {}
        failure = runtime.get('failure') or thread.get('failedTurn') or {}
        if not isinstance(failure, dict):
            failure = {}
        error = str(thread.get('error') or thread.get('lastError') or failure.get('message') or '')[:500]
        code = thread.get('errorCode') or failure.get('code') or failure.get('kind')
        category = {'rate_limit': 'provider_limit', 'rate_limit_exceeded': 'provider_limit',
                    'quota_exceeded': 'provider_limit', 'insufficient_quota': 'provider_limit',
                    'provider_limit': 'provider_limit',
                    'context_exhausted': 'context_exhausted',
                    'context_length_exceeded': 'context_exhausted',
                    'context_window_exceeded': 'context_exhausted',
                    'permission_denied': 'permission', 'environment_error': 'environment'}.get(code)
        lower = error.lower()
        unavailable = (code in ('model_not_found', 'model_unavailable', 'model_not_available',
                                'unsupported_model', 'model_not_supported')
                       or (status == 'error' and category is None and re.search(
                           r"\bmodel\b(?:\s+[`'\"\w./:-]+)?(?:\s+is)?\s+"
                           r'(unavailable|not available|not found|does not exist|not supported)\b'
                           r'|\b(unknown|unsupported|unavailable) model\b', lower)))
        if unavailable:
            category = 'provider_limit'
        if (thread.get('permissionRequired') is True or status == 'waiting_for_permission'
                or runtime.get('displayStatus') == 'waiting_for_permission'):
            category = 'permission'
        elif status == 'error' and category is None:
            if any(x in lower for x in ('context exhausted', 'context window exceeded', 'context length exceeded', 'maximum context length')):
                category = 'context_exhausted'
            elif any(x in lower for x in ('rate limit', 'quota exceeded', 'usage limit')):
                category = 'provider_limit'
            else:
                category = 'infrastructure'
        extra = {}
        if category == 'provider_limit':
            kind = 'unavailable' if unavailable else failure.get('limit_kind')
            if kind not in ('rate', 'quota', 'unknown', 'unavailable'):
                kind = ('quota' if code in ('quota_exceeded', 'insufficient_quota') or 'quota exceeded' in lower
                        else 'rate' if code in ('rate_limit', 'rate_limit_exceeded') or 'rate limit' in lower else 'unknown')
            extra['limit_kind'] = kind
            delay = failure.get('retry_after_seconds', thread.get('retry_after_seconds'))
            if isinstance(delay, (int, float)) and not isinstance(delay, bool) and math.isfinite(delay) and delay > 0:
                extra['retry_after_seconds'] = delay
        return {'thread_id': thread.get('id'), 'status': status, 'active': active, 'error': error,
                'failure_class': category, 'error_code': code, **extra,
                'provider': thread.get('providerId'),
                'model': (value.get('executionOptions') or {}).get('model')}

    def stop(self, thread_id):
        try:
            self._call('thread', 'stop', thread_id)
            return not self.inspect(thread_id)['active']
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return False


def default_backend():
    """Roam's bridge sets its directory for the commands it runs. Everything else is bb."""
    if os.environ.get('PIPELINE_ROAM_BRIDGE'):
        from roam_backend import RoamBackend
        return RoamBackend()
    return BBBackend()


class FakeBackend:
    """Explicitly controlled fake; completion never runs inference or edits files."""
    def __init__(self):
        self.threads = {}
        self.calls = []
        self.uncertain_stops = set()
        self.spawn_error = None

    def validate_roles(self, settings, roles=None):
        self.calls.append(('validate_roles',))
        if 'model_tiers' in settings:
            for role in roles or settings['roles']:
                self.select_role(settings, role)

    def select_role(self, settings, role, after=None):
        return _select(settings, role, after)

    def spawn(self, role, settings, worktree, prompt_path, title, parent_thread=None):
        self.calls.append(('spawn', role, str(worktree), str(prompt_path), title, parent_thread))
        if self.spawn_error:
            raise self.spawn_error
        thread_id = 'fake-' + str(len(self.threads) + 1)
        self.threads[thread_id] = {'thread_id': thread_id, 'status': 'active', 'active': True,
                                  **settings['roles'][role]}
        return thread_id

    def inspect(self, thread_id):
        self.calls.append(('inspect', thread_id))
        return dict(self.threads[thread_id])

    def tell(self, thread_id, message):
        self.calls.append(('tell', thread_id, message))

    def finish(self, thread_id, status='idle'):
        self.threads[thread_id].update(status=status, active=False)

    def stop(self, thread_id):
        self.calls.append(('stop', thread_id))
        if thread_id in self.uncertain_stops:
            return False
        self.finish(thread_id)
        return True
