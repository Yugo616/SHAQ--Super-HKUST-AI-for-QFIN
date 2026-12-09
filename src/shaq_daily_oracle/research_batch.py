from __future__ import annotations

import hashlib
import json
import os
import platform
import tempfile
import threading
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable
from zoneinfo import ZoneInfo

from filelock import FileLock

from .contracts import DOMAINS, validate_adversary_report, validate_domain_report
from .decision_sandbox import build_decision_input, execute_decision_script, decision_parameters, decision_mode
from .hashing import sha256_file, sha256_payload
from .lineage import build_lineage_graph
from .model_backends import ModelProfile, call_structured, safe_model_error_summary, _validate_result
from .model_execution import (ExecutionPolicy, execution_policy_scope, transient_model_failure,
                              retryable_model_failure,
                              compact_market_tables, CitationValidationError,
                              CITATION_RETRY_PREFIX, verified_request_prompt)
from .research_progress import safe_observe
from .sandboxed_codex import (
    DOMAIN_SKILLS,
    _adversary_schema,
    _bind_verified_lineage,
    _report_schema,
    integration_audit,
)
from .skill_versions import LocalSkillRegistry, parse_agent_profile


class ResearchBatchError(ValueError):
    """A research batch cannot be reproduced from its immutable inputs."""


class IncompleteDomainError(ResearchBatchError):
    """Retain valid sibling reports without treating a failed report as neutral."""

    def __init__(self, message, reports, audits, failures):
        super().__init__(message)
        self.reports, self.audits, self.failures = reports, audits, failures


class CandidateReportError(ResearchBatchError):
    """A returned report is invalid; shared storage and identity checks are distinct."""


def _candidate_local_failure(exc):
    return (isinstance(exc, (CitationValidationError, CandidateReportError))
            or retryable_model_failure(exc)
            or (getattr(exc, 'diagnostic', None) or {}).get('kind') in {'output_schema', 'output_json'})


HORIZON = "official_US_regular_session_open_to_close"


@dataclass(frozen=True)
class VariantSelection:
    version_id: str
    author: str
    label: str
    version_sha256: str
    source_commit_sha: str

    @classmethod
    def from_registry_row(cls, row: dict[str, Any]) -> "VariantSelection":
        version_id = str(row.get("version_id", ""))
        author = str(row.get("author", "team"))
        digest = str(row.get("version_sha256", ""))
        commit = str(row.get("source_commit_sha") or row.get("base_main_sha") or "bundled")
        if not version_id or len(digest) != 64:
            raise ResearchBatchError("selected Skill version has no immutable identity")
        return cls(
            version_id=version_id,
            author=author,
            label=str(row.get("label") or f"{author} · {version_id}"),
            version_sha256=digest,
            source_commit_sha=commit,
        )

    def identity(self) -> str:
        return sha256_payload(asdict(self))


@dataclass(frozen=True)
class FrozenEvidence:
    root: Path
    manifest: dict[str, Any]
    lineage: dict[str, Any]
    candidate_intake: dict[str, Any]


def _application_version() -> str:
    from .app_paths import application_version
    return application_version()


def _safe_name(value: str) -> str:
    output = "".join(character.lower() if character.isalnum() else "-" for character in value)
    output = "-".join(part for part in output.split("-") if part)
    if not output:
        raise ResearchBatchError("empty filesystem identity")
    return output


def _write_json_once(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(payload)
    except FileExistsError as exc:
        raise ResearchBatchError(f"immutable artifact already exists: {path.name}") from exc


def _write_json_same_or_once(path: Path, value: dict[str, Any]) -> None:
    """Create an immutable JSON artifact, accepting only byte-identical reuse."""

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    with FileLock(str(path) + ".write.lock"):
        try:
            with path.open("x", encoding="utf-8") as handle:
                handle.write(payload)
        except FileExistsError:
            if path.read_text(encoding="utf-8") != payload:
                raise ResearchBatchError(
                    f"immutable artifact differs from its existing bytes: {path.name}"
                )


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def freeze_evidence_bundle(
    *,
    root: Path,
    as_of_et: str,
    scheduled_cutoff_et: str,
    cutoff_status: str,
    candidates: list[dict[str, Any]],
    records: list[dict[str, Any]],
    files: dict[str, bytes],
    provider_manifest: dict[str, Any],
) -> FrozenEvidence:
    """Write one immutable evidence snapshot shared by every selected variant."""

    if cutoff_status not in {"on_time", "late_research_only"}:
        raise ResearchBatchError("invalid evidence cutoff status")
    if root.exists():
        return load_frozen_evidence(root)
    root.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".evidence-", dir=root.parent))
    try:
        file_hashes: dict[str, str] = {}
        for relative_path, content in sorted(files.items()):
            pure = PurePosixPath(relative_path)
            if pure.is_absolute() or ".." in pure.parts or not pure.parts:
                raise ResearchBatchError("evidence file path is unsafe")
            destination = temporary / pure
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
            file_hashes[pure.as_posix()] = sha256_file(destination)
        normalized_records = []
        for record in records:
            normalized = dict(record)
            path = PurePosixPath(str(normalized.get("raw_file_path", "")))
            if path.as_posix() not in file_hashes:
                raise ResearchBatchError("lineage record points outside the frozen files")
            normalized["raw_file_path"] = path.as_posix()
            normalized["raw_sha256"] = file_hashes[path.as_posix()]
            normalized_records.append(normalized)
        candidate_intake = {
            "schema_version": 1,
            "method": "shared_point_in_time_research_candidate_set",
            "candidates": sorted(candidates, key=lambda row: str(row["symbol"])),
        }
        unsigned = {
            "schema_version": 1,
            "as_of_et": as_of_et,
            "scheduled_cutoff_et": scheduled_cutoff_et,
            "cutoff_status": cutoff_status,
            "prediction_target": HORIZON,
            "provider_manifest": provider_manifest,
            "candidate_intake": candidate_intake,
            "candidate_set_sha256": sha256_payload(candidate_intake),
            "records": normalized_records,
            "file_sha256": file_hashes,
        }
        manifest = {**unsigned, "evidence_hash": sha256_payload(unsigned)}
        _write_json_once(temporary / "evidence_manifest.json", manifest)
        temporary.replace(root)
    except Exception:
        import shutil

        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return load_frozen_evidence(root)


def load_frozen_evidence(root: Path) -> FrozenEvidence:
    root = root.resolve()
    manifest_path = root / "evidence_manifest.json"
    if not manifest_path.is_file():
        raise ResearchBatchError("frozen evidence manifest is missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    declared = str(manifest.get("evidence_hash", ""))
    unsigned = {key: value for key, value in manifest.items() if key != "evidence_hash"}
    if declared != sha256_payload(unsigned):
        raise ResearchBatchError("frozen evidence manifest hash mismatch")
    # A collection can contain tens of thousands of files in a few folders.
    # Resolve each parent once; every file still gets its original hash check.
    parents = {PurePosixPath('.'): root}
    for relative_path, digest in manifest.get("file_sha256", {}).items():
        pure = PurePosixPath(str(relative_path))
        if (pure.is_absolute() or ".." in pure.parts or "\\" in str(relative_path)
                or PureWindowsPath(str(relative_path)).drive):
            raise ResearchBatchError("frozen evidence contains an unsafe path")
        try:
            if pure.parent not in parents:
                parent = (root / pure.parent).resolve()
                parent.relative_to(root)
                parents[pure.parent] = parent
            path = parents[pure.parent] / pure.name
            if path.is_symlink():
                path = path.resolve()
                path.relative_to(root)
        except ValueError as exc:
            raise ResearchBatchError("frozen evidence path escapes its root") from exc
        if not path.is_file() or sha256_file(path) != digest:
            raise ResearchBatchError("frozen evidence file hash mismatch")
    records = []
    for record in manifest.get("records", []):
        normalized = dict(record)
        normalized["raw_file_path"] = str((root / normalized["raw_file_path"]).resolve())
        records.append(normalized)
    lineage = build_lineage_graph(records, root, str(manifest["as_of_et"]))
    candidate_intake = dict(manifest["candidate_intake"])
    if sha256_payload(candidate_intake) != manifest.get("candidate_set_sha256"):
        raise ResearchBatchError("candidate set hash mismatch")
    return FrozenEvidence(
        root=root, manifest=manifest, lineage=lineage,
        candidate_intake=candidate_intake,
    )


def _evidence_content(path: str, expected_hash: str) -> Any:
    source = Path(path)
    if sha256_file(source) != expected_hash:
        raise ResearchBatchError("evidence changed before model packet construction")
    try:
        return json.loads(source.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"content_type": "binary_or_text_source", "sha256": expected_hash}


def market_input_view(content):
    """Benchmark context uses the full close/volume path; raw OHLC stays archived.

    Individual stock OHLC is untouched. This is a deterministic input view,
    not an AI summary, a sample of dates, or a new independent evidence root.
    """
    if not isinstance(content, dict) or 'daily_and_premarket' not in content:
        return content
    result = json.loads(json.dumps(content))
    for state in result['daily_and_premarket'].values():
        daily = state.get('daily', {})
        bars = daily.pop('bars', [])
        daily['path'] = {field: [row.get(field) for row in bars] for field in ('timestamp', 'close', 'volume')}
        daily['view'] = 'all_dates_unadjusted_close_and_volume; full_OHLC_in_original_source'
    return result


def _task_reuse_source(evidence):
    source = evidence.manifest.get('provider_manifest', {}).get('task_reuse_source_manifest')
    if source is None:
        return None
    unsigned = {k: v for k, v in source.items() if k != 'evidence_hash'}
    if source.get('evidence_hash') != sha256_payload(unsigned):
        raise ResearchBatchError('supplement source manifest hash mismatch')
    if (source.get('scheduled_cutoff_et') != evidence.manifest['scheduled_cutoff_et']
            or datetime.fromisoformat(source['as_of_et']) > datetime.fromisoformat(evidence.manifest['as_of_et'])
            or source.get('candidate_set_sha256') != evidence.manifest['candidate_set_sha256']
            or source.get('provider_manifest', {}).get('task_reuse_source_manifest')):
        raise ResearchBatchError('supplement requires the original same-session candidate snapshot')
    for path, digest in source.get('file_sha256', {}).items():
        if evidence.manifest['file_sha256'].get(path) != digest:
            raise ResearchBatchError('supplement changed original evidence files')
    records = [{**r, 'raw_file_path': str(evidence.root / r['raw_file_path'])}
               for r in source['records']]
    return FrozenEvidence(root=evidence.root, manifest=source,
        lineage=build_lineage_graph(records, evidence.root, source['as_of_et']),
        candidate_intake=evidence.candidate_intake)


def _tasks_for_domain(evidence: FrozenEvidence, domain: str, *, prompt_format_version=1) -> list[dict[str, Any]]:
    tasks = _fresh_tasks_for_domain(evidence, domain, prompt_format_version=prompt_format_version)
    source = _task_reuse_source(evidence)
    if source is None:
        return tasks
    original = {t['symbol']: t for t in _fresh_tasks_for_domain(source, domain,
                    prompt_format_version=prompt_format_version)}
    def content(task):
        return {k: v for k, v in task.items() if k not in {'task_id', 'as_of_et'}}
    # Retain the exact original prompt envelope only for byte-equivalent inputs.
    # New/changed evidence gets a new identity and the actual supplemental time.
    return [original[t['symbol']] if t['symbol'] in original
            and content(t) == content(original[t['symbol']]) else t for t in tasks]


def _fresh_tasks_for_domain(evidence: FrozenEvidence, domain: str, *, prompt_format_version=1) -> list[dict[str, Any]]:
    records = evidence.lineage["records"]
    declared_statuses = {
        (str(row.get("symbol", "*")).upper(), str(row.get("domain", ""))): str(
            row.get("status", "")
        )
        for row in evidence.manifest.get("provider_manifest", {}).get(
            "collection_statuses", []
        )
    }
    tasks = []
    for candidate in evidence.candidate_intake["candidates"]:
        symbol = str(candidate["symbol"]).upper()
        applicable = []
        for record in records:
            consumers = set(record.get("consumer_domains", [record["domain"]]))
            scopes = {str(value).upper() for value in record.get("scope_symbols", ["*"])}
            if domain not in consumers or not ({symbol, "*"} & scopes):
                continue
            applicable.append({
                "evidence_id": record["evidence_id"],
                "provider": record["provider"],
                "source_uri": record["source_uri"],
                "captured_at": record["captured_at"],
                "lineage_root_ids": evidence.lineage["evidence_to_roots"][record["evidence_id"]],
                "content": market_input_view(_evidence_content(record["raw_file_path"], record["raw_sha256"])),
            })
        own = [row for row in records if row["domain"] == domain and (
            "*" in {str(value).upper() for value in row.get("scope_symbols", ["*"])}
            or symbol in {str(value).upper() for value in row.get("scope_symbols", [])}
        )]
        declared = declared_statuses.get((symbol, domain)) or declared_statuses.get(("*", domain))
        if own:
            collection_status = "collected"
        elif declared in {"no_data", "not_entitled", "provider_error", "not_applicable"}:
            collection_status = declared
        elif domain == "event":
            collection_status = "not_applicable"
        else:
            collection_status = "no_data"
        task = {
            "task_id": "task_" + sha256_payload({
                "evidence_hash": evidence.manifest["evidence_hash"],
                "symbol": symbol,
                "domain": domain,
            })[:20],
            "symbol": symbol,
            "domain": domain,
            "as_of_et": evidence.manifest["as_of_et"],
            "horizon": HORIZON,
            "collection_status": collection_status,
            "evidence": sorted(applicable, key=lambda row: row["evidence_id"]),
        }
        event_inputs = [row for row in own if domain in row.get('consumer_domains', [row['domain']])]
        if domain == 'event' and event_inputs and all(
                row.get('root_component_type') == 'event_calendar' for row in event_inputs):
            # New calendar records are event context, never realized directional catalysts.
            # Older market-domain calendars retain their original task envelopes.
            task['event_context_only'] = True
        tasks.append(task)
    return tasks


def _deterministic_empty_report(task: dict[str, Any]) -> dict[str, Any]:
    status = str(task["collection_status"])
    component = {
        "market": "market_beta", "relationships": "industry_spillover",
        "event": "company_event", "capital": "capital_flow",
        "derivatives": "derivatives_distribution", "price_volume": "price_volume_state",
    }[task["domain"]]
    if status == "not_applicable":
        availability, verdict = "available", "not_applicable"
        thesis = "截止时间前没有适用于该候选的合格公司事件。"
    else:
        availability, verdict = status if status in {
            "no_data", "not_entitled", "provider_error"
        } else "no_data", "unavailable"
        thesis = "该数据配置没有提供本领域所需的合格证据。"
    return {
        "domain": task["domain"], "as_of_et": task["as_of_et"],
        "horizon": task["horizon"], "availability": availability,
        "verdict": verdict, "component_type": component, "thesis": thesis,
        "antithesis": "没有证据时不把其他领域的信号伪装成本领域判断。",
        "unknowns": ["本领域方向未知"],
        "invalidation": [], "evidence_ids": [], "lineage_root_ids": [],
    }


class ContentAddressedModelCache:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._rate_lock = threading.Lock()
        self._call_times: dict[str, deque[float]] = defaultdict(deque)
        self._call_slots: dict[str, threading.BoundedSemaphore] = {}

    def checkpoint_document(self, profile, key):
        path = self.root / profile.request_policy_identity() / f'{key}.json'
        return self._verified_document(path, cache_key=key) if path.is_file() else None

    def checkpoint_authenticated(self, key):
        pass  # Disk cache documents were already hash-verified on read.

    def _concurrency_slot(self, profile: ModelProfile) -> threading.BoundedSemaphore:
        with self._rate_lock:
            return self._call_slots.setdefault(profile.identity(),
                threading.BoundedSemaphore(profile.max_concurrency))

    def _wait_for_rate_slot(self, profile: ModelProfile) -> None:
        """Reserve one request in the configured rolling one-minute window."""

        identity = profile.identity()
        while True:
            with self._rate_lock:
                now = time.monotonic()
                calls = self._call_times[identity]
                while calls and now - calls[0] >= 60:
                    calls.popleft()
                if len(calls) < profile.rate_limit_per_minute:
                    calls.append(now)
                    return
                delay = max(0.01, 60 - (now - calls[0]))
            time.sleep(delay)

    def call(
        self,
        *,
        profile: ModelProfile,
        secret: str,
        prompt: str,
        schema: dict[str, Any],
        caller: Callable[..., tuple[dict[str, Any], dict[str, Any]]] = call_structured,
        on_model_start: Callable[[], None] | None = None,
        on_attempt_event: Callable[..., None] | None = None,
        execution_policy: ExecutionPolicy | None = None,
        validate: Callable[[dict[str, Any]], None] | None = None,
        snapshot_root: Path | None = None,
        group_symbols: list[str] | None = None,
        allow_legacy_cache: bool = False,
        recover_rejected_cache: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        request_policy_sha256 = profile.request_policy_identity()
        key_document = {
            "cache_schema_version": 2,
            "profile_sha256": profile.identity(),
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "schema_sha256": sha256_payload(schema),
        }
        cache_key = sha256_payload(key_document)
        policy_root = self.root / request_policy_sha256
        policy_root.mkdir(parents=True, exist_ok=True)
        path = policy_root / f"{cache_key}.json"
        if allow_legacy_cache and not path.exists() and (self.root / path.name).is_file():
            path = self.root / path.name
        lock = FileLock(str(path) + ".lock")
        with lock:
            if path.is_file():
                document = self._verified_document(path, cache_key=cache_key)
                if document["prompt"] != prompt or document["schema"] != schema:
                    raise ResearchBatchError("model cache input differs from its content key")
                try:
                    if validate:
                        validate(document["result"])
                except ValueError as exc:
                    if not recover_rejected_cache:
                        raise
                    # Explicit recovery preserves the old document, but not as a valid checkpoint.
                    locations = [(path, path.parent / 'rejected_model_calls')]
                    if snapshot_root and (snapshot_root / path.name).exists():
                        locations.append((snapshot_root / path.name, snapshot_root.parent / 'rejected_model_calls'))
                    for source, destination in locations:
                        original = self._verified_document(source, cache_key=cache_key)
                        if original != document:
                            raise ResearchBatchError('rejected cache conflicts with frozen call snapshot')
                        archived = destination / f"{document['cache_document_sha256']}.json"
                        _write_json_same_or_once(archived, original)
                        source.unlink()  # Exact rejected bytes are retained above, never a valid result.
                    if snapshot_root:
                        _write_json_same_or_once(snapshot_root.parent / 'call_attempts' / f'rejected-{document["cache_document_sha256"]}.json', {
                            'cache_key': cache_key, 'status': 'rejected_checkpoint',
                            'cache_document_sha256': document['cache_document_sha256'],
                            'error_type': type(exc).__name__,
                            'message': safe_model_error_summary(exc, sensitive_values=(secret,))})
                else:
                    if snapshot_root:
                        snapshot_path = snapshot_root / path.name
                        if snapshot_path.is_file():
                            original = self._verified_document(snapshot_path, cache_key=cache_key)
                            if original != document:
                                if any(original[field] != document[field] for field in ('key_document', 'prompt', 'schema')):
                                    raise ResearchBatchError('frozen model call input conflict')
                                if not recover_rejected_cache or validate is None:
                                    raise ResearchBatchError('model cache conflicts with frozen call snapshot')
                                try:
                                    validate(original['result'])
                                except ValueError as exc:
                                    # Another batch may already have repaired the shared global cache.
                                    # Reuse that validated output; quarantine only this rejected snapshot.
                                    _write_json_same_or_once(snapshot_root.parent / 'rejected_model_calls' /
                                        f"{original['cache_document_sha256']}.json", original)
                                    _write_json_same_or_once(snapshot_root.parent / 'call_attempts' /
                                        f"rejected-{original['cache_document_sha256']}.json", {
                                            'cache_key': cache_key, 'status': 'rejected_checkpoint',
                                            'cache_document_sha256': original['cache_document_sha256'],
                                            'error_type': type(exc).__name__,
                                            'message': safe_model_error_summary(exc, sensitive_values=(secret,))})
                                    snapshot_path.unlink()  # Rejected bytes and diagnostic are retained above.
                                else:
                                    raise ResearchBatchError('conflicting valid frozen model call snapshots')
                        _write_json_same_or_once(snapshot_root / path.name, document)
                    return document["result"], self._public_audit(document), True
            policy = execution_policy or ExecutionPolicy()
            attempts = []
            request_prompt = prompt
            transport_retries = citation_retries = 0
            max_attempts = 1 + policy.transient_retries + policy.citation_retries
            invocation_id = uuid.uuid4().hex
            started = time.monotonic()
            for attempt in range(max_attempts):
                attempt_started = time.monotonic()
                timestamp = datetime.now(ZoneInfo('America/New_York')).isoformat()
                returned = False
                try:
                    # Every method and candidate shares the same profile budget.
                    # Cache hits and completed attempts do not occupy a model slot.
                    with self._concurrency_slot(profile):
                        self._wait_for_rate_slot(profile)
                        if attempt and on_attempt_event:
                            safe_observe(on_attempt_event, stage='model_retry_started', attempt=attempt + 1,
                                             max_attempts=max_attempts, status='running')
                        if on_model_start:
                            on_model_start()
                        attempt_started = time.monotonic()
                        timestamp = datetime.now(ZoneInfo('America/New_York')).isoformat()
                        with execution_policy_scope(policy):
                            result, audit = caller(profile=profile, secret=secret, prompt=request_prompt, schema=schema)
                    returned = True
                    if validate:
                        validate(result)
                except Exception as exc:
                    rejected_output = {'result': result, 'audit': audit} if returned else getattr(exc, 'rejected_output', None)
                    # A backend may reject an enum before the domain validator runs.
                    # Reclassify only a retained, returned report with a concrete
                    # reference error, never authentication/transport/provider text.
                    if (not returned and isinstance(rejected_output, dict) and validate
                            and (getattr(exc, 'diagnostic', None) or {}).get('kind') == 'output_schema'):
                        try:
                            validate(rejected_output['result'])
                        except CitationValidationError as citation_error:
                            exc = citation_error
                        except (ValueError, TypeError, KeyError):
                            pass
                    rejected_hash = None
                    if rejected_output is not None:
                        # A returned but rejected response is evidence, never a valid checkpoint.
                        rejected = {
                            'schema_version': 1, 'status': 'validation_rejected',
                            'cache_key': cache_key, 'key_document': key_document,
                            'prompt': prompt, 'request_prompt': request_prompt, 'schema': schema, **rejected_output,
                            'result_sha256': sha256_payload(rejected_output['result']),
                            'audit_sha256': sha256_payload(rejected_output['audit']),
                            'validation_error': {'kind': getattr(exc, 'kind', 'validation'),
                                'error_type': type(exc).__name__,
                                'message': safe_model_error_summary(exc, sensitive_values=(secret,))},
                            'invocation_id': invocation_id, 'attempt': attempt + 1,
                        }
                        rejected_hash = sha256_payload(rejected)
                        rejected_root = snapshot_root.parent if snapshot_root else policy_root
                        _write_json_same_or_once(rejected_root / 'rejected_model_calls' / f'{rejected_hash}.json',
                            {**rejected, 'rejected_document_sha256': rejected_hash})
                    transient = transient_model_failure(exc)
                    retryable = retryable_model_failure(exc)
                    correctable = isinstance(exc, CitationValidationError) and rejected_output is not None
                    diagnostic = getattr(exc, 'diagnostic', None) or {}
                    safe_diagnostic = {key: value for key, value in diagnostic.items()
                        if (key in {'kind', 'backend', 'protocol'} and isinstance(value, str)
                            and len(value) <= 64 and all(c.isalnum() or c in '-_' for c in value))
                        or (key in {'status', 'returncode'} and type(value) is int)}
                    attempts.append({'attempt': attempt + 1, 'started_at_et': timestamp,
                        'elapsed_seconds': time.monotonic() - attempt_started,
                        'status': 'failed', 'error_type': type(exc).__name__, 'transient': transient,
                        'request_prompt': request_prompt,
                        'request_prompt_sha256': hashlib.sha256(request_prompt.encode('utf-8')).hexdigest(),
                        'citation_validation_failed': correctable,
                        'diagnostic': safe_diagnostic,
                        **({'rejected_document_sha256': rejected_hash} if rejected_hash else {}),
                        'message': safe_model_error_summary(exc, sensitive_values=(secret,))})
                    if snapshot_root:
                        _atomic_json(snapshot_root.parent / 'call_attempts' / f'{cache_key}-{invocation_id}.json', {
                            'cache_key': cache_key, 'input_bytes': len(prompt.encode('utf-8')),
                            'group_symbols': group_symbols or [], 'attempts': attempts,
                            'execution_policy': policy.public_dict()})
                    if on_attempt_event:
                        safe_observe(on_attempt_event, stage='model_attempt_failed', attempt=attempt + 1,
                                         max_attempts=max_attempts,
                                         status='failed', error_type=type(exc).__name__,
                                         transient=transient)
                    if correctable and citation_retries < policy.citation_retries:
                        citation_retries += 1
                        request_prompt = CITATION_RETRY_PREFIX + prompt
                    elif retryable and transport_retries < policy.transient_retries:
                        transport_retries += 1
                    else:
                        raise
                    if on_attempt_event:
                        safe_observe(on_attempt_event, stage='model_retry_scheduled', attempt=attempt + 2,
                                         max_attempts=max_attempts,
                                         status='scheduled',
                                         retry_reason=('citation_validation' if correctable else
                                                       'transport' if transient else 'local_process'),
                                         waiting_for='rate_slot')
                    continue
                attempts.append({'attempt': attempt + 1, 'started_at_et': timestamp,
                    'request_prompt_sha256': hashlib.sha256(request_prompt.encode('utf-8')).hexdigest(),
                    'elapsed_seconds': time.monotonic() - attempt_started, 'status': 'complete'})
                break
            audit = {**audit, 'attempts': attempts, 'attempt_count': len(attempts),
                'input_bytes': len(prompt.encode('utf-8')), 'group_symbols': group_symbols or [],
                'elapsed_seconds': time.monotonic() - started, 'execution_policy': policy.public_dict()}
            declared_policy = audit.get("request_policy_sha256")
            if declared_policy not in {None, request_policy_sha256}:
                raise ResearchBatchError("model audit request policy mismatch")
            audit = {**audit, "request_policy_sha256": request_policy_sha256}
            unsigned = {
                "schema_version": 2, "cache_key": cache_key,
                "key_document": key_document, "prompt": prompt, "schema": schema,
                **({'request_prompt': request_prompt} if request_prompt != prompt else {}),
                "result": result, "result_sha256": sha256_payload(result),
                "audit": audit, "audit_sha256": sha256_payload(audit),
            }
            document = {
                **unsigned, "cache_document_sha256": sha256_payload(unsigned)
            }
            _write_json_once(path, document)
            if snapshot_root:
                _write_json_same_or_once(snapshot_root / path.name, document)
            return result, self._public_audit(document), False

    @staticmethod
    def _public_audit(document: dict[str, Any]) -> dict[str, Any]:
        return {
            **document["audit"],
            "cache_key": document["cache_key"],
            "cache_document_sha256": document["cache_document_sha256"],
        }

    @staticmethod
    def _verified_document(path: Path, *, cache_key: str) -> dict[str, Any]:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ResearchBatchError("model cache document is unreadable") from exc
        declared = document.get("cache_document_sha256")
        unsigned = {
            key: value for key, value in document.items()
            if key != "cache_document_sha256"
        }
        if document.get("cache_key") != cache_key or declared != sha256_payload(unsigned):
            raise ResearchBatchError("model cache identity mismatch")
        key_document = document.get("key_document")
        prompt = document.get("prompt")
        schema = document.get("schema")
        if not isinstance(key_document, dict) or not isinstance(prompt, str) or not isinstance(schema, dict):
            raise ResearchBatchError("model cache lacks its exact frozen input")
        if key_document != {
            "cache_schema_version": 2,
            "profile_sha256": key_document.get("profile_sha256"),
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "schema_sha256": sha256_payload(schema),
        }:
            raise ResearchBatchError("model cache input hash mismatch")
        if sha256_payload(key_document) != cache_key:
            raise ResearchBatchError("model cache content key mismatch")
        if sha256_payload(document.get("result")) != document.get("result_sha256"):
            raise ResearchBatchError("model cache result hash mismatch")
        if sha256_payload(document.get("audit")) != document.get("audit_sha256"):
            raise ResearchBatchError("model cache audit hash mismatch")
        verified_request_prompt(document)
        return document

    def snapshot_calls(
        self, audits: list[dict[str, Any]], *, destination: Path
    ) -> list[str]:
        """Copy exact, verified model inputs and outputs into one immutable batch."""

        locations = {
            (
                str(row.get("cache_key", "")),
                str(row.get("request_policy_sha256", "")),
            )
            for row in audits
        }
        keys = sorted({key for key, _ in locations})
        if not keys or any(len(key) != 64 for key in keys):
            raise ResearchBatchError("model call audit has no content-addressed identity")
        if len(locations) != len(keys):
            raise ResearchBatchError("model call cache key has conflicting request policies")
        for key, request_policy_sha256 in sorted(locations):
            source = (
                self.root / request_policy_sha256 / f"{key}.json"
                if len(request_policy_sha256) == 64
                else self.root / f"{key}.json"
            )
            document = self._verified_document(source, cache_key=key)
            _write_json_same_or_once(destination / f"{key}.json", document)
        return keys


def shared_task_inputs(tasks):
    pool, compact = {}, []
    for task in tasks:
        refs = []
        for record in task['evidence']:
            key = sha256_payload(record['content'])
            pool[key] = record['content']
            refs.append({**{k:v for k,v in record.items() if k != 'content'}, 'content_ref': key})
        compact.append({**task, 'evidence': refs})
    return pool, compact


def _domain_prompt(
    *, domain: str, tasks: list[dict[str, Any]], documents: dict[str, str], prompt_format_version=1
) -> str:
    skill_name = DOMAIN_SKILLS[domain]
    skill = documents[f"skills/{skill_name}/SKILL.md"]
    foundation = documents.get(f"skills/{skill_name}/references/foundations.md", "")
    role_card = documents.get(f"skills/{skill_name}/agents/openai.yaml", "")
    role = parse_agent_profile(role_card) if role_card else {}
    pool, tasks = shared_task_inputs(tasks)
    if prompt_format_version >= 2:
        pool = {key: compact_market_tables(value) for key, value in pool.items()}
    component_instruction = (
        "This version uses final synthesis: your verdict describes only your domain's supported "
        "contribution, not an independently sufficient whole-stock forecast. Partial data limits the "
        "claim, not automatically the entire report. Do not require observing the future opening price "
        "or proving complete absorption. Distinguish a supported conditional mechanism from certainty. "
        "Missing indispensable data still requires unavailable; balanced evidence still permits neutral. "
    ) if decision_mode(documents["decision/cases.json"]) == "synthesis" else ""
    format_instruction = ("INPUT FORMAT v2: bars tables are lossless. columns names each row value; "
        "present lists indexes existing in the original row; null means all columns present "
        "(an absent field is distinct from a null value). "
        "All dates, values and original evidence references are retained.\n\n") if prompt_format_version >= 2 else ''
    return (format_instruction +
        "You are one isolated SHAQ Daily Oracle research-domain analyst. "
        "Use only the frozen packet below. Do not browse, call tools, add remembered company facts, "
        "or infer missing measurements. Analyze each task independently for the official US regular "
        "session open-to-close horizon. Write thesis, antithesis, unknowns and invalidation in concise "
        "Simplified Chinese. Cite only evidence_ids present in that task. Return one result for every "
        "task_id and no others. The program will replace lineage_root_ids from verified evidence. "
        "Do not output probability, confidence, strength, score, ranking, labels or outcomes.\n\n"
        f"{component_instruction}"
        f"ROLE CARD:\n{role_card}\n\n"
        f"ROLE TASK: {role.get('default_prompt', '')}\n\n"
        f"SKILL:\n{skill}\n\nFOUNDATIONS:\n{foundation}\n\n"
        "Each task's content_ref resolves to the shared evidence table below. Use only references assigned to that task.\n"
        f"SHARED EVIDENCE:\n{json.dumps(pool, sort_keys=True, ensure_ascii=False)}\n\n"
        f"FROZEN TASKS:\n{json.dumps(tasks, sort_keys=True, ensure_ascii=False)}"
    )


def _progress_call_id(profile: ModelProfile, prompt: str, schema: dict[str, Any]) -> str:
    return sha256_payload({
        "call_identity_version": 1,
        "profile_sha256": profile.identity(),
        "request_policy_sha256": profile.request_policy_identity(),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "schema_sha256": sha256_payload(schema),
    })


def _domain_schema(group, prompt_format_version):
    schema = _report_schema()
    item = schema['properties']['results']['items']['properties']
    item['task_id']['enum'] = [task['task_id'] for task in group]
    if prompt_format_version >= 3:
        allowed = sorted({row['evidence_id'] for task in group for row in task['evidence']})
        for report in item['report']['anyOf']:
            report['properties']['evidence_ids']['items']['enum'] = allowed
    if group and all(task.get('event_context_only') for task in group):
        for report in item['report']['anyOf']:
            verdict = report['properties']['verdict']
            verdict['enum'] = [value for value in verdict['enum'] if value not in {'bullish', 'bearish'}]
    return schema


def _domain_groups(tasks, domain, documents, profile, prompt_format_version):
    groups, group = [], []
    for task in tasks:
        prompt = _domain_prompt(domain=domain, tasks=group + [task], documents=documents,
                                prompt_format_version=prompt_format_version)
        if group and ((prompt_format_version >= 3 or (prompt_format_version >= 2 and domain == 'price_volume')) or
                len(prompt.encode('utf-8')) // 4 + profile.maximum_output_tokens > profile.maximum_context_tokens):
            groups.append(group)
            group = []
        group.append(task)
    if group:
        groups.append(group)
    return groups


def _unchanged_checkpoint_rows(evidence, tasks, domain, documents, profile, cache,
                               prompt_format_version, snapshot_root):
    source = _task_reuse_source(evidence)
    if source is None:
        return [], []
    old_tasks = _fresh_tasks_for_domain(source, domain, prompt_format_version=prompt_format_version)
    from .module_rules import default_rule, execute_rule
    code = documents.get(f'modules/{domain}/compute.js')
    if code and code != default_rule(domain):
        for task in old_tasks:
            task['computed_features'] = execute_rule(code, {'evidence':task['evidence'], 'symbol':task['symbol']})
    wanted = {t['task_id']: t for t in tasks}
    old_tasks = [t for t in old_tasks if t['evidence'] and t['collection_status'] == 'collected']
    rows, audits = [], []
    for group in _domain_groups(old_tasks, domain, documents, profile, prompt_format_version):
        matching = {t['task_id']: t for t in group if wanted.get(t['task_id']) == t}
        if not matching:
            continue
        schema = _domain_schema(group, prompt_format_version)
        prompt = _domain_prompt(domain=domain, tasks=group, documents=documents,
                                prompt_format_version=prompt_format_version)
        key = sha256_payload({'cache_schema_version': 2, 'profile_sha256': profile.identity(),
            'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(),
            'schema_sha256': sha256_payload(schema)})
        document = cache.checkpoint_document(profile, key)
        if document is None:
            continue
        if document['prompt'] != prompt or document['schema'] != schema:
            raise ResearchBatchError('supplement checkpoint input mismatch')
        selected = [r for r in document['result']['results'] if r['task_id'] in matching]
        if len(selected) != len(matching) or len({r['task_id'] for r in selected}) != len(matching):
            raise ResearchBatchError('supplement checkpoint task mismatch')
        for row in selected:
            task, report = matching[row['task_id']], row['report']
            if (report.get('domain') != domain or report.get('as_of_et') != task['as_of_et']
                    or not set(report.get('evidence_ids', [])) <= {e['evidence_id'] for e in task['evidence']}):
                raise ResearchBatchError('supplement checkpoint report mismatch')
            _validate_result(document['result'], schema)
            validate_domain_report(_bind_verified_lineage(report, evidence.lineage['evidence_to_roots']),
                evidence.lineage['evidence_to_roots'], {
                    r['evidence_id']: set(r.get('consumer_domains', [r['domain']]))
                    for r in evidence.lineage['records']})
        cache.checkpoint_authenticated(key)
        if snapshot_root:
            _write_json_same_or_once(snapshot_root / f'{key}.json', document)
        rows.extend(selected)
        audits.append({**ContentAddressedModelCache._public_audit(document), 'domain':domain, 'cache_hit':True,
                       'reused_task_ids':sorted(matching), 'source_evidence_hash':source.manifest['evidence_hash']})
    return rows, audits


def _run_domain(
    *,
    domain: str,
    evidence: FrozenEvidence,
    documents: dict[str, str],
    profile: ModelProfile,
    secret: str,
    cache: ContentAddressedModelCache,
    caller: Callable[..., tuple[dict[str, Any], dict[str, Any]]],
    observer: Callable[..., None] | None = None,
    batch_id: str = "",
    variant_key: str = "",
    execution_policy: ExecutionPolicy | None = None,
    prompt_format_version: int = 1,
    snapshot_root: Path | None = None,
    recover_rejected_cache: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    domain_started = time.monotonic()
    tasks = _tasks_for_domain(evidence, domain, prompt_format_version=prompt_format_version)
    from .module_rules import default_rule, execute_rule
    code = documents.get(f"modules/{domain}/compute.js")
    if code and code != default_rule(domain):
        for task in tasks:
            task["computed_features"] = execute_rule(code, {"evidence": task["evidence"], "symbol": task["symbol"]})
    all_tasks = tasks
    empty_reports = {task['task_id']: _deterministic_empty_report(task) for task in tasks
                     if not task['evidence'] or task['collection_status'] != 'collected'}
    tasks = [task for task in tasks if task['task_id'] not in empty_reports]
    if not tasks:
        for task in all_tasks:
            report = empty_reports[task['task_id']]
            safe_observe(observer, stage="report_validated", batch_id=batch_id,
                         variant_key=variant_key, symbol=task["symbol"], domain=domain,
                         status="no_data", elapsed_seconds=round(time.monotonic()-domain_started, 3),
                         report={**report, "original": report, "evidence": []})
        return [empty_reports[task['task_id']] for task in all_tasks], []
    rows, audits = _unchanged_checkpoint_rows(evidence, tasks, domain, documents, profile,
        cache, prompt_format_version, snapshot_root)
    reused_ids = {r['task_id'] for r in rows}
    groups = _domain_groups([t for t in tasks if t['task_id'] not in reused_ids],
                            domain, documents, profile, prompt_format_version)
    call_by_task, failures = {}, {}
    evidence_domains = {
        record['evidence_id']: set(record.get('consumer_domains', [record['domain']]))
        for record in evidence.lineage['records']
    }
    event_calendar_ids = {record['evidence_id'] for record in evidence.lineage['records']
        if record['domain'] == 'event' and record.get('root_component_type') == 'event_calendar'}
    company_event_ids = {record['evidence_id'] for record in evidence.lineage['records']
        if record['domain'] == 'event' and record.get('root_component_type') == 'stock_event'}
    for group in groups:
        schema = _domain_schema(group, prompt_format_version)
        prompt = _domain_prompt(domain=domain, tasks=group, documents=documents,
                                prompt_format_version=prompt_format_version)
        call_id = _progress_call_id(profile, prompt, schema)
        for task in group:
            call_by_task[task["task_id"]] = (call_id, None)
        started = time.monotonic()
        requested = safe_observe(observer, stage="call_requested", batch_id=batch_id,
                     variant_key=variant_key, domain=domain,
                     symbols=[task["symbol"] for task in group], call_id=call_id,
                     status="requested", elapsed_seconds=0.0)
        attempt = requested.get("attempt", 1) if isinstance(requested, dict) else 1
        for task in group:
            call_by_task[task["task_id"]] = (call_id, attempt)
        current_attempt = 0
        def model_start() -> None:
            nonlocal current_attempt
            current_attempt += 1
            safe_observe(observer, stage="model_started", batch_id=batch_id,
                         variant_key=variant_key, domain=domain,
                         symbols=[task["symbol"] for task in group], call_id=call_id,
                         attempt=current_attempt, status="running", elapsed_seconds=round(time.monotonic()-started, 3))
        def attempt_event(**fields) -> None:
            safe_observe(observer, batch_id=batch_id, variant_key=variant_key,
                         domain=domain, symbols=[task['symbol'] for task in group],
                         call_id=call_id, **fields)
        try:
            def validate_group(value):
                group_rows = value.get('results') if isinstance(value, dict) else None
                if not isinstance(group_rows, list) or len(group_rows) != len(group):
                    raise CandidateReportError(f'{domain} model output does not match frozen tasks')
                by_id = {row.get('task_id'): row.get('report') for row in group_rows if isinstance(row, dict)}
                if set(by_id) != {task['task_id'] for task in group}:
                    raise CandidateReportError(f'{domain} model output does not match frozen tasks')
                for task in group:
                    raw = by_id[task['task_id']]
                    if not isinstance(raw, dict) or raw.get('domain') != domain or raw.get('as_of_et') != task['as_of_et']:
                        raise CandidateReportError(f'{domain} changed its frozen task identity')
                    if task.get('event_context_only') and raw.get('verdict') in {'bullish', 'bearish'}:
                        raise CandidateReportError('event calendar supplies scheduled risk, not a directional company event')
                    ids = raw.get('evidence_ids')
                    if (not isinstance(ids, list) or any(not isinstance(e, str) for e in ids)
                            or len(ids) != len(set(ids))
                            or not set(ids) <= {row['evidence_id'] for row in task['evidence']}):
                        raise CitationValidationError(f'{domain} cited evidence outside its frozen task or duplicate evidence')
                    if (domain == 'event' and raw.get('verdict') in {'bullish', 'bearish'}
                            and event_calendar_ids & {row['evidence_id'] for row in task['evidence']}
                            and not company_event_ids & set(ids)):
                        raise CandidateReportError('event calendar or cross-domain context cannot replace cited company-event evidence')
                    try:
                        validate_domain_report(_bind_verified_lineage(raw, evidence.lineage['evidence_to_roots']),
                            evidence.lineage['evidence_to_roots'], evidence_domains)
                    except ValueError as invalid:
                        raise CandidateReportError(str(invalid)) from invalid
            result, audit, cache_hit = cache.call(profile=profile, secret=secret,
                prompt=prompt, schema=schema, caller=caller, on_model_start=model_start,
                on_attempt_event=attempt_event,
                execution_policy=execution_policy, validate=validate_group,
                allow_legacy_cache=prompt_format_version == 1,
                recover_rejected_cache=recover_rejected_cache,
                snapshot_root=snapshot_root, group_symbols=[task['symbol'] for task in group])
        except Exception as exc:
            if not _candidate_local_failure(exc):
                raise ResearchBatchError(f'{domain}: {type(exc).__name__}: {exc}') from exc
            safe_observe(observer, stage="failure", batch_id=batch_id,
                         variant_key=variant_key, domain=domain,
                         symbols=[task["symbol"] for task in group], call_id=call_id,
                         attempt=current_attempt or attempt, status="failed", error_type=type(exc).__name__,
                         message=str(exc), elapsed_seconds=round(time.monotonic()-started, 3))
            for task in group:
                failures[task['symbol']] = {'domain': domain, 'error_type': type(exc).__name__,
                    'message': safe_model_error_summary(exc, sensitive_values=(secret,))}
            continue
        safe_observe(observer, stage="cache_hit" if cache_hit else "model_returned", batch_id=batch_id,
                     variant_key=variant_key, domain=domain,
                     symbols=[task["symbol"] for task in group], call_id=call_id,
                     attempt=current_attempt or attempt, status="cache_hit" if cache_hit else "complete",
                     elapsed_seconds=round(time.monotonic() - started, 3))
        group_rows = result.get('results') if isinstance(result, dict) else None
        if not isinstance(group_rows, list):
            raise ResearchBatchError(f"{domain} model output has no result list")
        rows.extend(group_rows)
        audits.append({**audit, 'domain': domain, 'cache_hit': cache_hit})
    by_task = {str(row.get("task_id")): row.get("report") for row in rows if isinstance(row, dict)}
    if not failures and (len(rows) != len(tasks) or set(by_task) != {task["task_id"] for task in tasks}):
        raise ResearchBatchError(f"{domain} model output does not match frozen tasks")
    tasks = [task for task in tasks if task['task_id'] in by_task]
    evidence_domains = {
        record["evidence_id"]: set(record.get("consumer_domains", [record["domain"]]))
        for record in evidence.lineage["records"]
    }
    reports = []
    for task in tasks:
        raw = by_task[task["task_id"]]
        if not isinstance(raw, dict):
            raise ResearchBatchError(f"{domain} returned a non-object report")
        if raw.get("domain") != domain or raw.get("as_of_et") != task["as_of_et"]:
            raise ResearchBatchError(f"{domain} changed its frozen task identity")
        bound = _bind_verified_lineage(raw, evidence.lineage["evidence_to_roots"])
        try:
            reports.append(validate_domain_report(
                bound, evidence.lineage["evidence_to_roots"], evidence_domains
            ))
        except Exception as exc:
            safe_observe(observer, stage="validation_failure", batch_id=batch_id,
                         variant_key=variant_key, symbol=task["symbol"], domain=domain,
                         call_id=call_by_task.get(task["task_id"], ("", 1))[0],
                         attempt=call_by_task.get(task["task_id"], ("", 1))[1],
                         status="failed", error_type=type(exc).__name__, message=str(exc),
                         elapsed_seconds=round(time.monotonic()-domain_started, 3))
            raise
        report = reports[-1]
        catalog = {row["evidence_id"]: row for row in evidence.lineage["records"]}
        observed = {row["evidence_id"]: row.get("content") for row in task["evidence"]}
        safe_observe(observer, stage="report_validated", batch_id=batch_id,
                     variant_key=variant_key, symbol=task["symbol"], domain=domain,
                     call_id=call_by_task.get(task["task_id"], ("", 1))[0],
                     attempt=call_by_task.get(task["task_id"], ("", 1))[1],
                     status="reused" if task['task_id'] in reused_ids else "validated", report={**report, "original": report,
                         "evidence": [{**{key: catalog[eid].get(key) for key in
                             ("evidence_id", "provider", "source_uri", "captured_at", "unit")},
                             "observed": observed.get(eid)}
                             for eid in report.get("evidence_ids", []) if eid in catalog]})
    valid_reports = {task['task_id']: report for task, report in zip(tasks, reports, strict=True)}
    valid_reports.update(empty_reports)
    for task in all_tasks:
        if task["task_id"] not in empty_reports:
            continue
        report = empty_reports[task["task_id"]]
        safe_observe(observer, stage="report_validated", batch_id=batch_id,
                     variant_key=variant_key, symbol=task["symbol"], domain=domain,
                     status="no_data", elapsed_seconds=round(time.monotonic()-domain_started, 3),
                     report={**report, "original": report, "evidence": []})
    if failures:
        raise IncompleteDomainError(f'{domain}: 部分股票分析未完成',
            [valid_reports.get(task['task_id']) for task in all_tasks], audits, failures)
    return [valid_reports[task['task_id']] for task in all_tasks], audits


def _adversary_prompt(
    *, reports_by_symbol: dict[str, list[dict[str, Any]]], documents: dict[str, str],
    timing_context: dict[str, Any] | None = None,
) -> str:
    from .review_timing import TIMING_GUIDANCE
    timing_text = (f"EVIDENCE TIMING:\n{TIMING_GUIDANCE}\n"
                   f"{json.dumps(timing_context, sort_keys=True, ensure_ascii=False)}\n\n"
                   if timing_context is not None else '')
    skill = documents["skills/thesis-adversary/SKILL.md"]
    foundation = documents.get("skills/thesis-adversary/references/foundations.md", "")
    role_card = documents.get("skills/thesis-adversary/agents/openai.yaml", "")
    role = parse_agent_profile(role_card) if role_card else {}
    integrity_boundary = (
        "In this version domain verdicts are components, not standalone all-day predictions. "
        "Ordinary uncertainty, absent consensus, opposing mechanisms and unknown opening absorption "
        "belong in strongest_countercase, not veto. Veto only corrupted provenance, leaked results, "
        "fabricated facts or a report that actually substitutes a different target period. "
    ) if decision_mode(documents["decision/cases.json"]) == "synthesis" else ""
    return (
        "You are the non-voting SHAQ adversary. Audit only the supplied completed reports. "
        "Do not add evidence, use outside facts, browse, call tools or choose a stock direction. "
        "Return one result for every symbol and no others. A veto is only for integrity, leakage, "
        "unsupported facts or an unresolved contradiction, not ordinary uncertainty. Write the "
        "countercase and veto reason in concise Simplified Chinese.\n\n"
        f"{integrity_boundary}"
        f"ROLE CARD:\n{role_card}\n\n"
        f"ROLE TASK: {role.get('default_prompt', '')}\n\n"
        f"SKILL:\n{skill}\n\nFOUNDATIONS:\n{foundation}\n\n"
        f"{timing_text}"
        f"REPORTS:\n{json.dumps(reports_by_symbol, sort_keys=True, ensure_ascii=False)}"
    )


def _validated_adversary(value, expected_symbols):
    rows = value.get('results') if isinstance(value, dict) else None
    if not isinstance(rows, list):
        raise CandidateReportError('adversary output has no result list')
    by_symbol = {}
    for row in rows:
        if not isinstance(row, dict):
            raise CandidateReportError('adversary returned a non-object result')
        symbol = str(row.get('symbol', '')).upper()
        if symbol in by_symbol:
            raise CandidateReportError('adversary returned a duplicate symbol')
        try:
            by_symbol[symbol] = validate_adversary_report(row.get('report', {}))
        except ValueError as exc:
            raise CandidateReportError(str(exc)) from exc
    if set(by_symbol) != set(expected_symbols):
        raise CandidateReportError('adversary output does not match frozen candidates')
    return by_symbol


def _variant_evidence(evidence, documents):
    screening_path = evidence.root / "raw/screening.json"
    if not screening_path.is_file():
        return evidence
    from .module_rules import default_rule
    packet = json.loads(screening_path.read_text(encoding="utf-8"))
    script = documents.get("modules/screening/compute.js", default_rule("screening"))
    symbols = packet["candidate_sets"].get(sha256_payload(script))
    if symbols is None:
        raise ResearchBatchError("此筛选版本没有共享的候选证据，请重新采集")
    return replace(evidence, candidate_intake={**evidence.candidate_intake,
        "candidates": [c for c in evidence.candidate_intake["candidates"] if c["symbol"] in symbols]})


def authenticated_failed_checkpoints(*, evidence, manifest, skill_snapshots, failed_variants, calls):
    """Authenticate partial checkpoints by rebuilding their exact frozen requests.

    The adapter below has no storage, provider or fallback: missing calls never run.
    Reuse domain input construction/validation, including screening and compute rules,
    so self-consistent foreign prompts cannot masquerade as failed-variant outputs.
    """
    profile = ModelProfile.from_dict(manifest['model_profile'])
    if profile.identity() != manifest['batch_identity']['model_profile_hash']:
        raise ResearchBatchError('batch model profile differs from frozen identity')
    config = manifest['batch_identity'].get('execution_config', {})
    prompt_version = config.get('prompt_format_version', 1)
    if prompt_version not in {1, 2, 3}:
        raise ResearchBatchError('unsupported original prompt format')
    independent_candidates = config.get('candidate_isolation') and prompt_version >= 3

    class SnapshotInputs:
        def __init__(self):
            self.authenticated = set()

        def checkpoint_document(self, profile, key):
            return calls.get(key)

        def checkpoint_authenticated(self, key):
            self.authenticated.add(key)

        def call(self, *, profile, prompt, schema, validate=None, **unused):
            key = sha256_payload({'cache_schema_version': 2,
                'profile_sha256': profile.identity(),
                'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(),
                'schema_sha256': sha256_payload(schema)})
            document = calls.get(key)
            if document is None:
                raise CandidateReportError('frozen checkpoint unavailable')
            if document['prompt'] != prompt or document['schema'] != schema:
                raise ResearchBatchError('frozen checkpoint input mismatch')
            _validate_result(document['result'], schema)
            if validate:
                validate(document['result'])
            self.authenticated.add(key)
            return document['result'], ContentAddressedModelCache._public_audit(document), True

    cache = SnapshotInputs()
    for key in sorted(failed_variants):
        documents = skill_snapshots[key]['documents']
        selected = _variant_evidence(evidence, documents)
        reports_by_symbol = {str(row['symbol']).upper(): [] for row in selected.candidate_intake['candidates']}
        incomplete = False
        for domain in sorted(DOMAINS):
            try:
                reports, _ = _run_domain(domain=domain, evidence=selected, documents=documents,
                    profile=profile, secret='', cache=cache, caller=None,
                    prompt_format_version=prompt_version)
            except IncompleteDomainError as exc:
                incomplete = True
                reports = exc.reports
            except ValueError:
                incomplete = True
                continue
            for candidate, report in zip(selected.candidate_intake['candidates'], reports, strict=True):
                if report is not None:
                    reports_by_symbol[str(candidate['symbol']).upper()].append(report)
        if independent_candidates:
            # A sibling may fail after another stock has finished its own review.
            # Reconstruct only complete single-stock inputs, never partial reports.
            reports_by_symbol = {symbol: reports for symbol, reports in reports_by_symbol.items()
                if len(reports) == len(DOMAINS) and {report['domain'] for report in reports} == DOMAINS}
        elif incomplete:
            continue
        if not reports_by_symbol:
            continue
        try:
            from .review_timing import review_timing_context
            reviews = {}
            groups = ([{s:r} for s,r in reports_by_symbol.items()] if independent_candidates
                      else [reports_by_symbol])
            for group in groups:
                try:
                    adversary, _, _ = cache.call(profile=profile,
                        prompt=_adversary_prompt(reports_by_symbol=group, documents=documents,
                            timing_context=review_timing_context(selected, group) if config.get('review_timing_contract_version') == 1 else None),
                        schema=_adversary_schema(), validate=lambda value: _validated_adversary(value, group))
                    reviews.update(_validated_adversary(adversary, group))
                except ValueError:
                    continue
            if independent_candidates:
                reports_by_symbol = {symbol: reports for symbol, reports in reports_by_symbol.items()
                                     if symbol in reviews}
            elif set(reviews) != set(reports_by_symbol):
                continue
            if not reports_by_symbol:
                continue
            if decision_mode(documents['decision/cases.json']) == 'synthesis':
                from .synthesis import synthesis_prompt, synthesis_schema, validate_synthesis
                maximum = decision_parameters(documents['decision/cases.json'])['maximum_predictions']
                synthesis_groups = {tuple(sorted(reports_by_symbol))}
                if independent_candidates:
                    # Earlier failed attempts may have synthesized a smaller,
                    # complete candidate set before more candidates recovered.
                    # Stored enums are selection hints only: every byte of the
                    # request is rebuilt from authenticated reports and reviews.
                    for document in calls.values():
                        try:
                            symbols = document['schema']['properties']['decisions']['items']['properties']['symbol']['enum']
                        except (KeyError, TypeError):
                            continue
                        if (isinstance(symbols, list) and symbols and all(isinstance(s, str) for s in symbols)
                                and len(symbols) == len(set(symbols)) and set(symbols) <= set(reports_by_symbol)):
                            synthesis_groups.add(tuple(sorted(symbols)))
                for symbols in sorted(synthesis_groups):
                    group = {symbol: reports_by_symbol[symbol] for symbol in symbols}
                    group_reviews = {symbol: reviews[symbol] for symbol in symbols}
                    timing_context = (review_timing_context(selected, group)
                                      if config.get('review_timing_contract_version', 0) == 1 else None)
                    try:
                        cache.call(profile=profile, prompt=synthesis_prompt(reports=group,
                            adversary=group_reviews, documents=documents,
                            as_of_et=selected.manifest['as_of_et'], maximum_predictions=maximum,
                            citation_contract_version=config.get('synthesis_citation_contract_version', 1),
                            timing_context=timing_context),
                            schema=synthesis_schema(list(group)), validate=lambda value: validate_synthesis(
                                value, group, selected.lineage['evidence_to_roots'], maximum_predictions=maximum))
                    except ValueError:
                        continue
        except ValueError:
            continue
    return cache.authenticated


def validate_candidate_recovery(saved, result, evidence, documents, manifest, calls):
    from .contracts import validate_adversary_report
    if (saved.get('recovery_sha256') != sha256_payload({k:v for k,v in saved.items() if k!='recovery_sha256'})
            or saved.get('variant_result_sha256') != result['variant_result_sha256']
            or set(saved.get('reports_by_symbol', {})) != set(result.get('excluded_candidates', {}))
            or set(saved.get('adversary_by_symbol', {})) != set(result.get('excluded_candidates', {}))):
        raise ResearchBatchError('candidate recovery integrity mismatch')
    selected = _variant_evidence(evidence, documents)
    prompt_version = manifest['batch_identity'].get('execution_config', {}).get('prompt_format_version', 1)
    variant_key = f"{result['variant']['author']}/{result['variant']['version_id']}"
    authorized = authenticated_failed_checkpoints(evidence=evidence, manifest=manifest,
        skill_snapshots={variant_key: {'documents': documents}}, failed_variants={variant_key: {}}, calls=calls)
    task_lookup, expected = {}, {}
    for domain in sorted(DOMAINS):
        for task in _tasks_for_domain(selected, domain, prompt_format_version=prompt_version):
            task_lookup[task['task_id']] = task
            if not task['evidence'] or task['collection_status'] != 'collected':
                expected[(task['symbol'], domain)] = _deterministic_empty_report(task)
    reviews = {}
    if not saved.get('model_call_audits'):
        raise ResearchBatchError('candidate recovery has no verified model calls')
    for audit in saved['model_call_audits']:
        call = calls.get(audit.get('cache_key'))
        if (call is None or audit.get('cache_key') not in authorized
                or audit.get('cache_document_sha256') != call.get('cache_document_sha256')):
            raise ResearchBatchError('candidate recovery model call mismatch')
        for row in call['result'].get('results', []):
            task = task_lookup.get(row.get('task_id'))
            if task:
                expected[(task['symbol'], task['domain'])] = _bind_verified_lineage(
                    row['report'], evidence.lineage['evidence_to_roots'])
            elif row.get('symbol') and audit.get('domain') == 'adversary':
                reviews[row['symbol']] = validate_adversary_report(row['report'])
    for symbol, reports in saved['reports_by_symbol'].items():
        by_domain = {r.get('domain'): r for r in reports}
        if len(reports) != len(DOMAINS) or set(by_domain) != set(DOMAINS):
            raise ResearchBatchError('candidate recovery reports incomplete')
        for domain, report in by_domain.items():
            if report != expected.get((symbol, domain)):
                raise ResearchBatchError('candidate recovery report differs from verified model call')
        if saved['adversary_by_symbol'][symbol] != reviews.get(symbol):
            raise ResearchBatchError('candidate recovery review differs from verified model call')


def _recover_candidates(*, result, variant_root, evidence, documents, review_timing_contract_version=0, **kwargs):
    """Complete missing research separately; never replace a published selection."""
    destination = variant_root / 'candidate_recovery.json'
    if destination.is_file():
        saved = json.loads(destination.read_text(encoding='utf-8'))
        calls = {p.stem: kwargs['cache']._verified_document(p, cache_key=p.stem)
                 for p in kwargs['snapshot_root'].glob('*.json')}
        manifest = json.loads((kwargs['snapshot_root'].parent/'batch_manifest.json').read_text(encoding='utf-8'))
        validate_candidate_recovery(saved, result, evidence, documents, manifest, calls)
        return
    symbols = set(result['excluded_candidates'])
    recovered = {symbol: [] for symbol in symbols}
    audits, failures = [], {}
    recovered_reviews = {}
    if kwargs.get('prompt_format_version', 1) >= 3:
        candidates = [candidate for candidate in evidence.candidate_intake['candidates']
                      if str(candidate['symbol']).upper() in symbols]
        shared_failure = threading.Event()
        with ThreadPoolExecutor(max_workers=min(kwargs['profile'].max_concurrency, len(candidates)),
                                thread_name_prefix='shaq-recovery') as executor:
            futures = {str(candidate['symbol']).upper(): executor.submit(_run_candidate_analysis,
                candidate=candidate, evidence=evidence, documents=documents, shared_failure=shared_failure,
                review_timing_contract_version=review_timing_contract_version,
                recover_rejected_cache=True, **kwargs) for candidate in candidates}
            for symbol, future in futures.items():
                reports, calls, candidate_failures, reviews = future.result()
                recovered[symbol] = reports
                audits.extend(calls)
                recovered_reviews.update(reviews)
                if candidate_failures:
                    failures[symbol] = candidate_failures
        if failures:
            return
    else:
        # Older formats retain original groups, including successful siblings.
        for domain in sorted(DOMAINS):
            try:
                reports, domain_audits = _run_domain(domain=domain, evidence=evidence,
                    documents=documents, recover_rejected_cache=True, **kwargs)
            except IncompleteDomainError as exc:
                reports, domain_audits = exc.reports, exc.audits
                failures.update(exc.failures)
            audits.extend(domain_audits)
            for candidate, report in zip(evidence.candidate_intake['candidates'], reports, strict=True):
                symbol = str(candidate['symbol']).upper()
                if symbol in symbols and report is not None:
                    recovered[symbol].append(report)
        if failures:
            return
        for symbol in symbols:
            from .review_timing import review_timing_context
            group = {symbol: recovered[symbol]}
            timing = review_timing_context(evidence, group) if review_timing_contract_version == 1 else None
            try:
                review, review_audit, _ = kwargs['cache'].call(profile=kwargs['profile'], secret=kwargs['secret'],
                    prompt=_adversary_prompt(reports_by_symbol=group, documents=documents, timing_context=timing),
                    schema=_adversary_schema(), caller=kwargs['caller'],
                    execution_policy=kwargs['execution_policy'], snapshot_root=kwargs['snapshot_root'],
                    validate=lambda value: _validated_adversary(value, {symbol}), recover_rejected_cache=True)
            except Exception:
                return
            recovered_reviews.update(_validated_adversary(review, {symbol}))
            audits.append({**review_audit, 'domain': 'adversary'})
    unsigned = {'schema_version': 1, 'variant_result_sha256': result['variant_result_sha256'],
        'completed_at_et': datetime.now(ZoneInfo('America/New_York')).isoformat(),
        'reports_by_symbol': recovered, 'adversary_by_symbol': recovered_reviews, 'model_call_audits': audits,
        'predictions_unchanged': True}
    _write_json_once(destination, {**unsigned, 'recovery_sha256': sha256_payload(unsigned)})


def _run_adversary_group(*, reports_by_symbol, documents, timing_context, profile, secret,
                        cache, caller, observer, batch_id, variant_key, execution_policy,
                        snapshot_root, prompt_format_version, recover_rejected_cache):
    schema = _adversary_schema()
    symbols = sorted(reports_by_symbol)
    prompt = _adversary_prompt(reports_by_symbol=reports_by_symbol,
        documents=documents, timing_context=timing_context)
    call_id = _progress_call_id(profile, prompt, schema)
    safe_observe(observer, stage='adversary', batch_id=batch_id,
        variant_key=variant_key, symbols=symbols, status='running')
    result, audit, cache_hit = cache.call(
        profile=profile, secret=secret, prompt=prompt, schema=schema, caller=caller,
        on_attempt_event=lambda **fields: safe_observe(observer, batch_id=batch_id,
            variant_key=variant_key, domain='adversary', symbols=symbols,
            call_id=call_id, **fields),
        execution_policy=execution_policy, snapshot_root=snapshot_root,
        group_symbols=symbols, allow_legacy_cache=prompt_format_version == 1,
        validate=lambda value: _validated_adversary(value, reports_by_symbol),
        recover_rejected_cache=recover_rejected_cache)
    return _validated_adversary(result, reports_by_symbol), {
        **audit, 'domain': 'adversary', 'cache_hit': cache_hit}


def _run_candidate_analysis(*, candidate, evidence, documents, shared_failure,
                            review_timing_contract_version=0, **kwargs):
    """Run the same isolated, bounded work chain for fresh and recovery passes."""
    symbol = str(candidate['symbol']).upper()
    # Format 3 already uses one-stock groups. Selecting one intake row preserves
    # the original evidence hash, task IDs and canonical inputs.
    selected = replace(evidence, candidate_intake={**evidence.candidate_intake,
                                                   'candidates': [candidate]})
    reports, calls, failures, reviews = [], [], [], {}
    for domain in sorted(DOMAINS):
        if shared_failure.is_set():
            return reports, calls, failures, reviews
        try:
            domain_reports, domain_audits = _run_domain(
                domain=domain, evidence=selected, documents=documents, **kwargs)
        except IncompleteDomainError as exc:
            calls.extend(exc.audits)
            reports.extend(report for report in exc.reports if report is not None)
            failures.extend(exc.failures.values())
            return reports, calls, failures, reviews
        except Exception:
            shared_failure.set()
            raise
        reports.extend(domain_reports)
        calls.extend(domain_audits)
    if not shared_failure.is_set():
        from .review_timing import review_timing_context
        group = {symbol: reports}
        timing = review_timing_context(evidence, group) if review_timing_contract_version == 1 else None
        try:
            reviews, audit = _run_adversary_group(reports_by_symbol=group, documents=documents,
                                                timing_context=timing, **kwargs)
        except Exception as exc:
            if not _candidate_local_failure(exc):
                shared_failure.set()
                raise
            failures.append({'domain': 'adversary', 'error_type': type(exc).__name__,
                'message': safe_model_error_summary(exc, sensitive_values=(kwargs['secret'],))})
            safe_observe(kwargs['observer'], stage='failure', batch_id=kwargs['batch_id'],
                variant_key=kwargs['variant_key'], domain='adversary', symbols=[symbol],
                status='failed', message='该股票反方审查未完成')
        else:
            calls.append(audit)
    return reports, calls, failures, reviews


def run_variant(
    *,
    variant: VariantSelection,
    evidence: FrozenEvidence,
    registry: LocalSkillRegistry,
    profile: ModelProfile,
    secret: str,
    cache: ContentAddressedModelCache,
    integration_policy: dict[str, Any],
    output_root: Path,
    caller: Callable[..., tuple[dict[str, Any], dict[str, Any]]] = call_structured,
    observer: Callable[..., None] | None = None,
    batch_id: str = "",
    execution_policy: ExecutionPolicy | None = None,
    prompt_format_version: int = 1,
    documents_snapshot: dict[str, str] | None = None,
    recover_rejected_cache: bool = False,
    synthesis_citation_contract_version: int = 2,
    review_timing_contract_version: int = 0,
    candidate_isolation: bool = False,
) -> dict[str, Any]:
    variant_key = f"{variant.author}/{variant.version_id}"
    stage_started = time.monotonic()
    safe_observe(observer, stage="preparation", batch_id=batch_id,
                 variant_key=variant_key, status="complete", elapsed_seconds=round(time.monotonic()-stage_started, 3))
    variant_root = output_root / f"{_safe_name(variant.author)}--{_safe_name(variant.version_id)}"
    result_path = variant_root / "variant_result.json"
    if result_path.is_file():
        result = json.loads(result_path.read_text(encoding="utf-8"))
        declared = result.get("variant_result_sha256")
        unsigned = {key: value for key, value in result.items() if key != "variant_result_sha256"}
        if declared != sha256_payload(unsigned):
            raise ResearchBatchError("stored variant result hash mismatch")
        if result.get('excluded_candidates'):
            documents = documents_snapshot if documents_snapshot is not None else registry.effective_skills(variant.version_id, variant.author)
            try:
                _recover_candidates(result=result, variant_root=variant_root,
                    evidence=_variant_evidence(evidence, documents), documents=documents,
                    profile=profile, secret=secret, cache=cache, caller=caller, observer=observer,
                    batch_id=batch_id, variant_key=variant_key, execution_policy=execution_policy,
                    review_timing_contract_version=review_timing_contract_version,
                    prompt_format_version=prompt_format_version, snapshot_root=output_root.parent/'model_calls')
            except Exception as exc:
                if (variant_root/'candidate_recovery.json').is_file():
                    raise  # A saved supplement must pass its integrity check.
                failure = {'error_type': type(exc).__name__,
                    'message': safe_model_error_summary(exc, sensitive_values=(secret,)),
                    'at_et': datetime.now(ZoneInfo('America/New_York')).isoformat()}
                _write_json_once(variant_root/'recovery_attempts'/f'{sha256_payload(failure)}.json', failure)
                safe_observe(observer, stage='failure', batch_id=batch_id, variant_key=variant_key,
                    status='failed', message='补充分析暂未完成，已发布结果不受影响')
        recovery_pending = result.get('excluded_candidates') and not (variant_root/'candidate_recovery.json').is_file()
        safe_observe(observer, stage="variant_reused", batch_id=batch_id,
                     variant_key=variant_key, symbols=sorted(result.get("reports_by_symbol", {})),
                     status="incomplete" if recovery_pending else "complete", elapsed_seconds=round(time.monotonic()-stage_started, 3))
        for symbol, reports in result.get("reports_by_symbol", {}).items():
            for report in reports:
                safe_observe(observer, stage="report_validated", batch_id=batch_id,
                             variant_key=variant_key, symbol=symbol, domain=report.get("domain", ""),
                             status="reused", elapsed_seconds=0.0,
                             report={**report, "original": report, "evidence": []})
        return result
    documents = documents_snapshot if documents_snapshot is not None else registry.effective_skills(variant.version_id, variant.author)
    evidence = _variant_evidence(evidence, documents)
    safe_observe(observer, stage="screening", batch_id=batch_id,
                 variant_key=variant_key,
                 symbols=[str(row["symbol"]).upper() for row in evidence.candidate_intake["candidates"]],
                 status="complete", elapsed_seconds=round(time.monotonic()-stage_started, 3))
    reports_by_symbol = {
        str(row["symbol"]).upper(): [] for row in evidence.candidate_intake["candidates"]
    }
    tasks = [{'task_id': f'report:{symbol}:{domain}', 'symbol': symbol, 'domain': domain}
             for symbol in sorted(reports_by_symbol) for domain in sorted(DOMAINS)]
    if reports_by_symbol:
        tasks.append({'task_id': 'adversary'})
        if decision_mode(documents['decision/cases.json']) == 'synthesis':
            tasks.append({'task_id': 'synthesis'})
    tasks.append({'task_id': 'decision'})
    safe_observe(observer, stage='tasks_planned', batch_id=batch_id, variant_key=variant_key,
                 symbols=sorted(reports_by_symbol), tasks=tasks)
    if review_timing_contract_version not in {0, 1}:
        raise ResearchBatchError('unsupported review timing contract')
    from .review_timing import review_timing_context
    independent_candidates = candidate_isolation and prompt_format_version >= 3
    audits, domain_failures, excluded_candidates = [], [], {}
    adversary_by_symbol = {}

    def review(group):
        return _run_adversary_group(reports_by_symbol=group, documents=documents,
            timing_context=review_timing_context(evidence, group) if review_timing_contract_version == 1 else None,
            profile=profile, secret=secret, cache=cache, caller=caller, observer=observer,
            batch_id=batch_id, variant_key=variant_key, execution_policy=execution_policy,
            snapshot_root=output_root.parent / 'model_calls', prompt_format_version=prompt_format_version,
            recover_rejected_cache=recover_rejected_cache)

    if independent_candidates and reports_by_symbol:
        shared_failure = threading.Event()
        candidates = evidence.candidate_intake['candidates']
        with ThreadPoolExecutor(max_workers=min(profile.max_concurrency, len(candidates)),
                                thread_name_prefix='shaq-candidate') as executor:
            futures = {str(candidate['symbol']).upper(): executor.submit(_run_candidate_analysis,
                candidate=candidate, evidence=evidence, documents=documents, shared_failure=shared_failure,
                review_timing_contract_version=review_timing_contract_version,
                profile=profile, secret=secret, cache=cache, caller=caller, observer=observer,
                batch_id=batch_id, variant_key=variant_key, execution_policy=execution_policy,
                prompt_format_version=prompt_format_version, snapshot_root=output_root.parent / 'model_calls',
                recover_rejected_cache=recover_rejected_cache) for candidate in candidates}
            # Collect in frozen candidate order; worker timing must not reorder
            # published reports or audits. Each worker owns its callback state.
            for symbol, future in futures.items():
                try:
                    reports, calls, failures, reviews = future.result()
                except Exception as exc:
                    domain_failures.append(f'{symbol}: {type(exc).__name__}: {exc}')
                    continue
                reports_by_symbol[symbol] = reports
                audits.extend(calls)
                adversary_by_symbol.update(reviews)
                if failures:
                    excluded_candidates[symbol] = failures
    elif not independent_candidates:
        for domain in sorted(DOMAINS):
            try:
                reports, domain_audits = _run_domain(
                    domain=domain, evidence=evidence, documents=documents,
                    profile=profile, secret=secret, cache=cache, caller=caller,
                    observer=observer, batch_id=batch_id, variant_key=variant_key,
                    execution_policy=execution_policy, prompt_format_version=prompt_format_version,
                    snapshot_root=output_root.parent / 'model_calls',
                    recover_rejected_cache=recover_rejected_cache,
                )
            except IncompleteDomainError as exc:
                if not candidate_isolation:
                    domain_failures.append(str(exc))
                    continue
                reports, domain_audits = exc.reports, exc.audits
                for symbol, failure in exc.failures.items():
                    excluded_candidates.setdefault(symbol, []).append(failure)
            except Exception as exc:
                domain_failures.append(f'{domain}: {type(exc).__name__}: {exc}')
                continue
            for candidate, report in zip(evidence.candidate_intake['candidates'], reports, strict=True):
                if report is not None:
                    reports_by_symbol[str(candidate['symbol']).upper()].append(report)
            audits.extend(domain_audits)
    if domain_failures:
        raise ResearchBatchError('Required reports incomplete; synthesis blocked: ' + '; '.join(domain_failures))
    partial_reports = {symbol: reports_by_symbol.pop(symbol) for symbol in excluded_candidates}
    if excluded_candidates and not reports_by_symbol:
        raise ResearchBatchError('全部候选仍有未完成分析；已保存成功报告，可继续恢复')
    timing_context = (review_timing_context(evidence, reports_by_symbol)
                      if review_timing_contract_version == 1 else None)
    review_groups = [reports_by_symbol] if reports_by_symbol and not independent_candidates else []
    for review_group in review_groups:
        adversary_started = time.monotonic()
        adversary_symbols = sorted(review_group)
        try:
            reviews, adversary_audit = review(review_group)
        except Exception as exc:
            if not candidate_isolation or len(review_group) != 1 or not _candidate_local_failure(exc):
                raise
            symbol = adversary_symbols[0]
            excluded_candidates.setdefault(symbol, []).append({'domain': 'adversary',
                'error_type': type(exc).__name__, 'message': safe_model_error_summary(exc, sensitive_values=(secret,))})
            partial_reports[symbol] = reports_by_symbol.pop(symbol)
            safe_observe(observer, stage='failure', batch_id=batch_id, variant_key=variant_key,
                domain='adversary', symbols=[symbol], status='failed', message='该股票反方审查未完成')
            continue
        adversary_by_symbol.update(reviews)
        audits.append(adversary_audit)
    if excluded_candidates and not reports_by_symbol:
        raise ResearchBatchError('全部候选仍有未完成分析；已保存成功报告，可继续恢复')
    safe_observe(observer, stage="adversary", batch_id=batch_id,
                 variant_key=variant_key, symbols=sorted(reports_by_symbol), status="complete",
                 **({'elapsed_seconds': round(time.monotonic() - adversary_started, 3)}
                    if review_groups else {}))
    del integration_policy  # Decision policy is versioned code, not a hidden Python threshold.
    decision_input = build_decision_input(
        as_of_et=str(evidence.manifest["as_of_et"]),
        reports_by_symbol=reports_by_symbol,
        adversary_by_symbol=adversary_by_symbol,
        candidate_intake={**evidence.candidate_intake, 'candidates': [row for row in
            evidence.candidate_intake['candidates'] if str(row['symbol']).upper() in reports_by_symbol]},
        root_component_types=evidence.lineage["root_component_types"],
    )
    mode = decision_mode(documents["decision/cases.json"])
    parameters = decision_parameters(documents["decision/cases.json"])
    decision_input["research_parameters"] = parameters
    synthesis = None
    if mode == "synthesis" and reports_by_symbol:
        from .synthesis import synthesis_prompt, synthesis_schema, validate_synthesis
        synthesis_symbols = sorted(reports_by_symbol)
        synthesis_text = synthesis_prompt(reports=reports_by_symbol, adversary=adversary_by_symbol,
            documents=documents, as_of_et=evidence.manifest["as_of_et"],
            maximum_predictions=parameters["maximum_predictions"],
            citation_contract_version=synthesis_citation_contract_version,
            timing_context=timing_context)
        synthesis_shape = synthesis_schema(list(reports_by_symbol))
        synthesis_call_id = _progress_call_id(profile, synthesis_text, synthesis_shape)
        safe_observe(observer, stage='synthesis', batch_id=batch_id, variant_key=variant_key,
                     symbols=sorted(reports_by_symbol), status='running')
        synthesis, synthesis_audit, cache_hit = cache.call(
            profile=profile, secret=secret, caller=caller,
            prompt=synthesis_text, schema=synthesis_shape,
            on_attempt_event=lambda **fields: safe_observe(observer, batch_id=batch_id,
                variant_key=variant_key, domain='synthesis', symbols=synthesis_symbols,
                call_id=synthesis_call_id, **fields),
            execution_policy=execution_policy, snapshot_root=output_root.parent / 'model_calls',
            group_symbols=sorted(reports_by_symbol),
            allow_legacy_cache=prompt_format_version == 1,
            validate=lambda value: validate_synthesis(value, reports_by_symbol,
                evidence.lineage['evidence_to_roots'], maximum_predictions=parameters['maximum_predictions']),
            recover_rejected_cache=recover_rejected_cache,
        )
        decision_input["synthesis"] = validate_synthesis(synthesis, reports_by_symbol,
            evidence.lineage["evidence_to_roots"], maximum_predictions=parameters["maximum_predictions"])
        audits.append({**synthesis_audit, "domain": "synthesis", "cache_hit": cache_hit})
        safe_observe(observer, stage='synthesis', batch_id=batch_id, variant_key=variant_key,
                     symbols=sorted(reports_by_symbol), status='complete')
    elif mode == "synthesis":
        synthesis = {"decisions": []}
        decision_input["synthesis"] = {"schema_version": 1, "decisions": []}
    decision_result = execute_decision_script(script=documents["decision/decision.js"],
        decision_input=decision_input, citation_policy="available" if mode == "synthesis" else "directional")
    predictions = decision_result["predictions"]
    activation_path = (output_root.parents[2] / 'virtual_accounts' /
                       'zipline_minute_v2' / 'activation.json')
    if activation_path.is_file():
        activation = json.loads(activation_path.read_text(encoding='utf-8'))
        risk_rules = activation.get('rules', {})
        frozen_at = str(evidence.manifest['as_of_et'])
        if (risk_rules.get('risk_fraction') is not None
                and datetime.fromisoformat(frozen_at) >= datetime.fromisoformat(activation['activated_at'])):
            from .virtual_accounts import freeze_risk_sizing
            histories = {}
            for prediction in predictions:
                source = evidence.root / 'raw' / 'stocks' / f"{prediction['symbol']}.json"
                try:
                    payload = json.loads(source.read_text(encoding='utf-8'))
                except (FileNotFoundError, json.JSONDecodeError):
                    payload = {}
                histories[prediction['symbol']] = payload.get('daily', {}).get('bars', [])
            predictions = freeze_risk_sizing(
                predictions, histories, trade_date=frozen_at[:10], frozen_at_et=frozen_at,
                lookback=int(risk_rules['lookback']), policy_sha256=sha256_payload(activation))
    audit_by_symbol = integration_audit(
        reports_by_symbol=reports_by_symbol,
        adversary_by_symbol=adversary_by_symbol,
        predictions=predictions,
    )
    for row in decision_result["decisions"]:
        audit = audit_by_symbol[row["symbol"]]
        audit["decision_reason"] = row["reason"]
        audit["decision_evidence_root_ids"] = row["evidence_root_ids"]
        if row["action"] == "reject":
            audit["rejection_reasons"] = [row["reason"]]
    for symbol in excluded_candidates:
        audit_by_symbol[symbol] = {'published': False,
            'rejection_reasons': ['该股票部分分析未完成，暂不参与选择；其他股票正常输出'],
            'decision_reason': '分析未完成，已保留成功部分'}
    safe_observe(observer, stage="decision_complete", batch_id=batch_id,
                 variant_key=variant_key, symbols=sorted(reports_by_symbol),
                 status="complete")
    completed_at = datetime.now(ZoneInfo("America/New_York"))
    from .research_timing import assess_timing
    timing = assess_timing(evidence.manifest, completed_at.isoformat())
    result_unsigned = {
        "schema_version": 1,
        "completed_at_et": completed_at.isoformat(),
        "candidate_intake": evidence.candidate_intake,
        "score_eligible": timing['eligible'],
        "timing_assessment": timing,
        "variant": asdict(variant),
        "evidence_hash": evidence.manifest["evidence_hash"],
        "candidate_set_sha256": sha256_payload(evidence.candidate_intake),
        "model_name": profile.model,
        "model_profile_sha256": profile.identity(),
        "reports_by_symbol": {
            symbol: sorted(reports, key=lambda row: row["domain"])
            for symbol, reports in sorted({**reports_by_symbol, **partial_reports}.items())
        },
        "adversary_by_symbol": dict(sorted(adversary_by_symbol.items())),
        "predictions": predictions,
        "decision": {
            "decisions": decision_result["decisions"],
            "audit": decision_result["audit"],
        },
        "integration_audit": audit_by_symbol,
        "model_call_audits": audits,
        "orders": [],
        "broker_modules_loaded": False,
        "research_mode": True,
        **({'excluded_candidates': excluded_candidates} if excluded_candidates else {}),
        **({"synthesis": synthesis} if mode == "synthesis" else {}),
    }
    result = {
        **result_unsigned,
        "variant_result_sha256": sha256_payload(result_unsigned),
    }
    variant_root.mkdir(parents=True, exist_ok=True)
    _write_json_once(result_path, result)
    return result


class ResearchBatchRunner:
    def __init__(
        self,
        *,
        batches_root: Path,
        cache_root: Path,
        registry: LocalSkillRegistry,
        integration_policy: dict[str, Any],
    ) -> None:
        self.batches_root = batches_root
        self.cache = ContentAddressedModelCache(cache_root)
        self.registry = registry
        self.integration_policy = integration_policy

    def resume(self, *, batch_id: str, evidence: FrozenEvidence, profile: ModelProfile,
               secret: str, caller=call_structured, progress=None, observer=None,
               execution_policy: ExecutionPolicy | None = None):
        """Resume an original identity, never recollect evidence or resolve current methods."""
        if Path(batch_id).name != batch_id or not batch_id.startswith('LAB-'):
            raise ResearchBatchError('invalid batch identity')
        root = self.batches_root / batch_id
        manifest = json.loads((root / 'batch_manifest.json').read_text(encoding='utf-8'))
        identity = manifest['batch_identity']
        if manifest.get('batch_id') != batch_id or manifest.get('batch_identity_sha256') != sha256_payload(identity):
            raise ResearchBatchError('original batch manifest hash mismatch')
        # Re-read and hash-check exact evidence before every resume, including cached completion.
        evidence = load_frozen_evidence(evidence.root)
        if identity.get('evidence_hash') != evidence.manifest['evidence_hash'] or identity.get('candidate_set_hash') != evidence.manifest['candidate_set_sha256']:
            raise ResearchBatchError('resume evidence differs from original batch')
        if profile.identity() != identity.get('model_profile_hash'):
            raise ResearchBatchError('resume requires original model identity')
        snapshots = {}
        for key, digest in identity.get('skill_snapshot_sha256s', {}).items():
            author, version_id = key.split('/', 1)
            snapshot = json.loads((root / 'skills' / f'{_safe_name(author)}--{_safe_name(version_id)}.json').read_text(encoding='utf-8'))
            unsigned = {k: v for k, v in snapshot.items() if k != 'skill_snapshot_sha256'}
            if snapshot.get('skill_snapshot_sha256') != digest or sha256_payload(unsigned) != digest:
                raise ResearchBatchError('original method snapshot hash mismatch')
            if snapshot.get('document_sha256') != {path: hashlib.sha256(content.encode('utf-8')).hexdigest()
                    for path, content in snapshot['documents'].items()}:
                raise ResearchBatchError('original method document hash mismatch')
            snapshots[key] = snapshot
        if not snapshots:
            raise ResearchBatchError('original method snapshots unavailable; cannot safely resume')
        # Recover verified batch-local outputs even if the disposable global cache was cleared.
        for path in (root / 'model_calls').glob('*.json'):
            document = self.cache._verified_document(path, cache_key=path.stem)
            if document['key_document']['profile_sha256'] != profile.identity():
                raise ResearchBatchError('original call model identity mismatch')
            policy = document['audit'].get('request_policy_sha256', '')
            target = self.cache.root / policy / path.name if policy else self.cache.root / path.name
            if target.is_file():
                current = self.cache._verified_document(target, cache_key=path.stem)
                if current != document:
                    if any(current[field] != document[field] for field in ('key_document', 'prompt', 'schema')):
                        raise ResearchBatchError('frozen model call input conflict')
                    # Do not overwrite either document or guess output validity here. The actual
                    # call's full semantic validator will reconcile a rejected local snapshot.
                    continue
            _write_json_same_or_once(target, document)
        return self.run(evidence=evidence, variants=[VariantSelection(**value['variant']) for value in snapshots.values()],
            profile=profile, secret=secret, caller=caller, progress=progress, observer=observer,
            execution_policy=execution_policy, _resume_manifest=manifest, _resume_snapshots=snapshots)

    def run(
        self,
        *,
        evidence: FrozenEvidence,
        variants: list[VariantSelection],
        profile: ModelProfile,
        secret: str,
        caller: Callable[..., tuple[dict[str, Any], dict[str, Any]]] = call_structured,
        progress: Callable[[str, str], None] | None = None,
        observer: Callable[..., None] | None = None,
        execution_policy: ExecutionPolicy | None = None,
        _resume_manifest: dict[str, Any] | None = None,
        _resume_snapshots: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not variants:
            raise ResearchBatchError("select at least one Skill version")
        unique = {variant.identity(): variant for variant in variants}
        if len(unique) != len(variants):
            raise ResearchBatchError("selected Skill versions contain duplicates")
        selected_commits = sorted(
            ({
                "author": variant.author,
                "version_id": variant.version_id,
                "source_commit_sha": variant.source_commit_sha,
                "version_sha256": variant.version_sha256,
            } for variant in variants),
            key=lambda row: (row["author"], row["version_id"], row["version_sha256"]),
        )
        ordered_variants = sorted(variants, key=lambda row: row.identity())
        skill_snapshots: dict[str, dict[str, Any]] = {}
        for variant in ordered_variants:
            key = f"{variant.author}/{variant.version_id}"
            if _resume_snapshots is not None:
                skill_snapshots[key] = _resume_snapshots[key]
                continue
            documents = self.registry.effective_skills(
                variant.version_id, variant.author
            )
            unsigned_snapshot = {
                "schema_version": 1,
                "variant": asdict(variant),
                "documents": dict(sorted(documents.items())),
                "document_sha256": {
                    path: hashlib.sha256(content.encode("utf-8")).hexdigest()
                    for path, content in sorted(documents.items())
                },
            }
            skill_snapshots[key] = {
                **unsigned_snapshot,
                "skill_snapshot_sha256": sha256_payload(unsigned_snapshot),
            }
        skill_snapshot_sha256s = {
            key: value["skill_snapshot_sha256"]
            for key, value in sorted(skill_snapshots.items())
        }
        identity = {
            "evidence_hash": evidence.manifest["evidence_hash"],
            "candidate_set_hash": evidence.manifest["candidate_set_sha256"],
            "app_version": _application_version(),
            "operating_system": platform.system(),
            "data_provider_hash": evidence.manifest.get("provider_manifest", {}).get(
                "manifest_sha256"
            ),
            "model_profile_hash": profile.identity(),
            "selected_skill_commits": selected_commits,
            "skill_snapshot_sha256s": skill_snapshot_sha256s,
            "cutoff_status": evidence.manifest.get("cutoff_status"),
            "execution_config": {"prompt_format_version": 3, "price_volume_group_size": 1,
                                 "candidate_isolation": True,
                                 "synthesis_citation_contract_version": 2,
                                 **({'review_timing_contract_version': 1} if
                                     evidence.manifest.get('cutoff_status') == 'late_research_only' else {})},
        }
        if _resume_manifest is not None:
            identity = _resume_manifest['batch_identity']
        batch_id = (_resume_manifest['batch_id'] if _resume_manifest is not None else
                    "LAB-" + str(evidence.manifest["as_of_et"])[:10] + "-" + sha256_payload(identity)[:12])
        prompt_format_version = identity.get('execution_config', {}).get('prompt_format_version', 1)
        if prompt_format_version not in {1, 2, 3}:
            raise ResearchBatchError('unsupported original prompt format')
        root = self.batches_root / batch_id
        root.mkdir(parents=True, exist_ok=True)
        lock = FileLock(str(root / ".batch.lock"))
        with lock:
            for key, snapshot in sorted(skill_snapshots.items()):
                author, version_id = key.split("/", 1)
                _write_json_same_or_once(
                    root / "skills" / f"{_safe_name(author)}--{_safe_name(version_id)}.json",
                    snapshot,
                )
            manifest_path = root / "batch_manifest.json"
            if manifest_path.is_file():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest.get("batch_identity_sha256") != sha256_payload(identity):
                    raise ResearchBatchError("batch directory belongs to another identity")
            else:
                manifest = {
                    "schema_version": 2, "batch_id": batch_id,
                    "batch_identity": identity,
                    "batch_identity_sha256": sha256_payload(identity),
                    "prediction_target": HORIZON,
                    "research_only": True,
                    "orders_allowed": False,
                    "skill_snapshot_sha256s": skill_snapshot_sha256s,
                    "model_profile": profile.public_dict(),
                    "evidence_root": str(evidence.root),
                }
                _write_json_once(manifest_path, manifest)
        results, failures = {}, {}

        def execute(variant: VariantSelection) -> tuple[str, dict[str, Any]]:
            key = f"{variant.author}/{variant.version_id}"
            if progress:
                progress(key, 'running')
            value = run_variant(
                variant=variant, evidence=evidence, registry=self.registry,
                profile=profile, secret=secret, cache=self.cache,
                integration_policy=self.integration_policy,
                output_root=root / "variants", caller=caller,
                observer=observer, batch_id=batch_id,
                execution_policy=execution_policy, prompt_format_version=prompt_format_version,
                documents_snapshot=skill_snapshots[key]['documents'],
                recover_rejected_cache=_resume_manifest is not None,
                synthesis_citation_contract_version=identity.get('execution_config', {}).get(
                    'synthesis_citation_contract_version', 1),
                review_timing_contract_version=identity.get('execution_config', {}).get(
                    'review_timing_contract_version', 0),
                candidate_isolation=identity.get('execution_config', {}).get('candidate_isolation', False),
            )
            self.cache.snapshot_calls(
                value.get("model_call_audits", []),
                destination=root / "model_calls",
            )
            return key, value

        with ThreadPoolExecutor(
            max_workers=min(profile.max_concurrency, len(ordered_variants)),
            thread_name_prefix="shaq-shadow",
        ) as executor:
            future_to_variant = {
                executor.submit(execute, variant): variant for variant in ordered_variants
            }
            for future in as_completed(future_to_variant):
                variant = future_to_variant[future]
                key = f"{variant.author}/{variant.version_id}"
                try:
                    completed_key, value = future.result()
                    results[completed_key] = value
                    if progress:
                        progress(completed_key, 'complete')
                except Exception as exc:
                    safe_observe(observer, stage="failure", batch_id=batch_id,
                                 variant_key=key, status="failed",
                                 error_type=type(exc).__name__, message=str(exc))
                    failures[key] = {
                        "error_type": type(exc).__name__, "message": str(exc)
                    }
                    if progress:
                        progress(key, 'failed')
        incomplete = {key: {'error_type': 'IncompleteCandidates',
            'message': '部分股票分析未完成；其他股票结果已保存，可继续未完成分析',
            'symbols': sorted(value['excluded_candidates'])}
            for key, value in results.items() if value.get('excluded_candidates') and not
            (root/'variants'/f"{_safe_name(value['variant']['author'])}--{_safe_name(value['variant']['version_id'])}"/'candidate_recovery.json').is_file()}
        status_unsigned = {
            "schema_version": 2, "batch_id": batch_id,
            "completed_variants": sorted(results), "failed_variants": failures,
            "all_variants_completed": not failures and not incomplete and len(results) == len(variants),
            "incomplete_variants": incomplete,
            "orders": [], "research_mode": True,
            "skill_snapshot_count": len(skill_snapshots),
            "model_call_document_count": len(list((root / "model_calls").glob("*.json"))),
        }
        status = {
            **status_unsigned,
            "batch_status_sha256": sha256_payload(status_unsigned),
        }
        previous_status = root / 'batch_status.json'
        if previous_status.exists():
            previous = json.loads(previous_status.read_text(encoding="utf-8"))
            _write_json_same_or_once(root / 'attempts' / (sha256_payload(previous) + '.json'), previous)
        _write_json_same_or_once(root / 'attempts' / (sha256_payload(status) + '.json'), status)
        _atomic_json(previous_status, status)
        return {"batch_root": str(root), "manifest": manifest, "status": status, "results": results}
