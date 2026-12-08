from __future__ import annotations

import html
import hashlib
import json
import sqlite3
import threading
from copy import deepcopy
from collections import OrderedDict
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .hashing import sha256_payload, file_revision
from .research_batch import ResearchBatchError, load_frozen_evidence
from .research_timing import assess_timing, decision_order


class ResearchDashboardError(ValueError):
    """The disposable research index does not match its immutable source files."""


def display_model(variant, calls, annotation=None):
    """Display metadata only; never change frozen model/account identity."""
    def known(value):
        return isinstance(value, str) and value.strip().lower() not in {
            '', 'subscription-default', 'default', 'unknown', '未记录模型', '已记录模型'}
    keys = {item.get('cache_key') for item in variant.get('model_call_audits', [])}
    own = [call for call in calls if call.get('cache_key') in keys]
    for field, source in [('response_model', 'provider'), ('requested_model', 'requested')]:
        names = list(dict.fromkeys(call[field] for call in own if known(call.get(field))))
        if names:
            return {'name': ' / '.join(names), 'source': source}
    if known(variant.get('model_name')):
        return {'name': variant['model_name'], 'source': 'requested'}
    if annotation and annotation.get('source') == 'user_confirmation' and known(annotation.get('model')):
        return {'name': annotation['model'], 'source': 'user_confirmation'}
    return {'name': '', 'source': 'unknown'}


def _read(path: Path, fallback: Any = None) -> Any:
    if not path.is_file():
        return fallback
    return json.loads(path.read_text(encoding="utf-8"))


def _verified_variant(path: Path) -> dict[str, Any]:
    value = _read(path, {})
    if not isinstance(value, dict) or not value:
        raise ResearchDashboardError("variant result is missing")
    declared = value.get("variant_result_sha256")
    unsigned = {key: item for key, item in value.items() if key != "variant_result_sha256"}
    if declared != sha256_payload(unsigned):
        raise ResearchDashboardError("variant result hash mismatch")
    return value


def _verified_labels(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"labels": {}}
    value = _read(path, {})
    declared = value.get("labels_sha256") if isinstance(value, dict) else None
    unsigned = {key: item for key, item in value.items() if key != "labels_sha256"}
    if not declared or declared != sha256_payload(unsigned):
        raise ResearchDashboardError("research labels hash mismatch")
    return value


def _verified_skill_snapshot(path: Path) -> dict[str, Any]:
    value = _read(path, {})
    declared = value.get("skill_snapshot_sha256") if isinstance(value, dict) else None
    unsigned = {
        key: item for key, item in value.items()
        if key != "skill_snapshot_sha256"
    } if isinstance(value, dict) else {}
    if not declared or declared != sha256_payload(unsigned):
        raise ResearchDashboardError("Skill snapshot hash mismatch")
    documents = value.get("documents")
    hashes = value.get("document_sha256")
    if not isinstance(documents, dict) or not isinstance(hashes, dict) or set(documents) != set(hashes):
        raise ResearchDashboardError("Skill snapshot document list is invalid")
    for name, content in documents.items():
        if not isinstance(content, str) or hashlib.sha256(
            content.encode("utf-8")
        ).hexdigest() != hashes[name]:
            raise ResearchDashboardError("Skill snapshot document hash mismatch")
    return value


def _verified_model_call(path: Path) -> dict[str, Any]:
    value = _read(path, {})
    if not isinstance(value, dict) or value.get("cache_key") != path.stem:
        raise ResearchDashboardError("model call identity mismatch")
    declared = value.get("cache_document_sha256")
    unsigned = {
        key: item for key, item in value.items()
        if key != "cache_document_sha256"
    }
    if not declared or declared != sha256_payload(unsigned):
        raise ResearchDashboardError("model call document hash mismatch")
    if not isinstance(value.get("prompt"), str) or not isinstance(value.get("schema"), dict):
        raise ResearchDashboardError("model call exact input is missing")
    key_document = value.get("key_document", {})
    if set(key_document) != {
        "cache_schema_version", "profile_sha256", "prompt_sha256", "schema_sha256"
    } or key_document.get("cache_schema_version") != 2:
        raise ResearchDashboardError("model call content key is unsupported")
    if key_document.get("prompt_sha256") != hashlib.sha256(
        value["prompt"].encode("utf-8")
    ).hexdigest():
        raise ResearchDashboardError("model call prompt hash mismatch")
    if key_document.get("schema_sha256") != sha256_payload(value["schema"]):
        raise ResearchDashboardError("model call schema hash mismatch")
    if sha256_payload(key_document) != value["cache_key"]:
        raise ResearchDashboardError("model call content key mismatch")
    if sha256_payload(value.get("result")) != value.get("result_sha256"):
        raise ResearchDashboardError("model call result hash mismatch")
    if sha256_payload(value.get("audit")) != value.get("audit_sha256"):
        raise ResearchDashboardError("model call audit hash mismatch")
    audit = value.get("audit", {})
    from .model_execution import verified_request_prompt
    try:
        actual_prompt = verified_request_prompt(value)
    except ValueError as exc:
        raise ResearchDashboardError(str(exc)) from exc
    if (
        audit.get("profile_sha256") != key_document.get("profile_sha256")
        or audit.get("prompt_sha256") != hashlib.sha256(actual_prompt.encode('utf-8')).hexdigest()
        or audit.get("schema_sha256") != key_document.get("schema_sha256")
        or audit.get("output_sha256") != value.get("result_sha256")
    ):
        raise ResearchDashboardError("model call audit differs from its frozen payload")
    return value


def _verified_batch_manifest(value: dict[str, Any], batch_id: str) -> dict[str, Any]:
    if value.get("schema_version") != 2 or value.get("batch_id") != batch_id:
        raise ResearchDashboardError("batch manifest is missing or unsupported")
    identity = value.get("batch_identity")
    if not isinstance(identity, dict) or value.get("batch_identity_sha256") != sha256_payload(identity):
        raise ResearchDashboardError("batch identity hash mismatch")
    if value.get("skill_snapshot_sha256s") != identity.get("skill_snapshot_sha256s"):
        raise ResearchDashboardError("batch Skill identity mismatch")
    return value


def _verified_batch_status(value: dict[str, Any], batch_id: str) -> dict[str, Any]:
    if not value:
        return {}
    if value.get("schema_version") != 2 or value.get("batch_id") != batch_id:
        raise ResearchDashboardError("batch status identity mismatch")
    declared = value.get("batch_status_sha256")
    unsigned = {
        key: item for key, item in value.items()
        if key != "batch_status_sha256"
    }
    if not declared or declared != sha256_payload(unsigned):
        raise ResearchDashboardError("batch status hash mismatch")
    return value


class ResearchDashboardIndex:
    """SQLite is only a view; immutable batch files remain the source of truth."""

    def __init__(self, *, batches_root: Path, database: Path, cache_capacity: int = 64) -> None:
        self.batches_root = batches_root.resolve()
        self.database = database.resolve()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._detail_cache = OrderedDict()
        self._cache_capacity = cache_capacity
        self._cache_guard = threading.Lock()
        self._detail_locks = {}
        from .minute_settlements import MINUTE_NAMESPACE, MinuteStore
        self._minute_store = MinuteStore(self.batches_root.parent / MINUTE_NAMESPACE)

    def _detail_signature(self, batch_id):
        """Reuse verified data only while every dependency is unchanged.

        Platform-aware file revisions detect same-size edits with restored mtime
        and atomic replacements. This disposable display cache is not a
        replacement for hashes: any changed dependency gets full verification.
        """
        root = self.batches_root / batch_id
        manifest = _read(root / 'batch_manifest.json', {})
        evidence = self._find_evidence(manifest.get('batch_identity', {}).get('evidence_hash', ''))
        paths = list(root.rglob('*.json'))
        if evidence:
            paths.extend(p for p in evidence.rglob('*') if p.is_file())
        for folder in ('model_annotations', 'model_identity_links'):
            paths.extend((self.batches_root.parent / folder).glob('*.json'))
        # Model identity links may authenticate anchors in other batches.
        paths.extend(self.batches_root.glob('*/variants/*/variant_result.json'))
        stamps = []
        for path in sorted(set(paths)):
            stamps.append(file_revision(path))
        # Keep one bounded token per verified detail instead of retaining every
        # dependency's path/stat tuple in the LRU. JSON boundaries preserve the
        # exact ordered fields; ASCII escaping also supports POSIX byte names.
        encoded = json.dumps(stamps, ensure_ascii=True, separators=(',', ':'),
                             allow_nan=False).encode('ascii')
        return hashlib.sha256(encoded).hexdigest()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS research_batches (
              batch_id TEXT PRIMARY KEY,
              trade_date TEXT NOT NULL,
              cutoff_status TEXT NOT NULL,
              evidence_hash TEXT NOT NULL,
              candidate_count INTEGER NOT NULL,
              completed_variant_count INTEGER NOT NULL,
              failed_variant_count INTEGER NOT NULL,
              source_valid INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS research_variants (
              batch_id TEXT NOT NULL,
              variant_key TEXT NOT NULL,
              label TEXT NOT NULL,
              result_sha256 TEXT NOT NULL,
              prediction_count INTEGER NOT NULL,
              PRIMARY KEY (batch_id, variant_key)
            );
            CREATE TABLE IF NOT EXISTS research_predictions (
              batch_id TEXT NOT NULL,
              variant_key TEXT NOT NULL,
              symbol TEXT NOT NULL,
              direction TEXT NOT NULL,
              actual_direction TEXT,
              correct INTEGER,
              PRIMARY KEY (batch_id, variant_key, symbol)
            );
            """
        )
        return connection

    def rebuild(self) -> dict[str, Any]:
        self.batches_root.mkdir(parents=True, exist_ok=True)
        batches, variants, predictions = [], [], []
        verified_details = {}
        # Hashing evidence may take seconds. Do it before acquiring SQLite's
        # write transaction so simultaneous refreshes do not block each other.
        for root in sorted(self.batches_root.glob("LAB-*")):
            manifest = _read(root / "batch_manifest.json", {})
            status = _read(root / "batch_status.json", {})
            if not manifest or manifest.get("batch_id") != root.name:
                continue
            evidence_hash = str(manifest.get("batch_identity", {}).get("evidence_hash", ""))
            source_valid = False
            candidate_count = 0
            cutoff_status = "unknown"
            try:
                detail = self.batch_detail(root.name)
                verified_details[root.name] = detail
                source_valid = True
                candidate_count = len(detail["evidence"].get("candidates", []))
                cutoff_status = str(detail["evidence"].get("cutoff_status", "unknown"))
            except (ResearchDashboardError, ResearchBatchError, OSError, json.JSONDecodeError):
                source_valid = False
            completed = status.get("completed_variants", [])
            failed = status.get("failed_variants", {})
            batches.append(
                (
                    root.name, root.name[4:14], cutoff_status, evidence_hash,
                    candidate_count, len(completed), len(failed), 1 if source_valid else 0,
                ),
            )
            if not source_valid:
                continue
            try:
                labels = _verified_labels(root / "labels.json").get("labels", {})
            except ResearchDashboardError:
                labels = {}
            for path in sorted((root / "variants").glob("*/variant_result.json")):
                try:
                    result = _verified_variant(path)
                except ResearchDashboardError:
                    continue
                variant = result["variant"]
                key = f"{variant['author']}/{variant['version_id']}"
                variants.append(
                    (
                        root.name, key, variant["label"], result["variant_result_sha256"],
                        len(result.get("predictions", [])),
                    ),
                )
                for prediction in result.get("predictions", []):
                    symbol = prediction["symbol"]
                    label = labels.get(symbol, {})
                    actual = label.get("actual_direction") if label.get("status") in {
                        "provisional", "final"
                    } else None
                    correct = None
                    if actual in {"bullish", "bearish", "neutral"}:
                        correct = 1 if actual == prediction["direction"] else 0
                    predictions.append((root.name, key, symbol, prediction["direction"], actual, correct))
        with closing(self._connect()) as connection:
            connection.execute("DELETE FROM research_predictions")
            connection.execute("DELETE FROM research_variants")
            connection.execute("DELETE FROM research_batches")
            connection.executemany("INSERT INTO research_batches VALUES (?, ?, ?, ?, ?, ?, ?, ?)", batches)
            connection.executemany("INSERT INTO research_variants VALUES (?, ?, ?, ?, ?)", variants)
            connection.executemany("INSERT INTO research_predictions VALUES (?, ?, ?, ?, ?, ?)", predictions)
            # Capture the index before another refresh can replace its rows.
            # The returned details were verified for exactly this transaction.
            batches = [dict(row) for row in connection.execute(
                "SELECT * FROM research_batches ORDER BY trade_date DESC, batch_id DESC"
            )]
            versions = [dict(row) for row in connection.execute(
                "SELECT variant_key, label, COUNT(DISTINCT batch_id) AS batches, "
                "COUNT(*) FILTER (WHERE prediction_count > 0) AS nonempty_batches, "
                "SUM(prediction_count) AS predictions FROM research_variants "
                "GROUP BY variant_key, label ORDER BY label"
            )]
            performance = [dict(row) for row in connection.execute(
                "SELECT variant_key, COUNT(correct) AS evaluated, "
                "COALESCE(SUM(correct), 0) AS correct FROM research_predictions "
                "GROUP BY variant_key ORDER BY variant_key"
            )]
            connection.commit()
        return dict(batches=batches, versions=versions, performance=performance,
                    verified_details=verified_details)

    def _find_evidence(self, evidence_hash: str) -> Path | None:
        if not evidence_hash:
            return None
        evidence_root = self.batches_root.parent / "evidence" / evidence_hash
        if evidence_root.is_dir():
            return evidence_root
        for path in self.batches_root.parent.glob("evidence-*/*"):
            manifest = _read(path / "evidence_manifest.json", {})
            if manifest.get("evidence_hash") == evidence_hash:
                return path
        return None

    def cached_overview(self) -> dict[str, Any]:
        """Last rendered view for startup only; never an input to settlement.

        It remains explicitly stale until overview() revalidates the sources.
        Reading it does not enumerate evidence or open model-call documents.
        """
        try:
            saved = _read(self.database.with_suffix('.overview.json'), {})
            dashboard = saved.get('dashboard')
            if (saved.get('schema_version') != 1 or not isinstance(dashboard, dict)
                    or saved.get('sha256') != sha256_payload(dashboard)
                    or not isinstance(dashboard.get('daily_results'), list)
                    or not isinstance(dashboard.get('virtual_accounts'), dict)):
                return {'loading': True}
            return dict(dashboard, loading=True, cached=True)
        except (OSError, ValueError, TypeError, AttributeError):
            return {'loading': True}

    def _settlement_check_signature(self):
        root = self.batches_root.parent
        # Keep a conservative set of candidates, not a cached financial view.
        # With all sources initially valid, raw corruption can only REMOVE an
        # account row. One exception: it can reveal a hidden predecessor. Watch
        # all evidence on dates with hidden rows so that exception is immediate.
        # Result, Skill, model-call and completion changes are always watched.
        paths = set(self.batches_root.rglob('*.json'))
        paths.update(self._minute_store.root.glob('*/observations/*.json'))
        for folder in ('model_annotations', 'model_identity_links',
                       'entry_exceptions', 'hidden_history'):
            paths.update((root / folder).glob('*.json'))
        hidden_dates = {_read(path, {}).get('batch_id', '')[4:14]
                        for path in (root / 'hidden_history').glob('*.json')}
        evidence_roots = set()
        for day in hidden_dates:
            for manifest_path in self.batches_root.glob(f'LAB-{day}*/batch_manifest.json'):
                manifest = _read(manifest_path, {})
                evidence = self._find_evidence(manifest.get('batch_identity', {}).get('evidence_hash', ''))
                if evidence:
                    evidence_roots.add(evidence)
        for evidence in evidence_roots:
            paths.update(path for path in evidence.rglob('*') if path.is_file())
        return sha256_payload([file_revision(path) for path in sorted(paths)])

    def settlement_check_rows(self):
        """Reuse due metadata while its completion inputs are unchanged.

        Only dates and completion flags are retained. The display snapshot is
        never read here, and a due operation still validates its actual inputs.
        This does not consume retries or manufacture a retrieval receipt.
        """
        signature = self._settlement_check_signature()
        path = self.database.with_suffix('.settlement-check.json')
        try:
            saved = _read(path, {})
            unsigned = {key: value for key, value in saved.items() if key != 'sha256'}
            if (saved.get('schema_version') == 2 and saved.get('sources') == signature
                    and isinstance(saved.get('rows'), list)
                    and saved.get('sha256') == sha256_payload(unsigned)):
                return saved['rows']
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        overview = self.overview()
        verified = self.account_rows(overview['daily_results'])
        rows = [{'trade_date': row['trade_date'],
                 'minute': {'status': row.get('minute', {}).get('status')},
                 'labels': {symbol: {'status': value.get('status')}
                            for symbol, value in row.get('labels', {}).items()}}
                for row in verified]
        # An invalid batch can become readable after its evidence is restored.
        # Do not retain a decision which omitted such a batch.
        all_valid = all(batch.get('source_valid') for batch in overview.get('batches', []))
        if all_valid and signature == self._settlement_check_signature():
            from .settings import _atomic_json
            saved = dict(schema_version=2, sources=signature, rows=rows)
            try:
                _atomic_json(path, dict(saved, sha256=sha256_payload(saved)),
                             retry_windows_readers=True)
            except OSError:
                pass  # Losing a disposable scheduling cache only costs a recheck.
        return rows

    def overview(self) -> dict[str, Any]:
        snapshot = self.rebuild()
        batches, versions, performance, verified_details = (
            snapshot[key] for key in ('batches', 'versions', 'performance', 'verified_details'))
        if any(not batch['source_valid'] for batch in batches):
            try:
                self.database.with_suffix('.settlement-check.json').unlink(missing_ok=True)
            except OSError:
                pass
        latest = None
        for row in batches:
            if not row["source_valid"]:
                continue
            try:
                latest = verified_details[row['batch_id']]
                break
            except (ResearchDashboardError, ResearchBatchError):
                continue
        daily_results = self._daily_results(batches, verified_details=verified_details)
        from .virtual_accounts import AccountStore
        accounts = AccountStore(self.batches_root.parent / 'virtual_accounts').view(
            self.account_rows(daily_results))
        displayed = {(r['batch_id'], r['variant_key']): r.get('model', '') for r in daily_results}
        for row in accounts.get('results', []):
            name = displayed.get((row.get('batch_id'), row.get('variant_key')))
            if name:
                row['model'] = name
        result = {
            "generated_at_et": datetime.now(ZoneInfo("America/New_York")).isoformat(),
            "batches": batches, "versions": versions, "performance": performance,
            "latest": latest, "daily_results": daily_results, "virtual_accounts": accounts,
        }
        # Local presentation preference only. The settlement view and official
        # performance payload above remain unchanged for every caller.
        preference = _read(self.batches_root.parent / 'balance_preview.json', {})
        if isinstance(preference, dict) and preference.get('enabled') is True:
            from .balance_preview import project_saved_balances
            if accounts.get('rules'):
                result['balance_preview'] = project_saved_balances(accounts, daily_results)
        result['daily_results'] = [row for row in daily_results if not self._history_deleted(row)]
        # Persist only the display view. Full reports are loaded and verified
        # independently when opened; cached values never feed account rules.
        from .settings import _atomic_json
        snapshot = dict(result, latest=None)
        try:
            _atomic_json(self.database.with_suffix('.overview.json'), {
                'schema_version': 1, 'dashboard': snapshot, 'sha256': sha256_payload(snapshot),
            }, retry_windows_readers=True)
        except OSError:
            pass  # A disposable cache cannot make verified history unavailable.
        return result

    def _history_deleted(self, row):
        key = sha256_payload([row.get('batch_id'), row.get('variant_key'), row.get('variant_result_sha256')])
        marker = _read(self.batches_root.parent / 'hidden_history' / (key + '.json'), {})
        return (row.get('can_delete') is True and marker.get('result_sha256') == row.get('variant_result_sha256')
                and marker.get('batch_id') == row.get('batch_id') and marker.get('variant_key') == row.get('variant_key'))

    def delete_history_result(self, batch_id, variant_key, result_sha256):
        """Remove an obsolete display row, never shared evidence or its frozen record."""
        rows = self.overview()['daily_results']
        row = next((r for r in rows if r['batch_id'] == batch_id and r['variant_key'] == variant_key), None)
        if not row or row.get('can_delete') is not True or row.get('variant_result_sha256') != result_sha256:
            raise ResearchDashboardError('只能删除已被当天更新结果替代的旧记录；请刷新后重试')
        from .settings import _atomic_json
        marker = dict(batch_id=batch_id, variant_key=variant_key, result_sha256=result_sha256,
                      superseded_by=row['superseded_by'], deleted_at=datetime.now(ZoneInfo('UTC')).isoformat())
        key = sha256_payload([batch_id, variant_key, result_sha256])
        _atomic_json(self.batches_root.parent / 'hidden_history' / (key + '.json'), marker)
        return {'status': 'deleted', 'batch_id': batch_id, 'variant_key': variant_key}

    def account_rows(self, daily_results):
        """Join minute observations only at the execution/account boundary."""
        store = self._minute_store
        from .model_identity_links import read_model_links
        model_links = read_model_links(self.batches_root.parent)
        output = []
        for row in daily_results:
            if not row.get('series_key'):
                continue
            row = dict(row)
            if 'model_for_account' in row:
                row['model'] = row.pop('model_for_account')
            link = model_links.get(row.get('model_identity'))
            if link:
                row.update(account_model_identity=link['canonical_identity'], model=link['model'],
                           model_link_receipt_hash=link['receipt_hash'])
            symbols = [p['symbol'] for p in row['predictions']]
            identity = [row['batch_id'], row['variant_key'], row.get('variant_result_sha256')]
            path = self.batches_root.parent / 'entry_exceptions' / (sha256_payload(identity) + '.json')
            if path.is_file():
                try:
                    receipt = _read(path)
                    if [receipt.get('batch_id'), receipt.get('variant_key'), receipt.get('variant_result_sha256')] != identity:
                        raise ResearchDashboardError('Entry exception is bound to another frozen result')
                    minute = store.snapshot_with_entry_exception(row['trade_date'], symbols, receipt)
                except (ValueError, KeyError, TypeError) as exc:
                    minute = {'status': 'error', 'error': '单次行情例外校验失败：' + str(exc), 'records': {}}
            else:
                minute = store.snapshot(row['trade_date'], symbols)
            output.append(dict(row, minute=minute))
        return output

    def _daily_results(self, batches: list[dict[str, Any]], *,
                       verified_details: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Build the simple, comparable research replay view from immutable files.

        SQLite remains only an index.  This view deliberately uses official
        unadjusted open/close labels and one notional share; it never implies a
        broker fill or feeds any result back into a premarket decision.
        """
        chronological = sorted(batches, key=lambda row: (str(row["trade_date"]), str(row["batch_id"])))
        from .history_methods import method_document_identity
        details, latest_decision, timings = {}, {}, {}
        for batch in chronological:
            if not batch.get('source_valid'):
                continue
            try:
                detail = (verified_details[batch['batch_id']] if verified_details is not None
                          else self.batch_detail(batch['batch_id']))
            except (ResearchDashboardError, ResearchBatchError):
                continue
            details[batch['batch_id']] = detail
            for key, variant in detail.get('variants', {}).items():
                timing = assess_timing(detail['evidence'], variant.get('completed_at_et'),
                                       trade_date=batch['trade_date'],
                                       original_score_eligible=variant.get('score_eligible'))
                timings[(batch['batch_id'], key)] = timing
                if not timing['eligible']:
                    continue
                completed = variant.get('completed_at_et')
                if not completed:
                    continue
                documents = detail.get('skill_snapshots', {}).get(key, {}).get('documents', {})
                method_identity = method_document_identity(documents) or variant['variant'].get('version_sha256')
                identity = (batch['trade_date'], method_identity, variant.get('model_profile_sha256'))
                candidate = decision_order(completed, batch['batch_id'], key)
                if identity not in latest_decision or candidate > latest_decision[identity]:
                    latest_decision[identity] = candidate
        cumulative: dict[str, float] = {}
        scored_sessions: set[tuple[str, str]] = set()
        output: list[dict[str, Any]] = []
        for batch in chronological:
            if not batch.get("source_valid"):
                output.append({
                    "batch_id": batch["batch_id"], "trade_date": batch["trade_date"],
                    "variant_key": "engineering-failure", "label": "工程故障",
                    "predictions": [], "correct": 0, "incorrect": 0,
                    "daily_pnl": None, "cumulative_pnl": None,
                    "status": "engineering_failure", "cutoff_status": batch["cutoff_status"],
                })
                continue
            try:
                detail = details[str(batch["batch_id"])]
            except KeyError:
                continue
            labels = detail.get("labels", {}).get("labels", {})
            for key, variant in sorted(detail.get("variants", {}).items()):
                model_hash = str(variant.get("model_profile_sha256", ""))
                documents = detail.get('skill_snapshots', {}).get(key, {}).get('documents', {})
                method_identity = method_document_identity(documents) or variant.get('variant', {}).get('version_sha256')
                series_key = str(method_identity) + ":" + model_hash
                session_key = (str(batch["trade_date"]), series_key)
                timing = timings[(batch['batch_id'], key)]
                source_eligible = timing['eligible']
                identity = (batch['trade_date'], method_identity, variant.get('model_profile_sha256'))
                selected = latest_decision.get(identity)
                candidate = decision_order(variant.get('completed_at_et'), batch['batch_id'], key)
                eligible = source_eligible and selected == candidate and session_key not in scored_sessions
                superseded = bool(selected and candidate < selected)
                if eligible:
                    scored_sessions.add(session_key)
                predictions = list(variant.get("predictions", []))
                available = []
                pending = False
                statuses = set()
                for prediction in predictions:
                    label = labels.get(str(prediction.get("symbol", "")), {})
                    if label.get("status") not in {"provisional", "final"}:
                        pending = True
                        continue
                    if not isinstance(label.get("official_unadjusted_open"), (int, float)) or not isinstance(label.get("official_unadjusted_close"), (int, float)):
                        pending = True
                        continue
                    available.append((prediction, label))
                    statuses.add(label.get("status"))
                if not predictions:
                    state = "empty"
                    correct = incorrect = 0
                    daily_pnl: float | None = 0.0
                elif pending or len(available) != len(predictions):
                    state = "pending"
                    correct = incorrect = 0
                    daily_pnl = None
                else:
                    state = "provisional" if "provisional" in statuses else "final"
                    correct = sum(
                        1 for prediction, label in available
                        if prediction.get("direction") == label.get("actual_direction")
                    )
                    incorrect = len(available) - correct  # a flat outcome is intentionally incorrect
                    daily_pnl = round(sum(
                        float(label["official_unadjusted_close"]) - float(label["official_unadjusted_open"])
                        if prediction.get("direction") == "bullish"
                        else float(label["official_unadjusted_open"]) - float(label["official_unadjusted_close"])
                        for prediction, label in available
                    ), 6)
                previous = cumulative.get(series_key, 0.0)
                if daily_pnl is not None and eligible:
                    cumulative[series_key] = round(previous + daily_pnl, 6)
                output.append({
                    "batch_id": batch["batch_id"], "trade_date": batch["trade_date"],
                    "variant_key": key, "label": variant.get("variant", {}).get("label", key),
                    "series_key": series_key, "score_eligible": eligible,
                    "method_identity": method_identity,
                    "model_identity": variant.get('model_profile_sha256'),
                    "source_eligible": source_eligible,
                    "can_delete": superseded,
                    "superseded_by": selected[1] if superseded else None,
                    "completed_at_et": variant.get('completed_at_et'),
                    "publication_deadline_et": timing['publication_deadline_et'],
                    "timing_assessment": timing,
                    "variant_result_sha256": variant.get('variant_result_sha256'),
                    "labels": {p['symbol']: labels.get(p['symbol'], {}) for p in predictions},
                    "model": detail.get('model_display', {}).get(key, display_model(variant, detail.get('model_calls', [])))['name'],
                    "model_for_account": variant.get("model_name") or next((x.get("response_model") for x in detail.get("model_calls", []) if x.get("response_model")), "未记录模型"),
                    "predictions": [{key: row.get(key) for key in ('symbol', 'direction', 'risk_sizing') if key in row} for row in predictions],
                    "correct": correct, "incorrect": incorrect,
                    "daily_pnl": daily_pnl,
                    "cumulative_pnl": cumulative.get(series_key, previous),
                    "status": state, "cutoff_status": detail["evidence"].get("cutoff_status", "unknown"),
                })
            for key, reason in sorted((detail.get("status", {}).get("failed_variants", {}) or {}).items()):
                output.append({
                    "batch_id": batch["batch_id"], "trade_date": batch["trade_date"],
                    "variant_key": key, "label": key, "predictions": [], "correct": 0, "incorrect": 0,
                    "daily_pnl": None, "cumulative_pnl": cumulative.get(key, 0.0),
                    "status": "engineering_failure", "failure_reason": str(reason),
                    "cutoff_status": detail["evidence"].get("cutoff_status", "unknown"),
                })
        return sorted(output, key=lambda row: (str(row["trade_date"]), str(row["variant_key"])), reverse=True)

    def batch_detail(self, batch_id: str) -> dict[str, Any]:
        if Path(batch_id).name != batch_id or batch_id in {'.', '..'}:
            raise ResearchDashboardError('invalid batch id')
        try:
            (self.batches_root / batch_id).resolve().relative_to(self.batches_root)
        except ValueError as exc:
            raise ResearchDashboardError('batch path escapes research storage') from exc
        with self._cache_guard:
            lock = self._detail_locks.setdefault(batch_id, threading.Lock())
        with lock:
            signature = self._detail_signature(batch_id)
            with self._cache_guard:
                previous = self._detail_cache.get(batch_id)
                if previous and previous[0] == signature:
                    self._detail_cache.move_to_end(batch_id)
                    return deepcopy(previous[1])
                self._detail_cache.pop(batch_id, None)
            value = self._verified_batch_detail(batch_id)
            if signature != self._detail_signature(batch_id):
                raise ResearchDashboardError('research files changed during verification; retry')
            with self._cache_guard:
                self._detail_cache[batch_id] = (signature, deepcopy(value))
                while len(self._detail_cache) > self._cache_capacity:
                    self._detail_cache.popitem(last=False)
            return value

    def _verified_batch_detail(self, batch_id: str) -> dict[str, Any]:
        if Path(batch_id).name != batch_id:
            raise ResearchDashboardError("invalid batch id")
        root = (self.batches_root / batch_id).resolve()
        try:
            root.relative_to(self.batches_root)
        except ValueError as exc:
            raise ResearchDashboardError("batch path escapes research storage") from exc
        manifest = _verified_batch_manifest(
            _read(root / "batch_manifest.json", {}), batch_id
        )
        status = _verified_batch_status(
            _read(root / "batch_status.json", {}), batch_id
        )
        evidence_hash = manifest["batch_identity"]["evidence_hash"]
        evidence_root = self._find_evidence(evidence_hash)
        if evidence_root is None:
            raise ResearchDashboardError("batch evidence is unavailable")
        evidence = load_frozen_evidence(evidence_root)
        skill_snapshots = {}
        for path in sorted((root / "skills").glob("*.json")):
            snapshot = _verified_skill_snapshot(path)
            variant = snapshot.get("variant", {})
            key = f"{variant.get('author')}/{variant.get('version_id')}"
            expected = manifest.get("skill_snapshot_sha256s", {}).get(key)
            if not expected or expected != snapshot["skill_snapshot_sha256"]:
                raise ResearchDashboardError("batch Skill snapshot differs from its manifest")
            skill_snapshots[key] = {
                "skill_snapshot_sha256": snapshot["skill_snapshot_sha256"],
                "document_sha256": snapshot["document_sha256"],
                "documents": snapshot["documents"],
            }
        if set(skill_snapshots) != set(manifest.get("skill_snapshot_sha256s", {})):
            raise ResearchDashboardError("batch Skill snapshot set is incomplete")
        model_calls = []
        call_documents = {}
        for path in sorted((root / "model_calls").glob("*.json")):
            call = _verified_model_call(path)
            if call['key_document']['profile_sha256'] != manifest['batch_identity'].get('model_profile_hash'):
                raise ResearchDashboardError('batch model call profile mismatch')
            call_documents[call['cache_key']] = call
            audit = call["audit"]
            model_calls.append({
                "cache_key": call["cache_key"],
                "cache_document_sha256": call["cache_document_sha256"],
                "profile_sha256": call["key_document"].get("profile_sha256"),
                "prompt_sha256": call["key_document"].get("prompt_sha256"),
                "schema_sha256": call["key_document"].get("schema_sha256"),
                "response_model": audit.get("response_model"),
                "requested_model": audit.get("requested_model"),
                "provider": audit.get("provider"),
                "started_at_et": audit.get("started_at_et"),
                "completed_at_et": audit.get("completed_at_et"),
            })
        variants = {}
        candidate_recoveries = {}
        expected_model_calls: dict[str, str] = {}
        for path in sorted((root / "variants").glob("*/variant_result.json")):
            result = _verified_variant(path)
            key = f"{result['variant']['author']}/{result['variant']['version_id']}"
            if result.get("evidence_hash") != evidence_hash:
                raise ResearchDashboardError("variant evidence identity mismatch")
            if result.get("model_profile_sha256") != manifest["batch_identity"].get("model_profile_hash"):
                raise ResearchDashboardError("variant model identity mismatch")
            if key not in manifest.get("skill_snapshot_sha256s", {}):
                raise ResearchDashboardError("variant Skill identity is not in the batch")
            for audit in result.get("model_call_audits", []):
                cache_key = str(audit.get("cache_key", ""))
                document_hash = str(audit.get("cache_document_sha256", ""))
                if len(cache_key) != 64 or len(document_hash) != 64:
                    raise ResearchDashboardError("variant model call identity is incomplete")
                previous = expected_model_calls.setdefault(cache_key, document_hash)
                if previous != document_hash:
                    raise ResearchDashboardError("variant model call hash conflict")
            variants[key] = result
            recovery_path = path.parent / 'candidate_recovery.json'
            if recovery_path.is_file():
                recovery = json.loads(recovery_path.read_text(encoding='utf-8'))
                if (recovery.get('recovery_sha256') != sha256_payload({k:v for k,v in recovery.items() if k!='recovery_sha256'})
                        or recovery.get('variant_result_sha256') != result['variant_result_sha256']
                        or set(recovery.get('reports_by_symbol', {})) != set(result.get('excluded_candidates', {}))):
                    raise ResearchDashboardError('candidate recovery integrity mismatch')
                from .research_batch import validate_candidate_recovery
                try:
                    validate_candidate_recovery(recovery, result, evidence, skill_snapshots[key]['documents'],
                        manifest, call_documents)
                except (ValueError, KeyError, TypeError) as exc:
                    raise ResearchDashboardError('candidate recovery report verification failed') from exc
                candidate_recoveries[key] = recovery
        actual_model_calls = {
            row["cache_key"]: row["cache_document_sha256"] for row in model_calls
        }
        if any(actual_model_calls.get(key) != digest for key, digest in expected_model_calls.items()):
            raise ResearchDashboardError("batch model call snapshot set is incomplete")
        failed = status.get('failed_variants', {})
        if (not isinstance(failed, dict) or not set(failed) <= set(skill_snapshots)
                or set(failed) & set(variants)):
            raise ResearchDashboardError('batch failed variant identity mismatch')
        extras = set(actual_model_calls) - set(expected_model_calls)
        if extras:
            from .research_batch import authenticated_failed_checkpoints
            try:
                recoverable = {**failed, **{key: {} for key, value in variants.items()
                                           if value.get('excluded_candidates')}}
                for path in sorted((root/'attempts').glob('*.json')):
                    try:
                        previous = _read(path, {})
                        if not isinstance(previous, dict) or path.stem != sha256_payload(previous):
                            continue
                        previous = _verified_batch_status(previous, batch_id)
                        previous_failed = previous.get('failed_variants', {})
                        previous_completed = previous.get('completed_variants', [])
                        if (not isinstance(previous_failed, dict) or not isinstance(previous_completed, list)
                                or not set(previous_failed) <= set(skill_snapshots)
                                or not set(previous_completed) <= set(skill_snapshots)
                                or set(previous_failed) & set(previous_completed)):
                            continue
                    except (OSError, ValueError, TypeError):
                        continue  # An invalid old attempt cannot authorize an extra checkpoint.
                    recoverable.update(previous_failed)
                authenticated = authenticated_failed_checkpoints(evidence=evidence, manifest=manifest,
                    skill_snapshots=skill_snapshots, failed_variants=recoverable, calls=call_documents)
            except (ValueError, KeyError, TypeError) as exc:
                raise ResearchDashboardError('failed variant checkpoint authentication failed') from exc
            if not extras <= authenticated:
                raise ResearchDashboardError('batch contains model checkpoints outside frozen failed variants')
        if status:
            if set(status.get("completed_variants", [])) != set(variants):
                raise ResearchDashboardError("batch completion status differs from results")
            if status.get("skill_snapshot_count") != len(skill_snapshots):
                raise ResearchDashboardError("batch Skill count mismatch")
            if status.get("model_call_document_count") != len(model_calls):
                raise ResearchDashboardError("batch model call count mismatch")
        from .replay_summary import candidate_summary, compare_versions
        labels = _verified_labels(root / "labels.json")
        summaries = {key: {symbol: candidate_summary(value, symbol, labels.get('labels', {}).get(symbol, {}))
                           for symbol in value.get('reports_by_symbol', {})}
                     for key, value in variants.items()}
        comparisons = {a: {b: compare_versions(left, right, skill_snapshots[a]['documents'], skill_snapshots[b]['documents'])
                           for b, right in variants.items() if a != b} for a, left in variants.items()}
        models = {}
        from .model_identity_links import read_model_links
        model_links = read_model_links(self.batches_root.parent)
        for key, value in variants.items():
            identity = [batch_id, key, value.get('variant_result_sha256')]
            annotation = _read(self.batches_root.parent / 'model_annotations' / (sha256_payload(identity) + '.json'))
            if annotation:
                unsigned = {k:v for k,v in annotation.items() if k != 'annotation_sha256'}
                if (annotation.get('identity') != identity or annotation.get('annotation_sha256') != sha256_payload(unsigned)):
                    annotation = None  # Display annotations cannot invalidate a frozen prediction.
            link = model_links.get(value.get('model_profile_sha256'))
            if link:
                annotation = {'model': link['model'], 'source': 'user_confirmation'}
            models[key] = display_model(value, model_calls, annotation)
        return {
            "batch_id": batch_id, "manifest": manifest, "status": status,
            "candidate_recoveries": candidate_recoveries,
            "replay_summaries": summaries, "version_comparisons": comparisons,
            "evidence": {
                "evidence_hash": evidence.manifest["evidence_hash"],
                "cutoff_status": evidence.manifest["cutoff_status"],
                "as_of_et": evidence.manifest["as_of_et"],
                "scheduled_cutoff_et": evidence.manifest["scheduled_cutoff_et"],
                "provider_manifest": evidence.manifest["provider_manifest"],
                "candidates": evidence.candidate_intake["candidates"],
                "catalog": [{
                    "evidence_id": row.get("evidence_id"),
                    "domain": row.get("domain"),
                    "provider": row.get("provider"),
                    "source_uri": row.get("source_uri"),
                    "captured_at": row.get("captured_at"),
                    "published_at": row.get("published_at"),
                    "scope_symbols": row.get("scope_symbols", []),
                    "raw_sha256": row.get("raw_sha256"),
                } for row in evidence.manifest.get("records", [])],
            },
            "variants": variants,
            "labels": labels,
            "skill_snapshots": skill_snapshots,
            "model_calls": model_calls,
            "model_display": models,
        }

    def export_professor_report(self, destination: Path) -> Path:
        overview = self.overview()
        rows = []
        for batch in overview["batches"]:
            if not batch["source_valid"]:
                rows.append(
                    "<tr>"
                    f"<td>{html.escape(batch['trade_date'])}</td>"
                    "<td>—</td><td>工程记录不可完整核验</td>"
                    "<td>不纳入统计</td>"
                    f"<td>{html.escape(batch['cutoff_status'])}</td>"
                    "</tr>"
                )
                continue
            try:
                detail = self.batch_detail(batch["batch_id"])
            except (ResearchDashboardError, ResearchBatchError):
                continue
            labels = detail.get("labels", {}).get("labels", {})
            for key, variant in detail["variants"].items():
                prediction_rows = []
                result_rows = []
                for prediction in variant.get("predictions", []):
                    symbol = prediction["symbol"]
                    predicted = "看涨" if prediction["direction"] == "bullish" else "看跌"
                    prediction_rows.append(f"{symbol} {predicted}")
                    label = labels.get(symbol, {})
                    if label.get("status") != "final":
                        result_rows.append(f"{symbol} 待核验")
                        continue
                    actual = {
                        "bullish": "看涨", "bearish": "看跌", "neutral": "平盘",
                    }.get(label.get("actual_direction"), "未知")
                    return_pct = float(label.get("open_to_close_return", 0.0)) * 100
                    mark = "正确" if prediction["direction"] == label.get("actual_direction") else "错误"
                    result_rows.append(
                        f"{symbol} 实际{actual} {return_pct:+.2f}%（{mark}）"
                    )
                predictions = "、".join(prediction_rows) or "空榜"
                outcomes = "；".join(result_rows) if result_rows else "无预测，不记分"
                rows.append(
                    "<tr>"
                    f"<td>{html.escape(batch['trade_date'])}</td>"
                    f"<td>{html.escape(variant['variant']['label'])}</td>"
                    f"<td>{html.escape(predictions)}</td>"
                    f"<td>{html.escape(outcomes)}</td>"
                    f"<td>{html.escape(detail['evidence']['cutoff_status'])}</td>"
                    "</tr>"
                )
        performance = []
        for row in overview.get("performance", []):
            evaluated = int(row.get("evaluated") or 0)
            correct = int(row.get("correct") or 0)
            rate = f"{correct / evaluated:.1%}" if evaluated else "尚无已核验预测"
            performance.append(
                f"<li>{html.escape(row['variant_key'])}：{correct}/{evaluated}，{rate}</li>"
            )
        page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>SHAQ Daily Oracle Lab 研究报告</title>
<style>body{{font-family:Arial,'Microsoft YaHei',sans-serif;margin:42px;color:#0b2341}}
h1{{color:#1769aa}}table{{border-collapse:collapse;width:100%}}th,td{{padding:10px;border-bottom:1px solid #dbe5ee;text-align:left}}
.note{{padding:14px;background:#eef6fc;border-left:4px solid #1769aa}}</style>
<h1>SHAQ Daily Oracle Lab 研究记录</h1>
<p class="note">本报告只展示本地 Shadow 研究判断，不含账户、密钥、本地路径、原始付费数据或真实订单。</p>
<h2>已核验表现</h2><ul>{''.join(performance) or '<li>尚无已核验预测</li>'}</ul>
<table><thead><tr><th>日期</th><th>Skill版本</th><th>0–3只结果</th><th>盘后核验</th><th>截止状态</th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan="5">尚无研究批次</td></tr>'}</tbody></table></html>"""
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(page, encoding="utf-8")
        return destination
