"""Synthetic local Git histories; no providers or workers."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import history
import pipeline
import resume
from backend import FakeBackend
from common import atomic_json, load_json, event, ValidationError


class Replay(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve()
        pipeline.git(self.repo, 'init', '-q')
        pipeline.git(self.repo, 'config', 'user.name', 'Test')
        pipeline.git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo/'answer.txt').write_text('seed\n')
        pipeline.git(self.repo, 'add', 'answer.txt')
        pipeline.git(self.repo, 'commit', '-qm', 'seed')
        settings = load_json(pipeline.HERE/'settings.json')
        for k in ('state_root', 'control_project_id', 'control_environment_id'):
            settings.pop(k, None)
        atomic_json(self.repo/'.bb/pipeline/settings.json', settings)
        self.backend = FakeBackend()
        self.rd = Path(pipeline.request(self.repo, 'history', self.backend, launch=False)['path'])
        (self.rd/'spec.md').write_text('Write answer')
        self.definition = dict(id='a', goal='Write answer', acceptance='K1 preserve header and K2 return 42',
            dependencies=[], expected_files=['answer.txt'], lint=['python3', '-c', 'pass'],
            tests=['python3', '-c', 'pass'], check=['python3', '-c', 'pass'])
        atomic_json(self.rd/'tasks.json', dict(tasks=[self.definition], integration_checks=[['python3', '-c', 'pass']]))
        pipeline.go(self.repo, self.rd.name, self.backend)

    def record(self, **kw):
        return dict(version=1, root_run=self.rd.name, origin='a', source_run=self.rd.name,
                    task='a', role='build', ordinal=1, phase='launch', thread_id='t1', **kw)

    def test_legacy_chain(self):
        rd = self.rd
        for i, count in enumerate([3, 3, 3, 2, 2]):
            state = load_json(rd/'state.json')
            tid = state['tasks'][0]['id']
            for n in range(1, count+1):
                event(rd, event='spawn_result', task=tid, role='build', attempt=n,
                      thread_id='%s-%s' % (i,n), outcome='started')
            state.update(status='blocked', spawns=count)
            state['tasks'][0].update(status='blocked', attempt=count)
            atomic_json(rd/'state.json', state)
            if i < 4:
                tasks = None
                if i == 3:
                    tasks = self.repo/'renamed.json'
                    atomic_json(tasks, dict(tasks=[dict(self.definition, id='renamed')], integration_checks=[['python3','-c','pass']]))
                rd = Path(resume.prepare(self.repo, rd.name, self.backend, tasks=tasks)['path'])
                pipeline.go(self.repo, rd.name, self.backend)
        p = history.replay(self.repo, rd)
        self.assertFalse(p['quarantined'], p['issues'])
        self.assertEqual(p['confirmed_builds'], 13)
        self.assertEqual(p['origins']['renamed'], ['a'])
        self.assertEqual(history.replay(self.repo, rd), p)
        self.assertEqual(history.diagnostics(p)['overall']['accepted'], 0)

    def test_duplicate_conflict(self):
        r = self.record()
        history.append(self.rd, r)
        history.append(self.rd, r)
        self.assertEqual(history.replay(self.repo, self.rd)['confirmed_builds'], 1)
        self.assertTrue(history.replay(self.repo,self.rd)['partial'])
        history.append(self.rd, dict(r, thread_id='other'))
        p = history.replay(self.repo, self.rd)
        self.assertTrue(p['quarantined'])
        path = self.rd/'recovery.jsonl'
        with path.open('ab') as f: f.write(b'{"version":')
        before = path.read_bytes()
        self.assertTrue(history.replay(self.repo, self.rd)['quarantined'])
        with self.assertRaises(ValidationError): history.append(self.rd, r)
        self.assertEqual(path.read_bytes(), before)

    def test_mapping_and_cycle(self):
        old = [self.definition]
        renamed = dict(self.definition, id='new')
        self.assertEqual(history._mapping(old, [renamed], {'a':['a']}), {'new':['a']})
        with self.assertRaises(ValidationError):
            history._mapping(old, [renamed, dict(renamed,id='other')], {'a':['a']})
        with self.assertRaises(ValidationError):
            history._mapping(old, [dict(renamed,goal='Different words')], {'a':['a']})
        with self.assertRaises(ValidationError):
            history._mapping(old+[dict(self.definition,id='b')], [renamed], {'a':['a'],'b':['b']})
        state = load_json(self.rd/'state.json')
        link = {'source_run_id':self.rd.name, 'source_path':str(self.rd), 'source_fingerprint':'invalid'}
        state['resume'] = link
        atomic_json(self.rd/'state.json',state)
        atomic_json(self.rd/'resume.json',link)
        self.assertTrue(history.replay(self.repo,self.rd)['quarantined'])

    def test_legacy_evidence_and_unresolved_intent(self):
        history.append(self.rd, dict(self.record(), phase='intent', thread_id=None))
        self.assertTrue(history.replay(self.repo,self.rd)['quarantined'])
        history.append(self.rd,self.record())
        self.assertFalse(history.replay(self.repo,self.rd)['quarantined'])
        atomic_json(self.rd/'attempts/a/1/failure.json', {'reason':'K2', 'thread_id':'t1'})
        p = history.replay(self.repo,self.rd)
        self.assertEqual(p['evidence'][0]['data']['reason'],'K2')
        atomic_json(self.rd/'checks/a-1-pre-review/result.json', {'exit':1})
        self.assertEqual(len(history.replay(self.repo,self.rd)['evidence']),2)
        path = self.rd/'events.jsonl'
        original = path.read_text()
        rows = [dict(event='spawn_result',task='a',role='review',attempt=1,thread_id='r1',outcome='started'),
                dict(event='review_result',task='a',role='review',attempt=1,thread_id='r1',outcome='rejected')]
        path.write_text(original+''.join(json.dumps(r)+'\n' for r in rows))
        first = history.replay(self.repo,self.rd)
        path.write_text(original+''.join(json.dumps(r)+'\n' for r in reversed(rows)))
        self.assertEqual(first,history.replay(self.repo,self.rd))

    def test_copied_acceptance(self):
        state = load_json(self.rd/'state.json')
        commit = state['base_commit']
        pipeline.git(self.repo, 'branch',state['integration_branch'],commit)
        state.update(status='completed',spawns=2)
        state['tasks'][0].update(status='accepted',attempt=1,commit=commit)
        atomic_json(self.rd/'state.json',state)
        atomic_json(self.rd/'validated/a-1-review.json',dict(status='accepted',commit=commit,
                    files=['answer.txt'], check_result='passed',problem=''))
        for role in ('build','review'):
            event(self.rd,event='spawn_result',task='a',role=role,attempt=1,thread_id=role,outcome='started')
        next_rd = Path(resume.prepare(self.repo,self.rd.name,self.backend)['path'])
        pipeline.go(self.repo,next_rd.name,self.backend)
        pipeline.git(self.repo, 'branch','pipeline/'+next_rd.name,commit)
        p = history.replay(self.repo,next_rd)
        self.assertFalse(p['quarantined'],p['issues'])
        d = history.diagnostics(p)['overall']
        self.assertEqual((d['confirmed_builds'],d['reviews'],d['accepted']),(1,1,1))

    def test_metrics_unknown(self):
        rows = [self.record(), dict(self.record(), ordinal=2, thread_id='t2')]
        for n in range(1, 4):
            rows.append(dict(self.record(), role='review', ordinal=n, thread_id='r'+str(n), replacement=n==3))
        rows += [dict(self.record(), phase='reuse'), dict(self.record(), phase='terminal', outcome='accepted')]
        for row in rows: history.append(self.rd, row)
        d = history.diagnostics(history.replay(self.repo, self.rd))['overall']
        self.assertEqual((d['confirmed_builds'], d['reviews'], d['replacements'], d['candidate_reuses']), (2,3,1,1))
        self.assertEqual(d['acceptance_rate'], {'value':1.0, 'denominator':1})
        p = {'records':[], 'issues':['missing role history'], 'origins':{'a':['a']}, 'quarantined':True}
        d = history.diagnostics(p)['overall']
        self.assertIsNone(d['acceptance_rate']['value'])
        self.assertEqual(d['spawns']['lower_bound'], 0)
        self.assertIsNone(d['spawns']['value'])
