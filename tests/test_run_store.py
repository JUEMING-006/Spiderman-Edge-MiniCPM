import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path

from spiderman.app.controller import Controller
from spiderman.mocks.device import MockDevice
from spiderman.mocks.fixtures import FixtureAgent, DemoPolicy
from spiderman.protocol import message


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'runs.sqlite'

    def store(self):
        from spiderman.app.run_store import SqliteRunStore
        store = SqliteRunStore(self.path)
        self.addCleanup(store.close)
        return store

    def task(self, key='one'):
        return message('task',task_id=key,instruction='离线检查',image_ref='fixture-only')

    def device(self, deferred=False):
        return MockDevice('desk',['indicator.on'],deferred=deferred)

    def test_completed_decision_and_evidence_survive_restart_without_resending(self):
        store=self.store()
        first=Controller([self.device()],store=store)
        run=first.start(self.task(),FixtureAgent(),DemoPolicy())
        self.assertEqual(run.state,'succeeded')
        replacement=self.device()
        restored=Controller([replacement],store=self.store())
        self.assertEqual(restored.runs['one'].decision,run.decision)
        self.assertEqual(restored.runs['one'].history,run.history)
        self.assertFalse(replacement.indicator)
        with self.assertRaises(ValueError):
            restored.start(self.task(),FixtureAgent(),DemoPolicy())

    def test_interrupted_command_becomes_unknown_and_late_receipt_can_reconcile(self):
        device=self.device(deferred=True)
        run=Controller([device],store=self.store()).start(self.task(),FixtureAgent(),DemoPolicy())
        restored=Controller([device],store=self.store())
        self.assertEqual(restored.runs['one'].state,'unknown')
        self.assertFalse(device.indicator)
        self.assertTrue(restored.receive(device.finish(run.command['command_id'])))
        again=Controller([],store=self.store())
        self.assertEqual(again.runs['one'].state,'succeeded')

    def test_command_is_saved_before_device_io(self):
        owner=self
        class Device:
            def describe(self):return message('device',device_id='desk',capabilities=['indicator.on'])
            def submit(self, command):
                saved=owner.store().load()[0]
                owner.assertEqual(saved.command,command)
                owner.assertEqual(saved.state,'sent')
                raise OSError('reply lost')
        run=Controller([Device()],store=self.store()).start(self.task(),FixtureAgent(),DemoPolicy())
        self.assertEqual(run.state,'unknown')

    def test_storage_failure_prevents_device_io(self):
        from spiderman.app.run_store import SqliteRunStore
        class FailingStore(SqliteRunStore):
            def save(self, run):
                if run.command:raise sqlite3.OperationalError('disk full')
                return super().save(run)
        store=FailingStore(self.path);self.addCleanup(store.close)
        device=self.device()
        with self.assertRaises(sqlite3.Error):
            Controller([device],store=store).start(self.task(),FixtureAgent(),DemoPolicy())
        self.assertFalse(device.indicator)

    def test_analysis_crash_is_recorded_as_failed_on_restore(self):
        class Agent:
            def observe(self, task):raise RuntimeError('process interrupted')
        with self.assertRaises(RuntimeError):
            Controller([],store=self.store()).start(self.task(),Agent(),DemoPolicy())
        recovered=Controller([],store=self.store()).runs['one']
        self.assertEqual(recovered.state,'failed')
        self.assertIsNone(recovered.command)

    def test_unknown_storage_version_fails_without_overwriting(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute('PRAGMA user_version=99')
        from spiderman.app.run_store import SqliteRunStore
        with self.assertRaises(ValueError):SqliteRunStore(self.path)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0],99)

    def test_readonly_inspection_does_not_modify_pending_state(self):
        from spiderman.app.run_store import SqliteRunStore
        Controller([self.device(True)],store=self.store()).start(self.task(),FixtureAgent(),DemoPolicy())
        with SqliteRunStore(self.path,readonly=True) as reader:
            self.assertEqual(reader.load()[0].state,'accepted')
        with SqliteRunStore(self.path,readonly=True) as reader:
            self.assertEqual(reader.load()[0].state,'accepted')

    def test_cli_persists_and_inspects_without_hardware(self):
        import subprocess,sys,json
        result=subprocess.run([sys.executable,'-m','spiderman','decide',
            'examples/decision/authorized.json','--simulate','--database',str(self.path)],
            capture_output=True,text=True,encoding='utf-8')
        self.assertEqual(result.returncode,0,result.stderr)
        result=subprocess.run([sys.executable,'-m','spiderman','runs','--database',str(self.path)],
            capture_output=True,text=True,encoding='utf-8')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['runs'][0]['state'],'succeeded')
