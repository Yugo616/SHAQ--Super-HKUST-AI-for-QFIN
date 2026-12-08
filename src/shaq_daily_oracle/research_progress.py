from __future__ import annotations

import json
import threading
from collections import Counter, OrderedDict
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout
from .hashing import file_revision


ET = ZoneInfo("America/New_York")
_FORBIDDEN = {"raw_output", "raw_result", "prompt", "schema"}


def display_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep reports and references, not a full evidence copy per UI event.

    The append-only log and frozen batch retain the complete packets. Sending
    them repeatedly for every historical domain bloats the native GUI bridge;
    the progress view uses conclusions and evidence IDs, while replay owns data.
    """
    return [dict(event, report={key: value for key, value in event['report'].items()
                              if key != 'evidence'})
            if isinstance(event.get('report'), dict) else dict(event)
            for event in events]


class ResearchProgressLog:
    """Append-only, display-only research events; never part of batch identity."""

    _display_cache = OrderedDict()
    _display_lock = threading.Lock()
    _display_capacity = 64

    def __init__(self, path: Path, clock: Callable[[], str] | None = None) -> None:
        self.path = path
        self.clock = clock or (lambda: datetime.now(ET).isoformat())
        self._thread_lock = threading.Lock()
        self._append_cache = None

    def append(self, *, stage: str, batch_id: str = "", **fields: Any) -> dict[str, Any] | None:
        if _FORBIDDEN & fields.keys():
            raise ValueError("raw model inputs or outputs cannot be progress events")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        lock = FileLock(str(self.path) + ".lock")
        # Both variants share this recorder. Contention between their short
        # append operations must serialize, not silently discard a task plan.
        # The external file lock remains nonblocking for unavailable storage.
        self._thread_lock.acquire()
        try:
            lock.acquire(timeout=0)
        except Timeout:
            self._thread_lock.release()
            return None
        try:
            try:
                revision = file_revision(self.path)
            except OSError:
                revision = None
            if self._append_cache is None or self._append_cache[0] != revision:
                previous = self.read()
                attempts = Counter((row.get('call_id'), row.get('variant_key'))
                                   for row in previous if row.get('stage') == 'call_requested')
                self._append_cache = (revision, len(previous), attempts)
            _, count, attempts = self._append_cache
            sequence = count + 1
            if fields.get("call_id") and "attempt" not in fields:
                fields["attempt"] = 1 + attempts[(fields['call_id'], fields.get('variant_key'))]
            event = {
                "schema_version": 1,
                "sequence": sequence,
                "occurred_at_et": self.clock(),
                "stage": str(stage),
                "batch_id": str(batch_id),
                **fields,
            }
            with self.path.open("a+b") as handle:
                # Preserve an interrupted tail, but do not concatenate the next
                # valid event onto it and lose that new event during recovery.
                if handle.tell():
                    handle.seek(-1, 2)
                    if handle.read(1) != b'\n':
                        handle.write(b'\n')
                handle.write((json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n").encode('utf-8'))
                handle.flush()
            if event.get('stage') == 'call_requested':
                attempts[(event.get('call_id'), event.get('variant_key'))] += 1
            self._append_cache = (file_revision(self.path), count + 1, attempts)
            return event
        finally:
            lock.release()
            self._thread_lock.release()

    def read(self) -> list[dict[str, Any]]:
        try:
            lines = self.path.read_bytes().splitlines()
        except OSError:
            return []
        rows = []
        for line in lines:
            try:
                row = json.loads(line.decode("utf-8"))
            except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(row, dict) and isinstance(row.get("sequence"), int):
                rows.append(row)
        return sorted(rows, key=lambda row: row["sequence"])

    def read_display(self) -> list[dict[str, Any]]:
        """Reuse the compact view, never the raw evidence-heavy event log."""
        key = str(self.path.resolve())
        with self._display_lock:
            try:
                stat = self.path.stat()
                stamp = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                         stat.st_ino, stat.st_dev)
            except OSError:
                self._display_cache.pop(key, None)
                return []
            cached = self._display_cache.get(key)
            if cached and cached[0] == stamp:
                self._display_cache.move_to_end(key)
                return deepcopy(cached[1])
            rows = display_events(self.read())
            # If a writer appends during this read, the next stat invalidates it.
            self._display_cache[key] = (stamp, rows)
            while len(self._display_cache) > self._display_capacity:
                self._display_cache.popitem(last=False)
            return deepcopy(rows)


def safe_observe(observer: Callable[..., None] | None, **event: Any) -> Any:
    if observer is None:
        return None
    try:
        return observer(**event)
    except Exception:
        return None


def summarize_job(job: dict[str, Any]) -> dict[str, Any]:
    """Read-only projection of declared tasks and saved events, never a forecast."""
    events = job.get('research_progress', [])
    variants = {}
    calls = {}
    for key, status in job.get('variant_progress', {}).items():
        rows = [row for row in events if row.get('variant_key') == key]
        plans = [row for row in rows if row.get('stage') == 'tasks_planned']
        tasks = {task['task_id'] for task in plans[-1].get('tasks', [])} if plans else None
        completed = set()
        for row in rows:
            stage = row.get('stage')
            task = (f"report:{row.get('symbol')}:{row.get('domain')}" if stage == 'report_validated'
                    else 'decision' if stage == 'decision_complete'
                    else stage if stage in {'adversary', 'synthesis'} and row.get('status') == 'complete'
                    else None)
            if tasks is not None and task in tasks:
                completed.add(task)
            if tasks is not None and stage == 'variant_reused' and row.get('status') == 'complete':
                completed.update(tasks)
            if row.get('call_id') and stage in {'call_requested', 'model_started', 'model_returned', 'cache_hit', 'failure', 'validation_failure'}:
                identity = (key, row['call_id'])
                attempt = int(row.get('attempt', 1))
                if attempt >= calls.get(identity, (0, ''))[0]:
                    calls[identity] = (attempt, stage)
        variants[key] = dict(status=status, total_tasks=len(tasks) if tasks is not None else None,
                             completed_tasks=len(completed))
    known = bool(variants) and all(row['total_tasks'] is not None for row in variants.values())
    state = job.get('status', 'queued')
    stage = 'preparation'
    for row in events:
        event_stage = row.get('stage')
        if event_stage in {'preparation', 'screening', 'adversary', 'synthesis', 'decision_complete'}:
            stage = 'decision' if event_stage in {'synthesis', 'decision_complete'} else event_stage
        elif event_stage in {'tasks_planned', 'report_validated', 'model_started'}:
            stage = 'domain_analysis' if row.get('domain') or event_stage != 'model_started' else stage
    if state not in {'queued', 'running'}:
        stage = 'complete' if state == 'complete' else 'incomplete'
    observed = max([str(row.get('occurred_at_et') or '') for row in events] +
                   [str(job.get('completed_at_et') or job.get('started_at_et') or '')])
    try:
        started = datetime.fromisoformat(job.get('started_at_et', ''))
        trade_date = started.astimezone(ET).date().isoformat() if started.tzinfo else None
    except (TypeError, ValueError):
        trade_date = None
    return dict(scope='research_run', job_id=job.get('job_id'), batch_id=job.get('batch_id'),
                trade_date=trade_date, status=state, stage=stage, variants=variants,
                completed_tasks=sum(row['completed_tasks'] for row in variants.values()),
                total_tasks=sum(row['total_tasks'] for row in variants.values()) if known else None,
                completed_calls=sum(stage == 'model_returned' for _, stage in calls.values()),
                reused_calls=sum(stage == 'cache_hit' for _, stage in calls.values()),
                observed_calls=len(calls), total_calls=None,
                started_at=job.get('started_at_et'), completed_at=job.get('completed_at_et'),
                last_event_at=observed or None)
