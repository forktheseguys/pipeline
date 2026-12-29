"""Optional actual token counts from bb Tokenomics; never infer from context size."""
from pathlib import Path
import json
import subprocess
from common import load_json,atomic_json,event


def collect_usage(run_dir):
    rd=Path(run_dir); events=rd/'events.jsonl'
    if not events.exists(): return
    records=[]
    for line in events.read_text().splitlines():
        try: records.append(json.loads(line))
        except ValueError: continue
    spawns={e['thread_id']:e for e in records if e.get('event')=='spawn_result' and e.get('thread_id')}
    if not spawns: return
    cache=rd/'usage.json'; saved=load_json(cache) if cache.exists() else {}
    pending={k:v for k,v in spawns.items() if not saved.get(k,{}).get('available')}
    if not pending: return
    try:
        result=subprocess.run(['bb','tokenomics','threads','--days','30','--limit','1000','--json'],capture_output=True,text=True,timeout=10)
        rows=json.loads(result.stdout) if result.returncode==0 else []
        if not isinstance(rows,list): rows=[]
    except (OSError,ValueError,subprocess.SubprocessError): rows=[]
    lookup={r.get('threadId'):r for r in rows if isinstance(r,dict)}
    state=load_json(rd/'state.json')
    active={t.get('thread_id') for t in state['tasks'] if t.get('status') in ('building','reviewing')}
    if isinstance(state.get('summary'),dict) and state['summary'].get('status')=='running': active.add(state['summary'].get('thread_id'))
    for tid,spawn in pending.items():
        if tid in active: continue
        counts=lookup.get(tid,{}).get('tokens',{})
        if counts and all(isinstance(v,int) and not isinstance(v,bool) and v>=0 for v in counts.values()) and 'total' in counts:
            value={'available':True,'source':'bb tokenomics threads','scope':'thread cumulative provider-reported token totals; Claude subagents included','counts':counts}
        else: value={'available':False,'reason':'No actual token totals exposed by Tokenomics for this thread'}
        if saved.get(tid)!=value:
            event(rd,event='usage_result',role=spawn.get('role'),model=spawn.get('model'),task=spawn.get('task'),attempt=spawn.get('attempt'),thread_id=tid,outcome='recorded' if value['available'] else 'unavailable',tokens=value)
        saved[tid]=value
    atomic_json(cache,saved)
