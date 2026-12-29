"""Pi Roam adapter. A Roam script (roam_bridge.js) answers requests left in a directory.

It speaks the few bb verbs BBBackend uses, so model selection, failure
classification and lifecycle rules stay shared between both hosts.
"""
import json
import os
from pathlib import Path
import time
import uuid

from backend import BBBackend

PROVIDERS = {'claude-code': 'Anthropic', 'codex': 'OpenAI Codex'}
EFFORTS = ['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']


class RoamBackend(BBBackend):
    scheduler = False  # roam_bridge.js ticks while it watches; there is no bb automation.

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

    def _call(self, *args):
        verb, rest = args[:2], args[2:]
        if verb == ('settings', 'usage'):
            return {}  # Roam exposes no usage windows. Limits surface as failed workers.
        if verb == ('provider', 'list'):
            offered = self._ask('models')
            # Roam agents have no restricted permission mode. Never claim one.
            return [{'id': key, 'available': name in offered, 'capabilities': {'permissionModes': ['full']}}
                    for key, name in PROVIDERS.items()]
        if verb == ('provider', 'models'):
            models = self._ask('models').get(PROVIDERS.get(rest[0]), {}).get('models', [])
            return [{'id': model, 'supportedReasoningEfforts': EFFORTS} for model in models]
        if verb == ('thread', 'show'):
            return self._show(rest[0])
        if verb == ('thread', 'stop'):
            return self._ask('stop', name=rest[0])
        if verb == ('thread', 'tell'):
            return self._ask('tell', name=rest[0], message=rest[1])
        raise RuntimeError('not available in Roam: ' + ' '.join(map(str, args[:2])))

    def _show(self, name):
        worker = self._ask('show', name=name)
        state = worker['state']
        # Unknown states stay active, as in bb.
        status = {'working': 'active', 'idle': 'idle', 'stopped': 'idle', 'failed': 'error'}.get(state, 'unknown')
        model = worker.get('model') or {}
        names = {name: key for key, name in PROVIDERS.items()}
        return {'thread': {'id': worker['name'], 'status': status, 'activeBackgroundAgentCount': 0,
                           'queuedMessageCount': 0, 'providerId': names.get(model.get('provider')),
                           'error': worker.get('text', '') if state == 'failed' else ''},
                'executionOptions': {'model': model.get('model')}}

    def stop(self, thread_id):
        if super().stop(thread_id):
            return True
        end = time.monotonic() + self.stop_wait
        while time.monotonic() < end:
            time.sleep(self.stop_poll)
            try:
                if not self.inspect(thread_id)['active']:
                    return True
            except (OSError, ValueError, RuntimeError):
                return False
        return False

    def spawn(self, role, settings, worktree, prompt_path, title, parent_thread=None):
        if settings.get('full_access_workers') is not True:
            raise RuntimeError('Roam workers have full access; this checkout has not opted in')
        choice = settings['roles'][role]
        name = f'pipeline-{role}-{uuid.uuid4().hex[:8]}'
        return self._ask('spawn', name=name, title=title, provider=PROVIDERS[choice['provider']],
                         model=choice['model'], thinking=choice['reasoning'], folder=str(worktree),
                         task=Path(prompt_path).read_text(encoding='utf-8'))['name']
