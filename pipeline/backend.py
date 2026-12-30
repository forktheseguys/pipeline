"""Workers are Pi Roam subagents. roam_bridge.js answers requests left in a directory.

Unknown lifecycle states always remain active.
"""
import json
import os
from pathlib import Path
import re
import time
import uuid

from common import validate_fallbacks
from model_tiers import eligible

PROVIDERS = {'claude-code': 'Anthropic', 'codex': 'OpenAI Codex'}
EFFORTS = ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')


def _select(settings, role, after=None, supports=None):
    for choice in eligible(settings, role, after):
        if supports is None or supports(choice):
            return choice
    raise ValueError(f'{role}: no available approved model')


def _failure(error):
    """Classify a failed worker by the text Roam gives. It exposes no error codes."""
    lower = error.lower()
    if re.search(r"\bmodel\b(?:\s+[`'\"\w./:-]+)?(?:\s+is)?\s+"
                 r'(unavailable|not available|not found|does not exist|not supported)\b'
                 r'|\b(unknown|unsupported|unavailable) model\b', lower):
        return {'failure_class': 'provider_limit', 'limit_kind': 'unavailable'}
    if any(x in lower for x in ('context exhausted', 'context window exceeded', 'context length exceeded', 'maximum context length')):
        return {'failure_class': 'context_exhausted'}
    if any(x in lower for x in ('rate limit', 'quota exceeded', 'usage limit')):
        return {'failure_class': 'provider_limit',
                'limit_kind': 'quota' if 'quota exceeded' in lower else 'rate' if 'rate limit' in lower else 'unknown'}
    return {'failure_class': 'infrastructure'}


class RoamBackend:
    stop_wait, stop_poll = 30, 0.5  # Seconds. Roam ends a busy tool call a moment after it accepts the stop.

    def __init__(self, directory=None, timeout=120):
        self.directory = Path(directory or os.environ['PIPELINE_ROAM_BRIDGE'])
        self.timeout = timeout

    def _ask(self, op, **fields):
        key = uuid.uuid4().hex
        request, response = (self.directory/f'{kind}-{key}.json' for kind in ('req', 'res'))
        draft = self.directory/('.' + key)
        draft.write_text(json.dumps(dict(fields, op=op, id=key)) + '\n', encoding='utf-8')
        os.replace(draft, request)
        end = time.monotonic() + self.timeout
        while time.monotonic() < end:
            try:
                answer = json.loads(response.read_text(encoding='utf-8'))
            except (OSError, ValueError):  # Not there yet, or still being written.
                time.sleep(0.1)
                continue
            if 'error' in answer:
                raise RuntimeError('Roam refused ' + op + ': ' + str(answer['error'])[:1200])
            return answer['value']
        try:
            request.unlink()  # The bridge renames what it takes, so this proves nothing ran.
        except FileNotFoundError:
            raise RuntimeError('Roam ' + op + ' has no answer; its result is unknown') from None
        raise RuntimeError('Roam bridge is not running; ' + op + ' was not started')

    def _supports(self, settings):
        """One snapshot per selection or preflight."""
        try:
            offered = self._ask('models')
        except (OSError, RuntimeError, ValueError):
            offered = {}
        def supports(choice):
            models = offered.get(PROVIDERS.get(choice['provider']), {}).get('models', [])
            return (settings.get('full_access_workers') is True and choice['model'] in models
                    and choice['reasoning'] in EFFORTS)
        return supports

    def select_role(self, settings, role, after=None):
        return _select(settings, role, after, self._supports(settings) if 'model_tiers' in settings else None)

    def validate_roles(self, settings, roles=None):
        fallbacks = validate_fallbacks(settings)
        supports = self._supports(settings)
        if 'model_tiers' in settings:
            for role in roles or settings['roles']:
                _select(settings, role, supports=supports)
            return
        for role, choice in [*settings['roles'].items(), *((f'fallbacks.{r}', c) for r, c in fallbacks.items())]:
            if not supports(choice):
                raise ValueError(f'{role}: {choice["model"]} is unavailable, or this checkout has not opted in to full access')

    def spawn(self, role, settings, worktree, prompt_path, title, parent_thread=None):
        if settings.get('full_access_workers') is not True:
            raise RuntimeError('Roam workers have full access; this checkout has not opted in')
        choice = settings['roles'][role]
        name = f'pipeline-{role}-{uuid.uuid4().hex[:8]}'
        return self._ask('spawn', name=name, title=title, provider=PROVIDERS[choice['provider']],
                         model=choice['model'], thinking=choice['reasoning'], folder=str(worktree),
                         task=Path(prompt_path).read_text(encoding='utf-8'))['name']

    def tell(self, thread_id, message):
        self._ask('tell', name=thread_id, message=message)

    def inspect(self, thread_id):
        worker = self._ask('show', name=thread_id)
        status = {'working': 'active', 'idle': 'idle', 'stopped': 'idle', 'failed': 'error'}.get(worker['state'], 'unknown')
        error = str(worker.get('text') or '')[:500] if status == 'error' else ''
        model = worker.get('model') or {}
        names = {name: key for key, name in PROVIDERS.items()}
        return {'thread_id': worker['name'], 'status': status, 'active': status not in ('idle', 'error'),
                'error': error, 'failure_class': None, 'error_code': None,
                'provider': names.get(model.get('provider')), 'model': model.get('model'),
                **(_failure(error) if status == 'error' else {})}

    def stop(self, thread_id):
        try:
            self._ask('stop', name=thread_id)
        except (OSError, ValueError, RuntimeError):
            pass  # It may have ended by itself. Only a look at it decides.
        end = time.monotonic() + self.stop_wait
        while True:
            try:
                if not self.inspect(thread_id)['active']:
                    return True
            except (OSError, ValueError, RuntimeError):
                return False
            if time.monotonic() >= end:
                return False
            time.sleep(self.stop_poll)


def default_backend():
    if not os.environ.get('PIPELINE_ROAM_BRIDGE'):
        raise RuntimeError('run this through roam_bridge.js in a Pi Roam session; it starts the workers')
    return RoamBackend()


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
