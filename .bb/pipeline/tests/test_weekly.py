import sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pipeline
from backend import FakeBackend
from common import load_json,atomic_json

class Weekly(unittest.TestCase):
    def test_proposals_bounded_and_never_applied(self):
        with tempfile.TemporaryDirectory() as d:
            repo=Path(d);(repo/'.bb/pipeline').mkdir(parents=True)
            settings=load_json(pipeline.HERE/'settings.json')
            for k in ('state_root','control_project_id','control_environment_id'):settings.pop(k,None)
            atomic_json(repo/'.bb/pipeline/settings.json',settings);atomic_json(repo/'.pipeline/metrics.json',{})
            backend=FakeBackend();r=pipeline.weekly(repo,backend)
            atomic_json(r['report'],{'proposals':[{'title':'A','change':'lower cap','reason':'KPI'}]*4})
            backend.finish(r['thread_id']);pipeline.reap_weekly(repo,backend)
            state=next((repo/'.pipeline/weekly').glob('*.json'))
            self.assertEqual(load_json(state)['status'],'failed')
            self.assertFalse(Path(r['report']).with_suffix('.md').exists())
            self.assertEqual(load_json(repo/'.bb/pipeline/settings.json'),settings)
