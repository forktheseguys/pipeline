"""Deterministic fake-agent exercise using actual worktrees, hooks and commits."""
from __future__ import annotations
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from backend import FakeBackend
from common import load_json,atomic_json
import pipeline
from controller import tick


def run():
    root=Path(tempfile.mkdtemp(prefix='bb-pipeline-dry-run-'))
    repo=root/'repo'; repo.mkdir()
    def git(where,*args):
        return subprocess.run(['git','-C',str(where),*args],check=True,capture_output=True,text=True).stdout.strip()
    git(repo,'init','-q')
    git(repo,'config','user.name','Pipeline dry run'); git(repo,'config','user.email','pipeline@example.invalid')
    (repo/'.gitignore').write_text('.pipeline/\n__pycache__/\n.bb/\n')
    (repo/'README.md').write_text('Tiny fake task; agents are simulated, Git and checks are real.\n')
    git(repo,'add','.'); git(repo,'commit','-qm','seed')
    (repo/'.bb/pipeline').mkdir(parents=True)
    fixture_settings=load_json(pipeline.HERE/'settings.json')
    for key in ('state_root','control_project_id','control_environment_id'): fixture_settings.pop(key,None)
    atomic_json(repo/'.bb/pipeline/settings.json',fixture_settings)
    source_skills=pipeline.HERE.parent/'skills'
    if source_skills.exists(): shutil.copytree(source_skills,repo/'.bb/skills')
    backend=FakeBackend()
    rd=Path(pipeline.request(repo,'Create answer.txt containing 42',backend,launch=False)['path'])
    (rd/'spec.md').write_text('Create answer.txt containing exactly 42 and a newline. One intentional fake rejection exercises retry.\n')
    check=[sys.executable,'-c',"from pathlib import Path; assert Path('answer.txt').read_bytes() == b'42\\n'"]
    atomic_json(rd/'tasks.json',{'tasks':[{'id':'answer','goal':'Write answer.txt','acceptance':'Exactly 42 followed by newline',
        'dependencies':[],'expected_files':['answer.txt'],'lint':check,'tests':check,'check':check}],
        'integration_checks':[check]})
    pipeline.go(repo,rd.name,backend)
    now=time.time(); handled=set(); rejection=False
    for step in range(25):
        state=tick(rd,backend,now+step)
        for task in state['tasks']:
            tid=task.get('thread_id')
            if not tid or tid in handled: continue
            if task['status']=='building':
                wt=Path(task['worktree']); (wt/'answer.txt').write_text('42\n')
                git(wt,'add','answer.txt'); git(wt,'commit','-qm','Add the answer')
                commit=git(wt,'rev-parse','HEAD')
                atomic_json(task['report_path'],{'status':'done','files':['answer.txt'],'check_result':'hook passed','problem':'none','commit':commit})
            elif task['status']=='reviewing':
                verdict='rejected' if not rejection else 'accepted'
                rejection=True
                atomic_json(task['report_path'],{'status':verdict,'files':['answer.txt'],'check_result':'passed',
                    'problem':'intentional fake rejection to verify fresh retry' if verdict=='rejected' else 'none','commit':task['commit']})
            else: continue
            handled.add(tid); backend.finish(tid)
        summary=state.get('summary')
        if isinstance(summary,dict) and summary.get('thread_id') and summary['thread_id'] not in handled:
            Path(summary.get('summary_path',rd/'summary.md')).write_text('Simulated agents completed the tiny task on attempt two after an intentional rejection. Real Git commits, hooks, acceptance checks and integration checks passed.\n')
            atomic_json(summary['report_path'],{'status':'done','files':[str(rd/'summary.md')],'check_result':'passed','problem':'none'})
            handled.add(summary['thread_id']); backend.finish(summary['thread_id'])
        if state['status'] in ('completed','blocked','quarantined','failed'): break
    state=load_json(rd/'state.json')
    result={'mode':'simulated agents; actual Git, hooks, checks and controller','status':state['status'],
        'attempts':state['tasks'][0]['attempt'],'spawns':state['spawns'],'run_path':str(rd),
        'repo':str(repo),'integration_branch':state['integration_branch'],'final_checks':state.get('final_checks')}
    atomic_json(root/'result.json',result)
    if state['status']!='completed' or state['tasks'][0]['attempt']!=2 or state.get('summary',{}).get('status')!='done':
        raise RuntimeError('dry run failed; inspect '+str(rd/'state.json'))
    return result

if __name__=='__main__':print(json.dumps(run(),indent=2))
