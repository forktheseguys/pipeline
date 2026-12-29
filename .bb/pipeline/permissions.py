"""Read permission settings without exposing hooks, credentials or command contents."""
from __future__ import annotations
import json
from pathlib import Path
import re
from common import ValidationError


def worker_mode(settings, provider):
    if settings.get('full_access_workers') is True:
        return 'full'
    return 'accept-edits' if provider == 'claude-code' else 'auto'


def inspect_permissions(repo, settings, home=None):
    repo=Path(repo).resolve(); home=Path(home) if home else Path.home()
    inspected=[]; risks=[]
    paths=[home/'.claude/settings.json',home/'.claude/settings.local.json',repo/'.claude/settings.json',repo/'.claude/settings.local.json',
           Path('/Library/Application Support/ClaudeCode/managed-settings.json')]
    for path in paths:
        if not path.exists(): continue
        try: data=json.loads(path.read_text())
        except (OSError,ValueError) as exc: raise ValidationError('cannot inspect permission settings: '+str(path)) from exc
        permissions=data.get('permissions',{})
        allow=permissions.get('allow',[])
        broad=any(rule in ('Bash','Bash(*)','Bash(:*)','Write','Edit') or (isinstance(rule,str) and re.fullmatch(r'(?:Write|Edit)\((?:/{1,2}|~/)?\*{1,2}\)',rule)) for rule in allow)
        bypass=permissions.get('defaultMode')=='bypassPermissions'
        inspected.append({'path':str(path),'allow_rule_count':len(allow),'default_mode':permissions.get('defaultMode'),
                          'broad_allow':broad,'bypass_default':bypass,'has_hooks':bool(data.get('hooks'))})
        if broad or bypass: risks.append(str(path))
    codex=home/'.codex/config.toml'
    if codex.exists():
        content=codex.read_text()
        selected={}
        # Only known nonsecret enum settings; never print config lines or values from other keys.
        for key in ('approval_policy','sandbox_mode'):
            match=re.search(r'^'+key+r'\s*=\s*"([a-z-]+)"',content,re.M)
            if match: selected[key]=match.group(1)
        inspected.append({'path':str(codex),**selected})
        if selected.get('sandbox_mode')=='danger-full-access' or selected.get('approval_policy')=='never': risks.append(str(codex))
    modes={role:worker_mode(settings, value['provider']) for role,value in settings['roles'].items()}
    tier_modes = {tier['provider']: worker_mode(settings, tier['provider'])
                  for tier in settings.get('model_tiers', [])}
    return {'tier_permission_modes': tier_modes, 'readiness':'limited' if risks else 'provider-dependent','inherited_broad_permissions':risks,'inspected':inspected,'explicit_spawn_modes':modes,
            'artifact_access':'Worker reports and own check output belong in the worktree artifact directory; controller copies validated results.',
            'enforcement':'Provider-dependent, not a security sandbox. Explicit modes override remembered bypass defaults; inherited hooks remain active.',
            'unsupported':['Inherited broad Claude allowances prevent an exclusive per-worktree allowlist', 'No universal after-edit hook','No OS-level transcript isolation','Cannot prove arbitrary custom-provider tool enforcement statically']}
