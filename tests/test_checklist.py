import json
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from copy import deepcopy


class ChecklistTests(unittest.TestCase):
    def setUp(self):
        from spiderman.app.checklist import evaluate
        self.evaluate=evaluate
        base=Path('examples/checklist')
        self.scene=json.loads((base/'workspace.json').read_text('utf-8'))
        self.deployment=json.loads((base/'desktop.json').read_text('utf-8'))
        self.batch=json.loads((base/'normal.json').read_text('utf-8'))

    def run_case(self,**kwargs):
        return self.evaluate(self.scene,self.deployment,self.batch,now_ms=1100,**kwargs)

    def test_all_required_items_normal_and_no_actions_sent(self):
        report=self.run_case()
        self.assertEqual(report['status'],'passed')
        self.assertEqual(report['counts']['normal'],3)
        self.assertNotIn('command',report)

    def test_missing_uncertain_error_stale_future_and_wrong_source_cannot_pass(self):
        original=deepcopy(self.batch)
        for change in ({'finding':'uncertain'},{'finding':'error'},{'observed_at_ms':0},
                       {'observed_at_ms':1200},{'source_id':'other'}):
            self.batch=deepcopy(original);self.batch['observations'][0].update(change)
            self.batch['observations'][0]['evidence_id']='separate-capture'
            if change.get('finding') in ('error','uncertain'):
                self.batch['observations'][0].pop('observed_state')
            self.assertEqual(self.run_case()['status'],'needs_review',change)
        self.batch=deepcopy(original);self.batch['observations'].pop()
        self.assertEqual(self.run_case()['status'],'needs_review')

    def test_abnormal_item_is_separate_from_exception_and_exception_expires(self):
        self.batch['observations'][0]['observed_state']='on'
        self.assertEqual(self.run_case()['status'],'needs_attention')
        self.batch['exceptions']=[{'check_id':'lighting','until_ms':1200,'reason':'approved continued use','actor':'operator'}]
        self.assertEqual(self.run_case()['counts']['exempt'],1)
        self.batch['exceptions'][0]['until_ms']=1100
        self.assertEqual(self.run_case()['status'],'needs_attention')

    def test_wrong_scene_or_deployment_revision_is_rejected(self):
        original=deepcopy(self.batch)
        for field in ('scene_id','scene_revision','deployment_id','deployment_revision'):
            self.batch=deepcopy(original);self.batch[field]='wrong'
            with self.assertRaises(ValueError):self.run_case()

    def test_duplicate_checks_and_observations_are_rejected(self):
        self.scene['checks'].append(deepcopy(self.scene['checks'][0]))
        with self.assertRaises(ValueError):self.run_case()
        self.scene['checks'].pop()
        self.batch['observations'].append(deepcopy(self.batch['observations'][0]))
        with self.assertRaises(ValueError):self.run_case()

    def test_board_replacement_preserves_judgments_and_checks_actual_capability(self):
        from spiderman.mocks.device import MockDevice
        original=self.run_case()
        self.deployment['device_roles']['indicator']='replacement-2'
        report=self.run_case(devices=[MockDevice('replacement-2',['indicator.on'])])
        self.assertEqual([r['status'] for r in report['items']],[r['status'] for r in original['items']])
        self.assertTrue(report['items'][0]['action_option']['available'])
        self.assertEqual(report['items'][0]['action_option']['device_id'],'replacement-2')
        self.assertEqual(report['items'][0]['action_option']['authorization'],'required')
        self.assertFalse(original['items'][0]['action_option']['available'])

    def test_schema_rejects_hardware_fields_unknown_versions_and_nonboolean_required(self):
        for field,value in (('version','99'),('port','test-port')):
            data=deepcopy(self.scene);data[field]=value
            with self.assertRaises(ValueError):self.evaluate(data,self.deployment,self.batch,now_ms=1100)
        self.scene['checks'][0]['required']='yes'
        with self.assertRaises(ValueError):self.run_case()

    def test_second_scene_uses_identical_engine(self):
        base=Path('examples/checklist')
        report=self.evaluate(json.loads((base/'inventory.json').read_text('utf-8')),
            self.deployment,json.loads((base/'inventory-observations.json').read_text('utf-8')),now_ms=1100)
        self.assertEqual(report['status'],'passed')

    def test_backend_failure_is_review(self):
        class Backend:
            def judge(self, request):raise OSError('model unavailable')
        self.assertEqual(self.run_case(backend=Backend())['status'],'needs_review')

    def test_optional_issue_is_visible_but_does_not_fail_required_checks(self):
        self.scene['checks'][0]['required']=False
        self.batch['observations'][0]['observed_state']='on'
        result=self.run_case()
        self.assertEqual(result['status'],'passed')
        self.assertEqual(result['optional_warnings'],['lighting'])

    def test_missing_source_and_missing_capability_remain_explicit(self):
        from spiderman.mocks.device import MockDevice
        self.deployment['sources']={}
        self.deployment['device_roles']['indicator']='replacement-2'
        result=self.run_case(devices=[MockDevice('replacement-2',['indicator.read'])])
        self.assertEqual(result['status'],'needs_review')
        self.assertEqual(result['items'][0]['action_option']['reason'],'unsupported_capability')

    def test_conflicting_capture_metadata_and_unknown_check_are_rejected(self):
        self.batch['observations'][0]['observed_at_ms']=900
        with self.assertRaises(ValueError):self.run_case()
        self.batch['observations'][0]['observed_at_ms']=1000
        self.batch['observations'][0]['check_id']='not-configured'
        with self.assertRaises(ValueError):self.run_case()

    def test_invalid_backend_output_is_review(self):
        class Backend:
            def judge(self,request):return {'outcome':'match'}
        self.assertEqual(self.run_case(backend=Backend())['status'],'needs_review')

    def test_switching_deployment_profiles_does_not_touch_decision_logic(self):
        from spiderman.mocks.device import MockDevice
        for profile in ('desktop','replacement'):
            self.deployment=json.loads(Path('examples/checklist/'+profile+'.json').read_text('utf-8'))
            self.batch['deployment_id']=profile
            class Device(MockDevice):
                def submit(self, command):raise AssertionError('checklist must not submit')
            id=self.deployment['device_roles']['indicator']
            devices=[Device(id,['indicator.on'])] if id else []
            self.assertEqual(self.run_case(devices=devices)['counts']['normal'],3)

    def test_cli_is_offline_and_machine_readable(self):
        result=subprocess.run([sys.executable,'-m','spiderman','checklist',
            '--scene','examples/checklist/workspace.json','--deployment','examples/checklist/desktop.json',
            '--input','examples/checklist/normal.json','--now-ms','1100'],capture_output=True,text=True,encoding='utf-8')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'],'passed')
