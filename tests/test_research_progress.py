from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from shaq_daily_oracle.research_progress import ResearchProgressLog, safe_observe


class ResearchProgressLogTests(unittest.TestCase):
    def test_append_reuses_counts_but_observes_another_writer_and_replacement(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            log = ResearchProgressLog(Path(tmp)/'events.jsonl')
            with patch.object(log, 'read', wraps=log.read) as read:
                events = [log.append(stage='call_requested', call_id='call', variant_key='main')
                          for _ in range(4)]
                self.assertEqual(read.call_count, 1)
            self.assertEqual([e['sequence'] for e in events], [1,2,3,4])
            self.assertEqual([e['attempt'] for e in events], [1,2,3,4])
            other = ResearchProgressLog(log.path)
            self.assertEqual(other.append(stage='call_requested', call_id='call', variant_key='main')['attempt'], 5)
            self.assertEqual(log.append(stage='call_requested', call_id='call', variant_key='main')['attempt'], 6)
            log.path.write_text(json.dumps(events[0])+'\n')
            reset = log.append(stage='call_requested', call_id='call', variant_key='main')
            self.assertEqual((reset['sequence'], reset['attempt']), (2,2))

    def test_append_after_partial_tail_preserves_bytes_and_new_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = ResearchProgressLog(Path(tmp)/'events.jsonl')
            first = log.append(stage='preparation')
            with log.path.open('ab') as out:
                out.write(b'{"broken":')
            before = log.path.read_bytes()
            second = log.append(stage='screening')
            self.assertTrue(log.path.read_bytes().startswith(before))
            self.assertEqual(log.read(), [first,second])

    def test_home_keeps_all_job_metadata_but_loads_old_progress_on_demand(self):
        from datetime import datetime
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        from shaq_daily_oracle.lab_service import LabService
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root/'jobs').mkdir()
            for name, day in [('old','2026-12-07'),('today','2026-12-08')]:
                (root/'jobs'/f'job-{name}.json').write_text(json.dumps(dict(
                    job_id=f'job-{name}',batch_id=f'LAB-{day}-{name}',status='complete',
                    started_at_et=f'{day}T08:35:00-05:00')))
            lab = LabService.__new__(LabService)
            lab.paths=SimpleNamespace(research_root=root);lab.jobs={};lab.jobs_lock=threading.Lock()
            seen=[]
            def read(log):
                seen.append(log.path.name)
                return [dict(sequence=1,stage='preparation')]
            with patch('shaq_daily_oracle.lab_service.datetime', wraps=datetime) as clock, \
                    patch.object(ResearchProgressLog,'read_display',read):
                clock.now.return_value=datetime(2026,12,8,10,tzinfo=ZoneInfo('America/New_York'))
                rows=lab.job_statuses(include_historical_progress=False)
                self.assertEqual({r['job_id'] for r in rows},{'job-old','job-today'})
                self.assertEqual(seen,['job-today-research.jsonl'])
                self.assertNotIn('research_progress',next(r for r in rows if r['job_id']=='job-old'))
                old=lab.job_statuses(batch_id='LAB-2026-12-07-old')
                self.assertEqual(old[0]['research_progress'][0]['sequence'],1)
                self.assertEqual(seen[-1],'job-old-research.jsonl')

    def test_parallel_variants_keep_both_task_plans(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            log = ResearchProgressLog(Path(tmp) / 'events.jsonl')
            entered, release, second_started = threading.Event(), threading.Event(), threading.Event()
            read = log.read
            def slow_read():
                if not entered.is_set():
                    entered.set()
                    release.wait(2)
                return read()
            def second():
                second_started.set()
                log.append(stage='tasks_planned', variant_key='shadow', tasks=[{'task_id':'decision'}])
            with patch.object(log, 'read', side_effect=slow_read):
                first = threading.Thread(target=lambda: log.append(stage='tasks_planned', variant_key='main', tasks=[{'task_id':'decision'}]))
                other = threading.Thread(target=second)
                first.start(); self.assertTrue(entered.wait(1)); other.start()
                self.assertTrue(second_started.wait(1))
                other.join(.05)
                release.set(); first.join(2); other.join(2)
            self.assertEqual({row['variant_key'] for row in log.read()}, {'main','shadow'})
            self.assertEqual([row['sequence'] for row in log.read()], [1,2])

    def test_display_cache_reuses_unchanged_log_and_refreshes_on_append(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            log = ResearchProgressLog(Path(tmp) / 'events.jsonl')
            log.append(stage='preparation', batch_id='B')
            with patch.object(ResearchProgressLog, 'read', wraps=log.read) as read:
                first = log.read_display()
                first.clear()
                self.assertEqual(len(ResearchProgressLog(log.path).read_display()), 1)
                self.assertEqual(read.call_count, 1)
            log.append(stage='screening', batch_id='B')
            self.assertEqual(len(log.read_display()), 2)
            log.path.unlink()
            self.assertEqual(log.read_display(), [])

    def test_replay_only_reads_matching_job_progress(self):
        from unittest.mock import patch
        from shaq_daily_oracle.lab_service import LabService
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root/'jobs').mkdir()
            for job, batch in [('job-one', 'B1'), ('job-two', 'B2')]:
                (root/'jobs'/f'{job}.json').write_text(json.dumps(
                    dict(job_id=job, batch_id=batch, status='complete')))
            service = LabService.__new__(LabService)
            service.paths = SimpleNamespace(research_root=root)
            service.jobs = {}; service.jobs_lock = threading.Lock()
            service.dashboard = SimpleNamespace(batch_detail=lambda batch_id: {})
            seen = []
            def read(log):
                seen.append(log.path.name)
                return []
            with patch.object(ResearchProgressLog, 'read_display', read):
                service.batch_detail('B1', include_accounts=False)
            self.assertEqual(seen, ['job-one-research.jsonl'])

    def test_display_events_do_not_repeat_full_evidence_packets(self):
        from shaq_daily_oracle.research_progress import display_events
        event = {'stage': 'report_validated', 'report': {
            'thesis': 'Observed pressure', 'evidence_ids': ['ev-1'],
            'evidence': [{'observed': {'daily_bars': list(range(400))}}],
            'original': {'thesis': 'Observed pressure'}}}
        view = display_events([event])
        self.assertNotIn('evidence', view[0]['report'])
        self.assertEqual(view[0]['report']['evidence_ids'], ['ev-1'])
        self.assertEqual(view[0]['report']['original'], event['report']['original'])
        self.assertIn('evidence', event['report'])
        self.assertEqual(display_events([{'stage': 'model_started'}]),
                         [{'stage': 'model_started'}])

    def test_completed_and_failed_resume_jobs_and_events_survive_service_reload(self):
        from shaq_daily_oracle.lab_service import LabService
        def service(root):
            value=LabService.__new__(LabService)
            value.paths=SimpleNamespace(research_root=root)
            value.jobs={};value.jobs_lock=threading.Lock()
            value.dashboard=SimpleNamespace(batch_detail=lambda batch_id:{'batch_id':batch_id},
                overview=lambda:{'virtual_accounts':{'results':[]}})
            return value
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);first=service(root);saved={}
            for suffix,status in [('aaaaaaaaaaaa','complete'),('bbbbbbbbbbbb','failed')]:
                batch_id='LAB-2026-09-11-'+suffix;job_id='resume-'+batch_id
                first.jobs[job_id]={'job_id':job_id,'batch_id':batch_id}
                first._set_job(job_id,status=status,started_at_et='2026-09-15T08:00:00-04:00',
                    completed_at_et='2026-09-15T08:01:00-04:00')
                event=ResearchProgressLog(root/'jobs'/f'{job_id}-research.jsonl').append(
                    stage='decision_complete' if status=='complete' else 'failure',
                    batch_id=batch_id,variant_key='team/main',status=status)
                saved[job_id]=(batch_id,status,event,(root/'jobs'/f'{job_id}.json').read_bytes())
            # Preserve the original job namespace and ignore mismatched resume file identities.
            (root/'jobs/job-historical.json').write_text(json.dumps({'job_id':'job-historical','status':'complete'}))
            (root/'jobs/resume-LAB-forged.json').write_text(json.dumps({'job_id':'../../other','batch_id':'LAB-forged','status':'complete'}))
            (root/'jobs/resume-LAB-mismatch.json').write_text(json.dumps({'job_id':'resume-LAB-mismatch','batch_id':'LAB-other','status':'failed'}))
            restarted=service(root);rows={row['job_id']:row for row in restarted.job_statuses()}
            self.assertEqual(set(rows),set(saved)|{'job-historical'})
            for job_id,(batch_id,status,event,original) in saved.items():
                self.assertEqual(rows[job_id]['status'],status)
                self.assertEqual(rows[job_id]['research_progress'],[event])
                self.assertEqual(restarted.batch_detail(batch_id)['research_progress'],[event])
                self.assertEqual((root/'jobs'/f'{job_id}.json').read_bytes(),original)

    def test_append_is_incremental_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.jsonl"
            first = ResearchProgressLog(path, clock=lambda: "2026-09-11T08:00:00-04:00")
            start = first.append(stage="call_requested", batch_id="B", variant_key="team/main",
                         symbols=["AAPL", "MSFT"], domain="market", call_id="call-1",
                         attempt=1)
            second = ResearchProgressLog(path, clock=lambda: "2026-09-11T08:00:03-04:00")
            second.append(stage="model_returned", batch_id="B", variant_key="team/main",
                          symbols=["AAPL", "MSFT"], domain="market", call_id="call-1",
                          attempt=start["attempt"], status="complete", elapsed_seconds=3.0)

            rows = second.read()
            self.assertEqual([row["sequence"] for row in rows], [1, 2])
            self.assertEqual(rows[0]["symbols"], ["AAPL", "MSFT"])
            self.assertEqual(rows[0]["occurred_at_et"], "2026-09-11T08:00:00-04:00")
            self.assertEqual(rows[1]["elapsed_seconds"], 3.0)
            self.assertEqual(rows[0]["attempt"], rows[1]["attempt"])

    def test_locked_sidecar_returns_immediately(self):
        from filelock import FileLock
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.jsonl"
            lock = FileLock(str(path) + ".lock"); lock.acquire()
            started = time.monotonic()
            self.assertIsNone(ResearchProgressLog(path).append(stage="preparation"))
            self.assertLess(time.monotonic() - started, 0.1)
            lock.release()

    def test_bad_observer_and_unreadable_tail_are_nonblocking(self):
        safe_observe(lambda **event: (_ for _ in ()).throw(OSError("disk")), stage="preparation")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "progress.jsonl"
            log = ResearchProgressLog(path)
            log.append(stage="preparation", batch_id="B")
            with path.open("a", encoding="utf-8") as handle:
                handle.write("not-json\n")
            self.assertEqual(len(ResearchProgressLog(path).read()), 1)

    def test_event_rejects_raw_model_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = ResearchProgressLog(Path(tmp) / "progress.jsonl")
            with self.assertRaises(ValueError):
                log.append(stage="validation_failure", batch_id="B", raw_output={"thesis": "unsafe"})

    def test_truncated_multibyte_tail_keeps_valid_events_and_service_refreshes(self):
        from shaq_daily_oracle.lab_service import LabService
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); jobs = root / "jobs"; jobs.mkdir()
            job_id = "job-truncated"
            (jobs / f"{job_id}.json").write_text(json.dumps({
                "job_id": job_id, "status": "running",
                "started_at_et": "2026-09-11T08:00:00-04:00",
            }), encoding="utf-8")
            progress = jobs / f"{job_id}-research.jsonl"
            good = {"sequence": 1, "stage": "preparation", "message": "准备完成"}
            progress.write_bytes((json.dumps(good, ensure_ascii=False) + "\n").encode("utf-8")
                                 + '{"sequence":2,"message":"中文'.encode("utf-8")[:-1])
            service = LabService.__new__(LabService)
            service.paths = SimpleNamespace(research_root=root)
            service.jobs = {}; service.jobs_lock = threading.Lock()

            rows = service.job_statuses()
            self.assertEqual(rows[0]["research_progress"], [good])


if __name__ == "__main__":
    unittest.main()
