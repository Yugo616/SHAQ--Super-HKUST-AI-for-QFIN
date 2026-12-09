from __future__ import annotations

import json
from copy import deepcopy
from functools import partial
import hashlib
import math
import os
import platform
import re
import csv
import shutil
import tempfile
import threading
import uuid
import difflib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo
from filelock import FileLock, Timeout as LockTimeout

from .app_paths import AppPaths
from .update_admission import guarded_method, start_guarded_thread
from .data_providers import DataProfile, DataProviderError, YFinanceProvider, load_versioned_universe
from .hashing import sha256_payload
from .model_backends import ModelProfile, probe_model_profile, uses_local_subscription, require_explicit_model
from .research_batch import (
    ResearchBatchRunner,
    VariantSelection,
    load_frozen_evidence,
)
from .research_collection import collect_research_evidence, today_collection_status, validate_today_evidence
from .research_dashboard import ResearchDashboardIndex
from .research_labels import refresh_research_labels
from .research_progress import ResearchProgressLog
from .research_settings import ResearchSettingsStore
from .settings import _atomic_json as _settings_atomic_json, read_refresh_receipt
from .skill_versions import (
    GitHubRepositoryConfig,
    GitHubSkillClient,
    LocalSkillRegistry,
    SkillVersionManifest,
    parse_agent_profile,
    render_agent_profile,
    validate_artifact_set,
)


_atomic_json = partial(_settings_atomic_json, retry_windows_readers=True)


class LabServiceError(ValueError):
    """The desktop research workbench cannot safely complete the requested action."""


ET = ZoneInfo("America/New_York")
RESULT_REFRESH_INTERVAL = timedelta(minutes=15)
# Transport recovery is not a trading/model parameter. Polling only starts this
# one deferred retry when due; it must not endlessly repeat a failed day.
RESULT_RETRY_DELAY = timedelta(minutes=1)
RESULT_AUTOMATIC_RETRIES = 1


class _RefreshMarket:
    """One refresh shares a provider outage boundary, not independent storms."""

    def __init__(self, profile):
        self.provider = YFinanceProvider(profile)
        self.failure = None

    def history(self, *args, **kwargs):
        if self.failure is not None:
            raise DataProviderError(str(self.failure), diagnostic={
                **self.failure.diagnostic, 'deferred_after_provider_failure': True})
        try:
            return self.provider.fresh_history(*args, **kwargs)
        except DataProviderError as exc:
            from .data_retry import is_transient_diagnostic
            if (is_transient_diagnostic(exc.diagnostic) or exc.diagnostic.get('kind') in {
                    'resource_exhausted', 'auth_error', 'worker_crash', 'protocol_error'}):
                self.failure = exc
            raise

    fresh_history = history


SKILL_EXPLANATIONS = {
    "daily-oracle": "每日研究总控 · Daily Oracle Workflow：让六个领域看同一份冻结证据，并由程序而不是票数决定是否进入0–3只结果。",
    "market-common-shock": "市场环境 · Market Context：区分大盘、利率、美元、信用与波动冲击，以及这些影响是否可能延续到日内。",
    "pit-peer-spillover": "行业与关系传导 · Industry & Relationship Spillovers：根据行业、客户、供应商、竞争者和互补关系判断消息怎样传导。",
    "primary-event-reasoner": "公司催化事件 · Company Catalysts：只从截止前一手材料拆解新事实、原有预期和盘前吸收程度。",
    "capital-order-flow": "买卖压力与流动性 · Order Flow & Liquidity：只有逐笔主动方向与盘口承接语义齐全时才判断短期买卖压力。",
    "derivatives-evidence": "期权定价与仓位线索 · Options Pricing & Positioning：先解释隐含波动范围、偏斜和期限，不把Put、Call或OI机械当方向。",
    "price-volume-structure": "价格走势与参与度 · Price Action & Participation：从价格路径、残差缺口、参与度和流动性判断延续或反转。",
    "thesis-adversary": "反方审查 · Adversarial Review：检查重复证据、遗漏反例、周期错配和完整性问题，但不投票。",
}


class LabService:
    def module_document(self, *, module: str, version_id: str, author: str, draft_id: str = ""):
        from .module_rules import MODULES, default_rule
        if module not in MODULES:
            raise LabServiceError("未知计算模块")
        docs = self.registry.effective_skills(version_id, author)
        if draft_id:
            _, edits = self.registry.load_draft(author=self._local_author(), draft_id=draft_id)
            docs.update(edits)
        example = {"candidates": [{"symbol": "EXAMPLE"}], "maximum_candidates": 1} if module == "screening" else {"symbol": "EXAMPLE", "evidence": []}
        expected = {"symbols": ["EXAMPLE"]} if module == "screening" else {}
        return {"script": docs.get(f"modules/{module}/compute.js", default_rule(module)),
                "cases": docs.get(f"modules/{module}/cases.json", json.dumps({"reference": "现有基准方法；新增公式时填写对应研究依据", "cases": [{"name": "基本输入", "input": example, "expected": expected}]}, ensure_ascii=False, indent=2))}

    def save_module_draft(self, *, module, script, cases, draft_id):
        from .module_rules import MODULES, test_rule
        if module not in MODULES:
            raise LabServiceError("未知计算模块")
        receipt = test_rule(script, cases)
        self.registry.save_draft(author=self._local_author(), draft_id=draft_id,
            base_main_sha=self.registry.main_version()["version_sha256"],
            files={f"modules/{module}/compute.js": script, f"modules/{module}/cases.json": cases})
        return receipt

    def get_local_draft(self, draft_id):
        _, docs = self.registry.load_draft(author=self._local_author(), draft_id=draft_id)
        return docs

    def _local_author(self) -> str:
        return str(self.settings.load().get("github_login") or "local").lower()

    def copy_local_version(self, *, version_id: str, author: str) -> dict[str, Any]:
        files = self.registry.effective_skills(version_id, author)
        # Freeze the editor's actual default computation and fixed cases too.
        from .module_rules import MODULES
        for module in MODULES:
            document = self.module_document(module=module, version_id=version_id, author=author)
            files[f'modules/{module}/compute.js'] = document['script']
            files[f'modules/{module}/cases.json'] = document['cases']
        draft_id = "edit-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.registry.save_draft(
            author=self._local_author(), draft_id=draft_id, files=files,
            base_main_sha=self.registry.main_version()["version_sha256"],
        )
        return {"draft_id": draft_id, "base_version": version_id}

    def finalize_local_version(self, *, draft_id: str, description: str) -> dict[str, Any]:
        author = self._local_author()
        metadata, files = self.registry.load_draft(author=author, draft_id=draft_id)
        from .skill_versions import COMPLETE_METHOD_PATHS, transfer_content_identity
        # Only a complete frozen draft can become a new transferable version.
        # Old partial drafts must be recreated from an explicit selected version.
        if set(files) != COMPLETE_METHOD_PATHS:
            raise LabServiceError('旧草稿基底不完整，请从所选版本新建草稿后保存')
        complete = files
        manifest = SkillVersionManifest.create(
            version_id=draft_id, author=author, base_main_sha=metadata["base_main_sha"],
            files=complete, description=description.strip() or draft_id,
        )
        content_id = transfer_content_identity(manifest, complete)
        for row in self.registry.list_versions():
            if row['version_id'] == 'main':
                continue
            try:
                original, original_files = self.registry.transfer_package(row['version_id'], row['author'])
                if transfer_content_identity(original, original_files) == content_id:
                    return {'version_id': original.version_id, 'author': original.author, 'already_local': True}
            except Exception:
                continue
        self.registry.install(manifest=manifest, files=complete, commit_sha="local:" + manifest.identity())
        return {"version_id": draft_id, "author": author}

    @guarded_method
    def __init__(self, paths: AppPaths) -> None:
        if not all((
            paths.research_root, paths.batches_root, paths.skill_registry_root,
            paths.research_database, paths.research_settings_file,
        )):
            raise LabServiceError("research application paths are unavailable")
        self.paths = paths
        self.settings = ResearchSettingsStore(paths)
        self.registry = LocalSkillRegistry(
            root=paths.skill_registry_root, package_skills=paths.package_root / "skills"
        )
        from .bundled_versions import install_bundled_versions
        install_bundled_versions(self.registry)
        self.dashboard = ResearchDashboardIndex(
            batches_root=paths.batches_root, database=paths.research_database
        )
        self.jobs: dict[str, dict[str, Any]] = {}
        self.jobs_lock = threading.Lock()
        self._activity_lock = threading.Lock()
        from .virtual_accounts import AccountStore, AccountRules
        account_store = AccountStore(paths.research_root / 'virtual_accounts')
        if not (account_store.root / 'activation.json').exists():
            # Local legacy default for a brand-new profile. This uses no
            # credential and the experimental continuity policy still requires
            # the reviewed controller entrypoint.
            account_store.activate(AccountRules())

    @guarded_method
    def _refresh_minute_accounts(self, profile, eligible_dates=None, market_provider=None,
                                 reconcile_only=False):
        from .minute_settlements import refresh_minute_observations
        from .virtual_accounts import AccountStore
        try:
            with FileLock(str(self.paths.research_root / 'minute_refresh.lock'), timeout=0):
                # A batch completion and reopen refresh can arrive concurrently.
                # The whole collect/reconcile pair is one background operation.
                rows = self.dashboard.overview()['daily_results']
                result = ({'refreshed_dates': [], 'failures': []} if reconcile_only else
                          refresh_minute_observations(research_root=self.paths.research_root,
                            rows=rows, profile=profile, eligible_dates=eligible_dates,
                            market_provider=market_provider))
                try:
                    rows = self.dashboard.account_rows(rows)
                    AccountStore(self.paths.research_root / 'virtual_accounts').refresh(rows)
                except Exception as exc:
                    # Collection receipts already exist. Recover local account
                    # reconciliation without calling the provider again.
                    from .data_retry import failure_diagnostic
                    result['stage_failures'] = [{
                        'stage': 'account_reconciliation', 'error_type': type(exc).__name__,
                        'message': str(exc), 'diagnostic': failure_diagnostic(exc, 'account_reconciliation'),
                    }]
                return result
        except LockTimeout:
            return {'status': 'already_running', 'refreshed_dates': [], 'failures': []}

    @property
    def _result_refresh_receipt(self) -> Path:
        return self.paths.research_root / "label_refresh_status.json"

    def result_refresh_status(self) -> dict[str, Any]:
        try:
            value = read_refresh_receipt(self._result_refresh_receipt)
        except (FileNotFoundError, json.JSONDecodeError):
            value = {"status": "idle", "operation_id": "", "result": {}}
        if value.get('status') == 'running':
            try:
                with FileLock(str(self.paths.research_root / 'result_refresh.lock'), timeout=0):
                    value = {**value, 'status': 'interrupted',
                             'error': '价格更新进程已中断；已有价格和余额保留，可继续更新。'}
            except (LockTimeout, OSError):
                pass
        return {**value, 'scope': 'result_refresh',
                'impact': 'price_and_account_refresh_only',
                'occurred_at': value.get('completed_at') or value.get('attempted_at'),
                'retry_status': 'scheduled' if value.get('next_retry_at') else 'not_scheduled'}

    @guarded_method
    def start_result_refresh(self, *, manual: bool = False, eligible_dates=None,
                             retry_failed_only: bool = False, minute_only_date=None) -> dict[str, Any]:
        """Start one credential-free price/result refresh across app instances."""
        now = datetime.now(ET)
        prior = self.result_refresh_status()
        if prior.get('status') == 'running':
            return {**prior, 'status': 'already_running'}
        retry_at = prior.get('next_retry_at')
        automatic_retry = False
        if not manual and retry_at:
            if datetime.fromisoformat(retry_at).astimezone(ET) > now:
                return {**prior, 'status': 'not_due'}
            if prior.get('automatic_retry_count', 0) < RESULT_AUTOMATIC_RETRIES:
                retry_failed_only = automatic_retry = True
        retry_targets = None
        if minute_only_date is not None:
            # Date selection is settlement-only, never a new prediction run.
            datetime.strptime(minute_only_date, '%Y-%m-%d')
            if not manual or retry_failed_only:
                raise ValueError('Targeted minute retrieval requires a manual request')
            retry_targets = {'batches': [], 'dates': [minute_only_date],
                             'daily_dates': [], 'all_batches': False, 'all_dates': False,
                             'prior_result': prior.get('result', {}), 'stages': []}
        if retry_failed_only:
            from .data_retry import is_transient_diagnostic
            previous = prior.get('result', {})
            daily_failures = previous.get('failures', [])
            minute_failures = previous.get('minute_settlement', {}).get('failures', [])
            stage_failures = previous.get('stage_failures', [])
            selectable = lambda f: not automatic_retry or is_transient_diagnostic(f.get('diagnostic') or {})
            selected_stages = [f for f in stage_failures if selectable(f)]
            retry_targets = {
                'batches': [f['batch_id'] for f in daily_failures if f.get('batch_id') and selectable(f)],
                'dates': [f['trade_date'] for f in minute_failures if f.get('trade_date') and selectable(f)],
                'retained_daily_failures': [f for f in daily_failures if not selectable(f)],
                'retained_minute_failures': [f for f in minute_failures if not selectable(f)],
                'prior_result': previous,
                'stages': [f['stage'] for f in selected_stages],
                'all_batches': False, 'all_dates': False,
                'daily_dates': prior.get('eligible_dates'),
            }
            for failure in selected_stages:
                if failure['stage'] in {'daily_labels', 'setup'}:
                    ids = failure.get('batch_ids')
                    retry_targets['all_batches'] |= ids is None
                    retry_targets['batches'].extend(ids or [])
                    retry_targets['daily_dates'] = failure.get('daily_eligible_dates', failure.get('eligible_dates'))
                if failure['stage'] in {'daily_labels', 'minute_settlement', 'setup'}:
                    dates = failure.get('eligible_dates')
                    retry_targets['all_dates'] |= dates is None
                    retry_targets['dates'].extend(dates or [])
            if not retry_targets['batches'] and not retry_targets['dates'] and not selected_stages:
                return {**prior, 'status': 'nothing_to_retry'}
        if not manual and not retry_failed_only and eligible_dates is None and hasattr(self, 'dashboard'):
            from .minute_settlements import load_settlement_attempts, settlement_due_dates
            from datetime import date
            attempts = load_settlement_attempts(self.paths.research_root)
            possible = []
            for root in self.paths.batches_root.glob('LAB-*'):
                try:
                    day = date.fromisoformat(root.name[4:14]).isoformat()
                except ValueError:
                    continue
                possible.append({'trade_date': day})
            # This is a conservative clock-only gate: unknown rows count as
            # unfinished. Completion metadata then filters candidate dates;
            # actual due work is fully verified before consuming a retry.
            if not settlement_due_dates(possible, now, attempts, app_open=True):
                return {'status': 'not_due', 'eligible_dates': []}
            eligible_dates = settlement_due_dates(
                self.dashboard.settlement_check_rows(), now,
                attempts, app_open=True)
            if not eligible_dates:
                return {'status': 'not_due', 'eligible_dates': []}
            # The cheap cache is a conservative candidate set. A raw source
            # may since have become unavailable; a false positive must not
            # spend that day's retry before any price request was possible.
            overview = self.dashboard.overview()
            eligible_dates = settlement_due_dates(
                self.dashboard.account_rows(overview['daily_results']), now,
                attempts, app_open=True)
            if not eligible_dates:
                return {'status': 'not_due', 'eligible_dates': []}
        lock = FileLock(
            str(self.paths.research_root / "result_refresh.lock"),
            timeout=0, thread_local=False,
        )
        try:
            lock.acquire()
        except LockTimeout:
            current = self.result_refresh_status()
            return {**current, "status": "already_running"}
        if not manual and not retry_failed_only and eligible_dates is None and prior.get("attempted_at"):
            try:
                attempted = datetime.fromisoformat(str(prior["attempted_at"])).astimezone(ET)
            except ValueError:
                attempted = None
            if attempted is not None and now - attempted < RESULT_REFRESH_INTERVAL:
                lock.release()
                return {**prior, "status": "not_due", "next_eligible_at": (
                    attempted + RESULT_REFRESH_INTERVAL).isoformat()}

        operation_id = uuid.uuid4().hex
        running = {
            "status": "running", "operation_id": operation_id,
            "attempted_at": now.isoformat(), "manual": manual,
            "eligible_dates": eligible_dates,
            "retry_failed_only": retry_failed_only,
            "minute_only_date": minute_only_date,
            "retry_targets": retry_targets,
            "automatic_retry_count": prior.get('automatic_retry_count', 0) + 1 if automatic_retry else 0,
        }
        try:
            _atomic_json(self._result_refresh_receipt, running)
            thread = threading.Thread(
                target=self._run_result_refresh,
                args=(lock, running, eligible_dates), daemon=True,
                name="shaq-result-refresh",
            )
            self._owned_result_refresh = (operation_id, thread)
            start_guarded_thread(self.paths, thread)
        except Exception as exc:
            self._owned_result_refresh = None
            try:
                _atomic_json(self._result_refresh_receipt, {
                    **running, 'status': 'failed', 'error_type': type(exc).__name__,
                    'error': '价格更新任务未能启动，请重试。',
                    'completed_at': datetime.now(ET).isoformat(),
                })
            finally:
                lock.release()
            raise
        return running

    def wait_result_refresh(self, operation_id, timeout=180):
        """Wait observationally; only the owner running the work writes its outcome."""
        owned = getattr(self, '_owned_result_refresh', None)
        if owned and owned[0] == operation_id:
            owned[1].join(timeout)
        return self.result_refresh_status()

    def _run_result_refresh(self, lock: FileLock, running: dict[str, Any], eligible_dates=None) -> None:
        targets = running.get('retry_targets')
        result = deepcopy(targets.get('prior_result', {})) if targets else {}
        result.setdefault('refreshed_batches', [])
        result.setdefault('failures', [])
        result.setdefault('minute_settlement', {'refreshed_dates': [], 'failures': []})
        result.setdefault('stage_failures', [])
        batch_ids = (None if not targets or targets.get('all_batches') else set(targets['batches']))
        daily_dates = targets.get('daily_dates') if targets else eligible_dates
        minute_dates = (set(eligible_dates) if eligible_dates is not None else None) if not targets else (
            None if targets.get('all_dates') else set(targets['dates']))
        stage = 'setup'
        completed_stages = []

        def progress(name):
            # Count finished operations, never elapsed-time estimates.
            _atomic_json(self._result_refresh_receipt, {
                **running, 'stage': name, 'completed_stages': list(completed_stages),
                'total_stages': 3,
            })

        def clear_stage(name):
            result['stage_failures'] = [f for f in result['stage_failures'] if f.get('stage') != name]

        def finish():
            failures = result['failures'] + result['minute_settlement']['failures'] + result['stage_failures']
            successes = len(result['refreshed_batches']) + len(result['minute_settlement']['refreshed_dates'])
            from .data_retry import is_transient_diagnostic
            will_retry = (running.get('automatic_retry_count', 0) < RESULT_AUTOMATIC_RETRIES
                          and any(is_transient_diagnostic(f.get('diagnostic') or {}) for f in failures))
            next_retry = datetime.now(ET) + RESULT_RETRY_DELAY if will_retry else None
            _atomic_json(self._result_refresh_receipt, {
                **running, 'status': ('partial_failure' if successes else 'failed') if failures else 'complete',
                'stage': stage, 'completed_stages': list(completed_stages), 'total_stages': 3,
                'completed_at': datetime.now(ET).isoformat(), 'result': result,
                'failure_count': len(failures), 'success_count': successes,
                'next_retry_at': next_retry.isoformat() if next_retry else None,
                **({'error_type': result['stage_failures'][-1]['error_type'],
                    'error': result['stage_failures'][-1]['message']} if result['stage_failures'] else {}),
            })
        try:
            if not running.get('manual') and not running.get('retry_failed_only') and eligible_dates is not None:
                from .minute_settlements import record_settlement_attempt
                record_settlement_attempt(self.paths.research_root, eligible_dates, datetime.now(ET), app_open=True)
            progress(stage)
            profile = DataProfile.from_dict(self.settings.load()["data_profile"])
            if profile.market_provider != "yfinance":
                raise LabServiceError(
                    "价格与成绩刷新仅使用无需凭据的 Yahoo 数据配置；当前配置未执行"
                )
            market = _RefreshMarket(profile)
            clear_stage('setup')
            completed_stages.append('setup')
            if batch_ids is None or batch_ids:
                stage = 'daily_labels'
                progress(stage)
                daily = refresh_research_labels(
                    research_root=self.paths.research_root, batches_root=self.paths.batches_root,
                    profile=profile,
                    eligible_dates=set(daily_dates) if daily_dates is not None else None,
                    batch_ids=batch_ids, market_provider=market,
                )
                result['refreshed_batches'] = sorted(set(result['refreshed_batches']) | set(daily['refreshed_batches']))
                retained = [f for f in result['failures'] if batch_ids is not None and f.get('batch_id') not in batch_ids]
                result['failures'] = retained + daily['failures']
                clear_stage(stage)
            completed_stages.append('daily_labels')
            stage = 'minute_settlement'
            progress(stage)
            reconcile_only = targets is not None and not minute_dates and minute_dates is not None
            minute = self._refresh_minute_accounts(
                profile, eligible_dates=minute_dates, market_provider=market,
                **({'reconcile_only': True} if reconcile_only else {}))
            prior_minute = result['minute_settlement']
            minute['refreshed_dates'] = sorted(set(prior_minute['refreshed_dates']) | set(minute['refreshed_dates']))
            minute['failures'] = [f for f in prior_minute['failures']
                                 if minute_dates is not None and f.get('trade_date') not in minute_dates] + minute['failures']
            clear_stage(stage)
            clear_stage('account_reconciliation')
            result['stage_failures'].extend(minute.pop('stage_failures', []))
            result['minute_settlement'] = minute
            completed_stages.append('minute_settlement')
            finish()
        except Exception as exc:
            clear_stage(stage)
            from .data_retry import failure_diagnostic
            result['stage_failures'].append({
                'stage': stage, 'error_type': type(exc).__name__, 'message': str(exc),
                'diagnostic': failure_diagnostic(exc, stage),
                'batch_ids': sorted(batch_ids) if batch_ids is not None else None,
                'eligible_dates': sorted(minute_dates) if minute_dates is not None else None,
                'daily_eligible_dates': sorted(daily_dates) if daily_dates is not None else None,
            })
            finish()
        finally:
            lock.release()

    def refresh_labels_if_due(self):
        """Compatibility entry point for the research scheduler."""
        return self.start_result_refresh(manual=False)

    def prepare_if_due(self, *, now, start_et):
        """Scheduled stable-data work; never invoked by a page/status read."""
        from .research_schedule import preparation_window
        from .research_preparation import prepare_research_history
        config_path = self.paths.package_root / 'config/research-preparation.json'
        if not config_path.is_file():
            return {'status': 'not_configured'}
        config = json.loads(config_path.read_text(encoding='utf-8'))
        deadline = preparation_window(now, start_et, config['lead_minutes'])
        if deadline is None:
            from datetime import time as clock_time
            start = datetime.combine(now.astimezone(ET).date(), clock_time.fromisoformat(start_et), ET)
            return {'status': 'not_due', 'allow_result_refresh':
                    now < start - timedelta(minutes=config['lead_minutes'])}
        profile = DataProfile.from_dict(self.settings.load()['data_profile'])
        return prepare_research_history(self.paths, profile, now=now, deadline_et=deadline)

    def state(self, *, include_history: bool = True) -> dict[str, Any]:
        now = datetime.now(ET)
        settings = self.settings.public_settings()
        storage = shutil.disk_usage(self.paths.research_root)
        drafts = self.registry.list_drafts(author=str(settings.get("github_login") or "local"))
        return {
            "product_name": "SHAQ Daily Oracle Lab",
            "clock": today_collection_status(now),
            "platform": platform.system(),
            "research_mode": {
                "available": True, "orders_allowed": False,
                "broker_modules_loaded": False,
            },
            "operator_mode": {
                "platform_supported": platform.system() == "Darwin",
                "safety_ready": False,
                "requires_separate_setup": True,
            },
            "settings": settings,
            "versions": self.history_linked_versions() if include_history else self.registry.selectable_versions(),
            "drafts": drafts,
            "skill_explanations": SKILL_EXPLANATIONS,
            "storage": {
                "free_bytes": storage.free,
                "total_bytes": storage.total,
            },
            "dashboard": self.dashboard.overview() if include_history else self.dashboard.cached_overview(),
            "data_status": self.data_status(),
            "jobs": self.job_statuses(include_historical_progress=False),
            "result_refresh": self.result_refresh_status(),
        }

    def activity_status(self, revision: str = '') -> dict[str, Any]:
        """Discover external scheduler writes without indexing history or keys."""
        with self._activity_lock:
            return self._activity_status(revision)

    def _activity_status(self, revision: str) -> dict[str, Any]:
        from .job_corrections import observed_job_status
        from .operator_control import status as operator_status
        root = self.paths.research_root
        files = [self._result_refresh_receipt]
        for directory in ('jobs', 'job_corrections', 'automatic_runs'):
            files.extend((root / directory).glob('*.json'))
        files.extend((root / 'jobs').glob('*-research.jsonl'))
        stamps = []
        for path in sorted(files):
            try:
                stat = path.stat()
                stamps.append((path.relative_to(root).as_posix(), stat.st_mtime_ns, stat.st_size))
            except FileNotFoundError:
                continue
        with self.jobs_lock:
            memory = {key: dict(value) for key, value in self.jobs.items()}
        refresh = self.result_refresh_status()
        clock = today_collection_status(datetime.now(ET))
        formal = operator_status(self.paths)
        source = sha256_payload({'files': stamps, 'jobs': memory,
            'formal_operator': formal,
            'refresh_status': refresh.get('status'),
            'clock': {key: clock.get(key) for key in ('trade_date','today_available','today_message')}})
        cached = getattr(self, '_activity_cache', None)
        if cached and cached['source'] == source:
            # Only active lock ownership can change without a file write. Keep
            # checking it, but do not reread/summarize every historical report.
            jobs = cached['jobs']
            if any(observed_job_status(root, row).get('status') != row.get('status')
                   for row in jobs if row.get('status') in {'queued', 'running'}):
                jobs = self.job_statuses(include_historical_progress=False)
        else:
            jobs = self.job_statuses(include_historical_progress=False)
        current = sha256_payload({'source': source,
            'live_jobs': [(row.get('job_id'), row.get('status'), row.get('live_state')) for row in jobs],
        })
        self._activity_cache = {'source': source, 'jobs': jobs}
        value = dict(revision=current, changed=current != revision,
                     observed_at=datetime.now(ET).isoformat(), clock=clock)
        if value['changed']:
            value.update(jobs=jobs, result_refresh=refresh, formal_operator=formal)
        return value

    def compare_methods(
        self, left: dict[str, str], right: dict[str, str]
    ) -> dict[str, Any]:
        """Return an installed-method comparison without executing either method."""

        def canonical(selection: dict[str, str]) -> dict[str, Any]:
            author = str(selection.get("author", "team")).lower()
            version_id = str(selection.get("version_id", ""))
            for row in self.registry.selectable_versions():
                if str(row.get("author", "team")).lower() != author:
                    continue
                if version_id == str(row["version_id"]) or version_id in {
                    str(alias) for alias in row.get("aliases", [])
                }:
                    return row
            raise LabServiceError(
                f"Skill version is not installed: {author}/{version_id}"
            )

        left_row, right_row = canonical(left), canonical(right)
        if left_row.get("author") != right_row.get("author"):
            raise LabServiceError("method comparison requires one installed author")
        comparison = self.registry.compare_methods(
            str(left_row["version_id"]), str(right_row["version_id"]),
            author=str(left_row["author"]),
        )
        identity_fields = ("author", "version_id", "method_name", "status_badge")
        return {
            **comparison,
            "left_method": {key: left_row.get(key) for key in identity_fields},
            "right_method": {key: right_row.get(key) for key in identity_fields},
        }

    def data_status(self) -> dict[str, Any]:
        settings = self.settings.load()
        profile = DataProfile.from_dict(settings["data_profile"])
        universe_path = Path(profile.universe_file)
        if not universe_path.is_absolute():
            universe_path = self.paths.package_root / universe_path
        universe_rows: list[dict[str, str]] = []
        if universe_path.is_file():
            with universe_path.open(newline="", encoding="utf-8-sig") as handle:
                universe_rows = list(csv.DictReader(handle))
        universe_observed = max(
            (str(row.get("observed_active_at_utc", "")) for row in universe_rows),
            default="",
        )
        evidence_manifest = None
        locators = sorted(
            (self.paths.research_root / "evidence_sessions").glob("*.json"),
            reverse=True,
        )
        if locators:
            try:
                locator = json.loads(locators[0].read_text(encoding="utf-8"))
                manifest_path = (
                    self.paths.research_root / "evidence" /
                    locator["evidence_hash"] / "evidence_manifest.json"
                )
                value = json.loads(manifest_path.read_text(encoding="utf-8"))
                unsigned = {
                    key: item for key, item in value.items() if key != "evidence_hash"
                }
                if value.get("evidence_hash") != sha256_payload(unsigned):
                    raise LabServiceError("latest evidence manifest hash mismatch")
                evidence_manifest = value
            except Exception:
                evidence_manifest = None
        captured_at = str(evidence_manifest.get("as_of_et", "")) if evidence_manifest else ""
        provider_manifest = evidence_manifest.get("provider_manifest", {}) if evidence_manifest else {}
        collection = provider_manifest.get("collection_statuses", [])
        status_counts: dict[str, int] = {}
        for row in collection:
            status = str(row.get("status", "unknown"))
            status_counts[status] = status_counts.get(status, 0) + 1
        current_et = datetime.now(ET)
        try:
            evidence_time = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
            evidence_today = (
                evidence_time.tzinfo is not None
                and evidence_time.astimezone(ET).date() == current_et.date()
                and evidence_time <= current_et
            )
        except ValueError:
            evidence_today = False
        run_status = "fresh" if evidence_today else ("historical" if evidence_manifest else "not_run")
        if run_status == "fresh":
            run_note = "今日联网采集并冻结给各版本共用。"
            if evidence_manifest.get("cutoff_status") == "late_research_only":
                run_note += " 是否计入盘前成绩，以实际保存结论的时间为准。"
        elif run_status == "historical":
            run_note = "最近一次冻结证据属于历史日期，不代表今天已采集。"
        else:
            run_note = "尚未生成本机证据；开始今日批跑时会重新联网采集。"

        def domain_rows(domain: str) -> list[dict[str, Any]]:
            return [row for row in collection if row.get("domain") == domain]

        def source_status(domain: str, *, empty: str = "not_run") -> str:
            if run_status != "fresh":
                return run_status
            observed = domain_rows(domain)
            if not observed:
                return empty
            statuses = {str(row.get("status")) for row in observed}
            if "provider_error" in statuses:
                return "partial_failure" if "collected" in statuses else "provider_error"
            return "fresh" if "collected" in statuses else empty

        event_rows = domain_rows("event")
        if run_status != "fresh":
            event_status, event_note = run_status, run_note
        elif any(row.get("status") == "provider_error" or row.get('partial_failure') for row in event_rows):
            event_status = "partial_failure" if any(row.get("status") == "collected" for row in event_rows) else "provider_error"
            event_note = "部分公告或附件未取得；已取得正文保留，不能把封面当作完整财报。"
        elif any(row.get("status") == "collected" for row in event_rows):
            event_status, event_note = "fresh", "今日一手公告已采集；其余无适用事件的标的单独记录。"
        elif event_rows and all(row.get("status") == "not_applicable" for row in event_rows):
            event_status, event_note = "not_applicable", "今日已核对候选公司，今日无事件适用于这些标的。"
        else:
            event_status, event_note = "not_run", "尚无可核验的今日公司公告采集结果。"

        option_rows = domain_rows("derivatives")
        def option_count(field: str) -> str:
            values = [row.get(field) for row in option_rows]
            known = [value for value in values if type(value) in {int, float} and value >= 0]
            if not known:
                return "未记录"
            total = sum(known)
            return str(total) if len(known) == len(values) else f"至少{total}（部分未记录）"

        option_coverage = (
            f"源合约{option_count('source_contract_count')}；"
            f"保留{option_count('retained_contract_count')}；"
            f"有效双边价{option_count('valid_two_sided_price_count')}"
            if evidence_manifest else "将在运行时检查"
        )
        if any(row.get('open_interest_context_available') for row in option_rows):
            option_coverage += f"；OCC 标准合约 {option_count('open_interest_context_contracts')}"
        if run_status != "fresh":
            option_status, option_note = run_status, run_note
        elif any(row.get("status") == "provider_error" for row in option_rows):
            option_status = "partial_failure" if any(row.get("status") != "provider_error" for row in option_rows) else "provider_error"
            option_note = "期权来源出现接口故障；不可当作无合约或有效报价。"
        elif any(row.get('reason') == 'open_interest_context_only' for row in option_rows):
            option_status, option_note = 'limited', '已取得 OCC 期权未平仓量结构；不包含报价、隐含波动率或主动买卖方向。'
        elif any(row.get("reason") == "missing_exchange_quote_timestamp" for row in option_rows):
            option_status = "limited"
            option_note = "已取得部分期权链，但缺少交易所报价时间，不能验证报价新鲜度或推断方向。"
        elif any(row.get("reason") == "quote_not_fresh" for row in option_rows):
            option_status, option_note = "limited", "期权报价时间可见，但不满足新鲜度要求。"
        elif any(row.get("status") == "collected" for row in option_rows):
            option_status, option_note = "limited", "期权价格结构可用，但不具备可靠主动买卖或开平仓方向语义。"
        elif option_rows and all(row.get("reason") == "no_option_chain" for row in option_rows):
            option_status, option_note = "unavailable", "本批未取得期权链；这不同于报价时间缺失或接口故障。"
        else:
            option_status, option_note = "unavailable" if option_rows else "not_run", "本批没有可验证的期权报价时间与方向语义。"

        observations = provider_manifest.get("premarket_observations", {})
        unknown_volume = sum(
            row.get("volume_status") in {"volume_unavailable", "provider_reported_zero"}
            for row in observations.values() if isinstance(row, dict)
        )
        market_note = run_note
        if unknown_volume:
            market_note += f" {unknown_volume}只股票的供应商盘前量字段全为0，真实成交量未知。"
        supplemental_volume = provider_manifest.get('supplemental_premarket_volume') or {}
        volume_symbols = supplemental_volume.get('symbols') or {}
        delayed_count = sum(row.get('volume_status') == 'observed_positive' for row in volume_symbols.values())
        if delayed_count:
            market_note += f" 其中 {delayed_count} 只候选已补充 Alpaca 延迟全市场成交量；实际覆盖时间见依据。"
        market_coverage = (
            f"{sum(row.get('status') == 'collected' for row in observations.values() if isinstance(row, dict))}只股票有盘前价格柱；"
            f"{unknown_volume}只股票盘前成交量不可验证"
            if evidence_manifest else "将在运行时检查"
        )
        metadata_status = str(provider_manifest.get("metadata_status", ""))
        metadata_display_status = (
            run_status if run_status != "fresh" else
            ("provider_error" if metadata_status.startswith("provider_error") else
             ("unavailable" if metadata_status == "not_configured" else
              ("fresh" if metadata_status == "collected" else "not_run")))
        )
        metadata_note = (
            "公司身份与行业资料来源发生错误；不可视为今日已采集。"
            if metadata_display_status == "provider_error" else run_note
        )
        rows = [
            {
                "name": "股票、市场与行业行情",
                "source": profile.market_provider,
                "updated_at": captured_at,
                "status": source_status("market"),
                "coverage": market_coverage,
                "note": market_note,
            },
            {
                "name": "公司一手公告",
                "source": profile.event_provider,
                "updated_at": captured_at,
                "status": event_status,
                "coverage": "截止时间前SEC公告；当天没有公告会标为今日无事件",
                "note": event_note,
            },
            {
                "name": "期权报价与持仓结构",
                "source": profile.market_provider + (' + OCC' if any(row.get('open_interest_context_available') for row in option_rows) else ''),
                "updated_at": captured_at,
                "status": option_status,
                "coverage": option_coverage,
                "note": option_note,
            },
            {
                "name": "证券身份与行业资料",
                "source": profile.metadata_provider,
                "updated_at": captured_at,
                "status": metadata_display_status,
                "coverage": "候选公司身份与行业；不凭相关性虚构客户供应商关系",
                "note": metadata_note,
            },
            {
                "name": "标普500研究股票池",
                "source": universe_rows[0].get("source_role", "unknown") if universe_rows else "unavailable",
                "updated_at": universe_observed,
                "status": "versioned" if universe_rows else "provider_error",
                "coverage": f"{len(universe_rows)}只；每行保存已知时间",
                "note": "当前为版本化研究快照；成分变化只从被记录的已知时间起生效。",
            },
            {
                "name": "盘口变化与买卖压力",
                "source": provider_manifest.get('capabilities', {}).get('order_flow', 'unavailable'),
                "updated_at": captured_at,
                "status": source_status('capital', empty='unavailable'),
                "coverage": f"{sum(r.get('status')=='collected' for r in domain_rows('capital'))}只候选有盘口记录",
                "note": "Alpaca IEX 为单交易所盘口队列变化，不是全市场资金流或主动成交方向。",
            },
            {
                "name": "期权主动交易与开平仓",
                "source": "免费源未提供",
                "updated_at": "",
                "status": "unavailable",
                "coverage": "0",
                "note": "不会把Call、Put或未平仓量机械映射成涨跌。",
            },
            {
                "name": "客户、供应商与竞争网络",
                "source": "未配置可靠PIT来源",
                "updated_at": "",
                "status": "unavailable",
                "coverage": "行业资料可用，具体经济关系不可用",
                "note": "行业共同变化仍可分析，但不会声称存在未经证明的公司关系。",
            },
        ]
        if evidence_manifest:
            names = {'cboe_vix': 'Cboe波动率历史', 'federal_reserve_h15': '美联储公开利率', 'nasdaq_earnings': 'Nasdaq财报日历与预期'}
            for item in evidence_manifest.get('provider_manifest', {}).get('public_source_statuses', []):
                rows.append({'name': names.get(item['provider'], item['provider']), 'source': item.get('source_uri', ''),
                             'updated_at': item.get('captured_at', ''),
                             'status': item['status'] if run_status == 'fresh' else 'historical',
                             'coverage': '', 'note': item.get('error', '仅使用本次已保存的公开资料') if run_status == 'fresh' else run_note})
        return {
            "latest_evidence_hash": evidence_manifest["evidence_hash"] if evidence_manifest else "",
            "latest_cutoff_status": (
                evidence_manifest.get("cutoff_status") if evidence_manifest else "not_run"
            ),
            "collection_status_counts": status_counts,
            "items": rows,
        }

    def connection_secret(self, profile: dict[str, Any], secret: str) -> str:
        parsed = ModelProfile.from_dict(profile)
        if uses_local_subscription(parsed):
            return ''
        if secret.strip():
            return secret
        previous = next((p for p in self.settings.load().get('model_profiles', [])
                         if p.get('profile_id') == parsed.profile_id), None)
        if previous and all(previous.get(k) == profile.get(k) for k in ('protocol', 'base_url', 'auth_style')):
            return self.settings.get_model_secret(parsed.profile_id) or ''
        return ''

    def save_model_profile(
        self, profile: dict[str, Any], *, secret: str, probe: bool = True
    ) -> dict[str, Any]:
        parsed = ModelProfile.from_dict(profile)
        effective_secret = self.connection_secret(profile, secret)
        if not uses_local_subscription(parsed) and not effective_secret.strip():
            raise LabServiceError('请为此 API 连接填写 Key；更换服务地址不会沿用其他连接的密钥。')
        if probe:
            probe_model_profile(profile=parsed, secret=effective_secret)
        result = self.settings.save_model_profile(
            profile, secret=None if uses_local_subscription(parsed) else effective_secret
        )
        schedule_path = self.paths.research_root / 'schedule.json'
        if schedule_path.exists():
            schedule = json.loads(schedule_path.read_text(encoding='utf-8'))
            schedule['model_profile_id'] = parsed.profile_id
            if 'model' in schedule:
                schedule['model'] = parsed.model
            _atomic_json(schedule_path, schedule)
        return result

    def save_setup(self, submitted: dict[str, Any]) -> dict[str, Any]:
        sanitized = dict(submitted)
        action = sanitized.pop('data_connection_action', '')
        marketdata_token = str(sanitized.pop('marketdata_token', '')).strip()
        if action == 'connect_marketdata':
            from .marketdata_options import collect_historical_chain
            profile = DataProfile.from_dict(self.settings.load()['data_profile'])
            token = marketdata_token or self.settings.get_marketdata_token()
            universe = Path(profile.universe_file)
            if not universe.is_absolute(): universe = self.paths.package_root / universe
            now = datetime.now(ET)
            members = load_versioned_universe(universe, cutoff=now)
            if not members:
                raise LabServiceError('请先配置股票池。')
            # A connection test is not a premarket forecast capture.
            sample = collect_historical_chain(symbol=members[0].symbol.removeprefix('US.'),token=token,
                cutoff=now+timedelta(seconds=profile.request_timeout_seconds*2+1),
                timeout_seconds=profile.request_timeout_seconds,
                maximum_strikes=profile.maximum_option_contracts_per_side,maximum_expiries=profile.maximum_option_expiries)
            if sample['status'] != 'collected':
                raise LabServiceError('连接可访问，但测试股票未返回合格历史报价；未替换现有连接。')
            if marketdata_token:
                self.settings.set_marketdata_token(marketdata_token)
            return self.settings.save_research_setup({'data_profile':{'marketdata_options_enabled':True}})
        if action == 'disable_marketdata':
            return self.settings.save_research_setup({'data_profile':{'marketdata_options_enabled':False}})
        alpaca_key = str(sanitized.pop('alpaca_key_id', '')).strip()
        alpaca_secret = str(sanitized.pop('alpaca_secret_key', '')).strip()
        if action == 'connect_alpaca':
            from .alpaca_bars import probe_data_connection
            profile = DataProfile.from_dict(self.settings.load()['data_profile'])
            new_credentials = bool(alpaca_key or alpaca_secret)
            if not new_credentials:
                alpaca_key, alpaca_secret = self.settings.get_alpaca_credentials()
            universe = Path(profile.universe_file)
            if not universe.is_absolute(): universe = self.paths.package_root / universe
            now = datetime.now(ET)
            members = load_versioned_universe(universe, cutoff=now)
            if not members:
                raise LabServiceError('请先配置股票池，再测试数据连接。')
            receipt = probe_data_connection(key_id=alpaca_key, secret_key=alpaca_secret,
                symbol=members[0].symbol.removeprefix('US.'), now=now,
                timeout_seconds=profile.request_timeout_seconds,
                delay_seconds=profile.alpaca_sip_delay_seconds + profile.alpaca_safety_margin_seconds)
            # Do not replace a working connection when the proposed keys fail.
            if new_credentials:
                self.settings.set_alpaca_credentials(alpaca_key, alpaca_secret)
            self.settings.save_research_setup({'data_profile': {
                'alpaca_premarket_enabled': receipt['premarket_available'],
                'alpaca_orderflow_enabled': receipt['orderflow_available']}})
            return self.settings.save_alpaca_connection_receipt(receipt)
        if action == 'disable_alpaca':
            return self.settings.save_research_setup({'data_profile': {
                'alpaca_premarket_enabled': False, 'alpaca_orderflow_enabled': False}})
        if action:
            raise LabServiceError('无法识别的数据连接操作。')
        if alpaca_key or alpaca_secret:
            self.settings.set_alpaca_credentials(alpaca_key, alpaca_secret)
        openbb_secret = str(sanitized.pop("openbb_api_key", "")).strip()
        if openbb_secret:
            self.settings.set_openbb_secret(openbb_secret)
        return self.settings.save_research_setup(sanitized)

    def check_research_environment(self) -> dict[str, Any]:
        settings = self.settings.load()
        profile = DataProfile.from_dict(settings["data_profile"])
        universe_path = Path(profile.universe_file)
        if not universe_path.is_absolute():
            universe_path = self.paths.package_root / universe_path
        if not universe_path.is_file():
            raise LabServiceError("版本化股票池文件不可用")
        members = load_versioned_universe(
            universe_path,
            cutoff=datetime.now(ET),
        )
        if not members:
            raise LabServiceError("当前时点的PIT股票池为空")
        self.paths.research_root.mkdir(parents=True, exist_ok=True)
        descriptor, probe_name = tempfile.mkstemp(
            prefix=".storage-check-", dir=self.paths.research_root
        )
        os.close(descriptor)
        Path(probe_name).unlink(missing_ok=True)
        storage = shutil.disk_usage(self.paths.research_root)
        receipt = {
            "status": "ready",
            "data_profile_sha256": profile.identity(),
            "checked_at": datetime.now(ET).isoformat(),
            "universe_members": len(members),
            "free_bytes": storage.free,
            "storage_writable": True,
        }
        return self.settings.save_research_readiness(receipt)

    def _github_client(self, *, require_token: bool = False) -> GitHubSkillClient:
        settings = self.settings.load()
        config = GitHubRepositoryConfig.from_dict(settings["github"])
        token = self.settings.get_github_token() or ""
        environment_token = os.environ.get("SHAQ_GITHUB_TOKEN", "").strip()
        expiry_text = str(settings.get("github_token_expires_at", "")).strip()
        if token and not environment_token and expiry_text:
            try:
                expiry = datetime.fromisoformat(expiry_text)
            except ValueError as exc:
                raise LabServiceError("GitHub登录有效期记录损坏，请重新登录") from exc
            if expiry.tzinfo is None:
                raise LabServiceError("GitHub登录有效期记录损坏，请重新登录")
            refresh_at = datetime.now(timezone.utc) + timedelta(
                seconds=config.token_refresh_leeway_seconds
            )
            if expiry <= refresh_at:
                refresh_token = self.settings.get_github_refresh_token() or ""
                refresh_expiry_text = str(
                    settings.get("github_refresh_expires_at", "")
                ).strip()
                if not refresh_token or not refresh_expiry_text:
                    raise LabServiceError("GitHub登录已过期，请重新登录")
                try:
                    refresh_expiry = datetime.fromisoformat(refresh_expiry_text)
                except ValueError as exc:
                    raise LabServiceError(
                        "GitHub刷新令牌记录损坏，请重新登录"
                    ) from exc
                if (
                    refresh_expiry.tzinfo is None
                    or refresh_expiry <= datetime.now(timezone.utc)
                ):
                    raise LabServiceError("GitHub登录已过期，请重新登录")
                refreshed = GitHubSkillClient(
                    config=config, token=""
                ).refresh_user_token(refresh_token)
                self.settings.save_github_session(
                    login=str(settings.get("github_login", "")),
                    token=refreshed["token"],
                    upload_allowed=settings.get("github_upload_allowed") is True,
                    refresh_token=str(refreshed.get("refresh_token", "")),
                    expires_in=refreshed.get("expires_in"),
                    refresh_token_expires_in=refreshed.get(
                        "refresh_token_expires_in"
                    ),
                )
                token = refreshed["token"]
        if require_token and not token:
            raise LabServiceError("GitHub login is required")
        return GitHubSkillClient(config=config, token=token)

    def begin_github_login(self) -> dict[str, Any]:
        return self._github_client().begin_device_flow()

    def complete_github_login(self, device_code: str) -> dict[str, Any]:
        client = self._github_client()
        result = client.poll_device_flow(device_code)
        if result.get("status") != "authorized":
            return result
        authorized = GitHubSkillClient(config=client.config, token=result["token"])
        user = authorized.authenticated_user()
        access = authorized.repository_access()
        if not access["read"]:
            raise LabServiceError("GitHub账号无法读取团队仓库")
        self.settings.save_github_session(
            login=user["login"], token=result["token"],
            upload_allowed=access["write"],
            refresh_token=str(result.get("refresh_token", "")),
            expires_in=result.get("expires_in"),
            refresh_token_expires_in=result.get("refresh_token_expires_in"),
        )
        return {
            "status": "authorized", "user": user,
            "catalog_branch": authorized.config.catalog_branch,
            "repository_access": access, "upload_allowed": access["write"],
        }

    def check_team_updates(self) -> list[dict[str, Any]]:
        transfer = self._method_transfer()
        return [transfer.public(row) for row in transfer.catalog(self._github_client())]

    def _method_transfer(self):
        from .method_transfer import MethodTransfer
        if not hasattr(self, '_transfer'):
            self._transfer = MethodTransfer(self.registry)
        return self._transfer

    def open_method_transfer(self, direction):
        settings = self.settings.load()
        return self._method_transfer().open(direction, self._github_client(),
            login=str(settings.get('github_login', '')),
            upload_allowed=settings.get('github_upload_allowed') is True)

    def transfer_methods(self, operation_id, keys):
        settings = self.settings.load()
        return self._method_transfer().execute(operation_id, keys, self._github_client(),
            login=str(settings.get('github_login', '')),
            upload_allowed=settings.get('github_upload_allowed') is True)

    def install_team_version(self, *, branch: str, author: str, version_id: str) -> dict[str, Any]:
        manifest, files, commit = self._github_client().download_version(
            branch=branch, author=author, version_id=version_id
        )
        self.registry.install(manifest=manifest, files=files, commit_sha=commit)
        return next(
            row for row in self.registry.list_versions()
            if row.get("author") == manifest.author and row.get("version_id") == manifest.version_id
        )

    def skill_document(
        self, *, version_id: str, author: str, skill_name: str
    ) -> dict[str, Any]:
        if skill_name not in SKILL_EXPLANATIONS:
            raise LabServiceError("unknown Skill")
        documents = self.registry.effective_skills(version_id, author)
        baseline_documents = self.registry.effective_skills("main", "team")
        method_path = f"skills/{skill_name}/SKILL.md"
        foundations_path = f"skills/{skill_name}/references/foundations.md"
        agent_path = f"skills/{skill_name}/agents/openai.yaml"
        content = documents[method_path]
        diff_lines = list(difflib.unified_diff(
            baseline_documents[method_path].splitlines(), content.splitlines(),
            fromfile=f"main/{skill_name}/SKILL.md", tofile=f"{author}/{version_id}/{skill_name}/SKILL.md", lineterm="",
        ))
        return {
            "skill_name": skill_name,
            "content": content,
            "chinese_explanation": SKILL_EXPLANATIONS[skill_name],
            "version_id": version_id,
            "author": author,
            "diff_from_main": "\n".join(diff_lines),
            "changed_lines": sum(
                1 for line in diff_lines
                if line.startswith(("+", "-"))
                and not line.startswith(("+++", "---"))
            ),
            "package": {
                "method": content,
                "foundations": documents[foundations_path],
                "agent_profile": parse_agent_profile(documents[agent_path]),
                "paths": {"method": method_path, "foundations": foundations_path, "agent": agent_path},
            },
        }

    def save_skill_draft(
        self, *, skill_name: str, content: str, draft_id: str
    ) -> dict[str, Any]:
        settings = self.settings.load()
        author = self._local_author()
        main_sha = self.registry.main_version()["version_sha256"]
        path = f"skills/{skill_name}/SKILL.md"
        root = self.registry.save_draft(
            author=author, draft_id=draft_id, files={path: content},
            base_main_sha=main_sha,
        )
        return {"draft_id": draft_id, "skill_name": skill_name, "saved": True, "path": root.name}

    def save_skill_package_draft(
        self, *, skill_name: str, method: str, foundations: str,
        agent_profile: dict[str, Any], draft_id: str,
    ) -> dict[str, Any]:
        if skill_name not in SKILL_EXPLANATIONS:
            raise LabServiceError("unknown Skill")
        settings = self.settings.load()
        author = self._local_author()
        main_sha = self.registry.main_version()["version_sha256"]
        baseline = self.registry.effective_skills("main", "team")
        agent_path = f"skills/{skill_name}/agents/openai.yaml"
        baseline_profile = parse_agent_profile(baseline[agent_path])
        if agent_profile.get("allow_implicit_invocation") != baseline_profile["allow_implicit_invocation"]:
            raise LabServiceError("角色卡不能改变系统调用规则")
        files = {
            f"skills/{skill_name}/SKILL.md": method,
            f"skills/{skill_name}/references/foundations.md": foundations,
            agent_path: render_agent_profile(agent_profile),
        }
        root = self.registry.save_draft(
            author=author, draft_id=draft_id, files=files, base_main_sha=main_sha,
        )
        return {"draft_id": draft_id, "skill_name": skill_name, "saved": True, "path": root.name, "files": sorted(files)}

    def decision_document(self, *, version_id: str, author: str) -> dict[str, Any]:
        documents = self.registry.effective_skills(version_id, author)
        baseline = self.registry.effective_skills("main", "team")
        script_path = "decision/decision.js"
        cases_path = "decision/cases.json"
        script = documents[script_path]
        cases = documents[cases_path]
        receipt = validate_artifact_set({script_path: script, cases_path: cases})
        diff_lines = list(difflib.unified_diff(
            baseline[script_path].splitlines(), script.splitlines(),
            fromfile="main/decision/decision.js",
            tofile=f"{author}/{version_id}/decision/decision.js",
            lineterm="",
        ))
        return {
            "version_id": version_id,
            "author": author,
            "script": script,
            "cases": cases,
            "diff_from_main": "\n".join(diff_lines),
            "changed_lines": sum(
                1 for line in diff_lines
                if line.startswith(("+", "-"))
                and not line.startswith(("+++", "---"))
            ),
            "test_receipt": receipt,
        }

    def save_decision_draft(
        self, *, script: str, cases: str, draft_id: str
    ) -> dict[str, Any]:
        settings = self.settings.load()
        author = self._local_author()
        main_sha = self.registry.main_version()["version_sha256"]
        files = {
            "decision/decision.js": script,
            "decision/cases.json": cases,
        }
        receipt = validate_artifact_set(files)
        root = self.registry.save_draft(
            author=author,
            draft_id=draft_id,
            files=files,
            base_main_sha=main_sha,
        )
        return {
            "draft_id": draft_id,
            "saved": True,
            "path": root.name,
            "files": sorted(files),
            "test_receipt": receipt,
        }

    def test_decision(self, *, script: str, cases: str) -> dict[str, Any]:
        receipt = validate_artifact_set({
            "decision/decision.js": script,
            "decision/cases.json": cases,
        })
        return {"test_receipt": receipt}

    def upload_skill_draft(self, *, draft_id: str, description: str) -> dict[str, Any]:
        settings = self.settings.load()
        author = str(settings.get("github_login", "")).strip()
        if not author:
            raise LabServiceError("请先登录GitHub")
        if not settings.get("github_upload_allowed"):
            raise LabServiceError("该GitHub账号只有读取权限，不能上传Shadow版本")
        metadata, files = self.registry.load_draft(author=author, draft_id=draft_id)
        validate_artifact_set(files)
        changed_domains = {
            Path(path).parts[1] for path in files if path.startswith("skills/")
        }
        for domain in changed_domains:
            required = {
                f"skills/{domain}/SKILL.md",
                f"skills/{domain}/references/foundations.md",
                f"skills/{domain}/agents/openai.yaml",
            }
            if not required.issubset(files):
                raise LabServiceError("每个上传领域必须包含分析方法、研究依据和角色卡")
        decision_paths = {"decision/decision.js", "decision/cases.json"}
        if decision_paths.intersection(files) and not decision_paths.issubset(files):
            raise LabServiceError("决策规则与固定测试必须一起上传")
        manifest = SkillVersionManifest.create(
            version_id=draft_id, author=author,
            base_main_sha=metadata["base_main_sha"], files=files,
            description=description,
        )
        return self._github_client(require_token=True).upload_version(
            login=author, manifest=manifest, files=files
        )

    def selected_model_profile(
        self, profile_id: str = '', model: str = '', *, verify: bool = False
    ) -> ModelProfile:
        profile = self.settings.model_profile(profile_id or None)
        if not model:
            return profile
        saved_model = profile.model
        profile = ModelProfile.from_dict({**profile.public_dict(), 'model': model})
        require_explicit_model(profile)
        if verify and profile.model != saved_model:
            from .model_catalog import local_model_catalog, api_model_catalog
            catalog = (local_model_catalog(profile.protocol) if uses_local_subscription(profile)
                       else api_model_catalog(profile.public_dict(), self.connection_secret(profile.public_dict(), '')))
            if profile.model not in {row['id'] for row in catalog['models']}:
                raise LabServiceError('所选型号不在此连接的可选模型中，请刷新后重新选择。')
        return profile

    def estimate_batch(
        self, selections: list[dict[str, str]], model_profile_id: str = "", model: str = ""
    ) -> dict[str, Any]:
        variants = self._resolve_variants(selections)
        settings = self.settings.load()
        model_profile = self.selected_model_profile(model_profile_id, model)
        data_profile = DataProfile.from_dict(settings["data_profile"])
        unique_domain_documents = set()
        for variant in variants:
            documents = self.registry.effective_skills(variant.version_id, variant.author)
            for skill_name in SKILL_EXPLANATIONS:
                if skill_name == "daily-oracle":
                    continue
                package = {
                    path: documents[path]
                    for path in (
                        f"skills/{skill_name}/SKILL.md",
                        f"skills/{skill_name}/references/foundations.md",
                        f"skills/{skill_name}/agents/openai.yaml",
                    )
                }
                unique_domain_documents.add((skill_name, hashlib.sha256(
                    json.dumps(package, sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest()))
        unique_calls = len(unique_domain_documents)
        concurrent_slots = min(model_profile.max_concurrency, max(unique_calls, 1))
        maximum_wait_minutes = math.ceil(
            math.ceil(unique_calls / concurrent_slots) * self.settings.execution_policy().timeout_seconds
            * (1 + self.settings.execution_policy().transient_retries) / 60
        )
        available_domains = ["市场", "公司关系", "公司事件", "价量"]
        limited_domains = ["期权（波动结构可用，主动交易方向不可用）"]
        unavailable_domains = ["资金（缺少逐笔主动方与盘口深度）"]
        if data_profile.metadata_provider == "none":
            available_domains.remove("公司关系")
            limited_domains.append("公司关系（只有PIT行业资料）")
        return {
            "selected_versions": len(variants),
            "maximum_unique_model_calls": unique_calls,
            "maximum_model_wait_minutes": maximum_wait_minutes,
            "available_domains": available_domains,
            "limited_domains": limited_domains,
            "unavailable_domains": unavailable_domains,
            "note": "实际调用会因无数据领域和内容哈希缓存而减少。",
        }

    def _resolve_variants(self, selections: list[dict[str, str]]) -> list[VariantSelection]:
        available = {
            (str(row.get("author", "team")), str(row["version_id"])): row
            for row in self.registry.list_versions()
        }
        variants = []
        for selection in selections:
            key = (str(selection.get("author", "team")).lower(), str(selection.get("version_id", "")))
            if key not in available:
                raise LabServiceError(f"Skill version is not installed: {key[0]}/{key[1]}")
            variants.append(VariantSelection.from_registry_row(available[key]))
        return variants

    @guarded_method
    def start_batch(
        self, *, selections: list[dict[str, str]], model_profile_id: str = "", model: str = ""
    ) -> dict[str, Any]:
        self._require_today_available()
        variants = self._resolve_variants(selections)
        profile = self.selected_model_profile(model_profile_id, model, verify=True)
        require_explicit_model(profile)
        secret = "" if uses_local_subscription(profile) else (self.settings.get_model_secret(profile.profile_id) or "")
        if not secret and not uses_local_subscription(profile):
            raise LabServiceError("selected model credential is unavailable")
        job_identity = sha256_payload({
            "date": datetime.now(ET).date().isoformat(),
            "variants": sorted(variant.identity() for variant in variants),
            "profile": profile.identity(),
        })[:16]
        job_id = f"job-{job_identity}"
        lock_root = self.paths.research_root / 'jobs'
        lock_root.mkdir(parents=True, exist_ok=True)
        task_lock = FileLock(str(lock_root / (job_id + '.lock')), thread_local=False)
        try:
            task_lock.acquire(timeout=0)
        except LockTimeout:
            saved = lock_root / (job_id + '.json')
            return json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {
                'job_id': job_id, 'status': 'running', 'message': '已有任务正在运行',
            }
        with self.jobs_lock:
            existing = self.jobs.get(job_id)
            if existing and existing.get("status") in {"queued", "running"}:
                task_lock.release()
                return dict(existing)
            self.jobs[job_id] = {
                "job_id": job_id, "status": "queued", "started_at_et": None,
                "execution_lock_protocol": 1,
                "queued_at_et": datetime.now(ET).isoformat(),
                "completed_at_et": None, "message": "等待开始",
                "model_profile_id": profile.profile_id,
                "model": profile.model,
                "variant_progress": {f'{v.author}/{v.version_id}': 'queued' for v in variants},
            }
        thread = threading.Thread(
            target=self._run_batch_job,
            kwargs={
                "job_id": job_id, "variants": variants,
                "profile": profile, "secret": secret,
                "task_lock": task_lock,
            },
            daemon=True,
            name=f"shaq-research-{job_identity}",
        )
        self._start_prediction_thread(thread, task_lock, job_id)
        return dict(self.jobs[job_id])

    def _start_prediction_thread(self, thread, task_lock, job_id):
        try:
            start_guarded_thread(self.paths, thread)
        except Exception as exc:
            try:
                self._set_job(job_id, status='failed',
                    completed_at_et=datetime.now(ET).isoformat(),
                    message='分析未能启动，请稍后继续未完成分析',
                    error_type=type(exc).__name__,
                    variant_progress={key: value if value == 'complete' else 'failed'
                        for key, value in self.jobs[job_id].get('variant_progress', {}).items()})
            finally:
                task_lock.release()
            raise

    def _run_batch_job(
        self, *, job_id: str, variants: list[VariantSelection],
        profile: ModelProfile, secret: str, task_lock=None, resume_batch_id: str = '',
        resume_evidence=None,
    ) -> None:
        try:
            self._set_job(job_id, status="running", started_at_et=datetime.now(ET).isoformat(),
                          message="正在恢复原批次分析" if resume_batch_id else "正在冻结共享证据")
            event_log = ResearchProgressLog(self.paths.research_root / 'jobs' / f'{job_id}-research.jsonl')
            def observe(**event):
                if event.get('batch_id'):
                    self._set_job(job_id, batch_id=event['batch_id'])
                return event_log.append(**event)
            settings = self.settings.load()
            evidence = resume_evidence if resume_batch_id else self._today_evidence(
                profile=DataProfile.from_dict(settings["data_profile"]),
                sec_identity=str(settings["sec_identity"]),
                variants=variants,
                observer=observe,
                openbb_api_key=(self.settings.get_openbb_secret() or "") if "openbb-rest" in (
                    settings["data_profile"].get("market_provider"), settings["data_profile"].get("event_provider"),
                    settings["data_profile"].get("metadata_provider"),
                ) else "",
            )
            self._set_job(job_id, message="正在运行所选Skill版本")
            integration = json.loads(
                (self.paths.package_root / "config/integration.json").read_text(encoding="utf-8")
            )
            runner = ResearchBatchRunner(
                batches_root=self.paths.batches_root,
                cache_root=self.paths.research_root / "cache/model_calls",
                registry=self.registry, integration_policy=integration,
            )
            run = runner.resume if resume_batch_id else runner.run
            result = run(
                evidence=evidence, profile=profile, secret=secret,
                **({'batch_id': resume_batch_id} if resume_batch_id else {'variants': variants}),
                execution_policy=self.settings.execution_policy(),
                progress=lambda key, status: self._variant_progress(job_id, key, status),
                observer=observe,
            )
            completed = result["status"]["all_variants_completed"]
            published = set(result['status'].get('completed_variants', []))
            variant_errors = {**result['status'].get('failed_variants', {}),
                              **result['status'].get('incomplete_variants', {})}
            completed_count = len(published - variant_errors.keys())
            for key in result['status'].get('incomplete_variants', {}):
                self._variant_progress(job_id, key, 'partial_failure')
            final_status = 'complete' if completed else ('partial_failure' if published else 'failed')
            self._set_job(
                job_id, status=final_status,
                completed_at_et=datetime.now(ET).isoformat(),
                message=("所选版本已完成" if completed else
                         f"{completed_count} 个版本完成，{len(variant_errors)} 个未完成；可继续未完成分析"),
                batch_id=result["status"]["batch_id"],
                completed_variant_count=completed_count,
                failed_variant_count=len(variant_errors),
                variant_errors=variant_errors,
            )
            # Research completion and historical settlement are separate jobs.
            # Never make a finished model wait on Yahoo or turn it into failure.
            try:
                label_refresh = self.start_result_refresh(manual=False)
            except Exception as exc:
                label_refresh = {'status': 'failed', 'scope': 'result_refresh',
                                 'error_type': type(exc).__name__,
                                 'message': '价格更新未启动，分析结果已保存。'}
            try:
                self._set_job(job_id, label_refresh=label_refresh)
            except Exception:
                # Optional maintenance metadata cannot invalidate saved research.
                pass
        except Exception as exc:
            try:
                self._set_job(
                    job_id, status="failed", completed_at_et=datetime.now(ET).isoformat(),
                    message=str(exc), error_type=type(exc).__name__,
                    error_diagnostic=getattr(exc, 'diagnostic', {}),
                )
            except Exception as persistence_error:
                # _set_job updates memory first. Even a parent disk failure must
                # leave a terminal UI state and release the owned job lock.
                with self.jobs_lock:
                    self.jobs[job_id]['persistence_error'] = type(persistence_error).__name__
        finally:
            if task_lock is not None:
                task_lock.release()

    def resume_batch(self, batch_id: str) -> dict[str, Any]:
        """Explicit original-batch recovery; never invoke today's data collection."""
        if Path(batch_id).name != batch_id or not batch_id.startswith('LAB-'):
            raise LabServiceError('invalid batch identity')
        root = self.paths.batches_root / batch_id
        manifest = json.loads((root / 'batch_manifest.json').read_text(encoding='utf-8'))
        identity = manifest['batch_identity']
        if manifest.get('batch_identity_sha256') != sha256_payload(identity):
            raise LabServiceError('original batch manifest hash mismatch')
        candidates = self.settings.load().get('model_profiles', [])
        if manifest.get('model_profile'):
            candidates = [manifest['model_profile'], *candidates]
        profile = next((ModelProfile.from_dict(row) for row in candidates
                        if ModelProfile.from_dict(row).identity() == identity['model_profile_hash']), None)
        if profile is None:
            raise LabServiceError('找不到原批次模型配置；不能换模型续跑')
        secret = '' if uses_local_subscription(profile) else (self.settings.get_model_secret(profile.profile_id) or '')
        if not secret and not uses_local_subscription(profile):
            raise LabServiceError('原批次模型凭据不可用')
        evidence_root = self.dashboard._find_evidence(identity['evidence_hash'])
        if evidence_root is None:
            raise LabServiceError('原批次冻结证据不可用；不会重新采集替代')
        from .research_batch import load_frozen_evidence
        evidence = load_frozen_evidence(evidence_root)
        variants = []
        for key in identity.get('skill_snapshot_sha256s', {}):
            author, version_id = key.split('/', 1)
            from .research_batch import _safe_name
            value = json.loads((root / 'skills' / f'{_safe_name(author)}--{_safe_name(version_id)}.json').read_text(encoding='utf-8'))
            variants.append(VariantSelection(**value['variant']))
        job_id = 'resume-' + batch_id
        job_root = self.paths.research_root / 'jobs'
        job_root.mkdir(parents=True, exist_ok=True)
        task_lock = FileLock(str(job_root / (job_id + '.lock')), thread_local=False)
        try:
            task_lock.acquire(timeout=0)
        except LockTimeout:
            return {'job_id': job_id, 'batch_id': batch_id, 'status': 'running', 'message': '原批次正在恢复'}
        try:
            saved_status = json.loads((root / 'batch_status.json').read_text(encoding='utf-8'))
            completed = (set(saved_status.get('completed_variants', []))
                         - saved_status.get('incomplete_variants', {}).keys())
            self._set_job(job_id, batch_id=batch_id, status='queued',
                execution_lock_protocol=1,
                message='已恢复，正在继续未完成分析',
                model_profile_id=profile.profile_id,
                model=profile.model,
                queued_at_et=datetime.now(ET).isoformat(),
                started_at_et=datetime.now(ET).isoformat(), completed_at_et=None,
                variant_errors={},
                variant_progress={f'{v.author}/{v.version_id}':
                    'complete' if f'{v.author}/{v.version_id}' in completed else 'queued' for v in variants})
        except Exception:
            task_lock.release()
            raise
        thread = threading.Thread(target=self._run_batch_job, kwargs={
            'job_id': job_id, 'variants': variants, 'profile': profile, 'secret': secret,
            'task_lock': task_lock, 'resume_batch_id': batch_id, 'resume_evidence': evidence},
            daemon=True, name='shaq-resume')
        self._start_prediction_thread(thread, task_lock, job_id)
        return dict(self.jobs[job_id])

    def _variant_progress(self, job_id, key, status):
        with self.jobs_lock:
            progress = dict(self.jobs[job_id].get('variant_progress', {}))
            progress[key] = status
            self.jobs[job_id]['variant_progress'] = progress
        self._set_job(job_id)

    def _today_evidence(
        self, *, profile: DataProfile, sec_identity: str, openbb_api_key: str = "", variants=None,
        observer=None,
    ):
        now = self._require_today_available()
        from .module_rules import default_rule
        screening_rules = {}
        for variant in variants or []:
            docs = self.registry.effective_skills(variant.version_id, variant.author)
            script = docs.get("modules/screening/compute.js", default_rule("screening"))
            screening_rules[sha256_payload(script)] = script
        date_text = now.date().isoformat()
        locator_root = self.paths.research_root / "evidence_sessions"
        locator_root.mkdir(parents=True, exist_ok=True)
        locator = locator_root / f"{date_text}-{profile.identity()[:12]}-{sha256_payload(screening_rules)[:12]}.json"
        if locator.is_file():
            value = json.loads(locator.read_text(encoding="utf-8"))
            evidence = load_frozen_evidence(
                self.paths.research_root / "evidence" / value["evidence_hash"]
            )
            validate_today_evidence(evidence, now)
            return evidence
        staging_root = self.paths.research_root / "evidence_staging"
        staging_root.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=f"{date_text}-", dir=staging_root)) / "evidence"
        try:
            from .settings import SettingsError
            from .research_progress import safe_observe
            alpaca_credentials = None
            if profile.alpaca_premarket_enabled or profile.alpaca_orderflow_enabled:
                try:
                    alpaca_credentials = self.settings.get_alpaca_credentials()
                except SettingsError as exc:
                    # Supplementary credentials must not discard otherwise valid
                    # market data. The collectors keep these domains unavailable.
                    alpaca_credentials = ('', '')
                    safe_observe(observer, stage='data_preparation', component='alpaca_connection',
                        source='alpaca', status='failed', completed=0, total=1, message=str(exc))
            marketdata_token = ''
            if profile.marketdata_options_enabled:
                try:
                    marketdata_token = self.settings.get_marketdata_token()
                except SettingsError as exc:
                    safe_observe(observer, stage='data_preparation', component='marketdata_connection',
                        source='marketdata', status='failed', completed=0, total=1, message=str(exc))
            evidence = collect_research_evidence(
                root=temporary, package_root=self.paths.package_root,
                profile=profile, sec_identity=sec_identity,
                openbb_api_key=openbb_api_key,
                alpaca_credentials=alpaca_credentials,
                marketdata_token=marketdata_token,
                screening_rules=screening_rules or None,
                history_cache_root=self.paths.research_root / "cache/daily_bars",
                allow_replay=False,
                observer=observer,
            )
            validate_today_evidence(evidence, datetime.now(ET))
            destination = self.paths.research_root / "evidence" / evidence.manifest["evidence_hash"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                load_frozen_evidence(destination)
                shutil.rmtree(temporary.parent, ignore_errors=True)
            else:
                temporary.replace(destination)
                temporary.parent.rmdir()
            _atomic_json(locator, {
                "schema_version": 1, "trade_date": date_text,
                "data_profile_sha256": profile.identity(),
                "evidence_hash": evidence.manifest["evidence_hash"],
            })
            return load_frozen_evidence(destination)
        except Exception:
            shutil.rmtree(temporary.parent, ignore_errors=True)
            raise

    def _require_today_available(self):
        now = datetime.now(ET)
        status = today_collection_status(now)
        if not status['today_available']:
            raise LabServiceError(status['today_message'])
        return now

    def _set_job(self, job_id: str, **updates: Any) -> None:
        with self.jobs_lock:
            self.jobs[job_id] = {**self.jobs.get(job_id, {"job_id": job_id}), **updates}
            job = dict(self.jobs[job_id])
        jobs_root = self.paths.research_root / "jobs"
        _atomic_json(jobs_root / f"{job_id}.json", job)

    def history_linked_versions(self):
        from .history_methods import equivalent_method_documents
        from .research_dashboard import _verified_skill_snapshot
        versions = self.registry.selectable_versions()
        documents = [(row, self.registry.effective_skills(row['version_id'], row['author']))
                     for row in versions]
        for path in self.paths.batches_root.glob('*/skills/*.json'):
            try:
                snapshot = _verified_skill_snapshot(path)
                variant = snapshot['variant']
                key = f"{variant['author']}/{variant['version_id']}"
                matches = [row for row, docs in documents
                           if equivalent_method_documents(snapshot['documents'], docs)]
                if len(matches) == 1:
                    aliases = matches[0].setdefault('history_keys', [])
                    if key not in aliases:
                        aliases.append(key)
            except (ValueError, KeyError, OSError):
                continue
        return versions

    def job_statuses(self, *, batch_id: str | None = None,
                     include_historical_progress: bool = True) -> list[dict[str, Any]]:
        from .job_corrections import corrected_status, observed_job_status
        from .research_progress import summarize_job
        stored = {}
        jobs_root = self.paths.research_root / "jobs"
        if jobs_root.is_dir():
            for path in [*jobs_root.glob("job-*.json"), *jobs_root.glob("resume-LAB-*.json")]:
                try:
                    row = json.loads(path.read_text(encoding="utf-8"))
                    if path.name.startswith('resume-') and (
                        not re.fullmatch(r'resume-LAB-[A-Za-z0-9_-]+', path.stem)
                        or row.get('job_id') != path.stem
                        or row.get('batch_id') != path.stem.removeprefix('resume-')
                    ):
                        continue
                    stored[str(row["job_id"])] = row
                except Exception:
                    continue
        with self.jobs_lock:
            stored.update({key: dict(value) for key, value in self.jobs.items()})
        if batch_id is not None:
            stored = {key: row for key, row in stored.items() if row.get('batch_id') == batch_id}
        today = datetime.now(ET).date()
        for job_id, row in stored.items():
            row = observed_job_status(self.paths.research_root, corrected_status(self.paths.research_root, row))
            if (not row.get('model') and row.get('model_profile_id')
                    and re.fullmatch(r'LAB-[A-Za-z0-9_-]+', str(row.get('batch_id', '')))):
                # Legacy jobs can identify their model from the verified frozen batch,
                # never from a connection whose saved model may since have changed.
                try:
                    manifest = json.loads((self.paths.batches_root / row['batch_id'] / 'batch_manifest.json').read_text(encoding='utf-8'))
                    identity = manifest['batch_identity']
                    profile = ModelProfile.from_dict(manifest['model_profile'])
                    if (manifest.get('batch_id') == row['batch_id']
                            and manifest['batch_identity_sha256'] == sha256_payload(identity)
                            and profile.identity() == identity['model_profile_hash']
                            and profile.profile_id == row.get('model_profile_id')):
                        row = {**row, 'model': profile.model}
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            stored[job_id] = row
            try:
                started = datetime.fromisoformat(row.get('started_at_et', ''))
                current = started.tzinfo is None or started.astimezone(ET).date() == today
            except (TypeError, ValueError):
                current = True
            if (not include_historical_progress and batch_id is None and not current
                    and row.get('status') not in {'queued', 'running'}):
                # The workbench shows today's progress. Historical replay asks
                # for its batch explicitly and still reads every original event.
                continue
            row["research_progress"] = ResearchProgressLog(
                self.paths.research_root / "jobs" / f"{job_id}-research.jsonl"
            ).read_display()
            row['progress_summary'] = summarize_job(row)
        return sorted(stored.values(), key=lambda row: str(row.get("started_at_et") or ""), reverse=True)

    def correct_interrupted_job(self, *, job_id: str, trade_date: str,
                                job_sha256: str, automatic_run_sha256: str):
        from .job_corrections import append_correction
        return append_correction(self.paths.research_root, job_id=job_id,
            trade_date=trade_date, job_sha256=job_sha256,
            automatic_run_sha256=automatic_run_sha256)

    def batch_detail(self, batch_id: str, include_accounts: bool = True) -> dict[str, Any]:
        detail = self.dashboard.batch_detail(batch_id)
        if include_accounts:
            accounts = self.dashboard.overview()['virtual_accounts']
            detail['virtual_accounts'] = dict(accounts, results=[r for r in accounts['results'] if r['batch_id'] == batch_id])
        detail["research_progress"] = [
            event for job in self.job_statuses(batch_id=batch_id)
            for event in job.get("research_progress", []) if event.get("batch_id") == batch_id
        ]
        return detail
