import json,sys,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from common import atomic_json,event,load_json
from telemetry import collect_usage

class Telemetry(unittest.TestCase):
    @patch('telemetry.subprocess.run')
    def test_records_provider_counts_not_context(self, run):
        run.return_value=SimpleNamespace(returncode=0,stdout=json.dumps([{'threadId':'t','tokens':{'input':10,'output':2,'total':12},'context':{'latest':999}}]))
        with tempfile.TemporaryDirectory() as d:
            rd=Path(d);atomic_json(rd/'state.json',{'tasks':[],'summary':None})
            event(rd,event='spawn_result',role='build',thread_id='t',model='m',task='one',attempt=1)
            collect_usage(rd);value=load_json(rd/'usage.json')['t']
            self.assertEqual(value['counts']['total'],12);self.assertNotIn('context',value)
            collect_usage(rd);self.assertEqual(run.call_count,1)
    @patch('telemetry.subprocess.run')
    def test_missing_is_unavailable(self,run):
        run.return_value=SimpleNamespace(returncode=1,stdout='')
        with tempfile.TemporaryDirectory() as d:
            rd=Path(d);atomic_json(rd/'state.json',{'tasks':[],'summary':None});event(rd,event='spawn_result',thread_id='t')
            collect_usage(rd);self.assertFalse(load_json(rd/'usage.json')['t']['available'])
