"""Independent public-path acceptance replays. Only disposable Git and FakeBackend."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import controller
import history
import pipeline
import repair_policy
import resume
from backend import FakeBackend
from common import atomic_json, load_json, event, ValidationError


class Flow:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name).resolve()
        self.backend = FakeBackend()
        self.git(self.repo, 'init', '-q')
        self.git(self.repo, 'config', 'user.name', 'Test')
        self.git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'answer.txt').write_bytes(b'seed\n')
        self.git(self.repo, 'add', 'answer.txt')
        self.git(self.repo, 'commit', '-qm', 'seed')
        self.base = self.git(self.repo, 'rev-parse', 'HEAD')
        settings = load_json(pipeline.HERE / 'settings.json')
        for key in ('state_root', 'control_project_id', 'control_environment_id', 'model_tiers'):
            settings.pop(key, None)
        atomic_json(self.repo / '.bb/pipeline/settings.json', settings)
        self.rd = Path(pipeline.request(self.repo, 'Write answer', self.backend, launch=False)['path'])
        (self.rd / 'spec.md').write_text('K1 preserve header and K2 return 42')
        check = ['python3', '-c', "from pathlib import Path; assert Path('answer.txt').read_bytes().startswith(b'header\\n')"]
        self.manifest = dict(tasks=[dict(id='a', goal='Write answer',
            acceptance='K1 preserve header and K2 return 42', dependencies=[], expected_files=['answer.txt'],
            lint=['python3', '-c', 'pass'], tests=['python3', '-c', 'pass'], check=check)], integration_checks=[check])
        atomic_json(self.rd / 'tasks.json', self.manifest)
        pipeline.go(self.repo, self.rd.name, self.backend)

    def git(self, tree, *args):
        return pipeline.git(tree, *args)

    def tick(self, rd):
        return controller.tick(rd, self.backend)

    def blocked(self, rd):
        state = load_json(rd / 'state.json')
        state['status'] = 'blocked'
        state['tasks'][0]['status'] = 'blocked'
        atomic_json(rd / 'state.json', state)

    def successor(self, source, enabled=True, proposal=None, parent='thr_new'):
        result = resume.prepare(self.repo, source.name, self.backend,
                                tasks=proposal, incremental_repair=enabled)
        rd = Path(result['path'])
        with patch.dict(os.environ, BB_THREAD_ID=parent):
            pipeline.go(self.repo, rd.name, self.backend)
        return rd

    def running(self, budget=None):
        self.blocked(self.rd)
        if budget is not None:
            path = self.repo / '.bb/pipeline/settings.json'
            settings = load_json(path); settings['limits']['max_spawns'] = budget
            atomic_json(path, settings)
        return self.successor(self.rd)

    def finish_build(self, rd, value=41):
        state = self.tick(rd); task = state['tasks'][0]
        self.assertEqual(task['status'], 'building', task.get('reason'))
        tree = Path(task['worktree'])
        inputs = next(tree.glob('.pipeline-artifacts/inputs-*/instructions.json'))
        instruction = load_json(inputs)
        if instruction.get('reproduction_path'):
            record = instruction['reproduction_schema']
            for case in record['cases']:
                case['actual'] = (tree / 'answer.txt').read_text()
            atomic_json(instruction['reproduction_path'], record)
        (tree / 'answer.txt').write_text('header\n%d\n' % value)
        self.git(tree, 'add', 'answer.txt'); self.git(tree, 'commit', '-qm', 'answer')
        commit = self.git(tree, 'rev-parse', 'HEAD')
        self.report(task, 'done', commit)
        self.backend.finish(task['thread_id'])
        state = self.tick(rd)
        self.assertEqual(state['tasks'][0]['status'], 'reviewing', state['tasks'][0].get('reason'))
        self.assertEqual(self.git(self.repo, 'rev-parse', state['integration_branch']), self.base)
        return state['tasks'][0], commit

    def report(self, task, status, commit, problem=''):
        if status == 'accepted' and task.get('review_worktree'):
            tree = Path(task['review_worktree'])
            instruction = load_json(next(tree.glob('.pipeline-artifacts/inputs-*/instructions.json')))
            if instruction.get('matrix_path') and not Path(instruction['findings_path']).exists():
                # Independent check of exact bytes, then explicitly resolve prior cases.
                self.assertEqual((tree / 'answer.txt').read_bytes(), b'header\n42\n')
                matrix = load_json(instruction['matrix_path'])
                atomic_json(instruction['findings_path'], dict(version=1, cases=[dict(
                    row['history'][-1]['case'], outcome='passed', actual='header\n42\n')
                    for row in matrix['cases']]))
        atomic_json(task['report_path'], dict(status=status, commit=commit, files=['answer.txt'],
                    check_result='header passed', problem=problem))

    def reject(self, rd, task, commit):
        self.report(task, 'rejected', commit, 'K2 expected 42 got 41')
        self.backend.finish(task['thread_id'])
        return self.tick(rd)

    def finish_summary(self, rd, state):
        if state['status'] == 'summarizing':
            summary = state['summary']
            Path(summary['summary_path']).write_text('Synthetic replay complete.\n')
            self.report(summary, 'done', summary['commit'])
            self.backend.finish(summary['thread_id'])
            state = self.tick(rd)
        return state

    def receipts(self, rd):
        return list((rd / 'attempts').glob('*/*/candidate-receipt.json'))


class Replay(Flow, unittest.TestCase):
    def test_cross_run_repair(self):
        source = self.running(budget=3)
        task, rejected = self.finish_build(source)
        state = self.finish_summary(source, self.reject(source, task, rejected))
        self.assertEqual(state['status'], 'blocked')
        receipts = self.receipts(source)
        self.assertEqual(len(receipts), 1, 'rejection must preserve C before cleanup')
        receipt = load_json(receipts[0])
        self.assertEqual(self.git(self.repo, 'rev-parse', receipt['ref']), rejected)
        self.assertEqual(self.git(self.repo, 'rev-parse', state['integration_branch']), self.base)
        settings_path = self.repo / '.bb/pipeline/settings.json'
        settings = load_json(settings_path); settings['limits']['max_spawns'] = 30
        atomic_json(settings_path, settings)
        target = self.successor(source, parent='thr_next')
        state = self.tick(target); task = state['tasks'][0]
        self.assertEqual(task['status'], 'building', task.get('reason'))
        tree = Path(task['worktree'])
        self.assertEqual((tree / 'answer.txt').read_bytes(), b'header\n41\n')
        self.assertEqual(self.git(tree, 'rev-parse', 'HEAD'), self.base)
        self.assertEqual(self.git(tree, 'write-tree'), self.git(self.repo, 'rev-parse', rejected + '^{tree}'))
        # Independent reproduction, before writing the fix.
        self.assertNotEqual((tree / 'answer.txt').read_bytes(), b'header\n42\n')
        task, repaired = self.finish_build(target, 42)
        self.assertNotIn(rejected, self.git(self.repo, 'rev-list', repaired).splitlines())
        diff = (target / 'diffs' / ('a-%s.diff' % task['attempt'])).read_text()
        self.assertIn('+header', diff); self.assertIn('+42', diff)
        original = task['thread_id']
        Path(task['report_path']).write_text('{malformed')
        self.backend.finish(original)
        state = self.tick(target); replacement = state['tasks'][0]
        self.assertEqual(replacement['status'], 'reviewing', replacement.get('reason'))
        self.assertNotEqual(replacement['thread_id'], original)
        self.assertEqual(replacement['commit'], repaired)
        self.assertEqual((Path(replacement['review_worktree'])/'answer.txt').read_bytes(), b'header\n42\n')
        self.report(replacement, 'accepted', repaired)
        self.backend.finish(replacement['thread_id'])
        state = self.finish_summary(target, self.tick(target))
        self.assertEqual(state['status'], 'completed', state.get('reason'))
        self.assertTrue(state['final_checks']['passed'])
        self.assertEqual(self.git(self.repo, 'rev-parse', state['integration_branch']), repaired)
        d = history.diagnostics(history.replay(self.repo, target))['overall']
        self.assertEqual((d['confirmed_builds'], d['reviews'], d['replacements']), (2, 3, 1))
        self.assertEqual([c[1] for c in self.backend.calls if c[0]=='spawn'],
                         ['build','review','build','review','review','summary'])
        self.tick(target)
        self.assertEqual(len([c for c in self.backend.calls if c[:2]==('tell','thr_next')]), 1)
        self.assertFalse(any(c[:2] in [('inspect','thr_next'),('stop','thr_next')] for c in self.backend.calls))
        resume.verify(self.repo, target)
        print(json.dumps(dict(case='cross_run_repair',base=self.base,candidate=rejected,repair=repaired,
            private_ref=receipt['ref'],counts=d,final_checks=state['final_checks'],
            handoff=state.get('handoff'),approved_branch=state['integration_branch'])),flush=True)

    def test_legacy_limit_and_revision(self):
        rd = self.rd
        for index, count in enumerate((3,3,3,2,2)):
            state = load_json(rd/'state.json'); task = state['tasks'][0]
            for ordinal in range(1, count+1):
                row = dict(event='spawn_result',task=task['id'],role='build',attempt=ordinal,
                           thread_id='legacy-%s-%s' % (index,ordinal),outcome='started')
                event(rd, **row); event(rd, **row)
            path = rd/'events.jsonl'; path.write_text(''.join(reversed(path.read_text().splitlines(True))))
            state.update(status='blocked',spawns=count); task.update(status='blocked',attempt=count)
            atomic_json(rd/'state.json',state)
            if index < 4:
                proposal = None
                if index == 3:
                    manifest = load_json(rd/'tasks.json'); manifest['tasks'][0]['id']='renamed'
                    proposal=self.repo/'rename.json'; atomic_json(proposal,manifest)
                rd = self.successor(rd, enabled=None, proposal=proposal)
        self.assertEqual(history.replay(self.repo,rd)['confirmed_builds'],13)
        with self.assertRaises(ValidationError):
            resume.prepare(self.repo,rd.name,self.backend,incremental_repair=True)
        manifest=load_json(rd/'tasks.json')
        manifest['repair_strategy']={'renamed':dict(approach='Preserve parser and isolate numeric conversion',
                    regressions=['K2'],extra_builds=1,start='checkpoint')}
        proposal=self.repo/'strategy.json'; atomic_json(proposal,manifest)
        target=self.successor(rd,proposal=proposal)
        state=self.tick(target)
        self.assertEqual(state['tasks'][0]['status'],'building',state['tasks'][0].get('reason'))
        self.assertEqual(history.replay(self.repo,target)['confirmed_builds'],14)
        self.backend.threads[state['tasks'][0]['thread_id']].update(active=False,failure_class='context_exhausted')
        state=self.tick(target)
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn' and c[1]=='build']),1)
        self.assertEqual(history.replay(self.repo,target)['confirmed_builds'],14)
        limits=state['settings']['limits']
        case=dict(criterion='K2',check='answer',path='answer.txt',location='value',input='',expected='42',actual='41',outcome='failed')
        failed=dict(independent=True,cases=[case])
        renamed=dict(independent=True,cases=[dict(case,label='new label')])
        self.assertEqual(repair_policy.decide(dict(confirmed_builds=2,observations=[failed,renamed]),limits)['action'],'change_strategy')
        passed=dict(independent=True,cases=[dict(case,outcome='passed',actual='42')])
        self.assertEqual(repair_policy.decide(dict(confirmed_builds=2,observations=[failed,passed]),limits)['action'],'repair')

    def test_quarantine_and_default(self):
        source=self.running(budget=3)
        task,commit=self.finish_build(source)
        state=self.finish_summary(source,self.reject(source,task,commit))
        receipts=self.receipts(source)
        self.assertEqual(len(receipts),1,'ref tamper replay needs a preserved candidate')
        receipt=load_json(receipts[0])
        self.git(self.repo,'update-ref',receipt['ref'],self.base)
        target=self.successor(source)
        before=len([c for c in self.backend.calls if c[0]=='spawn'])
        state=self.tick(target)
        self.assertEqual(state['status'],'quarantined',state.get('reason'))
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn']),before)
        self.assertEqual(self.git(self.repo,'rev-parse',receipt['ref']),self.base)

    def replay_unconfirmed_stop(self):
        rd=self.running(); task,commit=self.finish_build(rd)
        self.backend.uncertain_stops.add(task['thread_id'])
        state=self.reject(rd,task,commit)
        self.assertEqual(state['status'],'quarantined')
        self.assertFalse(self.receipts(rd))
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn']),2)
        self.assertTrue(Path(task['worktree']).exists())

    def test_default_and_prepared_tamper(self):
        self.blocked(self.rd)
        result=resume.prepare(self.repo,self.rd.name,self.backend,incremental_repair=True)
        rd=Path(result['path']); state=load_json(rd/'state.json')
        state['settings']['recovery_plan']['grants'].append({'extra_builds':3})
        atomic_json(rd/'state.json',state)
        with self.assertRaises(ValidationError): pipeline.go(self.repo,rd.name,self.backend)
        self.assertFalse([c for c in self.backend.calls if c[0]=='spawn'])
        target=self.successor(self.rd,enabled=None)
        self.assertNotIn('recovery_plan',load_json(target/'state.json')['settings'])
        task,commit=self.finish_build(target,42)
        self.report(task,'accepted',commit); self.backend.finish(task['thread_id'])
        state=self.finish_summary(target,self.tick(target))
        self.assertEqual(state['status'],'completed',state.get('reason'))
        resume.verify(self.repo,target)

    def test_disabled_successor_retains_candidate_and_history(self):
        source=self.running(budget=3)
        task,commit=self.finish_build(source)
        self.finish_summary(source,self.reject(source,task,commit))
        receipt=load_json(self.receipts(source)[0])
        target=self.successor(source,enabled=False)
        state=self.tick(target); task=state['tasks'][0]
        self.assertEqual(task['status'],'building',task.get('reason'))
        self.assertEqual((Path(task['worktree'])/'answer.txt').read_bytes(),b'seed\n')
        self.assertEqual(self.git(self.repo,'rev-parse',receipt['ref']),commit)
        self.assertEqual(history.replay(self.repo,target)['confirmed_builds'],2)
        self.assertFalse(state['settings']['recovery_plan']['enabled'])

    def test_dirty_review_pin_quarantines_replacement(self):
        rd=self.running(); task,commit=self.finish_build(rd,42)
        (Path(task['review_worktree'])/'answer.txt').write_text('tamper\n')
        Path(task['report_path']).unlink(missing_ok=True)
        self.backend.finish(task['thread_id'])
        state=self.tick(rd)
        self.assertEqual(state['status'],'quarantined',state.get('reason'))
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn']),2)
        self.assertEqual(self.git(self.repo,'rev-parse',state['integration_branch']),self.base)

    def test_missing_candidate_requires_checkpoint_strategy(self):
        self.blocked(self.rd)
        state=load_json(self.rd/'state.json'); state['spawns']=1; state['tasks'][0]['attempt']=1
        atomic_json(self.rd/'state.json',state)
        event(self.rd,event='spawn_result',task='a',role='build',attempt=1,thread_id='historical',outcome='started')
        target=self.successor(self.rd); state=self.tick(target)
        self.assertEqual(state['tasks'][0]['status'],'blocked')
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn' and c[1]=='build']),0)
        self.assertIn('checkpoint',state['tasks'][0]['reason'])

    def test_scheduler_owns_project_lock_once(self):
        import subprocess
        rd=self.running()
        original=subprocess.run
        def simulated_tick(argv, *args, **kwargs):
            if len(argv)>4 and argv[-2:] == ['tick',rd.name]:
                from common import lock
                with self.assertRaises(ValidationError):
                    with lock(self.repo/'.pipeline/project.lock'):
                        pass
                try:
                    state=self.tick(rd)
                    return subprocess.CompletedProcess(argv,0,json.dumps(state),'')
                except ValidationError as exc:
                    return subprocess.CompletedProcess(argv,1,'',str(exc))
            return original(argv,*args,**kwargs)
        with patch.object(pipeline.subprocess,'run',side_effect=simulated_tick):
            result=pipeline.tick_all(self.repo)
        self.assertEqual(result,[])
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn' and c[1]=='build']),1)

    def replay_reviewer_slot_ceiling(self):
        rd=self.running(); task,commit=self.finish_build(rd,42)
        for slot in (1,2,3):
            self.assertEqual(task['status'],'reviewing',task.get('reason'))
            Path(task['report_path']).write_text('{bad')
            self.backend.finish(task['thread_id'])
            state=self.tick(rd); task=state['tasks'][0]
        self.assertEqual(task['status'],'blocked')
        self.assertEqual([c[1] for c in self.backend.calls if c[0]=='spawn' and c[1]!='summary'],
                         ['build','review','review','review'])
        self.assertEqual(history.replay(self.repo,rd)['confirmed_builds'],1)
        self.assertEqual(self.git(self.repo,'rev-parse',state['integration_branch']),self.base)

class ResolutionRegressions(Flow,unittest.TestCase):
 def test_empty_sidecar_bypasses_repeat_gate(self):
  rd=self.running()
  for value in (41,40):
   task,commit=self.finish_build(rd,value)
   atomic_json(Path(task['review_worktree'])/'.pipeline-artifacts/findings.json',dict(version=1,cases=[]))
   state=self.reject(rd,task,commit)
  p=history.replay(self.repo,rd)
  d=history.diagnostics(p)['overall']
  print('EMPTY_SIDECAR',json.dumps(dict(status=state['tasks'][0]['status'],builds=d['confirmed_builds'],observations=resume.recovery_observations(p))),flush=True)
  self.assertEqual(d['confirmed_builds'],2)
  self.assertNotEqual(state['tasks'][0]['status'],'building')

 def test_acceptance_with_failed_sidecar(self):
  rd=self.running(); task,commit=self.finish_build(rd,41)
  case=dict(criterion='K2',check='answer',path='answer.txt',location='value',input='',expected='42',actual='41',outcome='failed')
  atomic_json(Path(task['review_worktree'])/'.pipeline-artifacts/findings.json',dict(version=1,cases=[case]))
  self.report(task,'accepted',commit);self.backend.finish(task['thread_id'])
  state=self.tick(rd)
  print('CONTRADICTORY_ACCEPTANCE',json.dumps(dict(status=state['tasks'][0]['status'],checkpoint=self.git(self.repo,'rev-parse',state['integration_branch']),candidate=commit,bytes=self.git(self.repo,'show',commit+':answer.txt'))),flush=True)
  self.assertNotEqual(state['tasks'][0]['status'],'accepted')
  self.assertEqual(self.git(self.repo,'rev-parse',state['integration_branch']),self.base)

 def test_legacy_rejections_not_projected(self):
  task,commit=self.finish_build(self.rd,41)
  state=self.reject(self.rd,task,commit)
  # The legacy controller legitimately starts its next attempt; inspect the retained rejection.
  p=history.replay(self.repo,self.rd)
  obs=resume.recovery_observations(p)
  failure=load_json(self.rd/'attempts/a/1/failure.json')
  print('LEGACY_FINDINGS',json.dumps(dict(observations=obs,problem=failure['report']['problem'],issues=p['issues'])),flush=True)
  self.assertEqual(failure['report']['problem'],'K2 expected 42 got 41')
  self.assertTrue(obs); self.assertTrue(repair_policy.matrix(obs['a'])['outstanding'])
  self.assertEqual(state['tasks'][0]['attempt'], 2)
  self.assertEqual((Path(state['tasks'][0]['worktree'])/'answer.txt').read_bytes(), b'seed\n')
  self.assertNotIn('recovery_plan', state['settings'])
  self.blocked(self.rd)
  manifest=load_json(self.rd/'tasks.json')
  manifest['repair_strategy']={'a':dict(approach='Preserve parser and isolate numeric conversion',
      regressions=['unrelated'],extra_builds=1,start='checkpoint')}
  proposal=self.repo/'proposal.json'; atomic_json(proposal,manifest)
  with self.assertRaises(ValidationError):
   resume.prepare(self.repo,self.rd.name,self.backend,tasks=proposal,incremental_repair=True)
  (self.rd/'attempts/a/1/failure.json').unlink()
  self.assertTrue(history.replay(self.repo,self.rd)['issues'])

 def test_old_strategy_can_be_reapproved_after_intervening_strategy(self):
  self.blocked(self.rd); source=self.rd; ids=[]
  for approach in ('Preserve parser and isolate numeric conversion','Split parser and separately validate conversion','Preserve parser and isolate numeric conversion'):
   manifest=load_json(source/'tasks.json')
   manifest['repair_strategy']={'a':dict(approach=approach,regressions=['K2'],extra_builds=1,start='checkpoint')}
   proposal=self.repo/'proposal.json';atomic_json(proposal,manifest)

   if len(ids)==2:
    with self.assertRaises(ValidationError): self.successor(source,proposal=proposal)
    return
   source=self.successor(source,proposal=proposal)
   state=load_json(source/'state.json'); plan=state['settings']['recovery_plan']
   ids.append(plan['strategies']['a']['id']);self.blocked(source)


class ResolutionHandoffs(Flow,unittest.TestCase):
 def test_missing_repair_contract_and_reviewer_matrix(self):
  rd=self.running(); task,commit=self.finish_build(rd,41)
  state=self.reject(rd,task,commit);task=state['tasks'][0]
  build_input=next(Path(task['worktree']).glob('.pipeline-artifacts/inputs-*/instructions.json'))
  instruction=load_json(build_input)
  skill=(build_input.parent/'SKILL.md').read_text()
  self.assertTrue(task['repair_outstanding'])
  self.assertIn('reproduction_path',instruction)
  self.assertIn('reproduction.json',skill)
  task,commit=self.finish_build(rd,42)
  review_input=next(Path(task['review_worktree']).glob('.pipeline-artifacts/inputs-*/instructions.json'))
  review_instruction=load_json(review_input)
  self.assertIn('matrix_path',review_instruction)
  self.assertTrue((review_input.parent/'findings.json').exists())
  print('MISSING_HANDOFFS',json.dumps(dict(build_instruction_keys=sorted(instruction),review_instruction_keys=sorted(review_instruction),required_outstanding=task['repair_outstanding'],review_files=sorted(p.name for p in review_input.parent.iterdir()))),flush=True)

 def test_rejection_text_misclassified_as_permission(self):
  rd=self.running();task,commit=self.finish_build(rd,41)
  self.report(task,'rejected',commit,'K2 parser mishandles the permission denied message')
  self.backend.finish(task['thread_id']);state=self.tick(rd);task=state['tasks'][0]
  print('REJECTION_ROUTING',json.dumps(dict(status=task['status'],failure_class=task['failure_class'],receipts=len(self.receipts(rd)),reason=task['reason'])),flush=True)
  self.assertTrue(self.receipts(rd));self.assertEqual(task['status'],'building')


class ResolutionAcceptance(Flow, unittest.TestCase):
 def test_omitted_then_resolved(self):
  self.acceptance_outcome('omitted')

 def test_unknown_then_resolved(self):
  self.acceptance_outcome('unknown')

 def acceptance_outcome(self, outcome):
  rd=self.running(); task,commit=self.finish_build(rd)
  self.reject(rd,task,commit)
  task,commit=self.finish_build(rd,42)
  if outcome:
   instruction=load_json(next(Path(task['review_worktree']).glob('.pipeline-artifacts/inputs-*/instructions.json')))
   matrix=load_json(instruction['matrix_path']); self.assertTrue(matrix['outstanding'])
   cases=[] if outcome=='omitted' else [dict(row['history'][-1]['case'],outcome='unknown') for row in matrix['cases']]
   atomic_json(instruction['findings_path'],dict(version=1,cases=cases))
   self.report(task,'accepted',commit); self.backend.finish(task['thread_id'])
   state=self.tick(rd); task=state['tasks'][0]
   self.assertEqual(task['status'],'reviewing',task.get('reason'))
   self.assertEqual(self.git(self.repo,'rev-parse',state['integration_branch']),self.base)
  self.report(task,'accepted',commit); self.backend.finish(task['thread_id'])
  state=self.tick(rd)
  self.assertEqual(state['tasks'][0]['status'],'accepted')
  self.assertEqual(self.git(self.repo,'rev-parse',state['integration_branch']),commit)


if __name__ == '__main__':
    unittest.main()
