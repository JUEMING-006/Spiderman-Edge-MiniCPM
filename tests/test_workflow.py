import tempfile
import unittest
from pathlib import Path

from spiderman.decision.rules import CheckConfig
from spiderman.protocol import message


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        from spiderman.app.workflow import Workflow, SqliteWorkflowStore
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'work.sqlite'
        self.store=SqliteWorkflowStore(self.path);self.addCleanup(self.store.close)
        self.now=1100
        self.flow=Workflow(self.store,clock=lambda:self.now)
        self.config=CheckConfig('scene-a','check-1','r1','camera-a','absent',max_age_ms=5000)
        self.flow.create('case-1',self.config)

    def observation(self,key,finding,at):
        return message('observation',task_id=key,source='camera-a',observed_at_ms=at,
                       intent='report_marker',finding=finding,detail='人工观察样例')

    def observe(self,key='task-1',finding='present',at=1000,evidence='e-1',**kwargs):
        return self.flow.observe('case-1',self.observation(key,finding,at),evidence_id=evidence,
                                 scope=('scene-a','check-1','r1'),**kwargs)

    def test_full_human_workflow_requires_fresh_verification(self):
        self.assertEqual(self.observe()['state'],'awaiting_confirmation')
        self.flow.confirm('case-1',actor='operator-1')
        self.now=1200
        self.assertEqual(self.flow.handled('case-1',actor='operator-1')['state'],'awaiting_verification')
        self.now=1300
        self.assertEqual(self.observe('task-2','absent',1250,'e-2')['state'],'resolved')

    def test_old_or_uncertain_verification_does_not_resolve(self):
        self.observe();self.flow.confirm('case-1',actor='human');self.now=1200
        self.flow.handled('case-1',actor='human')
        with self.assertRaises(ValueError):self.observe('task-2','absent',1100,'e-2')
        self.now=1300
        self.assertEqual(self.observe('task-3','uncertain',1250,'e-3')['state'],'awaiting_verification')

    def test_duplicate_evidence_is_idempotent_but_conflicting_content_is_rejected(self):
        first=self.observe();again=self.observe()
        self.assertEqual(first,again)
        with self.assertRaises(ValueError):self.observe(finding='absent')

    def test_refresh_after_alert_cannot_skip_handling_even_after_uncertain_result(self):
        self.observe()
        self.now=6000
        self.assertEqual(self.observe('t2','uncertain',6000,'e2')['state'],'needs_review')
        self.now=6100
        self.assertEqual(self.observe('t3','absent',6100,'e3')['state'],'awaiting_confirmation')
        self.flow.confirm('case-1',actor='operator')
        self.flow.handled('case-1',actor='operator')
        with self.assertRaises(ValueError):
            self.observe('t4','absent',6100,'e4')
        self.now=6200
        self.assertEqual(self.observe('t5','absent',6200,'e5')['state'],'resolved')

    def test_wrong_scope_or_reused_task_cannot_supply_verification(self):
        with self.assertRaises(ValueError):
            self.flow.observe('case-1',self.observation('x','present',1000),evidence_id='x',scope=('scene-b','check-1','r1'))
        self.observe();self.flow.confirm('case-1',actor='human');self.now=1200
        self.flow.handled('case-1',actor='human');self.now=1300
        with self.assertRaises(ValueError):self.observe('task-1','absent',1250,'e-2')

    def test_restore_keeps_config_and_waiting_state_without_actions(self):
        from spiderman.app.workflow import Workflow,SqliteWorkflowStore
        self.observe();self.flow.confirm('case-1',actor='human')
        with SqliteWorkflowStore(self.path) as other:
            restored=Workflow(other,clock=lambda:self.now).get('case-1')
            self.assertEqual(restored['state'],'handling')
            self.assertEqual(restored['config']['revision'],'r1')

    def test_cancel_is_terminal_and_confirmation_expires_with_evidence(self):
        self.observe();self.now=6000
        with self.assertRaises(ValueError):self.flow.confirm('case-1',actor='human')
        self.flow.cancel('case-1',actor='human')
        with self.assertRaises(ValueError):self.flow.confirm('case-1',actor='human')
        with self.assertRaises(ValueError):self.observe('new','absent',6000,'e-2')

    def test_stale_editor_cannot_overwrite_cancel(self):
        stale=self.flow.get('case-1')
        self.flow.cancel('case-1',actor='human')
        stale['state']='resolved'
        with self.assertRaises(ValueError):self.store.save(stale)
        self.assertEqual(self.flow.get('case-1')['state'],'cancelled')

    def test_uncertain_and_failed_observations_request_review(self):
        self.assertEqual(self.observe(finding='error')['state'],'needs_review')
        self.now=1200
        self.assertEqual(self.observe('task-2','uncertain',1150,'e-2')['state'],'needs_review')

    def test_out_of_order_observation_cannot_clear_newer_problem(self):
        self.observe()
        with self.assertRaises(ValueError):self.observe('older','absent',900,'old')
        self.assertEqual(self.flow.get('case-1')['state'],'awaiting_confirmation')

    def test_clock_rollback_blocks_confirmation_and_completion(self):
        self.observe();self.now=900
        with self.assertRaises(ValueError):self.flow.confirm('case-1',actor='human')
        self.now=1100;self.flow.confirm('case-1',actor='human');self.now=1050
        with self.assertRaises(ValueError):self.flow.handled('case-1',actor='human')

    def test_cli_replays_workflow_and_reads_saved_result(self):
        import subprocess,sys,json
        result=subprocess.run([sys.executable,'-m','spiderman','workflow-replay',
            'examples/workflow/manual-verification.json','--database',str(self.path)],
            capture_output=True,text=True,encoding='utf-8')
        self.assertEqual(result.returncode,0,result.stderr)
        result=subprocess.run([sys.executable,'-m','spiderman','workflow-show','example-workflow',
            '--database',str(self.path)],capture_output=True,text=True,encoding='utf-8')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['state'],'resolved')

    def test_cancellation_during_judgment_wins_over_old_result(self):
        from spiderman.decision.rules import Judgment
        from spiderman.app.workflow import Workflow
        owner=self
        class Backend:
            def judge(self, request):
                owner.flow.cancel('case-1',actor='human')
                return Judgment('match','test result','fixture-only')
        competing=Workflow(self.store,clock=lambda:self.now,backend=Backend())
        with self.assertRaises(ValueError):
            competing.observe('case-1',self.observation('x','absent',1000),
                evidence_id='x',scope=('scene-a','check-1','r1'))
        self.assertEqual(self.flow.get('case-1')['state'],'cancelled')

    def test_second_scene_can_use_different_expected_state(self):
        self.observe()
        config=CheckConfig('scene-b','check-b','r2','camera-a','present')
        self.flow.create('case-b',config)
        result=self.flow.observe('case-b',self.observation('b','present',1000),
            evidence_id='b',scope=('scene-b','check-b','r2'))
        self.assertEqual(result['state'],'resolved')
        self.assertEqual(self.flow.get('case-1')['state'],'awaiting_confirmation')

    def test_invalid_scope_fails_as_input_error(self):
        with self.assertRaises(ValueError):
            self.flow.observe('case-1',self.observation('x','absent',1000),evidence_id='x',scope=None)
