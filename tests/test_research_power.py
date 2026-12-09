"""Scheduled work holds a scoped idle-sleep assertion, including the warmup handoff."""
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from shaq_daily_oracle import research_schedule as schedule


class ResearchPowerTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.waits = []
        self.now = datetime(2026, 12, 8, 8, 34, 58, tzinfo=schedule.ET)
        self.monotonic = 0.0
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.paths = SimpleNamespace(research_root=root, package_root=root)
        (root / 'config').mkdir()
        (root / 'config' / 'research-preparation.json').write_text('{"lead_minutes": 20}')
        self.schedule_path = root / 'schedule.json'
        self.settings = dict(enabled=True, start_et='08:35:00', selections=[], model_profile_id='fixture')
        self.schedule_path.write_text(json.dumps(self.settings))

    def run_worker(self, lab, after_sleep=None):
        testcase = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return testcase.now.astimezone(tz) if tz is not None else testcase.now

        def sleep(seconds):
            self.events.append('wait')
            self.waits.append(seconds)
            self.now += timedelta(seconds=seconds)
            self.monotonic += seconds
            if after_sleep:
                after_sleep()

        @contextmanager
        def hold():
            self.events.append('acquire')
            try:
                yield True
            finally:
                self.events.append('release')

        with patch('shaq_daily_oracle.lab_service.LabService', return_value=lab), \
                patch.object(schedule, 'datetime', Clock), \
                patch.object(schedule.time, 'monotonic', side_effect=lambda: self.monotonic), \
                patch.object(schedule.time, 'sleep', side_effect=sleep), \
                patch.object(schedule, 'hold_idle_sleep', side_effect=hold):
            return schedule.run_research_worker(self.paths)

    def lab(self):
        def prepare(**kwargs):
            self.events.append('prepare')
            return {'status': 'completed'}

        def start(**kwargs):
            self.events.append('start')
            return {'job_id': 'fixture', 'status': 'running'}

        def refresh():
            self.events.append('refresh')
            return {'status': 'not_due'}

        return SimpleNamespace(
            prepare_if_due=prepare, start_batch=start, refresh_labels_if_due=refresh,
            job_statuses=lambda **kw: [{'job_id': 'fixture', 'status': 'complete'}],
        )

    def disable(self):
        self.schedule_path.write_text(json.dumps({**self.settings, 'enabled': False}))

    def test_warmup_and_scheduled_start_share_one_assertion(self):
        self.assertEqual(self.run_worker(self.lab()), 0)
        self.assertEqual(self.events, ['acquire', 'prepare', 'wait', 'start', 'release', 'refresh'])

    def test_preparation_failure_keeps_assertion_until_scheduled_prediction_completes(self):
        lab = self.lab()
        start = lab.start_batch
        ledger = self.paths.research_root / 'automatic_runs' / '2026-12-08.json'

        def fail_preparation(**kwargs):
            self.events.append('prepare')
            raise RuntimeError('history provider unavailable')

        def start_at_deadline(**kwargs):
            self.assertEqual(self.now, datetime(2026, 12, 8, 8, 35, tzinfo=schedule.ET))
            self.assertEqual(json.loads(ledger.read_text())['status'], 'running')
            return start(**kwargs)

        lab.prepare_if_due = fail_preparation
        lab.start_batch = start_at_deadline
        self.assertEqual(self.run_worker(lab), 0)
        self.assertEqual(self.events, ['acquire', 'prepare', 'wait', 'start', 'release', 'refresh'])
        self.assertEqual(self.waits, [2])
        self.assertEqual(json.loads(ledger.read_text())['status'], 'complete')
        failure = json.loads((self.paths.research_root / 'preparation_failure.json').read_text())
        self.assertEqual(failure['message'], 'history provider unavailable')

    def test_disable_during_handoff_releases_assertion_and_skips_prediction(self):
        self.assertEqual(self.run_worker(self.lab(), after_sleep=self.disable), 0)
        self.assertEqual(self.events, ['acquire', 'prepare', 'wait', 'release'])
        self.assertFalse((self.paths.research_root / 'automatic_runs').exists())

    def test_changed_start_releases_after_one_poll_instead_of_waiting_for_old_deadline(self):
        self.now -= timedelta(minutes=5)

        def change_start():
            self.schedule_path.write_text(json.dumps({**self.settings, 'start_et': '08:45:00'}))

        self.assertEqual(self.run_worker(self.lab(), after_sleep=change_start), 0)
        self.assertEqual(self.events, ['acquire', 'prepare', 'wait', 'release'])
        self.assertEqual(self.waits, [5])

    def test_changed_selection_is_used_for_the_same_scheduled_start(self):
        lab = self.lab()
        start = lab.start_batch
        selection = [{'author': 'team', 'version_id': 'new'}]
        lab.start_batch = Mock(side_effect=start)

        def change_selection():
            self.schedule_path.write_text(json.dumps({
                **self.settings, 'selections': selection,
                'model_profile_id': 'updated-profile', 'model': 'updated-model',
            }))

        self.assertEqual(self.run_worker(lab, after_sleep=change_selection), 0)
        lab.start_batch.assert_called_once_with(
            selections=selection, model_profile_id='updated-profile', model='updated-model',
        )
        self.assertEqual(self.events, ['acquire', 'prepare', 'wait', 'start', 'release', 'refresh'])

    def test_backwards_wall_clock_cannot_extend_the_preparation_handoff(self):
        self.now -= timedelta(seconds=10)

        def move_clock_back():
            self.now -= timedelta(seconds=10)

        self.assertEqual(self.run_worker(self.lab(), after_sleep=move_clock_back), 0)
        self.assertEqual(self.events, ['acquire', 'prepare', 'wait', 'wait', 'wait', 'release'])
        self.assertEqual(self.waits, [5, 5, 2])

    def test_disable_while_preparation_fails_releases_assertion_without_starting_prediction(self):
        lab = self.lab()

        def fail_after_disable(**kwargs):
            self.events.append('prepare')
            self.disable()
            self.now += timedelta(seconds=2)
            raise RuntimeError('test failure')

        lab.prepare_if_due = fail_after_disable
        self.assertEqual(self.run_worker(lab), 0)
        self.assertEqual(self.events, ['acquire', 'prepare', 'release'])
        self.assertFalse((self.paths.research_root / 'automatic_runs').exists())

    def test_failure_releases_assertion_before_result_refresh(self):
        self.now += timedelta(seconds=2)
        lab = self.lab()

        def fail_start(**kwargs):
            self.events.append('start')
            raise RuntimeError('test failure')

        lab.start_batch = fail_start
        self.assertEqual(self.run_worker(lab), 1)
        self.assertEqual(self.events, ['acquire', 'start', 'release', 'refresh'])

    def test_disabling_running_job_releases_assertion_without_stopping_job(self):
        self.now += timedelta(seconds=2)
        lab = self.lab()
        statuses = iter(('running', 'complete'))

        def poll(**kwargs):
            state = next(statuses)
            self.events.append(state)
            return [{'job_id': 'fixture', 'status': state}]

        lab.job_statuses = poll
        self.assertEqual(self.run_worker(lab, after_sleep=self.disable), 0)
        self.assertEqual(self.events, [
            'acquire', 'start', 'running', 'wait', 'release', 'complete', 'refresh',
        ])

    def test_before_warmup_window_no_assertion(self):
        self.now -= timedelta(hours=1)
        self.assertEqual(self.run_worker(self.lab()), 0)
        self.assertEqual(self.events, ['prepare'])


class NativePowerTests(unittest.TestCase):
    def test_macos_idle_assertion_uses_worker_pid_and_reaps_child_on_exception(self):
        from shaq_daily_oracle import research_power as power

        child = Mock()
        child.poll.return_value = None
        with patch.object(power.sys, 'platform', 'darwin'), \
                patch.object(power.subprocess, 'Popen', return_value=child) as launch:
            with self.assertRaisesRegex(RuntimeError, 'prediction failure'):
                with power.hold_idle_sleep() as active:
                    self.assertTrue(active)
                    raise RuntimeError('prediction failure')
        args = launch.call_args.args[0]
        self.assertEqual(args, ['/usr/bin/caffeinate', '-i', '-w', str(power.os.getpid())])
        child.terminate.assert_called_once()
        child.wait.assert_called_once()

    def test_windows_restores_thread_state_without_display_requirement(self):
        from shaq_daily_oracle import research_power as power

        invocations = []
        previous_flags = 0x80000000

        def execution_state(flags):
            invocations.append((threading.get_ident(), flags))
            return previous_flags

        kernel = Mock()
        kernel.SetThreadExecutionState = execution_state
        with patch.object(power.sys, 'platform', 'win32'), \
                patch.object(power.ctypes, 'WinDLL', return_value=kernel, create=True):
            with self.assertRaisesRegex(RuntimeError, 'prediction failure'):
                with power.hold_idle_sleep() as active:
                    self.assertTrue(active)
                    raise RuntimeError('prediction failure')
        self.assertEqual(invocations, [
            (threading.get_ident(), 0x80000001), (threading.get_ident(), previous_flags),
        ])

    def test_unavailable_native_assertion_does_not_prevent_the_job(self):
        from shaq_daily_oracle import research_power as power

        with patch.object(power.sys, 'platform', 'darwin'), \
                patch.object(power.subprocess, 'Popen', side_effect=FileNotFoundError):
            with power.hold_idle_sleep() as active:
                self.assertFalse(active)
