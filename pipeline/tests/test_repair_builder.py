"""Repair controls exercised through public ticks and real temporary Git."""
from pathlib import Path
import sys
import unittest
sys.path[:0]=[str(Path(__file__).resolve().parent),str(Path(__file__).resolve().parents[1])]
import test_repair_replay as replay
from test_repair_replay import Flow
from common import load_json, atomic_json
import history
import pipeline


class Replay(Flow, unittest.TestCase):
    def test_reject_repair_accept(self):
        rd=self.running(); task,candidate=self.finish_build(rd)
        state=self.reject(rd,task,candidate); task=state['tasks'][0]
        self.assertEqual(task['status'],'building',task.get('reason'))
        self.assertEqual((Path(task['worktree'])/'answer.txt').read_bytes(),b'header\n41\n')
        self.assertEqual(len(self.receipts(rd)),1)
        task,commit=self.finish_build(rd,42)
        self.report(task,'accepted',commit); self.backend.finish(task['thread_id'])
        state=self.finish_summary(rd,self.tick(rd))
        self.assertEqual(state['status'],'completed',state.get('reason'))
        self.assertNotIn(candidate,self.git(self.repo,'rev-list',commit).splitlines())
        self.assertEqual(history.replay(self.repo,rd)['confirmed_builds'],2)
        self.assertTrue((rd/'checks/a-2-pre-review/result.json').is_file())
        self.assertTrue((rd/'checks/a-2-post-review/result.json').is_file())

    def test_linked_context(self):
        source=self.running(budget=3); state=self.tick(source); task=state['tasks'][0]
        tree=Path(task['worktree']); (tree/'answer.txt').write_bytes(b'header\n41\n')
        self.git(tree,'add','answer.txt'); self.git(tree,'commit','-qm','progress before context loss')
        commit=self.git(tree,'rev-parse','HEAD')
        self.backend.threads[task['thread_id']].update(active=False,failure_class='context_exhausted')
        state=self.finish_summary(source,self.tick(source))
        self.assertEqual(state['status'],'blocked')
        self.assertEqual(len(self.receipts(source)),1)
        target=self.successor(source); state=self.tick(target); task=state['tasks'][0]
        self.assertEqual(task['status'],'building',task.get('reason'))
        self.assertEqual((Path(task['worktree'])/'answer.txt').read_bytes(),b'header\n41\n')
        self.assertEqual(task['repair_seed']['binding']['candidate'],commit)
        self.assertEqual(history.replay(self.repo,target)['confirmed_builds'],2)

    def test_stop_and_tamper(self):
        replay.Replay.replay_unconfirmed_stop(self)

    def test_findings_and_required_reproduction(self):
        rd=self.running(); task,commit=self.finish_build(rd)
        cases=[dict(criterion=k,check='manual-'+k,path='answer.txt',location='value',
                    input='',expected='42',actual='41',outcome='failed') for k in ('K1','K2')]
        atomic_json(Path(task['review_worktree'])/'.pipeline-artifacts/findings.json',dict(version=1,cases=cases))
        state=self.reject(rd,task,commit); task=state['tasks'][0]
        self.assertEqual(task['status'],'building',task.get('reason'))
        self.assertEqual(len(task['repair_outstanding']),2)
        tree=Path(task['worktree']); (tree/'answer.txt').write_bytes(b'header\n42\n')
        self.git(tree,'add','answer.txt'); self.git(tree,'commit','-qm','fix without reproduction')
        fixed=self.git(tree,'rev-parse','HEAD'); self.report(task,'done',fixed)
        self.backend.finish(task['thread_id']); state=self.tick(rd)
        self.assertEqual(self.git(self.repo,'rev-parse',state['integration_branch']),self.base)
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn' and c[1]=='review']),1)
        self.assertIn('reproduction',load_json(rd/'attempts/a/2/failure.json')['reason'])
        observations=[r['observation'] for r in history.replay(self.repo,rd)['records'] if r.get('observation')]
        self.assertEqual({c['criterion'] for o in observations for c in o['cases']},{'K1','K2'})

    def test_context_loss_with_unconfirmed_review_process(self):
        rd=self.running(); task,commit=self.finish_build(rd)
        atomic_json(rd/'checks/unknown.process.json',dict(state='unknown',controller_owned=False,
                    worktree=task['review_worktree']))
        self.backend.threads[task['thread_id']].update(active=False,failure_class='context_exhausted')
        state=self.tick(rd)
        self.assertEqual(state['status'],'quarantined')
        self.assertFalse(self.receipts(rd))
        self.assertTrue(Path(task['worktree']).exists())
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn']),2)

    def test_rejected_open_scope_is_repaired_not_locked(self):
        self.blocked(self.rd)
        manifest=load_json(self.rd/'tasks.json'); manifest['tasks'][0]['expected_files']=['*']
        fresh=Path(pipeline.request(self.repo,'Write answer',self.backend,launch=False)['path'])
        (fresh/'spec.md').write_text('K1 preserve header and K2 return 42')
        atomic_json(fresh/'tasks.json',manifest); pipeline.go(self.repo,fresh.name,self.backend)
        self.blocked(fresh); rd=self.successor(fresh)
        task,commit=self.finish_build(rd)
        state=self.reject(rd,task,commit); task=state['tasks'][0]
        self.assertEqual((state['status'],task['status'],task['attempt']),('running','building',2),task.get('reason'))
        self.assertEqual(task['repair_seed']['binding']['candidate'],commit)
        self.assertEqual((Path(task['worktree'])/'answer.txt').read_text(),'header\n41\n')
        task,commit=self.finish_build(rd,42); self.report(task,'accepted',commit); self.backend.finish(task['thread_id'])
        self.assertEqual(self.finish_summary(rd,self.tick(rd))['status'],'completed')

    def test_advisory_findings_allow_acceptance(self):
        rd=self.running(); task,commit=self.finish_build(rd)
        task=self.reject(rd,task,commit)['tasks'][0]
        rejected=task['repair_seed']['binding']['candidate']
        task,commit=self.finish_build(rd,42)
        path=Path(task['review_worktree'])/'.pipeline-artifacts/findings.json'
        given=[load_json(p) for p in path.parent.glob('inputs-*-review-*/instructions.json')]
        self.assertEqual(len(given),1)
        repair=Path(given[0]['repair_diff_path']).read_text()
        self.assertIn('+42',repair); self.assertNotEqual(repair,Path(given[0]['diff_path']).read_text())
        self.assertNotEqual(rejected,commit)
        self.report(task,'accepted',commit); batch=load_json(path)
        batch['cases'].append(dict(criterion='K2',check='forged-record',path='answer.txt',location='value',
            input='hand-edited evidence',expected='rejected',actual='accepted; product verified correct',outcome='advisory'))
        atomic_json(path,batch); self.backend.finish(task['thread_id'])
        state=self.finish_summary(rd,self.tick(rd))
        self.assertEqual(state['status'],'completed',state.get('reason'))
        saved=load_json(rd/'attempts/a/2/findings.json')
        self.assertEqual(saved['cases'][-1]['outcome'],'advisory')

    def corrected(self, source, start):
        """A correction that strengthens the contract the rejected candidate was built for."""
        proposal=load_json(source/'tasks.json'); proposal.pop('repair_strategy',None)
        proposal['tasks'][0]['acceptance']+='\n\nCorrection for '+start
        proposal['repair_strategy']={'a':dict(approach='Correct the contract then rebuild from '+start,
                                              regressions=['K1','K2'],extra_builds=1,start=start)}
        path=self.repo/(start+'.json'); atomic_json(path,proposal)
        return self.successor(source,proposal=path)

    def incompatible(self):
        source=self.running(budget=3); task=self.tick(source)['tasks'][0]
        tree=Path(task['worktree']); (tree/'answer.txt').write_bytes(b'header\n41\n')
        self.git(tree,'add','answer.txt'); self.git(tree,'commit','-qm','candidate')
        self.backend.threads[task['thread_id']].update(active=False,failure_class='context_exhausted')
        self.finish_summary(source,self.tick(source))
        return self.corrected(source,'candidate')

    def spawns(self):
        return [c for c in self.backend.calls if c[0]=='spawn' and c[1]=='build']

    def test_changed_contract_blocks_without_quarantine(self):
        rd=self.incompatible(); before=len(self.spawns())
        state=self.finish_summary(rd,self.tick(rd)); task=state['tasks'][0]
        self.assertEqual((state['status'],task['attempt'],task['quarantined']),('blocked',0,False))
        self.assertIn('explicit checkpoint strategy',task['reason'])
        self.assertEqual(len(self.spawns()),before)
        state=self.tick(self.corrected(rd,'checkpoint')); task=state['tasks'][0]
        self.assertEqual(task['status'],'building',task.get('reason'))
        self.assertEqual((Path(task['worktree'])/'answer.txt').read_bytes(),b'seed\n')

    def test_stop_reconciles_only_a_never_launched_seed(self):
        rd=self.incompatible(); clean=load_json(rd/'state.json')
        def quarantine(**extra):
            state=load_json(rd/'state.json'); state.update(clean,status='quarantined',tasks=[dict(
                clean['tasks'][0],status='blocked',attempt=1,quarantined=True,
                reason='candidate quarantine: Current contract or checkpoint differs',**extra)])
            atomic_json(rd/'state.json',state)
        for extra in (dict(worktree='/unknown'),dict(spawn_intent=dict(role='build',at=1))):
            quarantine(**extra)
            self.assertEqual(pipeline.stop(self.repo,rd.name,self.backend)['status'],'quarantined')
        quarantine()
        self.assertEqual(pipeline.stop(self.repo,rd.name,self.backend)['status'],'stopped')
        self.assertFalse(history.replay(self.repo,rd)['issues'])
        state=self.tick(self.corrected(rd,'checkpoint'))
        self.assertEqual(state['tasks'][0]['status'],'building',state['tasks'][0].get('reason'))
