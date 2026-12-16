"""Explicit host adapter for the MNCS-native Forge slice.

The adapter is intentionally narrow. It locates a sibling ``mncs-language``
checkout (or an explicitly configured one), invokes the language-owned CLI
through Forge's bounded runner, and returns the language's structured result.
It does not turn a compiler result into an assurance claim or implement a
second execution or hashing authority.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import struct
import sys
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime
from importlib.resources import as_file, files
from pathlib import Path
from typing import Any, TypedDict

from .errors import ForgeError
from .compile_workspace import workspace as compile_workspace
from .execution import run_bounded
from .ports import Runner
from .process_effect import ProcessEffectClient
from .retained_embed import RetainedEmbedError, RetainedEmbedSession
from .serialization import reject_duplicate_keys

NATIVE_SCHEMA_VERSION = "0.1"
NATIVE_STATUS_CODES = {"PASS": 1, "FAIL": 2, "UNKNOWN": 3}
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_OUTPUT_BYTES = 1_000_000
NATIVE_ARTIFACT_OUTPUT_BYTES = 128_000_000
NATIVE_ABI_OUTPUT_BYTES = 8_000_000
# Identity-addressed cache entries are immutable; pruning only loses a warm
# hit, never correctness. Keep the newest generations across compiler churn.
NATIVE_ARTIFACT_CACHE_KEEP = 8
# Explicit Stage-0 embedding lane for host-granted process/effect providers.
# Pure applications use the selected compiler + canonical VM when composed.
STAGE0_EMBED_BACKEND = "mncs-research-bytecode"
NATIVE_SOURCE_PROFILE = "0.10"
_MNCS_TYPE_PREFIX = "mncs:0.2:finite-type:"
_MNCS_VARIANT_PREFIX = "mncs:0.2:finite-variant:"
_STATUS_VARIANTS = {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}
_VERIFICATION_COST_TIERS = {"low": 0, "medium": 1, "high": 2}
_VERIFIER_MATCH_MAX_ITEMS = 64
_VERIFIER_MATCH_MAX_TEXT_BYTES = 256
_ASSURANCE_REQUEST_MAX_ITEMS = 8
_ASSURANCE_REQUEST_MAX_TEXT_BYTES = 32
_LIFECYCLE_STAGES = {
    "NoEpoch": 0,
    "EpochActive": 1,
    "CandidateRegistered": 2,
    "EvidenceIncomplete": 3,
    "CandidateReady": 4,
    "CandidateSelected": 5,
    "CandidateRejected": 6,
    "CandidateFrozen": 7,
    "EvaluationComplete": 8,
    "AmbiguousHistory": 9,
    "BundleComplete": 10,
}


_LIFECYCLE_OPERATIONS = {
    "BeginEpoch": 0,
    "RegisterCandidate": 1,
    "AddEvidence": 2,
    "SelectCandidate": 3,
    "RejectCandidate": 4,
    "FreezeCandidate": 5,
    "RecordEvaluation": 6,
}
_LIFECYCLE_MODULE = "mncs.forge.lifecycle.v1"
_RECONCILIATION_MODULE = "mncs.forge.reconciliation.v1"
_CORE_MODULE = "mncs.forge.core.v1"
_IDENTITY_MODULE = "mncs.core.identity.v1"


def _encode_identity_component(value: str) -> str:
    return "".join(
        chr(byte)
        if (chr(byte).isalnum() and byte < 128) or byte in (ord("_"), ord("-"), ord("."))
        else f"%{byte:02X}"
        for byte in value.encode("utf-8")
    )


def _semantic_identity(kind: str, *components: str) -> str:
    encoded = "::".join(_encode_identity_component(component) for component in components)
    return f"mncs:0.2:{kind}:{encoded}"


def _finite_type_identity(module: str, name: str) -> str:
    return _semantic_identity("finite-type", module, name)


def _finite_variant_identity(module: str, type_name: str, variant: str) -> str:
    return _semantic_identity("finite-variant", module, type_name, variant)


def _record_type_identity(module: str, name: str, fields: Mapping[str, str]) -> str:
    canonical = "".join(
        f"{field_name}:{field_type};" for field_name, field_type in sorted(fields.items())
    )
    return _semantic_identity("record-type", module, name, canonical)


_STAGE_TYPE = _finite_type_identity(_LIFECYCLE_MODULE, "Stage")
_OPERATION_TYPE = _finite_type_identity(_LIFECYCLE_MODULE, "Operation")
_EVENT_KIND_TYPE = _finite_type_identity(_LIFECYCLE_MODULE, "EventKind")
_DISPOSITION_TYPE = _finite_type_identity(_LIFECYCLE_MODULE, "Disposition")
_FRESHNESS_TYPE = _finite_type_identity(_LIFECYCLE_MODULE, "Freshness")
_STATUS_TYPE = _finite_type_identity("mncs.core.status.v1", "Status")
_DIGEST_TYPE = _record_type_identity(_IDENTITY_MODULE, "Digest32", {"bytes": "[byte; 32]"})
_HISTORY_EVENT_TYPE = _record_type_identity(
    _LIFECYCLE_MODULE,
    "HistoryEvent",
    {
        "candidate": _DIGEST_TYPE,
        "epoch": _DIGEST_TYPE,
        "kind": "EventKind",
        "parent_candidate": _DIGEST_TYPE,
        "parent_epoch": _DIGEST_TYPE,
        "status": _STATUS_TYPE,
    },
)
_PROJECTION_INPUT_TYPE = _record_type_identity(
    _LIFECYCLE_MODULE,
    "ProjectionInput",
    {
        "current_candidate": _DIGEST_TYPE,
        "event_count": "byte",
        "events": "[HistoryEvent; 32]",
        "required_evidence": "byte",
        "bundle_present": "bool",
    },
)
_PROJECTION_STATE_TYPE = _record_type_identity(
    _LIFECYCLE_MODULE,
    "ProjectionState",
    {
        "active_epoch": _DIGEST_TYPE,
        "candidate_count": "i64",
        "current_candidate": _DIGEST_TYPE,
        "disposition": "Disposition",
        "epoch_count": "i64",
        "evaluated": "bool",
        "evidence": _STATUS_TYPE,
        "evidence_count": "i64",
        "frozen": "bool",
        "freshness": "Freshness",
        "lineage_ok": "bool",
        "parent_candidate": _DIGEST_TYPE,
        "parent_epoch": _DIGEST_TYPE,
        "stage": "Stage",
    },
)
_PROJECTION_RESULT_TYPE = _record_type_identity(
    _LIFECYCLE_MODULE,
    "ProjectionResult",
    {"projection": "ProjectionState", "reason": "byte", "status": _STATUS_TYPE},
)
_CATEGORY_INPUT_TYPE = _record_type_identity(
    _RECONCILIATION_MODULE,
    "CategoryInput",
    {
        "category": _DIGEST_TYPE,
        "count": "byte",
        "statuses": f"[{_STATUS_TYPE}; 8]",
        "unsupported_count": "byte",
    },
)
_CATEGORY_PROJECTION_TYPE = _record_type_identity(
    _RECONCILIATION_MODULE,
    "CategoryProjection",
    {
        "category": _DIGEST_TYPE,
        "conflict": "bool",
        "fail_count": "i64",
        "observed_count": "i64",
        "pass_count": "i64",
        "status": _STATUS_TYPE,
        "unknown_count": "i64",
        "unsupported_count": "i64",
        "valid": "bool",
    },
)
_RECONCILIATION_INPUT_TYPE = _record_type_identity(
    _RECONCILIATION_MODULE,
    "ReconciliationInput",
    {"categories": "[CategoryInput; 16]", "category_count": "byte"},
)
_RECONCILIATION_STATE_TYPE = _record_type_identity(
    _RECONCILIATION_MODULE,
    "ReconciliationState",
    {
        "categories": "[CategoryProjection; 16]",
        "category_count": "i64",
        "conflicting_category_count": "i64",
        "observed_count": "i64",
        "status": _STATUS_TYPE,
        "unsupported_count": "i64",
        "valid": "bool",
    },
)
_RECONCILIATION_RESULT_TYPE = _record_type_identity(
    _RECONCILIATION_MODULE,
    "ReconciliationResult",
    {"reason": "byte", "state": "ReconciliationState", "status": _STATUS_TYPE},
)
_FINITE_VARIANTS: dict[str, dict[str, int]] = {
    _STATUS_TYPE: _STATUS_VARIANTS,
    _STAGE_TYPE: _LIFECYCLE_STAGES,
    _OPERATION_TYPE: _LIFECYCLE_OPERATIONS,
    _EVENT_KIND_TYPE: {
        "Empty": 0,
        "EpochStarted": 1,
        "CandidateRegistered": 2,
        "EvidenceObserved": 3,
        "CandidateSelected": 4,
        "CandidateRejected": 5,
        "CandidateFrozen": 6,
        "EvaluationRecorded": 7,
    },
    _DISPOSITION_TYPE: {"Undisposed": 0, "Selected": 1, "Rejected": 2, "Conflict": 3},
    _FRESHNESS_TYPE: {
        "NotApplicable": 0,
        "Current": 1,
        "Stale": 2,
        "Unknown": 3,
    },
}
NATIVE_EXECUTION_CONTRACT = "mncs-forge.native-execution.v1"
NATIVE_LIFECYCLE_PROJECTION_CONTRACT = "mncs-forge.lifecycle-projection.v2"
NATIVE_RECONCILIATION_CONTRACT = "mncs-forge.reconciliation-projection.v1"
NATIVE_READINESS_CONTRACT = "mncs-forge.readiness-projection.v1"
NATIVE_PROVIDER_POLICY_CONTRACT = "mncs-forge.provider-capability-policy.v1"
NATIVE_BUNDLE_CONTRACT = "mncs-forge.bundle-preconditions.v1"
NATIVE_ASSURANCE_CONTRACT = "mncs-forge.assurance-loop.v1"
_ASSURANCE_WIRE_LENGTH = 24
_ASSURANCE_DECISIONS = {
    0: "StopPass",
    1: "StopFail",
    2: "StopUnknown",
    3: "RequestDiagnosis",
    4: "RequestRepair",
    5: "RequireReboundPlan",
    6: "RunSelectedVerification",
    7: "RequireFamilyProof",
    8: "Finalize",
}
_ASSURANCE_NEXT_ACTIONS = {
    0: "None",
    1: "Diagnose",
    2: "Repair",
    3: "ReboundPlan",
    4: "SelectedVerification",
    5: "FamilyProof",
}
_ASSURANCE_REASONS = {
    0: "None",
    1: "InitialPass",
    2: "InitialFail",
    3: "InitialEvidenceMissing",
    4: "FailingExecutionMissing",
    5: "DiagnosisMissing",
    6: "DiagnosisInsufficient",
    7: "RepairNotRequested",
    8: "RepairArgumentsIncomplete",
    9: "RepairInadmissible",
    10: "PlanStale",
    11: "SourceChangeMissing",
    12: "ReboundPlanMissing",
    13: "ReboundPlanStale",
    14: "PostRepairVerificationMissing",
    15: "PostRepairVerificationFail",
    16: "PostRepairVerificationUnknown",
    17: "FamilyProofMissing",
    18: "FamilyProofFail",
    19: "FamilyProofUnknown",
    20: "FamilyProofInsufficient",
    21: "IdentityBindingInvalid",
    22: "EvidenceStale",
    23: "ProviderEvidenceMissing",
    24: "AssuranceComplete",
    25: "InvalidInput",
}
_ASSURANCE_PHASES = {0: "InitialVerification", 1: "AfterRepair"}


@dataclass(frozen=True, slots=True)
class NativeInvocation:
    """One bounded language-owned invocation and its untrusted JSON payload."""

    command: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes
    payload: dict[str, Any] | None
    duration_seconds: float = 0.0
    transport: str = "process"

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.payload is not None


@dataclass(frozen=True, slots=True)
class NativeAssuranceInput:
    """Normalized, bounded facts crossing the Forge assurance membrane."""

    phase: str
    test_status: str
    post_repair_test_status: str
    debug_status: str
    family_proof_status: str
    test_present: bool
    failing_execution_present: bool
    post_repair_test_present: bool
    family_proof_present: bool
    plan_present: bool
    plan_current: bool
    repair_requested: bool
    repair_arguments_complete: bool
    repair_admissible: bool
    source_changed: bool
    rebound_plan_present: bool
    rebound_plan_current: bool
    proof_required: bool
    proof_sufficient: bool
    identity_binding_valid: bool
    evidence_fresh: bool
    provider_evidence_present: bool


@dataclass(frozen=True, slots=True)
class NativeAssuranceDecision:
    """Typed Forge-owned assurance result returned by the native application."""

    status: str
    decision: str
    next_action: str
    stop_reason: str
    phase: str
    terminal: bool
    valid: bool
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class NativeExecutionAssuranceInput:
    """Validated receipt facts crossing into Forge's execution assurance policy."""

    local_process_runner: bool
    property_map_complete: bool
    complete_receipt_missing: bool
    receipt_complete: bool
    requested_runner_capability: bool
    runner_capability_state: str
    requested_filesystem_isolation: bool
    filesystem_isolation_state: str
    requested_network_isolation: bool
    network_isolation_state: str
    requested_containerization: bool
    containerization_state: str
    requested_same_operator_execution: bool
    same_operator_execution_state: str


@dataclass(frozen=True, slots=True)
class NativeExecutionAssuranceRequestDecision:
    """Native validation and requested-property projection for Forge assurance."""

    status: str
    valid: bool
    requested_runner_capability: bool
    requested_filesystem_isolation: bool
    requested_network_isolation: bool
    requested_containerization: bool
    requested_same_operator_execution: bool
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class NativeExecutionAssuranceDecision:
    """Typed execution assurance verdict and per-property findings from MNCS."""

    status: str
    valid: bool
    property_map_incomplete: bool
    complete_receipt_missing: bool
    receipt_incomplete: bool
    isolation_conflict: str
    runner_capability: str
    filesystem_isolation: str
    network_isolation: str
    containerization: str
    same_operator_execution: str
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class NativeResourceBudgetDecision:
    """Typed result of Forge's canonical native resource-budget policy."""

    status: str
    memory_high_bytes: int
    memory_max_bytes: int
    memory_swap_max_bytes: int
    tasks_max: int
    concurrency_max: int
    runtime_max_seconds: float
    effective_host_memory_bytes: int
    duration_seconds: float
    execution_backend: str


@dataclass(frozen=True, slots=True)
class NativeResourceAdmissionDecision:
    """Typed MNCS decision for one bounded verifier admission."""

    status: str
    reason: str
    deferred: bool
    required_headroom_bytes: int
    runtime_seconds: float
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class NativeResourceOutcomeDecision:
    """MNCS classification of raw process, cgroup, and cleanup observations."""

    status: str
    metric: str
    resource_exhausted: bool
    deferred: bool
    cancellation_requested: bool
    superseded: bool
    has_execution_exit_status: bool
    execution_exit_status: int
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class NativeVerificationTransition:
    """MNCS transition for one continuous verification obligation."""

    disposition: str
    evidence_status: str
    retain_current_pending: bool
    defer_remaining: bool
    cancel_owned_work: bool
    cleanup_required: bool
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class NativeVerificationStatusDecision:
    """Native aggregate status, staleness and escalation decision."""

    status: str
    stale_observed: bool
    escalation_required: bool
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class NativeVerifierMatchDecision:
    """Typed Forge-native compatibility result for one declared micro-verifier."""

    compatible: bool
    mode_supported: bool
    uncertainty_supported: bool
    language_supported: bool
    artifact_type_supported: bool
    scope_supported: bool
    category_supported: bool
    cost_admitted: bool
    matched_uncertainty_classes: tuple[str, ...]
    overlap_count: int
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class NativeLifecycleResult:
    """The validated result of one language-owned lifecycle preflight."""

    stage: str
    operation: str
    next_stage: str
    status: str
    reason: int


@dataclass(frozen=True, slots=True)
class NativeLifecycleProjection:
    """Typed MNCS projection of bounded Forge lifecycle history."""

    stage: str
    active_epoch: bytes
    parent_epoch: bytes
    current_candidate: bytes
    parent_candidate: bytes
    evidence: str
    disposition: str
    freshness: str
    lineage_ok: bool
    epoch_count: int
    candidate_count: int
    evidence_count: int
    frozen: bool
    evaluated: bool
    status: str
    reason: int


@dataclass(frozen=True, slots=True)
class NativeReconciliationCategory:
    """Typed MNCS projection for one bounded technical evidence category."""

    category: bytes
    status: str
    pass_count: int
    fail_count: int
    unknown_count: int
    observed_count: int
    conflict: bool
    unsupported_count: int


@dataclass(frozen=True, slots=True)
class NativeReconciliationProjection:
    """Typed MNCS projection of a bounded technical evidence envelope."""

    categories: tuple[NativeReconciliationCategory, ...]
    status: str
    category_count: int
    conflicting_category_count: int
    unsupported_count: int
    observed_count: int
    valid: bool
    reason: int


@dataclass(frozen=True, slots=True)
class NativeReadinessRequirement:
    """Typed MNCS readiness classification for one host-normalized requirement."""

    identity: bytes
    classification: str
    pass_count: int
    fail_count: int
    unknown_count: int
    observed_count: int
    stale: bool
    noncomparable: bool
    valid: bool


@dataclass(frozen=True, slots=True)
class NativeReadinessProjection:
    """Typed MNCS projection of the bounded evidence-readiness envelope."""

    requirements: tuple[NativeReadinessRequirement, ...]
    status: str
    reason: str
    present_count: int
    missing_count: int
    failed_count: int
    unknown_count: int
    stale_count: int
    noncomparable_count: int
    ready: bool
    valid: bool


@dataclass(frozen=True, slots=True)
class NativeProviderCapabilityDecision:
    """MNCS classification of one provider against one required capability."""

    candidate: bool
    established: bool
    required_blocker: bool
    optional_unavailable: bool
    valid: bool


@dataclass(frozen=True, slots=True)
class NativeBundlePreconditionProjection:
    """Typed MNCS projection of deterministic bundle authorization inputs."""

    ready: bool
    status: str
    reason: str
    evidence_status: str
    evidence_ready: bool
    valid: bool


class AbiParameterContract(TypedDict, total=False):
    """One compiler-emitted function parameter contract."""

    scalar: Mapping[str, object]
    finite: Mapping[str, object]
    record: Mapping[str, object]
    sequence: Mapping[str, object]
    view: Mapping[str, object]
    vector: Mapping[str, object]
    mask: Mapping[str, object]


class AbiFunctionContract(TypedDict):
    """The typed subset of a compiler-emitted function contract we consume."""

    function_identity: str
    declaring_module: str
    name: str
    inputs: list[AbiParameterContract]
    outputs: list[AbiParameterContract]


class NormalizedReadiness(TypedDict):
    """Validated host observations crossing the readiness ABI boundary."""

    records: Sequence[Mapping[str, object]]
    freshness: str
    comparable: bool
    environment_match: bool
    policy_match: bool
    authority_match: bool


@dataclass(frozen=True, slots=True)
class NativeAbi:
    """Language-emitted ABI metadata consumed at the Forge boundary."""

    source_artifact_identity: str
    module: str
    functions: Mapping[str, AbiFunctionContract]
    composites: Mapping[str, Mapping[str, object]]


_NATIVE_CACHE_MAX_ENTRIES = 64
_NATIVE_CACHE_MAX_BYTES = 2 * 1024 * 1024
# The complete source-owned Forge ABI is about 2.5 MiB after typed projection.
# Keep its exact-identity cache bounded while allowing one warm ABI entry.
_NATIVE_ABI_CACHE_MAX_BYTES = 4 * 1024 * 1024
_COUNTER_MAX = (1 << 63) - 1


def _retained_size(value: object, *, remaining: int, seen: set[int] | None = None) -> int:
    """Conservatively estimate retained Python object size, stopping at a fixed cap."""

    if remaining <= 0:
        return 0
    visited = seen if seen is not None else set()
    identity = id(value)
    if identity in visited:
        return 0
    visited.add(identity)
    size = sys.getsizeof(value)
    if size >= remaining:
        return remaining
    if isinstance(value, Mapping):
        children = (child for pair in value.items() for child in pair)
    elif isinstance(value, (tuple, list, set, frozenset, OrderedDict)):
        children = iter(value)
    elif is_dataclass(value) and not isinstance(value, type):
        children = (getattr(value, field.name) for field in fields(value))
    else:
        return size
    for child in children:
        size += _retained_size(child, remaining=remaining - size, seen=visited)
        if size >= remaining:
            return remaining
    return size


class BoundedNativeCache:
    """Adapter-owned exact-key LRU with entry and approximate byte ceilings."""

    def __init__(
        self,
        *,
        max_entries: int = _NATIVE_CACHE_MAX_ENTRIES,
        max_bytes: int = _NATIVE_CACHE_MAX_BYTES,
    ) -> None:
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._items: OrderedDict[tuple[object, ...], tuple[object, int]] = OrderedDict()
        self._retained_bytes = 0
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._identity_invalidations = 0
        self._lock = threading.RLock()

    def get(self, key: tuple[object, ...]) -> Any | None:
        with self._lock:
            found = self._items.get(key)
            if found is None:
                self._misses = min(_COUNTER_MAX, self._misses + 1)
                return None
            self._items.move_to_end(key)
            self._hits = min(_COUNTER_MAX, self._hits + 1)
            return found[0]

    def put(self, key: tuple[object, ...], value: object) -> None:
        limit = self.max_bytes
        item_bytes = _retained_size((key, value), remaining=limit + 1)
        if item_bytes > limit:
            return
        with self._lock:
            prior = self._items.pop(key, None)
            if prior is not None:
                self._retained_bytes -= prior[1]
            while self._items and (
                len(self._items) >= self.max_entries
                or self._retained_bytes + item_bytes > self.max_bytes
            ):
                _old_key, (_old_value, old_bytes) = self._items.popitem(last=False)
                self._retained_bytes -= old_bytes
                self._evictions = min(_COUNTER_MAX, self._evictions + 1)
            self._items[key] = (value, item_bytes)
            self._retained_bytes += item_bytes

    def retain_semantic_identity(self, semantic_identity: str) -> None:
        """Drop generations that cannot satisfy an exact current semantic key."""

        with self._lock:
            stale = [key for key in self._items if len(key) < 2 or key[1] != semantic_identity]
            for key in stale:
                _value, item_bytes = self._items.pop(key)
                self._retained_bytes -= item_bytes
                self._identity_invalidations = min(_COUNTER_MAX, self._identity_invalidations + 1)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._retained_bytes = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._items),
                "entry_capacity": self.max_entries,
                "retained_bytes_estimate": self._retained_bytes,
                "byte_capacity": self.max_bytes,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
                "identity_invalidations": self._identity_invalidations,
            }


def canonical_candidate_material(
    parent_digest: bytes,
    source_digest: bytes,
    status: str,
    changed_files: bytes,
) -> bytes:
    """Mirror the MNCS chunk contract for host-side differential checks.

    The byte order is declared by the packaged Forge MNCS serialization module. This
    helper only materializes bytes; SHA-256 remains an explicit host boundary.
    """

    if len(parent_digest) != 32 or len(source_digest) != 32:
        raise ValueError("parent_digest and source_digest must each be 32 bytes")
    if len(changed_files) != 4:
        raise ValueError("changed_files must be exactly 4 bytes")
    try:
        status_code = NATIVE_STATUS_CODES[status]
    except KeyError as exc:
        raise ValueError("status must be PASS, FAIL, or UNKNOWN") from exc
    return bytes((67, 1, status_code)) + parent_digest + source_digest + changed_files


def canonical_candidate_digest(
    parent_digest: bytes,
    source_digest: bytes,
    status: str,
    changed_files: bytes,
) -> bytes:
    """Hash host-materialized candidate bytes at the declared boundary."""

    return hashlib.sha256(
        canonical_candidate_material(parent_digest, source_digest, status, changed_files)
    ).digest()


def selected_library_root(language: Path | None) -> Path | None:
    """Provider-owned effective stdlib selection; no Language ownership guess."""
    explicit = os.environ.get("MNCS_LIBRARY_ROOT")
    if explicit:
        return Path(explicit).expanduser().resolve()
    provider = os.environ.get("MNCS_STDLIB_ROOT")
    if provider:
        return Path(provider).expanduser().resolve() / "library"
    if language is not None:
        dedicated = language.parent / "mncs-stdlib/library"
        if dedicated.is_dir():
            return dedicated.resolve()
        legacy = language / "library"
        if legacy.is_dir():
            return legacy.resolve()
    return None


class NativeForgeAdapter:
    """Execute the language-owned Forge application without per-query processes."""

    def __init__(
        self,
        forge_root: Path,
        *,
        language_root: Path | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        output_bytes: int = DEFAULT_OUTPUT_BYTES,
        runner: Runner | None = None,
    ) -> None:
        self.forge_root = forge_root.resolve()
        self.language_root = self._discover_language_root(language_root)
        self.library_root = selected_library_root(self.language_root)
        self.timeout_seconds = timeout_seconds
        self.output_bytes = output_bytes
        self.runner = runner
        self._assurance_cache_option_supported: bool | None = None
        self._session_lock = threading.RLock()
        self._canonical_application = None
        self._retained_session: RetainedEmbedSession | None = None
        self._retained_identity: str | None = None
        self._retained_artifact_identity: str | None = None
        self._identity_signature: tuple[tuple[str, int, int, int, int], ...] | None = None
        self._identity_environment_signature: tuple[tuple[str, str], ...] | None = None
        self._identity_value: str | None = None
        self._process_invocations = 0
        self._retained_invocations = 0
        self._retained_call_mean_seconds = 0.0
        self._retained_call_max_seconds = 0.0
        self._artifact_cache_override: Path | None = None
        self._native_caches = {
            name: BoundedNativeCache(
                max_bytes=(
                    _NATIVE_ABI_CACHE_MAX_BYTES if name == "abi" else _NATIVE_CACHE_MAX_BYTES
                )
            )
            for name in (
                "lifecycle",
                "lifecycle_projection",
                "reconciliation",
                "readiness",
                "provider_policy",
                "bundle",
                "abi",
            )
        }
        self._resource_stack = ExitStack()
        configured_source = os.environ.get("MNCS_FORGE_NATIVE_SOURCE")
        if configured_source:
            self.native_source = Path(configured_source).expanduser().resolve()
            self.native_root = self.native_source.parent
        else:
            resource_root = files("mncs_forge.resources").joinpath("native", "forge")
            self.native_root = self._resource_stack.enter_context(as_file(resource_root))
            self.native_source = self.native_root / "core.mncs"
        self.assurance_descriptor = self.native_root / "assurance-application.json"

    def __del__(self) -> None:
        with suppress(Exception):
            self.close()

    def close(self) -> None:
        """Release adapter-owned retained application state at Forge shutdown."""

        lock = getattr(self, "_session_lock", None)
        if lock is None:  # pragma: no cover - partially constructed adapter
            return
        with lock:
            session = self._retained_session
            if session is not None:
                with suppress(Exception):
                    session.close()
                self._retained_session = None
                self._retained_identity = None
                self._retained_artifact_identity = None
        canonical = getattr(self, "_canonical_application", None)
        if canonical is not None:
            canonical.close()
            self._canonical_application = None
        for cache in getattr(self, "_native_caches", {}).values():
            cache.clear()
        # ``as_file`` normally resolves to the installed filesystem. This
        # also covers zip-backed importers and test fixtures.
        stack = getattr(self, "_resource_stack", None)
        if stack is not None:
            with suppress(Exception):
                stack.close()

    @staticmethod
    def _discover_language_root(explicit: Path | None) -> Path | None:
        candidates: list[Path] = []
        configured = os.environ.get("MNCS_LANGUAGE_ROOT")
        if configured:
            candidates.append(Path(configured))
        if explicit is not None:
            candidates.append(explicit)
        candidates.extend(
            ancestor / "mncs-language" for ancestor in Path(__file__).resolve().parents
        )
        for candidate in candidates:
            root = candidate.resolve()
            if (root / "Cargo.toml").is_file():
                return root
        return None

    @property
    def available(self) -> bool:
        return (
            self.language_root is not None
            and self.library_root is not None
            and self.library_root.is_dir()
        )

    @property
    def source_available(self) -> bool:
        """Whether the packaged Forge MNCS entrypoint is available."""

        return self.native_source.is_file()

    @property
    def forge_modules_available(self) -> bool:
        return (
            all(
                (self.native_root / name).is_file()
                for name in (
                    "assurance.mncs",
                    "assurance_application.mncs",
                    "core.mncs",
                    "bundle.mncs",
                    "identity.mncs",
                    "lifecycle.mncs",
                    "reconciliation.mncs",
                    "readiness.mncs",
                    "provider_policy.mncs",
                    "records.mncs",
                    "serialization.mncs",
                )
            )
            and self.assurance_descriptor.is_file()
        )

    def ensure_available(self) -> None:
        """Fail closed when required native execution cannot be selected."""

        if self.language_root is None:
            raise ForgeError("NATIVE_UNAVAILABLE", "mncs-language checkout is unavailable")
        if self.library_root is None or not self.library_root.is_dir():
            raise ForgeError("NATIVE_UNAVAILABLE", "selected stdlib library is unavailable")
        if not self.forge_modules_available:
            raise ForgeError("NATIVE_UNAVAILABLE", "packaged Forge MNCS modules are unavailable")
        self._command()

    def status(self, mode: str) -> dict[str, object]:
        """Return an observable, non-authoritative native selection status."""

        if mode == "off":
            return {"mode": mode, "selected": False, "available": False, "reason": "disabled"}
        available = self.available and self.forge_modules_available
        if available:
            try:
                command = self._command()
            except ForgeError as exc:
                return {
                    "mode": mode,
                    "selected": False,
                    "available": False,
                    "reason": exc.code,
                }
            embed_library = self._embed_library(command)
            return {
                "mode": mode,
                "selected": embed_library is not None,
                "available": True,
                "command": list(command),
                "retained": embed_library is not None,
                "embed_library": str(embed_library) if embed_library is not None else None,
                "execution_composition": {
                    "pure_applications": "canonical-vm"
                    if self._canonical_selection()
                    else "stage0-reference",
                    "resource_policy": "canonical-vm"
                    if self._canonical_selection()
                    else "stage0-reference",
                    "host_grants": "stage0-reference/embed",
                    "stage0_backend": STAGE0_EMBED_BACKEND,
                },
                **self._selected_binary_observation(),
            }
        return {
            "mode": mode,
            "selected": False,
            "available": False,
            "reason": "NATIVE_UNAVAILABLE",
        }

    def _selected_binary_observation(self) -> dict[str, object]:
        """Describe the selected prebuilt binary for provenance inspection.

        The observation is best-effort host metadata, never semantic input:
        cache keys already bind the binary content through
        :meth:`semantic_input_identity`.
        """

        assert self.language_root is not None
        try:
            selected = self._command()[0]
        except (IndexError, ForgeError):
            return {}
        for relative in (Path("target/release/mncs"), Path("target/debug/mncs")):
            binary = self.language_root / relative
            try:
                if os.path.samefile(binary, selected):
                    modified = datetime.fromtimestamp(
                        binary.stat().st_mtime_ns / 1_000_000_000, tz=UTC
                    ).isoformat()
                    return {
                        "binary": binary.as_posix(),
                        "binary_modified_at": modified,
                    }
            except OSError:
                continue
        return {}

    def _candidate_binaries(self) -> list[Path]:
        """Return usable prebuilt CLI binaries, newest build first.

        A stale release build predating the current checkout or library
        sources fails elaboration of newer standard-library modules, so
        release builds do not unconditionally win over newer debug builds.
        Ordering is total (mtime, then path) to keep selection deterministic.
        """

        assert self.language_root is not None
        candidates: list[tuple[int, str, Path]] = []
        for relative in (Path("target/release/mncs"), Path("target/debug/mncs")):
            binary = self.language_root / relative
            try:
                if not (binary.is_file() and os.access(binary, os.X_OK)):
                    continue
                mtime_ns = binary.stat().st_mtime_ns
            except OSError:
                continue
            candidates.append((mtime_ns, binary.as_posix(), binary))
        candidates.sort(reverse=True)
        return [binary for _, _, binary in candidates]

    def _command(self) -> list[str]:
        configured = os.environ.get("MNCS_CLI")
        if configured:
            if "\x00" in configured:
                raise ForgeError("NATIVE_CONFIG_INVALID", "MNCS_CLI contains NUL")
            return [configured]
        if self.language_root is None:
            raise ForgeError(
                "NATIVE_UNAVAILABLE",
                "mncs-language sibling checkout is unavailable; native Forge is UNKNOWN",
            )
        cargo = shutil.which("cargo")
        if cargo is None:
            raise ForgeError("NATIVE_UNAVAILABLE", "cargo is not available")
        if self.source_available:
            candidates = self._candidate_binaries()
            if candidates:
                # The CLI loads Forge source at invocation time. Its
                # timestamp therefore does not need to track the source
                # checkout, and using the built binary keeps lifecycle
                # preflights bounded without a cargo rebuild per call.
                return [str(candidates[0])]
        return [
            cargo,
            "run",
            "--quiet",
            "--manifest-path",
            str(self.language_root / "Cargo.toml"),
            "-p",
            "mncs-cli",
            "--",
        ]

    def _embed_library(self, command: Sequence[str] | None = None) -> Path | None:
        """Select the language-owned C ABI library matching the CLI build."""

        configured = os.environ.get("MNCS_EMBED_LIB")
        if configured:
            path = Path(configured).expanduser().resolve()
            return path if path.is_file() else None
        if self.language_root is None:
            return None
        selected = Path((command or self._command())[0])
        target_dir: Path | None = None
        for name in ("debug", "release"):
            candidate = self.language_root / "target" / name
            if selected.resolve().parent == candidate.resolve():
                target_dir = candidate
                break
        candidates: list[Path] = []
        if target_dir is not None:
            candidates.append(target_dir / "libmncs_embed.so")
            candidates.append(target_dir / "libmncs_embed.dylib")
            candidates.append(target_dir / "mncs_embed.dll")
        for name in ("release", "debug"):
            candidate_dir = self.language_root / "target" / name
            candidates.extend(
                (
                    candidate_dir / "libmncs_embed.so",
                    candidate_dir / "libmncs_embed.dylib",
                    candidate_dir / "mncs_embed.dll",
                )
            )
        existing = [path for path in candidates if path.is_file()]
        if target_dir is not None:
            matching = [path for path in existing if path.parent == target_dir]
            if matching:
                return max(matching, key=lambda path: path.stat().st_mtime_ns)
        return max(existing, key=lambda path: path.stat().st_mtime_ns) if existing else None

    def _environment(self) -> dict[str, str]:
        if (
            self.language_root is None
            or self.library_root is None
            or not self.library_root.is_dir()
        ):
            raise ForgeError(
                "NATIVE_UNAVAILABLE",
                "selected compiler/stdlib is unavailable; native Forge is UNKNOWN",
            )
        environment = dict(os.environ)
        environment["MNCS_LIBRARY_PATH"] = os.pathsep.join(
            (str(self.library_root), str(self.native_root))
        )
        return environment

    def invoke(
        self,
        arguments: list[str],
        *,
        stdin: bytes = b"",
        output_cap: int | None = None,
    ) -> NativeInvocation:
        if self.language_root is None:
            raise ForgeError(
                "NATIVE_UNAVAILABLE",
                "mncs-language sibling checkout is unavailable; native Forge is UNKNOWN",
            )
        if not self.forge_root.is_dir():
            raise ForgeError("NATIVE_CONFIG_INVALID", "Forge root is not a directory")
        command = [*self._command(), *arguments]
        self._process_invocations = min(_COUNTER_MAX, self._process_invocations + 1)
        selected_output_cap = self.output_bytes if output_cap is None else output_cap
        if not 1 <= selected_output_cap <= NATIVE_ARTIFACT_OUTPUT_BYTES:
            raise ForgeError("NATIVE_CONFIG_INVALID", "native output cap is outside its hard bound")
        if self.runner is not None:
            result = self.runner.execute(
                command,
                cwd=self.forge_root,
                timeout=self.timeout_seconds,
                output_cap=selected_output_cap,
                stderr_cap=selected_output_cap,
                environment=self._environment(),
                stdin=stdin,
            )
        else:
            result = run_bounded(
                command,
                cwd=self.forge_root,
                timeout=self.timeout_seconds,
                output_cap=selected_output_cap,
                stderr_cap=selected_output_cap,
                environment=self._environment(),
                stdin=stdin,
            )
        payload: dict[str, Any] | None = None
        try:
            decoded = result.stdout.decode("utf-8")
            value = json.loads(decoded, object_pairs_hook=reject_duplicate_keys)
            if isinstance(value, dict):
                payload = value
        except (UnicodeDecodeError, ValueError):
            payload = None
        return NativeInvocation(
            command=tuple(command),
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            payload=payload,
            duration_seconds=result.duration_seconds,
        )

    @staticmethod
    def _content_identity(paths: list[Path]) -> str:
        digest = hashlib.sha256()
        for path in sorted(path for path in paths if path.is_file()):
            relative = path.as_posix().encode("utf-8")
            digest.update(len(relative).to_bytes(4, "big"))
            digest.update(relative)
            content = path.read_bytes()
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
        return digest.hexdigest()

    @staticmethod
    def _file_signature(paths: Sequence[Path]) -> tuple[tuple[str, int, int, int, int], ...]:
        """Return a cheap freshness signature for exact material inputs.

        Content is hashed only when this signature changes.  Normal edits
        change mtime/size/inode, so a resident supervisor does not rescan the
        compiler tree before every semantic query while still re-admitting a
        session when a relevant source or runtime artifact changes.
        """

        result: list[tuple[str, int, int, int, int]] = []
        for path in sorted({item.resolve() for item in paths}, key=lambda item: item.as_posix()):
            try:
                stat = path.stat()
            except OSError:
                result.append((path.as_posix(), -1, -1, -1, -1))
                continue
            result.append(
                (path.as_posix(), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
            )
        return tuple(result)

    def _identity_material(
        self, command: Sequence[str]
    ) -> tuple[list[Path], list[Path], list[Path]]:
        self.ensure_available()
        assert self.language_root is not None
        forge_sources = sorted(
            [path for path in self.native_root.iterdir() if path.is_file()],
            key=lambda path: path.as_posix(),
        )
        library_sources = sorted(
            self.library_root.rglob("*.mncs"),
            key=lambda path: path.as_posix(),
        )
        selected_binary = Path(command[0]) if command and Path(command[0]).is_file() else None
        embed_library = self._embed_library(command)
        if selected_binary is not None and embed_library is not None:
            runtime_inputs = [selected_binary, embed_library]
        elif selected_binary is not None:
            runtime_inputs = [selected_binary]
        else:
            # A cargo fallback is an explicit development escape hatch.  It
            # has no single admitted compiler executable, so bind its source
            # inputs as well as the cargo launcher.  The normal prebuilt path
            # never hashes the Rust compiler tree.
            runtime_inputs = [Path(command[0])] if command else []
            runtime_inputs.extend((self.language_root / "crates").rglob("*.rs"))
            runtime_inputs.extend(
                path
                for path in (self.language_root / "Cargo.toml", self.language_root / "Cargo.lock")
                if path.is_file()
            )
        canonical = self._canonical_selection()
        if canonical is not None:
            compiler_root = Path(canonical["MNCS_COMPILER_CHECKOUT"]).resolve()
            probe = Path(
                os.environ.get(
                    "MNCS_COMPILER_PROBE",
                    str(compiler_root / ".bootstrap/target/release/mncs-compiler-stage0-probe"),
                )
            ).resolve()
            try:
                info = json.loads(
                    __import__("subprocess")
                    .run(
                        [str(probe), "--producer-info"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=True,
                    )
                    .stdout
                )
            except (OSError, ValueError, __import__("subprocess").SubprocessError) as error:
                raise ForgeError("NATIVE_COMPOSITION_INVALID", str(error)) from error
            runtime_inputs.extend(
                [
                    probe,
                    Path(canonical["MNCS_VM_BIN"]),
                    compiler_root / "tools/vm_provider.py",
                    compiler_root / ".mncs/project.json",
                    Path(canonical["MNCS_VM_CHECKOUT"]) / "python/mncs_vm_client/__init__.py",
                ]
            )
            runtime_inputs.extend(compiler_root / name for name in info["receipt"]["source_inputs"])
        stdlib_bundle = os.environ.get("MNCS_STDLIB_BUNDLE")
        if stdlib_bundle:
            bundle_path = Path(stdlib_bundle).expanduser()
            if bundle_path.is_file():
                runtime_inputs.append(bundle_path)
        for key in ("MNCS_BACKEND_CONFIG", "MNCS_TARGET_PROFILE"):
            configured = os.environ.get(key)
            if configured:
                configured_path = Path(configured).expanduser()
                if configured_path.is_file():
                    runtime_inputs.append(configured_path)
        return forge_sources, library_sources, runtime_inputs

    def semantic_input_identity(self) -> str:
        """Identify every source/runtime input that can affect a native result."""

        command = self._command()
        forge_sources, library_sources, runtime_inputs = self._identity_material(command)
        paths = [*forge_sources, *library_sources, *runtime_inputs]
        signature = self._file_signature(paths)
        runtime_configuration = {
            key: os.environ.get(key, "")
            for key in (
                "MNCS_RUNTIME_PROFILE",
                "MNCS_STDLIB_BUNDLE",
                "MNCS_BACKEND_CONFIG",
                "MNCS_TARGET_PROFILE",
                "MNCS_COMPILER_CHECKOUT",
                "MNCS_COMPILER_PROBE",
                "MNCS_VM_CHECKOUT",
                "MNCS_VM_BIN",
            )
        }
        environment_signature = tuple(sorted(runtime_configuration.items()))
        if (
            self._identity_signature == signature
            and self._identity_environment_signature == environment_signature
            and self._identity_value is not None
        ):
            return self._identity_value
        identity = {
            "contract": NATIVE_EXECUTION_CONTRACT,
            "forge_sources": self._content_identity(forge_sources),
            "library_sources": self._content_identity(library_sources),
            "runtime_inputs": self._content_identity(runtime_inputs),
            "command": command,
            "backend": STAGE0_EMBED_BACKEND,
            "source_profile": NATIVE_SOURCE_PROFILE,
            "runtime_configuration": runtime_configuration,
            "library_path": str(self.library_root.resolve())
            if self.library_root is not None
            else None,
        }
        prior_identity = self._identity_value
        self._identity_signature = signature
        self._identity_environment_signature = environment_signature
        self._identity_value = hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if prior_identity is not None and prior_identity != self._identity_value:
            for cache in self._native_caches.values():
                cache.retain_semantic_identity(self._identity_value)
        return self._identity_value

    def _artifact_cache_path(self, identity: str) -> Path:
        if self._artifact_cache_override is not None:
            return self._artifact_cache_override / f"forge-core-{identity}.json"
        configured = os.environ.get("MNCS_NATIVE_APPLICATION_CACHE_DIR")
        if configured:
            root = Path(configured).expanduser()
            if not root.is_absolute():
                root = self.forge_root / root
        else:
            root = self.forge_root / ".mncs" / "cache" / "native-applications"
        return root / f"forge-core-{identity}.json"

    def _read_cached_artifact(self, identity: str) -> bytes | None:
        """Read the identity-addressed artifact without admitting it."""

        try:
            cached = self._artifact_cache_path(identity).read_bytes()
        except OSError:
            return None
        return cached or None

    def _compile_fresh_artifact(self, identity: str) -> bytes:
        """Compile the Forge core for one identity; semantic calls never use this path."""

        cache_path = self._artifact_cache_path(identity)
        with compile_workspace(self.forge_root) as directory:
            output_dir = Path(directory)
            command = [
                *self._command(),
                "compile",
                str(self.native_source.resolve()),
                "--emit",
                "backend",
                "--quiet",
                "--omit-result",
                "--output-dir",
                str(output_dir),
                "--target",
                STAGE0_EMBED_BACKEND,
            ]
            if self.runner is not None:
                result = self.runner.execute(
                    command,
                    cwd=self.forge_root,
                    timeout=self.timeout_seconds,
                    output_cap=max(self.output_bytes, NATIVE_ARTIFACT_OUTPUT_BYTES),
                    stderr_cap=max(self.output_bytes, NATIVE_ARTIFACT_OUTPUT_BYTES),
                    environment=self._environment(),
                )
            else:
                result = run_bounded(
                    command,
                    cwd=self.forge_root,
                    timeout=self.timeout_seconds,
                    output_cap=max(self.output_bytes, NATIVE_ARTIFACT_OUTPUT_BYTES),
                    stderr_cap=max(self.output_bytes, NATIVE_ARTIFACT_OUTPUT_BYTES),
                    environment=self._environment(),
                )
            artifact_path = output_dir / "backend.json"
            if result.returncode != 0 or not artifact_path.is_file():
                detail = (result.stderr or result.stdout)[-4000:].decode("utf-8", errors="replace")
                raise ForgeError(
                    "NATIVE_ADMISSION_FAILED",
                    "Forge MNCS application compilation/admission failed: " + detail,
                )
            artifact = artifact_path.read_bytes()
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
            temporary.write_bytes(artifact)
            os.replace(temporary, cache_path)
        except OSError:
            # The admitted artifact is still valid for this resident session;
            # an unwritable cache only loses the next-process warm hit.
            pass
        else:
            self._prune_artifact_cache(cache_path.parent, keep=cache_path.name)
        return artifact

    @staticmethod
    def _prune_artifact_cache(directory: Path, *, keep: str) -> None:
        """Bound the identity-addressed artifact cache to its newest entries.

        Best-effort: a concurrent compiler generation recreates any entry a
        prune removes. In-flight ``.*.tmp`` writes from other processes and
        the just-written entry are never touched.
        """

        try:
            entries = sorted(
                directory.glob("forge-core-*.json"),
                key=lambda path: path.stat().st_mtime_ns,
                reverse=True,
            )
        except OSError:
            return
        for stale in entries[NATIVE_ARTIFACT_CACHE_KEEP:]:
            if stale.name == keep:
                continue
            with suppress(OSError):
                stale.unlink()

    def _open_retained_session(
        self, embed_library: Path, artifact: bytes
    ) -> tuple[RetainedEmbedSession, str]:
        """Open one embed session and bind its language-reported identity."""

        try:
            session = RetainedEmbedSession(embed_library, artifact)
        except RetainedEmbedError as exc:
            raise ForgeError("NATIVE_ADMISSION_FAILED", str(exc)) from exc
        info = session.info()
        artifact_identity = info.get("artifact_identity")
        if not isinstance(artifact_identity, str) or not artifact_identity:
            session.close()
            raise ForgeError("NATIVE_ADMISSION_FAILED", "admitted artifact has no identity")
        return session, artifact_identity

    def ensure_session(self) -> RetainedEmbedSession:
        """Admit the exact Forge core artifact and retain one embed session.

        Single-flight within this adapter: concurrent callers needing the
        same uncached preparation share one compilation instead of each
        compiling. Preparation has no caller cancellation, so a waiter
        never cancels work another caller still needs. A cache hit opens
        the artifact exactly once: the validating session is adopted,
        never discarded and reopened.
        """

        identity = self.semantic_input_identity()
        with self._session_lock:
            if self._retained_session is not None and self._retained_identity == identity:
                return self._retained_session
            if self._retained_session is not None:
                self._retained_session.close()
                self._retained_session = None
                self._retained_identity = None
                self._retained_artifact_identity = None
            embed_library = self._embed_library()
            if embed_library is None:
                raise ForgeError(
                    "NATIVE_EMBED_UNAVAILABLE",
                    "the language-owned mncs-embed library is unavailable",
                )
            cache_path = self._artifact_cache_path(identity)
            cached = self._read_cached_artifact(identity)
            if cached is not None:
                try:
                    session, artifact_identity = self._open_retained_session(embed_library, cached)
                except ForgeError:
                    # A present-but-invalid cache entry is not an authority.
                    # The exact source/runtime identity below produces a
                    # fresh one, replacing the corrupt entry.
                    pass
                else:
                    self._prune_artifact_cache(cache_path.parent, keep=cache_path.name)
                    self._retained_session = session
                    self._retained_identity = identity
                    self._retained_artifact_identity = artifact_identity
                    return session
            artifact = self._compile_fresh_artifact(identity)
            session, artifact_identity = self._open_retained_session(embed_library, artifact)
            self._retained_session = session
            self._retained_identity = identity
            self._retained_artifact_identity = artifact_identity
            return session

    def process_effect_client(self) -> ProcessEffectClient:
        """Return a generic process-capability adapter over the retained core."""

        return ProcessEffectClient(self.ensure_session())

    def retained_status(self) -> dict[str, object]:
        session = self._retained_session
        return {
            "active": (session is not None and not session.closed)
            or (
                self._canonical_application is not None
                and self._canonical_application.session is not None
            ),
            "stage0_effect_runtime": "explicit Language embed",
            "canonical_vm": self._canonical_application.status()
            if self._canonical_application
            else None,
            "semantic_input_identity": self._retained_identity,
            "artifact_identity": self._retained_artifact_identity,
            "call_count": self._retained_invocations,
            "process_invocations": self._process_invocations,
            "mean_call_seconds": self._retained_call_mean_seconds,
            "max_call_seconds": self._retained_call_max_seconds,
        }

    def cache_status(self) -> dict[str, object]:
        """Return bounded cardinality and byte observations for resident projections."""

        return {name: cache.stats() for name, cache in self._native_caches.items()}

    def _execute_is_overridden(self) -> bool:
        bound = getattr(self.execute, "__func__", None)
        return bound is not NativeForgeAdapter.execute

    def _canonical_selection(self) -> dict[str, str] | None:
        selected = {
            key: os.environ.get(key, "")
            for key in (
                "MNCS_COMPILER_CHECKOUT",
                "MNCS_VM_CHECKOUT",
                "MNCS_VM_BIN",
                "MNCS_VM_ARTIFACT_CACHE",
            )
        }
        if not any(selected.values()):
            return None
        if not all(selected.values()):
            raise ForgeError(
                "NATIVE_COMPOSITION_INVALID", "canonical compiler/runtime selection is incomplete"
            )
        return selected

    def execute_canonical(
        self, source: Path, request: Mapping[str, object], *, libraries: Sequence[Path] = ()
    ) -> NativeInvocation:
        """Retain admission/indexes for explicit canonical source/request work."""
        selected = self._canonical_selection()
        if selected is None:
            raise ForgeError(
                "NATIVE_COMPOSITION_UNAVAILABLE", "no canonical compiler/runtime providers selected"
            )
        from .compiler_vm import CanonicalVmApplication

        started = __import__("time").perf_counter()
        try:
            selection_key = (tuple(sorted(selected.items())), os.environ.get("MNCS_COMPILER_PROBE"))
            if (
                self._canonical_application is not None
                and getattr(self, "_canonical_selection_key", None) != selection_key
            ):
                self._canonical_application.close()
                self._canonical_application = None
            if self._canonical_application is None:
                self._canonical_selection_key = selection_key
                self._canonical_application = CanonicalVmApplication(
                    compiler_checkout=Path(selected["MNCS_COMPILER_CHECKOUT"]),
                    vm_checkout=Path(selected["MNCS_VM_CHECKOUT"]),
                    executable=Path(selected["MNCS_VM_BIN"]),
                    cache=Path(selected["MNCS_VM_ARTIFACT_CACHE"]),
                    compiler_executable=Path(os.environ["MNCS_COMPILER_PROBE"])
                    if os.environ.get("MNCS_COMPILER_PROBE")
                    else None,
                    timeout=self.timeout_seconds,
                )
            result = self._canonical_application.call(source, dict(request), libraries=libraries)
        except (OSError, ValueError, RuntimeError) as error:
            raise ForgeError("NATIVE_CANONICAL_REFUSED", str(error)) from error
        payload = {
            **result["execution"],
            "vm_record": result["record"],
            "execution_provenance": result["execution_provenance"],
        }
        return NativeInvocation(
            command=(selected["MNCS_VM_BIN"], "serve"),
            returncode=0,
            stdout=json.dumps(payload).encode(),
            stderr=b"",
            payload=payload,
            duration_seconds=__import__("time").perf_counter() - started,
            transport="canonical-vm-retained",
        )

    def _execute_stage0_reference_cli(
        self,
        request: Mapping[str, object],
        *,
        source: Path | None = None,
        target_module: str | None = None,
    ) -> NativeInvocation:
        """Run the exact typed resource-identity grant through the selected Language CLI.

        Pure resource decisions use the canonical VM when it is selected. This
        compatibility path retains the structured digest grant when the
        selected toolchain has no retained host-grant provider.
        """
        target = request.get("target")
        arguments = request.get("arguments")
        if not isinstance(target, Mapping) or not isinstance(arguments, list):
            raise ForgeError("NATIVE_REQUEST_INVALID", "native request shape is invalid")
        module = target_module or target.get("module")
        function = target.get("function")
        if not isinstance(module, str) or not isinstance(function, str):
            raise ForgeError("NATIVE_REQUEST_INVALID", "native target is invalid")
        grants = request.get("grants", [])
        if not isinstance(grants, list) or any(not isinstance(grant, Mapping) for grant in grants):
            raise ForgeError("NATIVE_FALLBACK_GRANTS", "Stage-0 fallback grant shape is invalid")
        if grants and (
            function != "resource_budget_identity"
            or len(grants) != 1
            or set(grants[0]) != {"capability", "locator", "bytes"}
            or grants[0].get("capability") != "resource_budget_identity"
            or grants[0].get("locator") != "forge-resource-budget-identity"
            or grants[0].get("bytes") != []
        ):
            raise ForgeError(
                "NATIVE_FALLBACK_GRANTS",
                "Stage-0 fallback only admits the exact structured resource identity grant",
            )
        selected_source = (source or self.native_source).resolve()
        if not selected_source.is_file():
            raise ForgeError("NATIVE_UNAVAILABLE", "selected Stage-0 policy source is unavailable")
        try:
            step_budget = int(request.get("step_budget", 0))
        except (TypeError, ValueError) as exc:
            raise ForgeError("NATIVE_REQUEST_INVALID", "native step budget is invalid") from exc
        if not 0 < step_budget <= 10_000_000:
            raise ForgeError("NATIVE_REQUEST_INVALID", "native step budget is outside its bound")
        if self.library_root is None:
            raise ForgeError("NATIVE_UNAVAILABLE", "selected Language library root is unavailable")
        environment = self._environment()
        host_arguments = [self._host_call_value(argument) for argument in arguments]
        with tempfile.TemporaryDirectory(
            prefix=".mncs-resource-policy-", dir=self.forge_root
        ) as directory:
            arguments_path = Path(directory) / "arguments.json"
            arguments_path.write_text(
                json.dumps(host_arguments, separators=(",", ":"), ensure_ascii=False),
                encoding="utf-8",
            )
            command = [
                *self._command(),
                "call",
                str(selected_source),
                "--module",
                module,
                "--function",
                function,
                "--args",
                str(arguments_path),
                "--step-budget",
                str(step_budget),
            ]
            for library in (self.native_root, self.library_root):
                command.extend(("--library", str(library)))
            for grant in grants:
                command.extend(("--grant-structured", str(grant["capability"])))
            # Admission cannot invoke the runner whose resource gate it is
            # currently deciding. This pure policy call still uses Forge's
            # bounded subprocess transport, with a short fixed time ceiling.
            result = run_bounded(
                command,
                cwd=self.forge_root,
                timeout=min(self.timeout_seconds, 60.0),
                output_cap=self.output_bytes,
                stderr_cap=self.output_bytes,
                environment=environment,
            )
        payload: dict[str, Any] | None = None
        try:
            document = json.loads(result.stdout)
            call = document.get("call") if isinstance(document, dict) else None
            if isinstance(document, dict) and isinstance(call, dict):
                payload = dict(call)
                payload["status"] = document.get("status")
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = None
        return NativeInvocation(
            command=tuple(command),
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            payload=payload,
            duration_seconds=result.duration_seconds,
            transport="stage0-reference-cli",
        )

    def _semantic_invocation(
        self,
        request: Mapping[str, object],
        *,
        request_name: str,
        prefer_retained: bool = False,
    ) -> NativeInvocation:
        """Dispatch to the canonical VM, retained embedding, or typed-grant adapter."""

        target = request.get("target")
        arguments = request.get("arguments")
        if not isinstance(target, Mapping) or not isinstance(arguments, list):
            raise ForgeError("NATIVE_REQUEST_INVALID", "native request shape is invalid")
        module = target.get("module")
        function = target.get("function")
        if not isinstance(module, str) or not isinstance(function, str):
            raise ForgeError("NATIVE_REQUEST_INVALID", "native target is invalid")
        use_retained_session = prefer_retained and self._retained_session is not None
        grants = request.get("grants", [])
        if not isinstance(grants, list) or any(not isinstance(grant, Mapping) for grant in grants):
            raise ForgeError("NATIVE_REQUEST_INVALID", "native grants are not a list of objects")
        if (
            not use_retained_session
            and not grants
            and not self._execute_is_overridden()
            and self._canonical_selection() is not None
        ):
            assert self.library_root is not None
            return self.execute_canonical(
                self.native_source, request, libraries=(self.native_root, self.library_root)
            )
        if (
            self._execute_is_overridden() or self._embed_library() is None
        ) and not use_retained_session:
            if grants:
                if (
                    function == "resource_budget_identity"
                    and len(grants) == 1
                    and set(grants[0]) == {"capability", "locator", "bytes"}
                    and grants[0].get("capability") == "resource_budget_identity"
                    and grants[0].get("locator") == "forge-resource-budget-identity"
                    and grants[0].get("bytes") == []
                ):
                    return self._execute_stage0_reference_cli(
                        request,
                        source=self.native_root / "resource_policy.mncs",
                        target_module="mncs.forge.resource_policy.v1",
                    )
                raise ForgeError(
                    "NATIVE_EMBED_UNAVAILABLE",
                    "native host-granted calls require the retained language embedding",
                )
            with tempfile.TemporaryDirectory(
                prefix=".mncs-native-", dir=self.forge_root
            ) as directory:
                request_path = Path(directory) / request_name
                request_path.write_text(json.dumps(request), encoding="utf-8")
                return self.execute(self.native_source, request_path)
        session = self.ensure_session()
        try:
            payload, duration = session.call(
                module,
                function,
                arguments,
                step_budget=int(request.get("step_budget", 0)),
                grants=[dict(grant) for grant in grants],
            )
        except RetainedEmbedError as exc:
            raise ForgeError("NATIVE_EXECUTION", str(exc)) from exc
        prior_count = self._retained_invocations
        self._retained_invocations = min(_COUNTER_MAX, prior_count + 1)
        sample_count = max(self._retained_invocations, 1)
        self._retained_call_mean_seconds += (
            duration - self._retained_call_mean_seconds
        ) / sample_count
        self._retained_call_max_seconds = max(self._retained_call_max_seconds, duration)
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return NativeInvocation(
            command=("mncs-embed", self._retained_artifact_identity or "unknown"),
            returncode=0,
            stdout=encoded,
            stderr=b"",
            payload=payload,
            duration_seconds=duration,
            transport="retained",
        )

    def source_study(self, source: Path, *, node_id: str = "forge-native") -> NativeInvocation:
        return self.invoke(["source-study", str(source.resolve()), "--node-id", node_id])

    def execute(self, source: Path, request: Path, *, backend: bool = False) -> NativeInvocation:
        command = "execute-backend" if backend else "execute"
        return self.invoke([command, str(source.resolve()), str(request.resolve())])

    @staticmethod
    def _assurance_wire(value: NativeAssuranceInput) -> bytes:
        """Encode the fixed transport membrane for the generic run-app entrypoint."""

        if value.phase not in _ASSURANCE_PHASES.values():
            raise ForgeError("NATIVE_ASSURANCE_INPUT", "assurance phase is invalid")
        status_codes = _STATUS_VARIANTS
        statuses = (
            value.test_status,
            value.post_repair_test_status,
            value.debug_status,
            value.family_proof_status,
        )
        if any(status not in status_codes for status in statuses):
            raise ForgeError("NATIVE_ASSURANCE_INPUT", "assurance status is invalid")
        flags = (
            value.test_present,
            value.failing_execution_present,
            value.post_repair_test_present,
            value.family_proof_present,
            value.plan_present,
            value.plan_current,
            value.repair_requested,
            value.repair_arguments_complete,
            value.repair_admissible,
            value.source_changed,
            value.rebound_plan_present,
            value.rebound_plan_current,
            value.proof_required,
            value.proof_sufficient,
            value.identity_binding_valid,
            value.evidence_fresh,
            value.provider_evidence_present,
        )
        if not all(isinstance(flag, bool) for flag in flags):
            raise ForgeError("NATIVE_ASSURANCE_INPUT", "assurance presence flags are invalid")
        phase_code = 0 if value.phase == "InitialVerification" else 1
        wire = bytes(
            (
                70,
                1,
                phase_code,
                status_codes[value.test_status],
                status_codes[value.post_repair_test_status],
                status_codes[value.debug_status],
                status_codes[value.family_proof_status],
                *(1 if flag else 0 for flag in flags),
            )
        )
        if len(wire) != _ASSURANCE_WIRE_LENGTH:
            raise ForgeError("NATIVE_ASSURANCE_INPUT", "assurance wire shape is invalid")
        return wire

    def _assurance_cache_dir(self) -> Path:
        configured = os.environ.get("MNCS_NATIVE_APPLICATION_CACHE_DIR")
        if configured:
            path = Path(configured).expanduser()
            return path if path.is_absolute() else self.forge_root / path
        return self.forge_root / ".mncs" / "cache" / "native-applications"

    def assurance_loop(self, value: NativeAssuranceInput) -> NativeAssuranceDecision:
        """Run the canonical Forge assurance state machine in the retained core."""

        if not isinstance(value, NativeAssuranceInput):
            raise ForgeError("NATIVE_ASSURANCE_INPUT", "assurance input is not typed")
        self.ensure_available()
        abi = self.language_owned_abi()
        function_contract = abi.functions.get("assurance_loop")
        if function_contract is None:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "assurance loop function is absent")
        inputs = function_contract.get("inputs")
        outputs = function_contract.get("outputs")
        if (
            not isinstance(inputs, list)
            or len(inputs) != 1
            or not isinstance(outputs, list)
            or len(outputs) != 1
        ):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "assurance loop ABI has invalid arity")
        input_contract = inputs[0].get("record") if isinstance(inputs[0], Mapping) else None
        output_contract = outputs[0].get("record") if isinstance(outputs[0], Mapping) else None
        if not isinstance(input_contract, Mapping) or not isinstance(output_contract, Mapping):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "assurance loop ABI is not record-based")
        input_type = input_contract.get("type_identity")
        output_type = output_contract.get("type_identity")
        if not isinstance(input_type, str) or not isinstance(output_type, str):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "assurance loop ABI identities are malformed")
        evidence_type = self._abi_record_type(
            abi, "ForgeEvidenceState", context="ForgeEvidenceState"
        )
        evidence_fields = {
            "test_status": self._abi_finite_value(
                abi, "Status", value.test_status, context="assurance test status"
            ),
            "post_repair_test_status": self._abi_finite_value(
                abi,
                "Status",
                value.post_repair_test_status,
                context="assurance post-repair test status",
            ),
            "debug_status": self._abi_finite_value(
                abi, "Status", value.debug_status, context="assurance debug status"
            ),
            "family_proof_status": self._abi_finite_value(
                abi, "Status", value.family_proof_status, context="assurance family proof status"
            ),
            "test_present": {"boolean": {"value": value.test_present}},
            "failing_execution_present": {"boolean": {"value": value.failing_execution_present}},
            "post_repair_test_present": {"boolean": {"value": value.post_repair_test_present}},
            "family_proof_present": {"boolean": {"value": value.family_proof_present}},
            "plan_present": {"boolean": {"value": value.plan_present}},
            "plan_current": {"boolean": {"value": value.plan_current}},
            "repair_requested": {"boolean": {"value": value.repair_requested}},
            "repair_arguments_complete": {"boolean": {"value": value.repair_arguments_complete}},
            "repair_admissible": {"boolean": {"value": value.repair_admissible}},
            "source_changed": {"boolean": {"value": value.source_changed}},
            "rebound_plan_present": {"boolean": {"value": value.rebound_plan_present}},
            "rebound_plan_current": {"boolean": {"value": value.rebound_plan_current}},
            "proof_required": {"boolean": {"value": value.proof_required}},
            "proof_sufficient": {"boolean": {"value": value.proof_sufficient}},
            "identity_binding_valid": {"boolean": {"value": value.identity_binding_valid}},
            "evidence_fresh": {"boolean": {"value": value.evidence_fresh}},
            "provider_evidence_present": {"boolean": {"value": value.provider_evidence_present}},
        }
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "assurance_loop"},
            "arguments": [
                self._record_value(
                    input_type,
                    "ForgeLoopInput",
                    {
                        "evidence": self._record_value(
                            evidence_type, "ForgeEvidenceState", evidence_fields
                        ),
                        "phase": self._abi_finite_value(
                            abi, "LoopPhase", value.phase, context="assurance phase"
                        ),
                        "valid": {"boolean": {"value": True}},
                    },
                )
            ],
            "step_budget": 200_000,
        }
        invocation = self._semantic_invocation(request, request_name="assurance-request.json")
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_ASSURANCE_UNKNOWN",
                "native Forge assurance loop did not return a valid retained decision "
                f"(returncode {invocation.returncode})",
            )
        returned = invocation.payload.get("returned")
        if (
            not isinstance(returned, list)
            or len(returned) != 1
            or not isinstance(returned[0], Mapping)
            or not isinstance(returned[0].get("record"), Mapping)
            or returned[0]["record"].get("type_identity") != output_type
        ):
            raise ForgeError(
                "NATIVE_ABI_MISMATCH", "assurance loop result type disagrees with language ABI"
            )
        result_fields = self._record_fields(invocation.payload, context="assurance loop")
        state_type = self._abi_record_type(abi, "ForgeLoopState", context="ForgeLoopState")
        state_fields = self._record_value_fields(
            result_fields.get("state"), state_type, context="assurance loop state"
        )
        status = self._abi_finite_variant(
            result_fields.get("status"), abi, "Status", context="assurance status"
        )
        decision = self._abi_finite_variant(
            result_fields.get("decision"), abi, "LoopDecision", context="assurance decision"
        )
        next_action = self._abi_finite_variant(
            result_fields.get("next_action"), abi, "NextAction", context="assurance next action"
        )
        stop_reason = self._abi_finite_variant(
            result_fields.get("stop_reason"), abi, "StopReason", context="assurance stop reason"
        )
        phase = self._abi_finite_variant(
            state_fields.get("phase"), abi, "LoopPhase", context="assurance phase"
        )
        terminal = self._boolean(result_fields.get("terminal"), context="assurance terminal flag")
        valid = self._boolean(result_fields.get("valid"), context="assurance validity")
        if not valid:
            raise ForgeError(
                "NATIVE_ASSURANCE_UNKNOWN",
                "native assurance result is invalid",
            )
        return NativeAssuranceDecision(
            status=str(status),
            decision=str(decision),
            next_action=str(next_action),
            stop_reason=str(stop_reason),
            phase=str(phase),
            terminal=terminal,
            valid=valid,
            duration_seconds=invocation.duration_seconds,
        )

    def execution_assurance_request_validate(
        self, requested_properties: Sequence[str]
    ) -> NativeExecutionAssuranceRequestDecision:
        """Validate exact assurance property names and project request flags in MNCS."""

        if isinstance(requested_properties, (str, bytes)) or not isinstance(
            requested_properties, Sequence
        ):
            raise ForgeError(
                "NATIVE_ASSURANCE_INPUT", "assurance properties must be a bounded sequence"
            )
        if len(requested_properties) > _ASSURANCE_REQUEST_MAX_ITEMS:
            raise ForgeError(
                "NATIVE_ASSURANCE_INPUT",
                f"assurance properties exceed {_ASSURANCE_REQUEST_MAX_ITEMS} items",
            )
        encoded_properties: list[dict[str, object]] = []
        for index, value in enumerate(requested_properties):
            if not isinstance(value, str):
                raise ForgeError(
                    "NATIVE_ASSURANCE_INPUT",
                    f"assurance property {index} must be text",
                )
            try:
                encoded = value.encode("utf-8")
            except UnicodeEncodeError as error:
                raise ForgeError(
                    "NATIVE_ASSURANCE_INPUT",
                    f"assurance property {index} is not valid UTF-8 text",
                ) from error
            if len(encoded) > _ASSURANCE_REQUEST_MAX_TEXT_BYTES:
                raise ForgeError(
                    "NATIVE_ASSURANCE_INPUT",
                    f"assurance property {index} exceeds "
                    f"{_ASSURANCE_REQUEST_MAX_TEXT_BYTES} UTF-8 bytes",
                )
            encoded_properties.append(
                self._sequence_value([{"byte": {"value": byte}} for byte in encoded])
            )

        self.ensure_available()
        abi = self.language_owned_abi()
        function_name = "execution_assurance_request_validate"
        function_contract = abi.functions.get(function_name)
        if function_contract is None:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "execution assurance request policy is absent")
        declaring_module = function_contract.get("declaring_module")
        if not isinstance(declaring_module, str) or not declaring_module:
            raise ForgeError(
                "NATIVE_ABI_UNKNOWN", "execution assurance request has no declaring module"
            )
        input_type = self._abi_record_type(
            abi, "ExecutionAssuranceRequestInput", context="ExecutionAssuranceRequestInput"
        )
        output_type = self._abi_record_type(
            abi, "ExecutionAssuranceRequestDecision", context="ExecutionAssuranceRequestDecision"
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": declaring_module, "function": function_name},
            "arguments": [
                self._record_value(
                    input_type,
                    "ExecutionAssuranceRequestInput",
                    {"requested_properties": self._sequence_value(encoded_properties)},
                )
            ],
            "step_budget": 50_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="execution-assurance-request-validation.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_ASSURANCE_UNKNOWN",
                "native execution assurance request validation did not return a decision "
                f"(returncode {invocation.returncode})",
            )
        returned = invocation.payload.get("returned")
        if (
            not isinstance(returned, list)
            or len(returned) != 1
            or not isinstance(returned[0], Mapping)
            or not isinstance(returned[0].get("record"), Mapping)
            or returned[0]["record"].get("type_identity") != output_type
        ):
            raise ForgeError(
                "NATIVE_ABI_MISMATCH", "execution assurance request result type is invalid"
            )
        result_fields = self._record_fields(
            invocation.payload, context="execution assurance request validation"
        )
        status = self._abi_finite_variant(
            result_fields.get("status"),
            abi,
            "ExecutionAssuranceRequestStatus",
            context="execution assurance request status",
        )
        valid = self._boolean(
            result_fields.get("valid"), context="execution assurance request validity"
        )
        requested = {
            name: self._boolean(result_fields.get(name), context=f"{name} request flag")
            for name in (
                "requested_runner_capability",
                "requested_filesystem_isolation",
                "requested_network_isolation",
                "requested_containerization",
                "requested_same_operator_execution",
            )
        }
        if (status == "Valid") != valid:
            raise ForgeError(
                "NATIVE_ABI_MISMATCH", "execution assurance request status and validity disagree"
            )
        return NativeExecutionAssuranceRequestDecision(
            status=status,
            valid=valid,
            requested_runner_capability=requested["requested_runner_capability"],
            requested_filesystem_isolation=requested["requested_filesystem_isolation"],
            requested_network_isolation=requested["requested_network_isolation"],
            requested_containerization=requested["requested_containerization"],
            requested_same_operator_execution=requested["requested_same_operator_execution"],
            duration_seconds=invocation.duration_seconds,
        )

    def execution_assurance_assess(
        self, value: NativeExecutionAssuranceInput
    ) -> NativeExecutionAssuranceDecision:
        """Classify normalized execution receipt facts through Forge's MNCS policy."""

        if not isinstance(value, NativeExecutionAssuranceInput):
            raise ForgeError("NATIVE_ASSURANCE_INPUT", "execution assurance input is not typed")
        boolean_fields = (
            value.local_process_runner,
            value.property_map_complete,
            value.complete_receipt_missing,
            value.receipt_complete,
            value.requested_runner_capability,
            value.requested_filesystem_isolation,
            value.requested_network_isolation,
            value.requested_containerization,
            value.requested_same_operator_execution,
        )
        property_states = (
            value.runner_capability_state,
            value.filesystem_isolation_state,
            value.network_isolation_state,
            value.containerization_state,
            value.same_operator_execution_state,
        )
        if not all(isinstance(flag, bool) for flag in boolean_fields):
            raise ForgeError("NATIVE_ASSURANCE_INPUT", "execution assurance flags are malformed")
        if any(
            state not in {"Established", "NotEstablished", "Unknown", "Unreadable"}
            for state in property_states
        ):
            raise ForgeError("NATIVE_ASSURANCE_INPUT", "execution property state is invalid")

        self.ensure_available()
        abi = self.language_owned_abi()
        function_contract = abi.functions.get("execution_assurance_assess")
        if function_contract is None:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "execution assurance policy is absent")
        declaring_module = function_contract.get("declaring_module")
        if not isinstance(declaring_module, str) or not declaring_module:
            raise ForgeError(
                "NATIVE_ABI_UNKNOWN", "execution assurance function has no declaring module"
            )
        inputs = function_contract.get("inputs")
        outputs = function_contract.get("outputs")
        if (
            not isinstance(inputs, list)
            or len(inputs) != 1
            or not isinstance(outputs, list)
            or len(outputs) != 1
        ):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "execution assurance ABI has invalid arity")
        input_contract = inputs[0].get("record") if isinstance(inputs[0], Mapping) else None
        output_contract = outputs[0].get("record") if isinstance(outputs[0], Mapping) else None
        if not isinstance(input_contract, Mapping) or not isinstance(output_contract, Mapping):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "execution assurance ABI is not record-based")
        input_type = input_contract.get("type_identity")
        output_type = output_contract.get("type_identity")
        if not isinstance(input_type, str) or not isinstance(output_type, str):
            raise ForgeError(
                "NATIVE_ABI_UNKNOWN", "execution assurance ABI identities are malformed"
            )

        fields: dict[str, object] = {
            "local_process_runner": {"boolean": {"value": value.local_process_runner}},
            "property_map_complete": {"boolean": {"value": value.property_map_complete}},
            "complete_receipt_missing": {"boolean": {"value": value.complete_receipt_missing}},
            "receipt_complete": {"boolean": {"value": value.receipt_complete}},
        }
        for property_name, requested, state in (
            (
                "runner_capability",
                value.requested_runner_capability,
                value.runner_capability_state,
            ),
            (
                "filesystem_isolation",
                value.requested_filesystem_isolation,
                value.filesystem_isolation_state,
            ),
            (
                "network_isolation",
                value.requested_network_isolation,
                value.network_isolation_state,
            ),
            (
                "containerization",
                value.requested_containerization,
                value.containerization_state,
            ),
            (
                "same_operator_execution",
                value.requested_same_operator_execution,
                value.same_operator_execution_state,
            ),
        ):
            fields[f"requested_{property_name}"] = {"boolean": {"value": requested}}
            fields[f"{property_name}_state"] = self._abi_finite_value(
                abi,
                "ExecutionPropertyState",
                state,
                context=f"execution property {property_name}",
            )

        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": declaring_module, "function": "execution_assurance_assess"},
            "arguments": [
                self._record_value(
                    input_type,
                    "ExecutionAssuranceInput",
                    fields,
                )
            ],
            "step_budget": 200_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="execution-assurance-request.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_ASSURANCE_UNKNOWN",
                "native execution assurance did not return a valid retained decision "
                f"(returncode {invocation.returncode})",
            )
        returned = invocation.payload.get("returned")
        if (
            not isinstance(returned, list)
            or len(returned) != 1
            or not isinstance(returned[0], Mapping)
            or not isinstance(returned[0].get("record"), Mapping)
            or returned[0]["record"].get("type_identity") != output_type
        ):
            raise ForgeError(
                "NATIVE_ABI_MISMATCH",
                "execution assurance result type disagrees with language ABI",
            )
        result_fields = self._record_fields(invocation.payload, context="execution assurance")
        status = self._abi_finite_variant(
            result_fields.get("status"), abi, "Status", context="execution assurance status"
        )
        isolation_conflict = self._abi_finite_variant(
            result_fields.get("isolation_conflict"),
            abi,
            "IsolationConflict",
            context="execution isolation conflict",
        )
        findings = {
            name: self._abi_finite_variant(
                result_fields.get(name),
                abi,
                "ExecutionPropertyFinding",
                context=f"execution property finding {name}",
            )
            for name in (
                "runner_capability",
                "filesystem_isolation",
                "network_isolation",
                "containerization",
                "same_operator_execution",
            )
        }
        return NativeExecutionAssuranceDecision(
            status=str(status),
            valid=self._boolean(result_fields.get("valid"), context="execution assurance validity"),
            property_map_incomplete=self._boolean(
                result_fields.get("property_map_incomplete"),
                context="execution property map completeness",
            ),
            complete_receipt_missing=self._boolean(
                result_fields.get("complete_receipt_missing"),
                context="complete execution receipt presence",
            ),
            receipt_incomplete=self._boolean(
                result_fields.get("receipt_incomplete"),
                context="execution receipt completeness",
            ),
            isolation_conflict=str(isolation_conflict),
            runner_capability=str(findings["runner_capability"]),
            filesystem_isolation=str(findings["filesystem_isolation"]),
            network_isolation=str(findings["network_isolation"]),
            containerization=str(findings["containerization"]),
            same_operator_execution=str(findings["same_operator_execution"]),
            duration_seconds=invocation.duration_seconds,
        )

    def resource_budget_select(
        self,
        observation: Mapping[str, object],
        settings: Mapping[str, object],
    ) -> NativeResourceBudgetDecision:
        """Serialize host observations/configuration and execute native policy."""

        self.ensure_available()
        abi = self.language_owned_abi()
        function_contract = abi.functions.get("resource_budget_select")
        if function_contract is None:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "resource budget function is absent")
        inputs = function_contract.get("inputs")
        outputs = function_contract.get("outputs")
        if (
            not isinstance(inputs, list)
            or len(inputs) != 2
            or not isinstance(outputs, list)
            or len(outputs) != 1
        ):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "resource budget function ABI has invalid arity")

        observation_type = self._abi_record_type(
            abi, "ResourceObservation", context="ResourceObservation"
        )
        policy_type = self._abi_record_type(abi, "ResourcePolicy", context="ResourcePolicy")
        output_type = self._abi_record_type(
            abi, "ResourceBudgetDecision", context="ResourceBudgetDecision"
        )
        host_total = observation.get("host_memory_total_bytes")
        cgroup_max = observation.get("cgroup_memory_max_bytes")
        has_host_total = isinstance(host_total, int) and not isinstance(host_total, bool)
        has_cgroup_max = isinstance(cgroup_max, int) and not isinstance(cgroup_max, bool)
        for value, present, context in (
            (host_total, has_host_total, "host memory observation"),
            (cgroup_max, has_cgroup_max, "cgroup memory observation"),
        ):
            if present and not -(1 << 63) <= int(value) < (1 << 63):
                raise ForgeError("NATIVE_RESOURCE_INPUT", f"{context} is outside the i64 ABI")

        fields_valid = True

        def integer_setting(key: str, *, ignore_invalid: bool = False) -> tuple[bool, int]:
            nonlocal fields_valid
            if key not in settings:
                return False, 0
            raw = settings[key]
            if not isinstance(raw, int) or isinstance(raw, bool):
                if not ignore_invalid:
                    fields_valid = False
                return False, 0
            return True, min((1 << 63) - 1, max(-(1 << 63), raw))

        def float_setting(key: str) -> tuple[bool, float]:
            nonlocal fields_valid
            if key not in settings:
                return False, 0.0
            raw = settings[key]
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                fields_valid = False
                return True, 0.0
            try:
                value = float(raw)
            except (OverflowError, ValueError):
                fields_valid = False
                return True, 0.0
            if not math.isfinite(value):
                fields_valid = False
                return True, 0.0
            return True, value

        has_fraction, fraction = float_setting("memory_fraction")
        has_memory_cap, memory_cap = integer_setting("memory_cap_bytes")
        has_memory_max, memory_max = integer_setting("memory_max_bytes", ignore_invalid=True)
        has_tasks_max, tasks_max = integer_setting("pids_limit")
        has_concurrency_max, concurrency_max = integer_setting("concurrency_limit")
        has_runtime_max, runtime_max = float_setting("runtime_max_seconds")

        observation_value = self._record_value(
            observation_type,
            "ResourceObservation",
            {
                "has_host_memory_total": self._mncs_boolean(has_host_total),
                "host_memory_total_bytes": self._mncs_integer(
                    int(host_total) if has_host_total else 0
                ),
                "has_cgroup_memory_max": self._mncs_boolean(has_cgroup_max),
                "cgroup_memory_max_bytes": self._mncs_integer(
                    int(cgroup_max) if has_cgroup_max else 0
                ),
            },
        )
        policy_value = self._record_value(
            policy_type,
            "ResourcePolicy",
            {
                "fields_valid": self._mncs_boolean(fields_valid),
                "has_memory_fraction": self._mncs_boolean(has_fraction),
                "memory_fraction": self._mncs_float(fraction),
                "has_memory_cap": self._mncs_boolean(has_memory_cap),
                "memory_cap_bytes": self._mncs_integer(memory_cap),
                "has_memory_max": self._mncs_boolean(has_memory_max),
                "memory_max_bytes": self._mncs_integer(memory_max),
                "has_tasks_max": self._mncs_boolean(has_tasks_max),
                "tasks_max": self._mncs_integer(tasks_max),
                "has_concurrency_max": self._mncs_boolean(has_concurrency_max),
                "concurrency_max": self._mncs_integer(concurrency_max),
                "has_runtime_max": self._mncs_boolean(has_runtime_max),
                "runtime_max_seconds": self._mncs_float(runtime_max),
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "resource_budget_select"},
            "arguments": [observation_value, policy_value],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(request, request_name="resource-budget-request.json")
        if not invocation.ok or invocation.payload is None:
            diagnostic = (
                (invocation.stderr or invocation.stdout)
                .decode("utf-8", errors="replace")
                .strip()[:512]
            )
            detail = (
                f" (transport={invocation.transport}, returncode={invocation.returncode}"
                + (f", diagnostic={diagnostic}" if diagnostic else ", no structured response")
                + ")"
            )
            raise ForgeError(
                "NATIVE_RESOURCE_UNKNOWN",
                "native resource budget call failed" + detail,
            )
        if invocation.payload.get("status") != "returned":
            details = invocation.payload.get("failure_reason")
            raise ForgeError(
                "NATIVE_RESOURCE_UNKNOWN",
                f"resource policy execution did not return through {invocation.transport}: "
                f"{details if details is not None else invocation.payload.get('status')}",
            )
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "resource budget result arity is invalid")
        result_fields = self._record_value_fields(
            returned[0], output_type, context="resource budget result"
        )
        status = self._abi_finite_variant(
            result_fields.get("status"),
            abi,
            "ResourceBudgetStatus",
            context="resource budget status",
        )
        if status not in {"Selected", "Unavailable", "InvalidPolicy"}:
            raise ForgeError("NATIVE_ABI_MISMATCH", "resource budget status is unknown")
        return NativeResourceBudgetDecision(
            status=status,
            memory_high_bytes=self._integer(
                result_fields.get("memory_high_bytes"), context="resource budget MemoryHigh"
            ),
            memory_max_bytes=self._integer(
                result_fields.get("memory_max_bytes"), context="resource budget MemoryMax"
            ),
            memory_swap_max_bytes=self._integer(
                result_fields.get("memory_swap_max_bytes"), context="resource budget swap maximum"
            ),
            tasks_max=self._integer(
                result_fields.get("tasks_max"), context="resource budget TasksMax"
            ),
            concurrency_max=self._integer(
                result_fields.get("concurrency_max"), context="resource budget concurrency"
            ),
            runtime_max_seconds=self._native_float(
                result_fields.get("runtime_max_seconds"), context="resource budget runtime"
            ),
            effective_host_memory_bytes=self._integer(
                result_fields.get("effective_host_memory_bytes"),
                context="resource budget effective host memory",
            ),
            duration_seconds=invocation.duration_seconds,
            execution_backend=invocation.transport,
        )

    def resource_budget_identity(self, decision: NativeResourceBudgetDecision) -> str:
        """Return the language-generated structured digest for one decision."""

        if not isinstance(decision, NativeResourceBudgetDecision):
            raise ForgeError("NATIVE_RESOURCE_INPUT", "resource budget decision is not typed")
        if decision.status != "Selected":
            raise ForgeError(
                "NATIVE_RESOURCE_INPUT", "only a selected resource budget has an envelope identity"
            )
        abi = self.language_owned_abi()
        decision_type = self._abi_record_type(
            abi, "ResourceBudgetDecision", context="ResourceBudgetDecision"
        )
        decision_value = self._record_value(
            decision_type,
            "ResourceBudgetDecision",
            {
                "status": self._abi_finite_value(
                    abi,
                    "ResourceBudgetStatus",
                    decision.status,
                    context="resource budget identity status",
                ),
                "memory_high_bytes": self._mncs_integer(decision.memory_high_bytes),
                "memory_max_bytes": self._mncs_integer(decision.memory_max_bytes),
                "memory_swap_max_bytes": self._mncs_integer(decision.memory_swap_max_bytes),
                "tasks_max": self._mncs_integer(decision.tasks_max),
                "concurrency_max": self._mncs_integer(decision.concurrency_max),
                "runtime_max_seconds": self._mncs_float(decision.runtime_max_seconds),
                "effective_host_memory_bytes": self._mncs_integer(
                    decision.effective_host_memory_bytes
                ),
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "resource_budget_identity"},
            "arguments": [decision_value],
            "grants": [
                {
                    "capability": "resource_budget_identity",
                    "locator": "forge-resource-budget-identity",
                    "bytes": [],
                }
            ],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="resource-budget-identity.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError("NATIVE_RESOURCE_UNKNOWN", "native resource identity call failed")
        if invocation.payload.get("status") != "returned":
            raise ForgeError("NATIVE_RESOURCE_UNKNOWN", "native resource identity did not return")
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "resource identity result arity is invalid")
        value = returned[0]
        if not isinstance(value, Mapping) or not isinstance(value.get("sequence"), Mapping):
            raise ForgeError("NATIVE_ABI_MISMATCH", "resource identity is not a byte sequence")
        raw_values = value["sequence"].get("values")
        if not isinstance(raw_values, list) or len(raw_values) != 32:
            raise ForgeError("NATIVE_ABI_MISMATCH", "resource identity is not a SHA-256 digest")
        digest = bytes(self._byte(item, context="resource identity byte") for item in raw_values)
        return digest.hex()

    def resource_admission(
        self,
        observation: Mapping[str, object],
        policy: Mapping[str, object],
    ) -> NativeResourceAdmissionDecision:
        """Run native admission over raw containment, memory, process, and slot facts."""

        self.ensure_available()
        abi = self.language_owned_abi()
        function_contract = abi.functions.get("resource_admission")
        if function_contract is None:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "resource admission function is absent")
        inputs = function_contract.get("inputs")
        outputs = function_contract.get("outputs")
        if (
            not isinstance(inputs, list)
            or len(inputs) != 2
            or not isinstance(outputs, list)
            or len(outputs) != 1
        ):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "resource admission ABI has invalid arity")

        def boolean_value(source: Mapping[str, object], key: str) -> bool:
            value = source.get(key)
            if not isinstance(value, bool):
                raise ForgeError("NATIVE_RESOURCE_INPUT", f"{key} must be a boolean")
            return value

        def integer_value(
            source: Mapping[str, object], key: str, *, optional: bool = False
        ) -> tuple[bool, int]:
            value = source.get(key)
            if optional and value is None:
                return False, 0
            if not isinstance(value, int) or isinstance(value, bool):
                raise ForgeError("NATIVE_RESOURCE_INPUT", f"{key} must be an integer")
            if not -(1 << 63) <= value < (1 << 63):
                raise ForgeError("NATIVE_RESOURCE_INPUT", f"{key} is outside the i64 ABI")
            return True, value

        def float_value(source: Mapping[str, object], key: str) -> float:
            raw = source.get(key)
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                raise ForgeError("NATIVE_RESOURCE_INPUT", f"{key} must be numeric")
            value = float(raw)
            if not math.isfinite(value):
                raise ForgeError("NATIVE_RESOURCE_INPUT", f"{key} must be finite")
            return value

        has_available, available = integer_value(
            observation, "available_memory_bytes", optional=True
        )
        has_host_available, host_available = integer_value(
            observation, "host_available_memory_bytes", optional=True
        )
        has_cgroup_available, cgroup_available = integer_value(
            observation, "cgroup_available_memory_bytes", optional=True
        )
        active_tasks_known, active_tasks = integer_value(observation, "active_tasks", optional=True)
        observation_type = self._abi_record_type(
            abi, "ResourceAdmissionObservation", context="ResourceAdmissionObservation"
        )
        policy_type = self._abi_record_type(
            abi, "ResourceAdmissionPolicy", context="ResourceAdmissionPolicy"
        )
        observation_value = self._record_value(
            observation_type,
            "ResourceAdmissionObservation",
            {
                "containment_available": self._mncs_boolean(
                    boolean_value(observation, "containment_available")
                ),
                "has_budget": self._mncs_boolean(boolean_value(observation, "has_budget")),
                "has_available_memory": self._mncs_boolean(has_available),
                "available_memory_bytes": self._mncs_integer(available),
                "has_host_available_memory": self._mncs_boolean(has_host_available),
                "host_available_memory_bytes": self._mncs_integer(host_available),
                "has_cgroup_available_memory": self._mncs_boolean(has_cgroup_available),
                "cgroup_available_memory_bytes": self._mncs_integer(cgroup_available),
                "active_tasks_known": self._mncs_boolean(active_tasks_known),
                "active_tasks": self._mncs_integer(active_tasks),
                "execution_slot_available": self._mncs_boolean(
                    boolean_value(observation, "execution_slot_available")
                ),
                "requested_runtime_seconds": self._mncs_float(
                    float_value(observation, "requested_runtime_seconds")
                ),
            },
        )
        policy_value = self._record_value(
            policy_type,
            "ResourceAdmissionPolicy",
            {
                "containment_required": self._mncs_boolean(
                    boolean_value(policy, "containment_required")
                ),
                "memory_max_bytes": self._mncs_integer(
                    integer_value(policy, "memory_max_bytes")[1]
                ),
                "concurrency_max": self._mncs_integer(integer_value(policy, "concurrency_max")[1]),
                "runtime_max_seconds": self._mncs_float(float_value(policy, "runtime_max_seconds")),
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "resource_admission"},
            "arguments": [observation_value, policy_value],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(request, request_name="resource-admission.json")
        if not invocation.ok or invocation.payload is None:
            diagnostic = (
                (invocation.stderr or invocation.stdout)
                .decode("utf-8", errors="replace")
                .strip()[:512]
            )
            detail = (
                f" (transport={invocation.transport}, returncode={invocation.returncode}"
                + (f", diagnostic={diagnostic}" if diagnostic else ", no structured response")
                + ")"
            )
            raise ForgeError(
                "NATIVE_RESOURCE_UNKNOWN",
                "native resource admission call failed" + detail,
            )
        if invocation.payload.get("status") != "returned":
            raise ForgeError("NATIVE_RESOURCE_UNKNOWN", "native resource admission did not return")
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "resource admission result arity is invalid")
        output_type = self._abi_record_type(
            abi, "ResourceAdmissionDecision", context="ResourceAdmissionDecision"
        )
        fields = self._record_value_fields(returned[0], output_type, context="resource admission")
        status = self._abi_finite_variant(
            fields.get("status"),
            abi,
            "ResourceAdmissionStatus",
            context="resource admission status",
        )
        reason = self._abi_finite_variant(
            fields.get("reason"),
            abi,
            "ResourceAdmissionReason",
            context="resource admission reason",
        )
        if status not in {"Admit", "Uncontained", "Defer", "Unavailable", "InvalidInput"}:
            raise ForgeError("NATIVE_ABI_MISMATCH", "resource admission status is unknown")
        return NativeResourceAdmissionDecision(
            status=status,
            reason=str(reason),
            deferred=self._boolean(fields.get("deferred"), context="resource admission deferred"),
            required_headroom_bytes=self._integer(
                fields.get("required_headroom_bytes"), context="resource admission headroom"
            ),
            runtime_seconds=self._native_float(
                fields.get("runtime_seconds"), context="resource admission runtime"
            ),
            duration_seconds=invocation.duration_seconds,
        )

    def resource_outcome(self, observation: Mapping[str, object]) -> NativeResourceOutcomeDecision:
        """Classify an execution from bounded raw facts using Forge MNCS semantics."""

        self.ensure_available()
        abi = self.language_owned_abi()
        exit_status = observation.get("exit_status")
        has_exit_status = isinstance(exit_status, int) and not isinstance(exit_status, bool)
        wrapper_exit_status = observation.get("wrapper_returncode")
        has_wrapper_exit_status = isinstance(wrapper_exit_status, int) and not isinstance(
            wrapper_exit_status, bool
        )
        if has_exit_status and not -(1 << 63) <= int(exit_status) < (1 << 63):
            raise ForgeError("NATIVE_RESOURCE_INPUT", "process exit status is outside the i64 ABI")
        if has_wrapper_exit_status and not -(1 << 63) <= int(wrapper_exit_status) < (1 << 63):
            raise ForgeError("NATIVE_RESOURCE_INPUT", "wrapper exit status is outside the i64 ABI")
        systemd_result_names = {
            "success": "Success",
            "exit-code": "ExitCode",
            "oom-kill": "OomKill",
            "out-of-memory": "OutOfMemory",
            "timeout": "Timeout",
            "failed": "Failed",
        }
        result_name = observation.get("systemd_result", "unknown")
        if not isinstance(result_name, str):
            raise ForgeError("NATIVE_RESOURCE_INPUT", "systemd result is not a string")
        systemd_result = systemd_result_names.get(result_name, "Unknown")
        systemd_result_value = self._abi_finite_value(
            abi,
            "ResourceSystemdResult",
            systemd_result,
            context="raw systemd result",
        )

        def boolean_value(key: str, *, default: bool = False) -> bool:
            value = observation.get(key, default)
            if not isinstance(value, bool):
                raise ForgeError("NATIVE_RESOURCE_INPUT", f"{key} must be a boolean")
            return value

        def counter_value(key: str) -> int:
            value = observation.get(key, 0)
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
                or value >= (1 << 63)
            ):
                raise ForgeError("NATIVE_RESOURCE_INPUT", f"{key} must be a nonnegative i64")
            return value

        record_type = self._abi_record_type(
            abi, "ResourceOutcomeObservation", context="ResourceOutcomeObservation"
        )
        record_value = self._record_value(
            record_type,
            "ResourceOutcomeObservation",
            {
                "has_exit_status": self._mncs_boolean(has_exit_status),
                "exit_status": self._mncs_integer(int(exit_status) if has_exit_status else 0),
                "has_wrapper_exit_status": self._mncs_boolean(has_wrapper_exit_status),
                "wrapper_exit_status": self._mncs_integer(
                    int(wrapper_exit_status) if has_wrapper_exit_status else 0
                ),
                "systemd_result": systemd_result_value,
                "timed_out": self._mncs_boolean(boolean_value("timed_out")),
                "output_limited": self._mncs_boolean(boolean_value("output_limited")),
                "memory_high_events": self._mncs_integer(counter_value("memory_high_events")),
                "memory_max_events": self._mncs_integer(counter_value("memory_max_events")),
                "memory_oom_events": self._mncs_integer(counter_value("memory_oom_events")),
                "memory_oom_kill_events": self._mncs_integer(
                    counter_value("memory_oom_kill_events")
                ),
                "memory_oom_group_kill_events": self._mncs_integer(
                    counter_value("memory_oom_group_kill_events")
                ),
                "process_limit_events": self._mncs_integer(counter_value("process_limit_events")),
                "cleanup_known": self._mncs_boolean(boolean_value("cleanup_known", default=True)),
                "cleanup_succeeded": self._mncs_boolean(
                    boolean_value("cleanup_succeeded", default=True)
                ),
                "cancellation_requested": self._mncs_boolean(
                    boolean_value("cancellation_requested")
                ),
                "superseded": self._mncs_boolean(boolean_value("superseded")),
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "resource_outcome"},
            "arguments": [record_value],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(request, request_name="resource-outcome.json")
        if not invocation.ok or invocation.payload is None:
            raise ForgeError("NATIVE_RESOURCE_UNKNOWN", "native resource classification failed")
        if invocation.payload.get("status") != "returned":
            raise ForgeError(
                "NATIVE_RESOURCE_UNKNOWN", "native resource classification did not return"
            )
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "resource outcome result arity is invalid")
        result_type = self._abi_record_type(
            abi, "ResourceOutcomeResult", context="ResourceOutcomeResult"
        )
        fields = self._record_value_fields(returned[0], result_type, context="resource outcome")
        status = str(
            self._abi_finite_variant(
                fields.get("status"),
                abi,
                "ResourceOutcomeStatus",
                context="resource outcome status",
            )
        )
        metric = str(
            self._abi_finite_variant(
                fields.get("metric"),
                abi,
                "ResourceOutcomeMetric",
                context="resource outcome metric",
            )
        )
        return NativeResourceOutcomeDecision(
            status=status,
            metric=metric,
            resource_exhausted=self._boolean(
                fields.get("resource_exhausted"), context="resource outcome exhausted flag"
            ),
            deferred=self._boolean(
                fields.get("deferred"), context="resource outcome deferred flag"
            ),
            cancellation_requested=self._boolean(
                fields.get("cancellation_requested"), context="resource outcome cancellation flag"
            ),
            superseded=self._boolean(
                fields.get("superseded"), context="resource outcome stale flag"
            ),
            has_execution_exit_status=self._boolean(
                fields.get("has_execution_exit_status"),
                context="native execution status availability",
            ),
            execution_exit_status=self._integer(
                fields.get("execution_exit_status"), context="native execution exit status"
            ),
            duration_seconds=invocation.duration_seconds,
        )

    def verification_resource_transition(
        self, state: Mapping[str, object]
    ) -> NativeVerificationTransition:
        """Resolve pending/defer/stale work from explicit continuous state."""

        self.ensure_available()
        if self._embed_library() is None:
            raise ForgeError(
                "NATIVE_EMBED_UNAVAILABLE",
                "continuous resource transitions require retained mncs-embed execution",
            )
        abi = self.language_owned_abi()
        record_type = self._abi_record_type(
            abi, "ContinuousResourceState", context="ContinuousResourceState"
        )

        def integer_value(key: str) -> int:
            value = state.get(key)
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not -(1 << 63) <= value < (1 << 63)
            ):
                raise ForgeError("NATIVE_CONTINUOUS_INPUT", f"{key} must be an i64")
            return value

        def boolean_value(key: str) -> bool:
            value = state.get(key)
            if not isinstance(value, bool):
                raise ForgeError("NATIVE_CONTINUOUS_INPUT", f"{key} must be a boolean")
            return value

        def finite_value(type_name: str, key: str) -> dict[str, object]:
            value = state.get(key)
            if not isinstance(value, str):
                raise ForgeError("NATIVE_CONTINUOUS_INPUT", f"{key} must be a finite variant")
            return self._abi_finite_value(abi, type_name, value, context=key)

        record = self._record_value(
            record_type,
            "ContinuousResourceState",
            {
                "current_generation": self._mncs_integer(integer_value("current_generation")),
                "work_generation": self._mncs_integer(integer_value("work_generation")),
                "source_identity_matches": self._mncs_boolean(
                    boolean_value("source_identity_matches")
                ),
                "verification_required": self._mncs_boolean(boolean_value("verification_required")),
                "in_flight": self._mncs_boolean(boolean_value("in_flight")),
                "has_outcome": self._mncs_boolean(boolean_value("has_outcome")),
                "resource_outcome_observed": self._mncs_boolean(
                    boolean_value("resource_outcome_observed")
                ),
                "outcome": finite_value("ResourceOutcomeStatus", "outcome"),
                "evidence_status": finite_value("VerificationEvidenceStatus", "evidence_status"),
                "pending_exists": self._mncs_boolean(boolean_value("pending_exists")),
                "pending_count": self._mncs_integer(integer_value("pending_count")),
                "pending_capacity": self._mncs_integer(integer_value("pending_capacity")),
                "queue_remaining": self._mncs_integer(integer_value("queue_remaining")),
                "resource_gate_closed": self._mncs_boolean(boolean_value("resource_gate_closed")),
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {
                "module": _CORE_MODULE,
                "function": "verification_resource_transition",
            },
            "arguments": [record],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="continuous-resource-state.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError("NATIVE_CONTINUOUS_UNKNOWN", "native continuous transition failed")
        if invocation.payload.get("status") != "returned":
            raise ForgeError(
                "NATIVE_CONTINUOUS_UNKNOWN", "native continuous transition did not return"
            )
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "continuous transition result arity is invalid")
        result_type = self._abi_record_type(
            abi, "VerificationResourceTransition", context="VerificationResourceTransition"
        )
        fields = self._record_value_fields(
            returned[0], result_type, context="continuous transition"
        )
        return NativeVerificationTransition(
            disposition=str(
                self._abi_finite_variant(
                    fields.get("disposition"),
                    abi,
                    "VerificationDisposition",
                    context="verification disposition",
                )
            ),
            evidence_status=str(
                self._abi_finite_variant(
                    fields.get("evidence_status"),
                    abi,
                    "VerificationEvidenceStatus",
                    context="verification evidence status",
                )
            ),
            retain_current_pending=self._boolean(
                fields.get("retain_current_pending"), context="retain pending flag"
            ),
            defer_remaining=self._boolean(
                fields.get("defer_remaining"), context="defer remaining flag"
            ),
            cancel_owned_work=self._boolean(
                fields.get("cancel_owned_work"), context="cancel owned work flag"
            ),
            cleanup_required=self._boolean(
                fields.get("cleanup_required"), context="cleanup required flag"
            ),
            duration_seconds=invocation.duration_seconds,
        )

    def continuous_trigger_matches(self, state: Mapping[str, object]) -> bool:
        """Match one bounded Language Service event against a declared trigger."""

        self.ensure_available()
        if self._embed_library() is None:
            raise ForgeError(
                "NATIVE_EMBED_UNAVAILABLE",
                "continuous trigger decisions require retained mncs-embed execution",
            )
        abi = self.language_owned_abi()
        record_type = self._abi_record_type(
            abi, "ContinuousTriggerInput", context="ContinuousTriggerInput"
        )

        def values(key: str, capacity: int) -> list[str]:
            raw = state.get(key, [])
            if not isinstance(raw, list) or len(raw) > capacity:
                raise ForgeError(
                    "NATIVE_CONTINUOUS_INPUT",
                    f"{key} must be a list with at most {capacity} entries",
                )
            result: list[str] = []
            for value in raw:
                if not isinstance(value, str) or not value:
                    raise ForgeError(
                        "NATIVE_CONTINUOUS_INPUT", f"{key} contains an empty or non-text value"
                    )
                if len(value.encode("utf-8")) > 1024:
                    raise ForgeError(
                        "NATIVE_CONTINUOUS_INPUT", f"{key} contains text over 1024 UTF-8 bytes"
                    )
                result.append(value)
            return result

        def text_sequence(items: list[str]) -> dict[str, object]:
            encoded = [
                self._sequence_value([{"byte": {"value": byte}} for byte in item.encode("utf-8")])
                for item in items
            ]
            return self._sequence_value(encoded)

        fields: dict[str, object] = {}
        for key in (
            "event_kinds",
            "change_kinds",
            "guarantee_domains",
            "risk_flags",
            "subject_kinds",
            "contract_patterns",
            "obligation_patterns",
            "diagnostic_patterns",
            "diagnostic_added",
            "diagnostic_resolved",
            "semantic_subjects",
            "obligation_added",
            "obligation_resolved",
            "obligation_status_changed",
            "impact_change_kinds",
            "impact_guarantee_domains",
            "impact_risk_flags",
            "impact_node_kinds",
            "impact_node_identities",
        ):
            capacity = (
                64
                if key
                in {
                    "event_kinds",
                    "change_kinds",
                    "guarantee_domains",
                    "risk_flags",
                    "subject_kinds",
                    "contract_patterns",
                    "obligation_patterns",
                    "diagnostic_patterns",
                }
                else 256
            )
            fields[key] = text_sequence(values(key, capacity))
        for key in ("security", "reconciled"):
            value = state.get(key)
            if not isinstance(value, bool):
                raise ForgeError("NATIVE_CONTINUOUS_INPUT", f"{key} must be a boolean")
            fields[key] = self._mncs_boolean(value)
        if len(values("impact_node_kinds", 256)) != len(values("impact_node_identities", 256)):
            raise ForgeError(
                "NATIVE_CONTINUOUS_INPUT",
                "impact node kind and identity arrays must have the same length",
            )
        record = self._record_value(record_type, "ContinuousTriggerInput", fields)
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "continuous_trigger_matches"},
            "arguments": [record],
            "step_budget": 40_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="continuous-trigger-match.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_CONTINUOUS_UNKNOWN", "native continuous trigger decision failed"
            )
        if invocation.payload.get("status") != "returned":
            raise ForgeError(
                "NATIVE_CONTINUOUS_UNKNOWN", "native continuous trigger decision did not return"
            )
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "continuous trigger result arity is invalid")
        result_type = self._abi_record_type(
            abi, "ContinuousTriggerDecision", context="ContinuousTriggerDecision"
        )
        result_fields = self._record_value_fields(
            returned[0], result_type, context="continuous trigger decision"
        )
        if not self._boolean(result_fields.get("valid"), context="trigger pattern validity"):
            raise ForgeError(
                "CONTINUOUS_TRIGGER_PATTERN",
                "identity/diagnostic patterns support exact strings or one terminal '*' only",
            )
        return self._boolean(result_fields.get("matched"), context="trigger match result")

    def continuous_debounce_ms(self, global_value: int, trigger_values: Sequence[int]) -> int:
        """Select the bounded maximum debounce delay in canonical Forge semantics."""

        if len(trigger_values) > 64:
            raise ForgeError("NATIVE_CONTINUOUS_INPUT", "at most 64 debounce values are supported")
        if not isinstance(global_value, int) or isinstance(global_value, bool):
            raise ForgeError("NATIVE_CONTINUOUS_INPUT", "global debounce value must be an integer")
        values: list[dict[str, object]] = []
        for value in trigger_values:
            if not isinstance(value, int) or isinstance(value, bool):
                raise ForgeError("NATIVE_CONTINUOUS_INPUT", "debounce values must be integers")
            values.append(self._mncs_integer(value))
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "continuous_debounce_ms"},
            "arguments": [self._mncs_integer(global_value), self._sequence_value(values)],
            "step_budget": 10_000,
        }
        invocation = self._semantic_invocation(request, request_name="continuous-debounce.json")
        if (
            not invocation.ok
            or invocation.payload is None
            or invocation.payload.get("status") != "returned"
        ):
            raise ForgeError(
                "NATIVE_CONTINUOUS_UNKNOWN", "native debounce selection did not return"
            )
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "continuous debounce result arity is invalid")
        selected = self._integer(returned[0], context="continuous debounce result")
        if not 0 <= selected <= 5000:
            raise ForgeError("NATIVE_ABI_MISMATCH", "continuous debounce result is out of bounds")
        return selected

    def verification_queue_admit(self, total_count: int) -> tuple[int, int]:
        """Return the native bounded per-event verifier selection counts."""

        if not isinstance(total_count, int) or isinstance(total_count, bool):
            raise ForgeError("NATIVE_CONTINUOUS_INPUT", "verifier count must be an integer")
        if not -(1 << 63) <= total_count < (1 << 63):
            raise ForgeError("NATIVE_CONTINUOUS_INPUT", "verifier count is outside the i64 ABI")
        abi = self.language_owned_abi()
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "verification_queue_admit"},
            "arguments": [self._mncs_integer(total_count)],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(request, request_name="continuous-queue-admit.json")
        if not invocation.ok or invocation.payload is None:
            raise ForgeError("NATIVE_CONTINUOUS_UNKNOWN", "native queue admission failed")
        if invocation.payload.get("status") != "returned":
            raise ForgeError("NATIVE_CONTINUOUS_UNKNOWN", "native queue admission did not return")
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "queue admission result arity is invalid")
        result_type = self._abi_record_type(
            abi, "VerificationQueueDecision", context="VerificationQueueDecision"
        )
        fields = self._record_value_fields(returned[0], result_type, context="queue admission")
        if not self._boolean(fields.get("valid"), context="queue admission validity"):
            raise ForgeError("NATIVE_CONTINUOUS_INPUT", "native queue admission rejected the count")
        selected = self._integer(fields.get("selected_count"), context="selected verifier count")
        deferred = self._integer(fields.get("deferred_count"), context="deferred verifier count")
        if selected < 0 or deferred < 0 or selected + deferred != total_count:
            raise ForgeError("NATIVE_ABI_MISMATCH", "native queue admission counts do not balance")
        return selected, deferred

    def verifier_match_decide(
        self,
        *,
        active_mode: str,
        requested_uncertainties: Sequence[str],
        verifier_modes: Sequence[str],
        verifier_uncertainties: Sequence[str],
        language: str | None,
        verifier_languages: Sequence[str],
        artifact_type: str | None,
        verifier_artifact_types: Sequence[str],
        scope: str | None,
        verifier_scopes: Sequence[str],
        required_category: str | None,
        verifier_category: str,
        verifier_cost: str,
        maximum_cost: str,
    ) -> NativeVerifierMatchDecision:
        """Decide one micro-verifier match in the Forge MNCS core."""

        def byte_view(
            value: object, *, context: str, allow_empty: bool = False
        ) -> dict[str, object]:
            if not isinstance(value, str) or (not allow_empty and not value):
                raise ForgeError("NATIVE_VERIFIER_MATCH_INPUT", f"{context} must be non-empty text")
            encoded = value.encode("utf-8")
            if len(encoded) > _VERIFIER_MATCH_MAX_TEXT_BYTES:
                raise ForgeError(
                    "NATIVE_VERIFIER_MATCH_INPUT",
                    f"{context} exceeds {_VERIFIER_MATCH_MAX_TEXT_BYTES} UTF-8 bytes",
                )
            return self._sequence_value([{"byte": {"value": byte}} for byte in encoded])

        def text_sequence(values: Sequence[str], *, context: str) -> dict[str, object]:
            if isinstance(values, (str, bytes)) or len(values) > _VERIFIER_MATCH_MAX_ITEMS:
                raise ForgeError(
                    "NATIVE_VERIFIER_MATCH_INPUT",
                    f"{context} must contain at most {_VERIFIER_MATCH_MAX_ITEMS} values",
                )
            return self._sequence_value(
                [
                    byte_view(value, context=f"{context}[{index}]")
                    for index, value in enumerate(values)
                ]
            )

        def optional_byte_view(value: object, *, context: str) -> dict[str, object]:
            if value is None:
                return byte_view("", context=context, allow_empty=True)
            return byte_view(value, context=context, allow_empty=True)

        if not isinstance(active_mode, str) or not active_mode:
            raise ForgeError("NATIVE_VERIFIER_MATCH_INPUT", "active mode must be non-empty text")
        if not isinstance(verifier_category, str) or not verifier_category:
            raise ForgeError(
                "NATIVE_VERIFIER_MATCH_INPUT", "verifier category must be non-empty text"
            )
        verifier_tier = _VERIFICATION_COST_TIERS.get(verifier_cost, -1)
        maximum_tier = _VERIFICATION_COST_TIERS.get(maximum_cost, -1)
        if len(requested_uncertainties) > _VERIFIER_MATCH_MAX_ITEMS:
            raise ForgeError(
                "NATIVE_VERIFIER_MATCH_INPUT",
                f"requested uncertainty classes exceed {_VERIFIER_MATCH_MAX_ITEMS}",
            )

        fields: dict[str, object] = {
            "requested_mode": byte_view(active_mode, context="active mode"),
            "requested_uncertainties": text_sequence(
                requested_uncertainties, context="requested uncertainty classes"
            ),
            "verifier_modes": text_sequence(verifier_modes, context="verifier modes"),
            "verifier_uncertainties": text_sequence(
                verifier_uncertainties, context="verifier uncertainty classes"
            ),
            "requested_language": optional_byte_view(language, context="language"),
            "has_language": self._mncs_boolean(language is not None),
            "verifier_languages": text_sequence(verifier_languages, context="verifier languages"),
            "requested_artifact_type": optional_byte_view(artifact_type, context="artifact type"),
            "has_artifact_type": self._mncs_boolean(artifact_type is not None),
            "verifier_artifact_types": text_sequence(
                verifier_artifact_types, context="verifier artifact types"
            ),
            "requested_scope": optional_byte_view(scope, context="scope"),
            "has_scope": self._mncs_boolean(scope is not None),
            "verifier_scopes": text_sequence(verifier_scopes, context="verifier scopes"),
            "requested_category": optional_byte_view(
                required_category, context="required category"
            ),
            "has_category": self._mncs_boolean(required_category is not None),
            "verifier_category": byte_view(verifier_category, context="verifier category"),
            "verifier_cost_tier": self._mncs_integer(verifier_tier),
            "maximum_cost_tier": self._mncs_integer(maximum_tier),
        }
        abi = self.language_owned_abi()
        input_type = self._abi_record_type(abi, "VerifierMatchInput", context="VerifierMatchInput")
        record = self._record_value(input_type, "VerifierMatchInput", fields)
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "verifier_match"},
            "arguments": [record],
            "step_budget": 2_000_000,
        }
        invocation = self._semantic_invocation(request, request_name="verifier-match.json")
        if not invocation.ok or invocation.payload is None:
            raise ForgeError("NATIVE_VERIFIER_MATCH_UNKNOWN", "native verifier match failed")
        if invocation.payload.get("status") != "returned":
            raise ForgeError(
                "NATIVE_VERIFIER_MATCH_UNKNOWN", "native verifier match did not return"
            )
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "verifier match result arity is invalid")
        result_type = self._abi_record_type(
            abi, "VerifierMatchDecision", context="VerifierMatchDecision"
        )
        result_fields = self._record_value_fields(
            returned[0], result_type, context="verifier match decision"
        )
        flags_value = result_fields.get("overlap_flags")
        if not isinstance(flags_value, Mapping) or not isinstance(
            flags_value.get("sequence"), Mapping
        ):
            raise ForgeError("NATIVE_ABI_MISMATCH", "verifier overlap flags are malformed")
        raw_flags = flags_value["sequence"].get("values")
        if not isinstance(raw_flags, list) or len(raw_flags) != _VERIFIER_MATCH_MAX_ITEMS:
            raise ForgeError("NATIVE_ABI_MISMATCH", "verifier overlap flags have an invalid length")
        flags = [
            self._boolean(flag, context=f"verifier overlap flag {index}")
            for index, flag in enumerate(raw_flags)
        ]
        if any(flags[len(requested_uncertainties) :]):
            raise ForgeError("NATIVE_ABI_MISMATCH", "native verifier overlap exceeds the request")
        overlap_count = self._integer(
            result_fields.get("overlap_count"), context="verifier uncertainty overlap count"
        )
        matched = tuple(
            value for index, value in enumerate(requested_uncertainties) if flags[index]
        )
        if overlap_count != len(matched):
            raise ForgeError("NATIVE_ABI_MISMATCH", "native verifier overlap count is inconsistent")
        return NativeVerifierMatchDecision(
            compatible=self._boolean(
                result_fields.get("compatible"), context="verifier compatibility"
            ),
            mode_supported=self._boolean(
                result_fields.get("mode_supported"), context="verifier mode compatibility"
            ),
            uncertainty_supported=self._boolean(
                result_fields.get("uncertainty_supported"),
                context="verifier uncertainty compatibility",
            ),
            language_supported=self._boolean(
                result_fields.get("language_supported"), context="verifier language compatibility"
            ),
            artifact_type_supported=self._boolean(
                result_fields.get("artifact_type_supported"),
                context="verifier artifact type compatibility",
            ),
            scope_supported=self._boolean(
                result_fields.get("scope_supported"), context="verifier scope compatibility"
            ),
            category_supported=self._boolean(
                result_fields.get("category_supported"), context="verifier category compatibility"
            ),
            cost_admitted=self._boolean(
                result_fields.get("cost_admitted"), context="verifier cost admission"
            ),
            matched_uncertainty_classes=matched,
            overlap_count=overlap_count,
            duration_seconds=invocation.duration_seconds,
        )

    def verification_cost_admit(self, verifier_cost: str | None, maximum_cost: str) -> bool:
        """Compare serialized cost-tier ordinals through the MNCS policy."""

        verifier_tier = _VERIFICATION_COST_TIERS.get(verifier_cost, -1)
        maximum_tier = _VERIFICATION_COST_TIERS.get(maximum_cost, -1)
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "verification_cost_admit"},
            "arguments": [
                self._mncs_integer(verifier_tier),
                self._mncs_integer(maximum_tier),
            ],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="continuous-cost-admission.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError("NATIVE_CONTINUOUS_UNKNOWN", "native cost admission failed")
        if invocation.payload.get("status") != "returned":
            raise ForgeError("NATIVE_CONTINUOUS_UNKNOWN", "native cost admission did not return")
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "cost admission result arity is invalid")
        return self._boolean(returned[0], context="verification cost admission")

    def verification_status_decide(
        self,
        statuses: Sequence[str],
        *,
        verification_required: bool = True,
        unresolved_count: int = 0,
    ) -> NativeVerificationStatusDecision:
        """Decide a bounded verification status set through the MNCS status lattice."""

        if isinstance(statuses, (str, bytes)) or len(statuses) > 16:
            raise ForgeError("NATIVE_CONTINUOUS_INPUT", "status set exceeds the 16-result bound")
        if (
            not isinstance(unresolved_count, int)
            or isinstance(unresolved_count, bool)
            or not 0 <= unresolved_count < (1 << 63)
        ):
            raise ForgeError(
                "NATIVE_CONTINUOUS_INPUT", "unresolved obligation count is outside the i64 bound"
            )
        stale_observed = False
        normalized: list[str] = []
        for status in statuses:
            if status == "STALE":
                stale_observed = True
                normalized.append("UNKNOWN")
            elif isinstance(status, str) and status in _STATUS_VARIANTS:
                normalized.append(status)
            else:
                raise ForgeError("NATIVE_CONTINUOUS_INPUT", "status set contains an invalid status")
        self.ensure_available()
        if self._embed_library() is None:
            raise ForgeError(
                "NATIVE_EMBED_UNAVAILABLE",
                "continuous status aggregation requires retained mncs-embed execution",
            )
        abi = self.language_owned_abi()
        record_type = self._abi_record_type(
            abi, "VerificationStatusSet", context="VerificationStatusSet"
        )
        status_values = [
            self._abi_finite_value(abi, "Status", status, context="verifier result status")
            for status in normalized
        ]
        status_values.extend(
            self._abi_finite_value(abi, "Status", "PASS", context="unused verifier status slot")
            for _ in range(16 - len(status_values))
        )
        record = self._record_value(
            record_type,
            "VerificationStatusSet",
            {
                "statuses": self._sequence_value(status_values),
                "status_count": {"byte": {"value": len(normalized)}},
                "unresolved_count": self._mncs_integer(unresolved_count),
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "verification_status_decide"},
            "arguments": [
                record,
                self._mncs_boolean(stale_observed),
                self._mncs_boolean(verification_required),
            ],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="continuous-status-decision.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError("NATIVE_CONTINUOUS_UNKNOWN", "native status decision failed")
        if invocation.payload.get("status") != "returned":
            raise ForgeError("NATIVE_CONTINUOUS_UNKNOWN", "native status decision did not return")
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "status decision result arity is invalid")
        result_type = self._abi_record_type(
            abi, "VerificationStatusDecision", context="VerificationStatusDecision"
        )
        fields = self._record_value_fields(
            returned[0], result_type, context="verification status decision"
        )
        return NativeVerificationStatusDecision(
            status=self._abi_finite_variant(
                fields.get("status"), abi, "Status", context="aggregate verification status"
            ),
            stale_observed=self._boolean(fields.get("stale_observed"), context="stale status flag"),
            escalation_required=self._boolean(
                fields.get("escalation_required"), context="status escalation flag"
            ),
            duration_seconds=invocation.duration_seconds,
        )

    def status_aggregate(self, statuses: Sequence[str]) -> str:
        """Fold provider-facing status values through the shared MNCS lattice.

        Each native call is bounded to sixteen observations. Larger inputs are
        carried forward as one native aggregate plus the next fifteen
        observations, so Python only batches transport values.
        """

        if isinstance(statuses, (str, bytes)):
            raise ForgeError("NATIVE_PROVIDER_STATUS_INPUT", "status values must be a sequence")
        normalized = [status for status in statuses if status in _STATUS_VARIANTS]
        self.ensure_available()
        abi = self.language_owned_abi()
        status_set_type = self._abi_record_type(abi, "ForgeStatusSet", context="ForgeStatusSet")

        aggregate: str | None = None
        offset = 0
        first = True
        while first or offset < len(normalized):
            first = False
            capacity = 16 if aggregate is None else 15
            chunk = normalized[offset : offset + capacity]
            offset += len(chunk)
            active = ([aggregate] if aggregate is not None else []) + chunk
            status_values = [
                self._abi_finite_value(abi, "Status", status, context="provider status")
                for status in active
            ]
            status_values.extend(
                self._abi_finite_value(abi, "Status", "PASS", context="unused provider status")
                for _ in range(16 - len(status_values))
            )
            record = self._record_value(
                status_set_type,
                "ForgeStatusSet",
                {
                    "statuses": self._sequence_value(status_values),
                    "status_count": {"byte": {"value": len(active)}},
                },
            )
            request = {
                "schema_version": NATIVE_SCHEMA_VERSION,
                "target": {"module": _CORE_MODULE, "function": "status_aggregate"},
                "arguments": [record],
                "step_budget": 20_000,
            }
            invocation = self._semantic_invocation(
                request, request_name="provider-status-aggregate.json"
            )
            if not invocation.ok or invocation.payload is None:
                raise ForgeError(
                    "NATIVE_PROVIDER_STATUS_UNKNOWN", "native provider status aggregation failed"
                )
            if invocation.payload.get("status") != "returned":
                raise ForgeError(
                    "NATIVE_PROVIDER_STATUS_UNKNOWN",
                    "native provider status aggregation did not return",
                )
            returned = invocation.payload.get("returned")
            if not isinstance(returned, list) or len(returned) != 1:
                raise ForgeError(
                    "NATIVE_ABI_MISMATCH", "provider status aggregate result arity is invalid"
                )
            aggregate = self._finite_variant(
                returned[0], _STATUS_TYPE, context="provider aggregate status"
            )
            if not chunk:
                break
        if aggregate is None:
            raise ForgeError(
                "NATIVE_ABI_MISMATCH", "provider status aggregation returned no status"
            )
        return aggregate

    def execution_result_status(self, exit_status: int | None, reported_status: str | None) -> str:
        """Classify one declared workflow result through the shared MNCS kernel."""

        if exit_status is not None and (
            not isinstance(exit_status, int)
            or isinstance(exit_status, bool)
            or not -(1 << 63) <= exit_status < (1 << 63)
        ):
            raise ForgeError(
                "NATIVE_EXECUTION_RESULT_INPUT",
                "workflow exit status is not a signed 64-bit integer",
            )
        if reported_status is not None and (
            not isinstance(reported_status, str) or reported_status not in _STATUS_VARIANTS
        ):
            raise ForgeError(
                "NATIVE_EXECUTION_RESULT_INPUT", "workflow reported status is not recognized"
            )
        abi = self.language_owned_abi()
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "execution_result_status"},
            "arguments": [
                self._mncs_boolean(exit_status is not None),
                self._mncs_integer(exit_status if exit_status is not None else 0),
                self._mncs_boolean(reported_status is not None),
                self._abi_finite_value(
                    abi,
                    "Status",
                    reported_status if reported_status is not None else "UNKNOWN",
                    context="workflow reported status",
                ),
            ],
            "step_budget": 20_000,
        }
        invocation = self._semantic_invocation(request, request_name="execution-result-status.json")
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_EXECUTION_RESULT_UNKNOWN", "native workflow result classification failed"
            )
        if invocation.payload.get("status") != "returned":
            raise ForgeError(
                "NATIVE_EXECUTION_RESULT_UNKNOWN",
                "native workflow result classification did not return",
            )
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError(
                "NATIVE_ABI_MISMATCH", "workflow result classification arity is invalid"
            )
        return self._abi_finite_variant(
            returned[0], abi, "Status", context="workflow result status"
        )

    @staticmethod
    def _provider_capability_digest(value: str, *, context: str) -> bytes:
        if not isinstance(value, str) or not value:
            raise ForgeError("NATIVE_PROVIDER_POLICY_INPUT", f"{context} is malformed")
        try:
            encoded = value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ForgeError("NATIVE_PROVIDER_POLICY_INPUT", f"{context} is malformed") from exc
        return hashlib.sha256(b"mncs-forge.provider-capability.v1\0" + encoded).digest()

    def provider_capability_projection(
        self,
        capability: str | None,
        *,
        declared_capabilities: Sequence[str],
        probed_capabilities: Sequence[str],
        unsupported_constructs: Sequence[str],
        provider_status: str,
        provider_required: bool,
        provider_available: bool,
    ) -> NativeProviderCapabilityDecision:
        """Classify one provider/capability pair through the MNCS policy fold.

        Capability identifiers are host-encoded and hashed; membership and
        probe qualification are decided in MNCS. The fact lists are streamed
        in sixteen-item chunks, so existing unbounded config lists are neither
        truncated nor subject to a new compatibility limit.
        """

        if provider_status not in _STATUS_VARIANTS:
            raise ForgeError("NATIVE_PROVIDER_POLICY_INPUT", "provider status is invalid")
        if type(provider_required) is not bool or type(provider_available) is not bool:
            raise ForgeError("NATIVE_PROVIDER_POLICY_INPUT", "provider flags are invalid")
        normalized_lists: list[Sequence[str]] = []
        for label, values in (
            ("declared capabilities", declared_capabilities),
            ("probed capabilities", probed_capabilities),
            ("unsupported constructs", unsupported_constructs),
        ):
            if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
                raise ForgeError("NATIVE_PROVIDER_POLICY_INPUT", f"{label} are malformed")
            for value in values:
                if not isinstance(value, str) or not value:
                    raise ForgeError("NATIVE_PROVIDER_POLICY_INPUT", f"{label} are malformed")
            normalized_lists.append(values)
        if capability is not None and (not isinstance(capability, str) or not capability):
            raise ForgeError("NATIVE_PROVIDER_POLICY_INPUT", "required capability is malformed")

        capability_digest = (
            self._provider_capability_digest(capability, context="required capability")
            if capability is not None
            else bytes(32)
        )
        fingerprint = hashlib.sha256(b"mncs-forge.provider-policy-input.v1\0")
        fingerprint.update(capability_digest)
        fingerprint.update(provider_status.encode("ascii"))
        fingerprint.update(bytes((provider_required, provider_available, capability is not None)))
        for label, values in zip(
            (b"declared\0", b"probed\0", b"unsupported\0"), normalized_lists, strict=True
        ):
            fingerprint.update(label)
            fingerprint.update(len(values).to_bytes(8, "big"))
            for value in values:
                encoded = value.encode("utf-8")
                fingerprint.update(len(encoded).to_bytes(8, "big"))
                fingerprint.update(encoded)
        cache_key = (
            NATIVE_PROVIDER_POLICY_CONTRACT,
            self.semantic_input_identity(),
            fingerprint.hexdigest(),
        )
        cached = self._native_caches["provider_policy"].get(cache_key)
        if isinstance(cached, NativeProviderCapabilityDecision):
            return cached

        self.ensure_available()
        abi = self.language_owned_abi()
        state_type = self._abi_record_type(
            abi, "ProviderCapabilityState", context="ProviderCapabilityState"
        )
        chunk_type = self._abi_record_type(abi, "CapabilityChunk", context="CapabilityChunk")
        digest_type = self._abi_record_type(abi, "Digest32", context="Digest32")
        zero_digest = self._digest_value(
            bytes(32), context="unused capability", type_identity=digest_type
        )
        state_value = self._record_value(
            state_type,
            "ProviderCapabilityState",
            {
                "provider_status": self._abi_finite_value(
                    abi, "Status", provider_status, context="provider policy status"
                ),
                "provider_required": self._mncs_boolean(provider_required),
                "provider_available": self._mncs_boolean(provider_available),
                "candidate": self._mncs_boolean(False),
                "probed": self._mncs_boolean(False),
                "unsupported": self._mncs_boolean(False),
                "established": self._mncs_boolean(False),
                "required_blocker": self._mncs_boolean(False),
                "optional_unavailable": self._mncs_boolean(False),
                "valid": self._mncs_boolean(True),
            },
        )
        capability_value = (
            self._digest_value(
                capability_digest,
                context="required capability",
                type_identity=digest_type,
            )
            if capability is not None
            else zero_digest
        )
        chunk_size = 16
        chunk_count = max(
            1,
            *((len(values) + chunk_size - 1) // chunk_size for values in normalized_lists),
        )
        for chunk_index in range(chunk_count):
            offset = chunk_index * chunk_size
            encoded_chunks: list[list[dict[str, object]]] = []
            counts: list[int] = []
            for values in normalized_lists:
                selected = values[offset : offset + chunk_size]
                chunk_values = [
                    self._digest_value(
                        self._provider_capability_digest(value, context="provider capability"),
                        context="provider capability",
                        type_identity=digest_type,
                    )
                    for value in selected
                ]
                counts.append(len(chunk_values))
                chunk_values.extend(zero_digest for _ in range(chunk_size - len(chunk_values)))
                encoded_chunks.append(chunk_values)
            chunk_value = self._record_value(
                chunk_type,
                "CapabilityChunk",
                {
                    "requested": capability_value,
                    "capability_active": self._mncs_boolean(capability is not None),
                    "declared": self._sequence_value(encoded_chunks[0]),
                    "declared_count": {"byte": {"value": counts[0]}},
                    "probed": self._sequence_value(encoded_chunks[1]),
                    "probed_count": {"byte": {"value": counts[1]}},
                    "unsupported": self._sequence_value(encoded_chunks[2]),
                    "unsupported_count": {"byte": {"value": counts[2]}},
                },
            )
            request = {
                "schema_version": NATIVE_SCHEMA_VERSION,
                "target": {"module": _CORE_MODULE, "function": "provider_capability_fold"},
                "arguments": [state_value, chunk_value],
                "step_budget": 200_000,
            }
            invocation = self._semantic_invocation(
                request, request_name="provider-capability-policy.json"
            )
            if not invocation.ok or invocation.payload is None:
                raise ForgeError(
                    "NATIVE_PROVIDER_POLICY_UNKNOWN", "native provider capability policy failed"
                )
            returned = invocation.payload.get("returned")
            if (
                invocation.payload.get("status") != "returned"
                or not isinstance(returned, list)
                or len(returned) != 1
            ):
                raise ForgeError(
                    "NATIVE_ABI_MISMATCH", "provider capability policy result arity is invalid"
                )
            self._record_value_fields(
                returned[0], state_type, context="provider capability policy state"
            )
            state_value = returned[0]

        fields = self._record_value_fields(
            state_value, state_type, context="provider capability policy state"
        )
        decision = NativeProviderCapabilityDecision(
            candidate=self._boolean(
                fields.get("candidate"), context="provider capability candidate"
            ),
            established=self._boolean(
                fields.get("established"), context="provider capability established"
            ),
            required_blocker=self._boolean(
                fields.get("required_blocker"), context="required provider blocker"
            ),
            optional_unavailable=self._boolean(
                fields.get("optional_unavailable"), context="optional provider availability"
            ),
            valid=self._boolean(fields.get("valid"), context="provider policy validity"),
        )
        if not decision.valid or (decision.established and not decision.candidate):
            raise ForgeError(
                "NATIVE_PROVIDER_POLICY_UNKNOWN", "native provider capability policy is invalid"
            )
        self._native_caches["provider_policy"].put(cache_key, decision)
        return decision

    def continuous_consumer_state(
        self,
        *,
        durable_status_present: bool,
        cursor_recovery_required: bool,
        owner_retry_required: bool,
        supervisor_present: bool,
        test_supervisor_without_status_path: bool,
        test_supervisor_has_stream_identity: bool,
        stream_identity_matches: bool,
        event_cursor_is_integer: bool,
        event_cursor_matches: bool,
    ) -> str:
        """Classify the resident cursor pair through the MNCS Forge core."""

        inputs = (
            durable_status_present,
            cursor_recovery_required,
            owner_retry_required,
            supervisor_present,
            test_supervisor_without_status_path,
            test_supervisor_has_stream_identity,
            stream_identity_matches,
            event_cursor_is_integer,
            event_cursor_matches,
        )
        if any(type(value) is not bool for value in inputs):
            raise ForgeError(
                "NATIVE_CONTINUOUS_INPUT", "resident cursor evidence must contain booleans"
            )
        self.ensure_available()
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "continuous_consumer_state"},
            "arguments": [self._mncs_boolean(value) for value in inputs],
            "step_budget": 2_000,
        }
        invocation = self._semantic_invocation(
            request,
            request_name="resident-consumer-state.json",
            prefer_retained=True,
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError("NATIVE_CONTINUOUS_UNKNOWN", "native resident cursor decision failed")
        if invocation.payload.get("status") != "returned":
            raise ForgeError(
                "NATIVE_CONTINUOUS_UNKNOWN", "native resident cursor decision did not return"
            )
        returned = invocation.payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError("NATIVE_ABI_MISMATCH", "resident cursor result arity is invalid")
        code = self._byte(returned[0], context="resident cursor state")
        states = ("starting", "ready", "blocked", "retry_required", "unknown", "reconciling")
        if code >= len(states):
            raise ForgeError(
                "NATIVE_ABI_MISMATCH", "resident cursor state code is outside the contract"
            )
        return states[code]

    @staticmethod
    def _abi_shape(abi: NativeAbi, kind: str, name: str, *, context: str) -> Mapping[str, object]:
        for key, contract in abi.composites.items():
            shape = contract.get(kind)
            if isinstance(shape, Mapping) and (
                shape.get("name") == name or (kind == "finite" and key == name)
            ):
                return shape
        raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} is absent from language-owned ABI")

    @staticmethod
    def _abi_object_mapping(value: object, *, context: str) -> dict[str, object]:
        """Narrow one untrusted JSON object to a string-keyed object map."""

        if not isinstance(value, Mapping):
            raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} is not an object")
        result: dict[str, object] = {}
        for key, child in value.items():
            if not isinstance(key, str):
                raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} has a non-string key")
            result[key] = child
        return result

    @classmethod
    def _abi_parameters(cls, value: object, *, context: str) -> list[AbiParameterContract]:
        """Validate and type compiler-emitted function value contracts."""

        if not isinstance(value, list):
            raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} are not a list")
        parameters: list[AbiParameterContract] = []
        for index, item in enumerate(value):
            parameter = cls._abi_object_mapping(item, context=f"{context}[{index}]")
            parameter_contract: AbiParameterContract = {}
            shape_count = 0
            for kind in ("scalar", "finite", "record", "sequence", "view", "vector", "mask"):
                raw_shape = parameter.get(kind)
                if raw_shape is None:
                    continue
                shape = cls._abi_object_mapping(raw_shape, context=f"{context}[{index}].{kind}")
                shape_count += 1
                if kind == "scalar":
                    parameter_contract["scalar"] = shape
                elif kind == "finite":
                    parameter_contract["finite"] = shape
                elif kind == "record":
                    parameter_contract["record"] = shape
                elif kind == "sequence":
                    parameter_contract["sequence"] = shape
                elif kind == "view":
                    parameter_contract["view"] = shape
                elif kind == "vector":
                    parameter_contract["vector"] = shape
                else:
                    parameter_contract["mask"] = shape
            if shape_count != 1:
                raise ForgeError(
                    "NATIVE_ABI_UNKNOWN", f"{context}[{index}] has an invalid value contract"
                )
            parameters.append(parameter_contract)
        return parameters

    @classmethod
    def _abi_record_type(cls, abi: NativeAbi, name: str, *, context: str) -> str:
        shape = cls._abi_shape(abi, "record", name, context=context)
        identity = shape.get("type_identity")
        if not isinstance(identity, str) or not identity:
            raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} has no record identity")
        return identity

    @classmethod
    def _abi_finite_value(
        cls, abi: NativeAbi, name: str, variant: str, *, context: str
    ) -> dict[str, object]:
        shape = cls._abi_shape(abi, "finite", name, context=context)
        type_identity = shape.get("type_identity")
        variants = shape.get("variants")
        if not isinstance(type_identity, str) or not isinstance(variants, Mapping):
            raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} has malformed finite metadata")
        for discriminant_text, variant_identity in variants.items():
            if not isinstance(discriminant_text, str) or not isinstance(variant_identity, str):
                continue
            if variant_identity.endswith(f"::{variant}"):
                try:
                    discriminant = int(discriminant_text)
                except ValueError as exc:
                    raise ForgeError(
                        "NATIVE_ABI_UNKNOWN", f"{context} has an invalid discriminant"
                    ) from exc
                return {
                    "finite": {
                        "type_identity": type_identity,
                        "variant_identity": variant_identity,
                        "discriminant": discriminant,
                    }
                }
        raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} variant {variant!r} is absent")

    @classmethod
    def _abi_finite_variant(cls, value: object, abi: NativeAbi, name: str, *, context: str) -> str:
        shape = cls._abi_shape(abi, "finite", name, context=context)
        type_identity = shape.get("type_identity")
        variants = shape.get("variants")
        if (
            not isinstance(type_identity, str)
            or not isinstance(variants, Mapping)
            or not isinstance(value, Mapping)
            or not isinstance(value.get("finite"), Mapping)
        ):
            raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} is malformed")
        finite = value["finite"]
        if finite.get("type_identity") != type_identity:
            raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} has an invalid type")
        variant_identity = finite.get("variant_identity")
        discriminant = finite.get("discriminant")
        if (
            not isinstance(variant_identity, str)
            or not isinstance(discriminant, int)
            or isinstance(discriminant, bool)
        ):
            raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} is malformed")
        expected = variants.get(str(discriminant))
        if expected != variant_identity:
            raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} has an invalid variant")
        return variant_identity.rsplit("::", 1)[-1]

    def language_owned_abi(self) -> NativeAbi:
        """Load and validate ABI metadata emitted by the language compiler."""

        self.ensure_available()
        cache_key = ("language-owned-abi", self.semantic_input_identity())
        cached = self._native_caches["abi"].get(cache_key)
        if cached is not None:
            return cached
        invocation = self.invoke(
            ["abi", str(self.native_source.resolve())], output_cap=NATIVE_ABI_OUTPUT_BYTES
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_ABI_UNKNOWN",
                "language-owned ABI metadata did not return valid JSON",
            )
        payload = invocation.payload
        if payload.get("schema_version") != "0.1" or payload.get("module") != _CORE_MODULE:
            raise ForgeError(
                "NATIVE_ABI_UNKNOWN", "language-owned ABI metadata has an invalid header"
            )
        source_identity = payload.get("source_artifact_identity")
        functions = payload.get("functions")
        composites = payload.get("composites")
        if (
            not isinstance(source_identity, str)
            or not isinstance(functions, Mapping)
            or not isinstance(composites, Mapping)
        ):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "language-owned ABI metadata is incomplete")
        raw_functions = self._abi_object_mapping(functions, context="ABI functions")
        typed_functions: dict[str, AbiFunctionContract] = {}
        for function_name, raw_function in raw_functions.items():
            function_object = self._abi_object_mapping(
                raw_function, context=f"ABI function {function_name}"
            )
            function_identity = function_object.get("function_identity")
            declaring_module = function_object.get("declaring_module")
            exported_name = function_object.get("name")
            if (
                not isinstance(function_identity, str)
                or not function_identity
                or not isinstance(declaring_module, str)
                or not declaring_module
                or not isinstance(exported_name, str)
                or not exported_name
            ):
                raise ForgeError(
                    "NATIVE_ABI_UNKNOWN",
                    f"ABI function {function_name} is missing declaration identity",
                )
            typed_functions[function_name] = {
                "function_identity": function_identity,
                "declaring_module": declaring_module,
                "name": exported_name,
                "inputs": self._abi_parameters(
                    function_object.get("inputs"), context=f"ABI function {function_name} inputs"
                ),
                "outputs": self._abi_parameters(
                    function_object.get("outputs"), context=f"ABI function {function_name} outputs"
                ),
            }
        typed_composites = {
            composite_name: self._abi_object_mapping(
                composite, context=f"ABI composite {composite_name}"
            )
            for composite_name, composite in self._abi_object_mapping(
                composites, context="ABI composites"
            ).items()
        }
        if "evidence_readiness" not in typed_functions:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "readiness function is absent from language ABI")
        result = NativeAbi(
            source_artifact_identity=source_identity,
            module=str(payload["module"]),
            functions=typed_functions,
            composites=typed_composites,
        )
        readiness_contract = result.functions["evidence_readiness"]
        inputs = readiness_contract["inputs"]
        outputs = readiness_contract["outputs"]
        if len(inputs) != 1 or len(outputs) != 1:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "readiness ABI has an invalid arity")
        for value, context in ((inputs[0], "readiness input"), (outputs[0], "readiness result")):
            record = value.get("record")
            if not isinstance(record, Mapping):
                raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} is not a record contract")
            if not isinstance(record.get("name"), str) or not record["name"]:
                raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} has no record name")
            if not isinstance(record.get("type_identity"), str) or not record["type_identity"]:
                raise ForgeError("NATIVE_ABI_UNKNOWN", f"{context} has no record identity")
        self._native_caches["abi"].put(cache_key, result)
        return result

    @staticmethod
    def _finite_argument(type_name: str, variant: str, discriminant: int) -> dict[str, object]:
        type_identity = (
            type_name
            if type_name.startswith(_MNCS_TYPE_PREFIX)
            else f"{_MNCS_TYPE_PREFIX}{type_name}"
        )
        variant_type_name = type_identity[len(_MNCS_TYPE_PREFIX) :]
        return {
            "finite": {
                "type_identity": type_identity,
                "variant_identity": f"{_MNCS_VARIANT_PREFIX}{variant_type_name}::{variant}",
                "discriminant": discriminant,
            }
        }

    @staticmethod
    def _finite_value(
        type_identity: str, module: str, type_name: str, variant: str
    ) -> dict[str, object]:
        try:
            discriminant = _FINITE_VARIANTS[type_identity][variant]
        except KeyError as exc:
            raise ForgeError(
                "NATIVE_CONFIG_INVALID", f"unknown native finite variant: {variant}"
            ) from exc
        return {
            "finite": {
                "type_identity": type_identity,
                "variant_identity": _finite_variant_identity(module, type_name, variant),
                "discriminant": discriminant,
            }
        }

    @staticmethod
    def _record_value(
        type_identity: str, name: str, fields: Mapping[str, object]
    ) -> dict[str, object]:
        return {
            "record": {
                "type_identity": type_identity,
                "name": name,
                "fields": [[field_name, fields[field_name]] for field_name in sorted(fields)],
            }
        }

    @classmethod
    def _host_call_value(cls, value: object) -> dict[str, object]:
        """Translate native typed values to Language CLI host-call JSON."""

        if not isinstance(value, Mapping) or len(value) != 1:
            raise ForgeError("NATIVE_REQUEST_INVALID", "native host argument is malformed")
        kind, raw = next(iter(value.items()))
        if not isinstance(raw, Mapping):
            raise ForgeError("NATIVE_REQUEST_INVALID", "native host argument payload is malformed")
        if kind in {"integer", "boolean", "byte"}:
            return {str(kind): {"value": raw.get("value")}}
        if kind == "float":
            bits = raw.get("bits")
            try:
                number = (
                    struct.unpack(">d", struct.pack(">Q", bits))[0]
                    if isinstance(bits, int) and not isinstance(bits, bool)
                    else float(raw["value"])
                )
            except (KeyError, OverflowError, TypeError, ValueError, struct.error) as error:
                raise ForgeError(
                    "NATIVE_REQUEST_INVALID", "native float host argument is malformed"
                ) from error
            return {"float": {"value": number}}
        if kind == "record":
            name = raw.get("name")
            source_fields = raw.get("fields")
            if not isinstance(name, str) or not isinstance(source_fields, list):
                raise ForgeError(
                    "NATIVE_REQUEST_INVALID", "native record host argument is malformed"
                )
            fields: dict[str, object] = {}
            for item in source_fields:
                if (
                    not isinstance(item, list)
                    or len(item) != 2
                    or not isinstance(item[0], str)
                    or item[0] in fields
                ):
                    raise ForgeError(
                        "NATIVE_REQUEST_INVALID", "native record host fields are malformed"
                    )
                fields[item[0]] = cls._host_call_value(item[1])
            return {"record": {"type": name, "fields": fields}}
        if kind == "finite":
            type_identity = raw.get("type_identity")
            variant_identity = raw.get("variant_identity")
            discriminant = raw.get("discriminant")
            if (
                not isinstance(type_identity, str)
                or not type_identity.startswith(_MNCS_TYPE_PREFIX)
                or not isinstance(variant_identity, str)
                or not variant_identity.startswith("mncs:0.2:finite-variant:")
                or not isinstance(discriminant, int)
                or isinstance(discriminant, bool)
                or discriminant < 0
            ):
                raise ForgeError(
                    "NATIVE_REQUEST_INVALID", "native finite host argument is malformed"
                )
            type_component = type_identity.removeprefix(_MNCS_TYPE_PREFIX)
            variant = variant_identity.removeprefix("mncs:0.2:finite-variant:")
            type_variant_prefix = f"{type_component}::"
            if not variant.startswith(type_variant_prefix):
                raise ForgeError(
                    "NATIVE_REQUEST_INVALID", "native finite variant does not match its type"
                )
            variant_name = variant.removeprefix(type_variant_prefix)
            type_name = type_component.rsplit("::", 1)[-1]
            if not type_name or not variant_name or "::" in variant_name:
                raise ForgeError(
                    "NATIVE_REQUEST_INVALID", "native finite variant name is malformed"
                )
            raw_payload = raw.get("payload", [])
            if not isinstance(raw_payload, list):
                raise ForgeError("NATIVE_REQUEST_INVALID", "native finite payload is malformed")
            payload: dict[str, object] = {}
            for item in raw_payload:
                if (
                    not isinstance(item, list)
                    or len(item) != 2
                    or not isinstance(item[0], str)
                    or item[0] in payload
                ):
                    raise ForgeError(
                        "NATIVE_REQUEST_INVALID", "native finite payload fields are malformed"
                    )
                payload[item[0]] = cls._host_call_value(item[1])
            finite: dict[str, object] = {"type": type_name, "variant": variant_name}
            if payload:
                finite["payload"] = payload
            return {"finite": finite}
        if kind == "sequence":
            values = raw.get("values")
            if not isinstance(values, list):
                raise ForgeError(
                    "NATIVE_REQUEST_INVALID", "native sequence host argument is malformed"
                )
            return {"sequence": {"values": [cls._host_call_value(item) for item in values]}}
        raise ForgeError("NATIVE_REQUEST_INVALID", f"unsupported native host argument kind: {kind}")

    @staticmethod
    def _mncs_integer(value: int) -> dict[str, object]:
        return {"integer": {"value": value, "type": {"bits": 64, "signed": True}}}

    @staticmethod
    def _mncs_float(value: float) -> dict[str, object]:
        bits = struct.unpack(">Q", struct.pack(">d", value))[0]
        return {"float": {"bits": bits, "type": {"bits": 64}}}

    @staticmethod
    def _mncs_boolean(value: bool) -> dict[str, object]:
        return {"boolean": {"value": value}}

    @staticmethod
    def _sequence_value(values: Sequence[object]) -> dict[str, object]:
        return {"sequence": {"values": list(values)}}

    @staticmethod
    def _digest_value(
        value: object, *, context: str, type_identity: str = _DIGEST_TYPE
    ) -> dict[str, object]:
        if value is None or value == "":
            raw = bytes(32)
        elif isinstance(value, bytes):
            raw = value
        elif isinstance(value, str):
            encoded = value.rsplit(":", 1)[-1]
            try:
                raw = bytes.fromhex(encoded)
            except ValueError as exc:
                raise ForgeError(
                    "NATIVE_LIFECYCLE_UNKNOWN", f"{context} is not a digest identity"
                ) from exc
        else:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} is not a digest identity")
        if len(raw) != 32:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} is not a 32-byte digest")
        return NativeForgeAdapter._record_value(
            type_identity,
            "Digest32",
            {
                "bytes": NativeForgeAdapter._sequence_value(
                    [{"byte": {"value": item}} for item in raw]
                )
            },
        )

    @staticmethod
    def _history_event_value(event: Mapping[str, object]) -> dict[str, object]:
        kind = str(event.get("kind", "Empty"))
        if kind not in _FINITE_VARIANTS[_EVENT_KIND_TYPE]:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"unknown native history event: {kind}")
        status = str(event.get("status", "UNKNOWN"))
        if status not in _STATUS_VARIANTS:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"unknown native event status: {status}")
        return NativeForgeAdapter._record_value(
            _HISTORY_EVENT_TYPE,
            "HistoryEvent",
            {
                "candidate": NativeForgeAdapter._digest_value(
                    event.get("candidate"), context="history candidate"
                ),
                "epoch": NativeForgeAdapter._digest_value(
                    event.get("epoch"), context="history epoch"
                ),
                "kind": NativeForgeAdapter._finite_value(
                    _EVENT_KIND_TYPE, _LIFECYCLE_MODULE, "EventKind", kind
                ),
                "parent_candidate": NativeForgeAdapter._digest_value(
                    event.get("parent_candidate"), context="history parent candidate"
                ),
                "parent_epoch": NativeForgeAdapter._digest_value(
                    event.get("parent_epoch"), context="history parent epoch"
                ),
                "status": NativeForgeAdapter._finite_value(
                    _STATUS_TYPE, "mncs.core.status.v1", "Status", status
                ),
            },
        )

    @staticmethod
    def reconciliation_category_identity(category: str) -> bytes:
        """Bind a host category label without making strings part of the ABI."""

        if not isinstance(category, str) or not category:
            raise ForgeError("NATIVE_RECONCILIATION_UNKNOWN", "evidence category is malformed")
        return hashlib.sha256(
            b"mncs-forge.reconciliation.category.v1\0" + category.encode("utf-8")
        ).digest()

    @classmethod
    def _reconciliation_category_value(
        cls, category: str, records: Sequence[Mapping[str, object]]
    ) -> dict[str, object]:
        if len(records) == 0 or len(records) > 8:
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN",
                "native evidence category must contain between 1 and 8 records",
            )
        statuses: list[dict[str, object]] = []
        unsupported_count = 0
        for record in records:
            if not isinstance(record, Mapping):
                raise ForgeError(
                    "NATIVE_RECONCILIATION_UNKNOWN",
                    f"native evidence record is malformed for category {category}",
                )
            status = record.get("status")
            if not isinstance(status, str) or status not in _STATUS_VARIANTS:
                raise ForgeError(
                    "NATIVE_RECONCILIATION_UNKNOWN",
                    f"native evidence status is invalid for category {category}",
                )
            statuses.append(
                cls._finite_value(_STATUS_TYPE, "mncs.core.status.v1", "Status", str(status))
            )
            unsupported = record.get("unsupported_constructs", [])
            if isinstance(unsupported, Sequence) and not isinstance(unsupported, (str, bytes)):
                unsupported_count += len(unsupported)
            elif unsupported is not None:
                raise ForgeError(
                    "NATIVE_RECONCILIATION_UNKNOWN",
                    f"unsupported construct list is malformed for category {category}",
                )
        if unsupported_count > 255:
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN",
                f"unsupported construct count exceeds the byte bound for category {category}",
            )
        statuses.extend(
            cls._finite_value(_STATUS_TYPE, "mncs.core.status.v1", "Status", "UNKNOWN")
            for _ in range(8 - len(statuses))
        )
        return cls._record_value(
            _CATEGORY_INPUT_TYPE,
            "CategoryInput",
            {
                "category": cls._digest_value(
                    cls.reconciliation_category_identity(category),
                    context="reconciliation category",
                ),
                "count": {"byte": {"value": len(records)}},
                "statuses": cls._sequence_value(statuses),
                "unsupported_count": {"byte": {"value": unsupported_count}},
            },
        )

    @staticmethod
    def readiness_requirement_identity(requirement: str) -> bytes:
        """Bind a host requirement label without putting the label in the ABI."""

        if not isinstance(requirement, str) or not requirement:
            raise ForgeError("NATIVE_READINESS_UNKNOWN", "evidence requirement is malformed")
        return hashlib.sha256(
            b"mncs-forge.readiness.requirement.v1\0" + requirement.encode("utf-8")
        ).digest()

    @classmethod
    def _readiness_requirement_value(
        cls,
        requirement: str,
        normalized: NormalizedReadiness,
        *,
        abi: NativeAbi,
    ) -> dict[str, object]:
        records = normalized.get("records")
        if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                f"native readiness records are malformed for requirement {requirement}",
            )
        if len(records) > 8:
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                f"native readiness exceeds the eight-record bound for requirement {requirement}",
            )
        statuses: list[dict[str, object]] = []
        for record in records:
            if not isinstance(record, Mapping):
                raise ForgeError(
                    "NATIVE_READINESS_UNKNOWN",
                    f"native readiness record is malformed for requirement {requirement}",
                )
            status = record.get("status")
            if not isinstance(status, str) or status not in _STATUS_VARIANTS:
                raise ForgeError(
                    "NATIVE_READINESS_UNKNOWN",
                    f"native readiness status is invalid for requirement {requirement}",
                )
            statuses.append(
                cls._abi_finite_value(abi, "Status", status, context="readiness status")
            )
        statuses.extend(
            cls._abi_finite_value(abi, "Status", "UNKNOWN", context="readiness status")
            for _ in range(8 - len(statuses))
        )
        freshness = normalized.get("freshness")
        freshness_variants = _FINITE_VARIANTS[_FRESHNESS_TYPE]
        if not isinstance(freshness, str):
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                f"native readiness freshness is invalid for requirement {requirement}",
            )
        canonical_freshness = next(
            (variant for variant in freshness_variants if variant.upper() == freshness.upper()),
            None,
        )
        if canonical_freshness is None:
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                f"native readiness freshness is invalid for requirement {requirement}",
            )
        freshness = canonical_freshness
        flags: dict[str, bool] = {}
        for name in ("comparable", "environment_match", "policy_match", "authority_match"):
            value = normalized.get(name)
            if not isinstance(value, bool):
                raise ForgeError(
                    "NATIVE_READINESS_UNKNOWN",
                    f"native readiness {name} flag is invalid for requirement {requirement}",
                )
            flags[name] = value
        return cls._record_value(
            cls._abi_record_type(abi, "RequirementInput", context="RequirementInput"),
            "RequirementInput",
            {
                "authority_match": {"boolean": {"value": flags["authority_match"]}},
                "comparable": {"boolean": {"value": flags["comparable"]}},
                "count": {"byte": {"value": len(records)}},
                "environment_match": {"boolean": {"value": flags["environment_match"]}},
                "freshness": cls._abi_finite_value(
                    abi, "Freshness", freshness, context="readiness freshness"
                ),
                "identity": cls._digest_value(
                    cls.readiness_requirement_identity(requirement),
                    context="readiness requirement identity",
                    type_identity=cls._abi_record_type(abi, "Digest32", context="Digest32"),
                ),
                "policy_match": {"boolean": {"value": flags["policy_match"]}},
                "statuses": cls._sequence_value(statuses),
            },
        )

    @staticmethod
    def _record_fields(payload: dict[str, Any], *, context: str) -> dict[str, Any]:
        if payload.get("status") != "returned":
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} did not return a value")
        returned = payload.get("returned")
        if not isinstance(returned, list) or len(returned) != 1:
            raise ForgeError(
                "NATIVE_LIFECYCLE_UNKNOWN",
                f"{context} returned an unexpected value count",
            )
        value = returned[0]
        if not isinstance(value, dict) or not isinstance(value.get("record"), dict):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} did not return a record")
        fields = value["record"].get("fields")
        if not isinstance(fields, list):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} record fields are malformed")
        result: dict[str, Any] = {}
        for field in fields:
            if (
                not isinstance(field, list)
                or len(field) != 2
                or not isinstance(field[0], str)
                or field[0] in result
            ):
                raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has malformed fields")
            result[field[0]] = field[1]
        return result

    @staticmethod
    def _finite_variant(value: object, type_name: str, *, context: str) -> str:
        if not isinstance(value, dict) or not isinstance(value.get("finite"), dict):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} is not a finite value")
        finite = value["finite"]
        type_identity = (
            type_name
            if type_name.startswith(_MNCS_TYPE_PREFIX)
            else f"{_MNCS_TYPE_PREFIX}{type_name}"
        )
        if finite.get("type_identity") != type_identity:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has an invalid type")
        variant_type_name = type_identity[len(_MNCS_TYPE_PREFIX) :]
        expected_prefix = f"{_MNCS_VARIANT_PREFIX}{variant_type_name}::"
        variant_identity = finite.get("variant_identity")
        if not isinstance(variant_identity, str) or not variant_identity.startswith(
            expected_prefix
        ):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has an invalid type")
        variant = variant_identity[len(expected_prefix) :]
        discriminant = finite.get("discriminant")
        if not isinstance(discriminant, int) or isinstance(discriminant, bool):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has no discriminant")
        expected_values = _FINITE_VARIANTS[type_identity]
        expected = expected_values.get(variant)
        if expected is None or discriminant != expected:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has an invalid variant")
        return variant

    @staticmethod
    def _record_value_fields(value: object, expected_type: str, *, context: str) -> dict[str, Any]:
        if not isinstance(value, dict) or not isinstance(value.get("record"), dict):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} is not a record")
        record = value["record"]
        if record.get("type_identity") != expected_type:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has an invalid type")
        fields = record.get("fields")
        if not isinstance(fields, list):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has malformed fields")
        result: dict[str, Any] = {}
        for field in fields:
            if (
                not isinstance(field, list)
                or len(field) != 2
                or not isinstance(field[0], str)
                or field[0] in result
            ):
                raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has malformed fields")
            result[field[0]] = field[1]
        return result

    @staticmethod
    def _boolean(value: object, *, context: str) -> bool:
        if not isinstance(value, dict) or not isinstance(value.get("boolean"), dict):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} is not a boolean")
        result = value["boolean"].get("value")
        if not isinstance(result, bool):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has an invalid value")
        return result

    @staticmethod
    def _integer(value: object, *, context: str) -> int:
        if not isinstance(value, dict) or not isinstance(value.get("integer"), dict):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} is not an integer")
        result = value["integer"].get("value")
        if not isinstance(result, int) or isinstance(result, bool):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has an invalid value")
        return result

    @staticmethod
    def _native_float(value: object, *, context: str) -> float:
        if not isinstance(value, Mapping) or not isinstance(value.get("float"), Mapping):
            raise ForgeError("NATIVE_ABI_MISMATCH", f"{context} is not a binary64 value")
        floating = value["float"]
        bits = floating.get("bits")
        type_shape = floating.get("type")
        if (
            not isinstance(bits, int)
            or isinstance(bits, bool)
            or not 0 <= bits < (1 << 64)
            or not isinstance(type_shape, Mapping)
            or type_shape.get("bits") != 64
        ):
            raise ForgeError("NATIVE_ABI_MISMATCH", f"{context} has an invalid binary64 shape")
        result = struct.unpack(">d", struct.pack(">Q", bits))[0]
        if not math.isfinite(result):
            raise ForgeError("NATIVE_ABI_MISMATCH", f"{context} is not finite")
        return result

    @classmethod
    def _digest_bytes(
        cls, value: object, *, context: str, type_identity: str = _DIGEST_TYPE
    ) -> bytes:
        fields = cls._record_value_fields(value, type_identity, context=context)
        sequence = fields.get("bytes")
        if not isinstance(sequence, dict) or not isinstance(sequence.get("sequence"), dict):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} bytes are malformed")
        values = sequence["sequence"].get("values")
        if not isinstance(values, list) or len(values) != 32:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} bytes are malformed")
        output = bytearray()
        for item in values:
            output.append(cls._byte(item, context=context))
        return bytes(output)

    @staticmethod
    def _byte(value: object, *, context: str) -> int:
        if not isinstance(value, dict) or not isinstance(value.get("byte"), dict):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} is not a byte")
        result = value["byte"].get("value")
        if not isinstance(result, int) or isinstance(result, bool) or not 0 <= result <= 255:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", f"{context} has an invalid value")
        return result

    def lifecycle_preflight(
        self, stage: str, operation: str, evidence: str = "UNKNOWN"
    ) -> NativeLifecycleResult:
        """Run the typed MNCS lifecycle kernel for a covered Forge transition.

        The request is created in a bounded temporary directory and carries
        finite values only. Forge identities are deliberately excluded from
        this preflight because the MNCS kernel is checking transition
        semantics, while identity production remains a host boundary.
        """

        if stage not in _LIFECYCLE_STAGES:
            raise ForgeError("NATIVE_CONFIG_INVALID", f"unknown native lifecycle stage: {stage}")
        if operation not in _LIFECYCLE_OPERATIONS:
            raise ForgeError(
                "NATIVE_CONFIG_INVALID", f"unknown native lifecycle operation: {operation}"
            )
        if evidence not in _STATUS_VARIANTS:
            raise ForgeError("NATIVE_CONFIG_INVALID", f"unknown native status: {evidence}")
        if not self.available:
            raise ForgeError("NATIVE_UNAVAILABLE", "mncs-language checkout is unavailable")
        if not self.forge_modules_available:
            raise ForgeError(
                "NATIVE_UNAVAILABLE", "packaged Forge MNCS lifecycle source is unavailable"
            )
        command = tuple(self._command())
        semantic_identity = self.semantic_input_identity()
        cache_key = (
            NATIVE_EXECUTION_CONTRACT,
            semantic_identity,
            *command,
            stage,
            operation,
            evidence,
        )
        cached = self._native_caches["lifecycle"].get(cache_key)
        if cached is not None:
            return cached
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {
                "module": "mncs.forge.core.v1",
                "function": "lifecycle_preflight",
            },
            "arguments": [
                self._finite_argument(_STAGE_TYPE, stage, _LIFECYCLE_STAGES[stage]),
                self._finite_argument(_OPERATION_TYPE, operation, _LIFECYCLE_OPERATIONS[operation]),
                self._finite_argument(_STATUS_TYPE, evidence, _STATUS_VARIANTS[evidence]),
            ],
            "step_budget": 4096,
        }
        invocation = self._semantic_invocation(request, request_name="lifecycle-request.json")
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_LIFECYCLE_UNKNOWN",
                "language-owned lifecycle preflight did not return valid JSON "
                f"(returncode {invocation.returncode})",
            )
        fields = self._record_fields(invocation.payload, context="lifecycle preflight")
        state = fields.get("state")
        if not isinstance(state, dict) or not isinstance(state.get("record"), dict):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", "lifecycle result state is malformed")
        state_fields = state["record"].get("fields")
        if not isinstance(state_fields, list):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", "lifecycle result state has no fields")
        state_map: dict[str, Any] = {}
        for field in state_fields:
            if (
                not isinstance(field, list)
                or len(field) != 2
                or not isinstance(field[0], str)
                or field[0] in state_map
            ):
                raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", "lifecycle result state is malformed")
            state_map[field[0]] = field[1]
        next_stage = self._finite_variant(
            state_map.get("stage"), _STAGE_TYPE, context="lifecycle next stage"
        )
        status = self._finite_variant(
            fields.get("status"), _STATUS_TYPE, context="lifecycle result status"
        )
        reason = self._byte(fields.get("reason"), context="lifecycle result reason")
        result = NativeLifecycleResult(
            stage=stage,
            operation=operation,
            next_stage=next_stage,
            status=status,
            reason=reason,
        )
        self._native_caches["lifecycle"].put(cache_key, result)
        return result

    def lifecycle_projection(
        self,
        events: Sequence[Mapping[str, object]],
        *,
        current_candidate: str | None,
        required_evidence: int,
        bundle_present: bool = False,
    ) -> NativeLifecycleProjection:
        """Project bounded typed lifecycle history in the MNCS runtime.

        The host supplies normalized record observations, digest identities,
        and current-candidate bundle presence. The native module owns parentage,
        disposition, freshness, status, and stage projection; persistence and
        digest production remain outside the language boundary.
        """

        if len(events) > 32:
            raise ForgeError(
                "NATIVE_LIFECYCLE_UNKNOWN", "native history exceeds the 32-event bound"
            )
        if not isinstance(required_evidence, int) or isinstance(required_evidence, bool):
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", "native evidence bound is not an integer")
        if not 0 <= required_evidence <= 255:
            raise ForgeError(
                "NATIVE_LIFECYCLE_UNKNOWN", "native evidence bound is outside byte range"
            )
        if type(bundle_present) is not bool:
            raise ForgeError("NATIVE_LIFECYCLE_UNKNOWN", "native bundle presence must be a boolean")
        self.ensure_available()
        event_list = [dict(event) for event in events]
        cache_key = (
            NATIVE_LIFECYCLE_PROJECTION_CONTRACT,
            self.semantic_input_identity(),
            json.dumps(event_list, sort_keys=True),
            current_candidate or "",
            required_evidence,
            bundle_present,
        )
        cached = self._native_caches["lifecycle_projection"].get(cache_key)
        if cached is not None:
            return cached
        event_values = [self._history_event_value(event) for event in event_list]
        event_values.extend(self._history_event_value({}) for _ in range(32 - len(event_values)))
        request_value = self._record_value(
            _PROJECTION_INPUT_TYPE,
            "ProjectionInput",
            {
                "current_candidate": self._digest_value(
                    current_candidate, context="current candidate"
                ),
                "event_count": {"byte": {"value": len(event_list)}},
                "events": self._sequence_value(event_values),
                "required_evidence": {"byte": {"value": required_evidence}},
                "bundle_present": self._mncs_boolean(bundle_present),
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": "mncs.forge.core.v1", "function": "lifecycle_project"},
            "arguments": [request_value],
            "step_budget": 200_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="lifecycle-projection-request.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_LIFECYCLE_UNKNOWN",
                "language-owned lifecycle projection did not return valid JSON "
                f"(returncode {invocation.returncode})",
            )
        result_fields = self._record_fields(invocation.payload, context="lifecycle projection")
        projection_fields = self._record_value_fields(
            result_fields.get("projection"),
            _PROJECTION_STATE_TYPE,
            context="lifecycle projection state",
        )
        stage = self._finite_variant(
            projection_fields.get("stage"), _STAGE_TYPE, context="lifecycle projection stage"
        )
        evidence = self._finite_variant(
            projection_fields.get("evidence"), _STATUS_TYPE, context="lifecycle projection evidence"
        )
        disposition = self._finite_variant(
            projection_fields.get("disposition"),
            _DISPOSITION_TYPE,
            context="lifecycle projection disposition",
        )
        freshness = self._finite_variant(
            projection_fields.get("freshness"),
            _FRESHNESS_TYPE,
            context="lifecycle projection freshness",
        )
        status = self._finite_variant(
            result_fields.get("status"), _STATUS_TYPE, context="lifecycle projection status"
        )
        result = NativeLifecycleProjection(
            stage=stage,
            active_epoch=self._digest_bytes(
                projection_fields.get("active_epoch"), context="active epoch"
            ),
            parent_epoch=self._digest_bytes(
                projection_fields.get("parent_epoch"), context="parent epoch"
            ),
            current_candidate=self._digest_bytes(
                projection_fields.get("current_candidate"), context="current candidate"
            ),
            parent_candidate=self._digest_bytes(
                projection_fields.get("parent_candidate"), context="parent candidate"
            ),
            evidence=evidence,
            disposition=disposition,
            freshness=freshness,
            lineage_ok=self._boolean(
                projection_fields.get("lineage_ok"), context="lifecycle lineage flag"
            ),
            epoch_count=self._integer(
                projection_fields.get("epoch_count"), context="lifecycle epoch count"
            ),
            candidate_count=self._integer(
                projection_fields.get("candidate_count"), context="lifecycle candidate count"
            ),
            evidence_count=self._integer(
                projection_fields.get("evidence_count"), context="lifecycle evidence count"
            ),
            frozen=self._boolean(projection_fields.get("frozen"), context="lifecycle frozen flag"),
            evaluated=self._boolean(
                projection_fields.get("evaluated"), context="lifecycle evaluated flag"
            ),
            status=status,
            reason=self._byte(result_fields.get("reason"), context="lifecycle projection reason"),
        )
        self._native_caches["lifecycle_projection"].put(cache_key, result)
        return result

    def reconciliation_projection(
        self, categories: Mapping[str, Sequence[Mapping[str, object]]]
    ) -> NativeReconciliationProjection:
        """Project bounded technical evidence categories through MNCS.

        Category labels, record identities, and disclosure-shaped values remain
        host concerns. The native kernel owns the bounded status fold, per
        category conflict classification, and aggregate technical status.
        """

        if not isinstance(categories, Mapping):
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN",
                "native reconciliation categories are malformed",
            )
        for category, records in categories.items():
            if not isinstance(category, str) or not category:
                raise ForgeError(
                    "NATIVE_RECONCILIATION_UNKNOWN",
                    "native reconciliation category is malformed",
                )
            if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
                raise ForgeError(
                    "NATIVE_RECONCILIATION_UNKNOWN",
                    f"native evidence records are malformed for category {category}",
                )
        ordered = sorted(categories.items())
        if len(ordered) > 16:
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN",
                "native reconciliation exceeds the 16-category bound",
            )
        self.ensure_available()
        category_values = [
            self._reconciliation_category_value(category, records) for category, records in ordered
        ]
        empty = self._reconciliation_category_value("__unused__", [{"status": "UNKNOWN"}])
        category_values.extend(empty for _ in range(16 - len(category_values)))
        try:
            serialized = json.dumps(
                {
                    "categories": [
                        {
                            "category": category,
                            "records": [dict(record) for record in records],
                        }
                        for category, records in ordered
                    ]
                },
                sort_keys=True,
            )
        except (TypeError, ValueError) as exc:
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN",
                "native reconciliation input cannot be serialized",
            ) from exc
        cache_key = (
            NATIVE_RECONCILIATION_CONTRACT,
            self.semantic_input_identity(),
            serialized,
        )
        cached = self._native_caches["reconciliation"].get(cache_key)
        if cached is not None:
            return cached
        request_value = self._record_value(
            _RECONCILIATION_INPUT_TYPE,
            "ReconciliationInput",
            {
                "categories": self._sequence_value(category_values),
                "category_count": {"byte": {"value": len(ordered)}},
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {
                "module": "mncs.forge.core.v1",
                "function": "evidence_reconcile",
            },
            "arguments": [request_value],
            "step_budget": 500_000,
        }
        invocation = self._semantic_invocation(request, request_name="reconciliation-request.json")
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN",
                "language-owned reconciliation did not return valid JSON "
                f"(returncode {invocation.returncode})",
            )
        result_fields = self._record_fields(invocation.payload, context="reconciliation")
        state_fields = self._record_value_fields(
            result_fields.get("state"),
            _RECONCILIATION_STATE_TYPE,
            context="reconciliation state",
        )
        category_sequence = state_fields.get("categories")
        if not isinstance(category_sequence, dict) or not isinstance(
            category_sequence.get("sequence"), dict
        ):
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN", "reconciliation categories are malformed"
            )
        category_items = category_sequence["sequence"].get("values")
        if not isinstance(category_items, list) or len(category_items) != 16:
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN", "reconciliation categories are malformed"
            )
        category_count = self._integer(
            state_fields.get("category_count"), context="reconciliation category count"
        )
        if category_count != len(ordered) or not 0 <= category_count <= 16:
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN",
                "reconciliation category count disagrees with the request",
            )
        result_status = self._finite_variant(
            result_fields.get("status"),
            _STATUS_TYPE,
            context="reconciliation result status",
        )
        state_status = self._finite_variant(
            state_fields.get("status"),
            _STATUS_TYPE,
            context="reconciliation state status",
        )
        valid = self._boolean(state_fields.get("valid"), context="reconciliation validity")
        reason = self._byte(result_fields.get("reason"), context="reconciliation reason")
        if not valid or reason != 0 or state_status != result_status:
            raise ForgeError(
                "NATIVE_RECONCILIATION_UNKNOWN",
                "language-owned reconciliation reported an invalid bounded projection",
            )
        projected: list[NativeReconciliationCategory] = []
        for index in range(category_count):
            fields = self._record_value_fields(
                category_items[index],
                _CATEGORY_PROJECTION_TYPE,
                context="reconciliation category projection",
            )
            category_digest = self._digest_bytes(
                fields.get("category"), context="reconciliation category identity"
            )
            expected_digest = self.reconciliation_category_identity(ordered[index][0])
            if category_digest != expected_digest:
                raise ForgeError(
                    "NATIVE_RECONCILIATION_MISMATCH",
                    "native reconciliation category identity disagrees with the request",
                )
            projected.append(
                NativeReconciliationCategory(
                    category=category_digest,
                    status=self._finite_variant(
                        fields.get("status"),
                        _STATUS_TYPE,
                        context="reconciliation category status",
                    ),
                    pass_count=self._integer(
                        fields.get("pass_count"), context="reconciliation pass count"
                    ),
                    fail_count=self._integer(
                        fields.get("fail_count"), context="reconciliation fail count"
                    ),
                    unknown_count=self._integer(
                        fields.get("unknown_count"), context="reconciliation unknown count"
                    ),
                    observed_count=self._integer(
                        fields.get("observed_count"), context="reconciliation observed count"
                    ),
                    conflict=self._boolean(
                        fields.get("conflict"), context="reconciliation conflict flag"
                    ),
                    unsupported_count=self._integer(
                        fields.get("unsupported_count"),
                        context="reconciliation unsupported count",
                    ),
                )
            )
        result = NativeReconciliationProjection(
            categories=tuple(projected),
            status=result_status,
            category_count=category_count,
            conflicting_category_count=self._integer(
                state_fields.get("conflicting_category_count"),
                context="reconciliation conflict count",
            ),
            unsupported_count=self._integer(
                state_fields.get("unsupported_count"),
                context="reconciliation unsupported count",
            ),
            observed_count=self._integer(
                state_fields.get("observed_count"), context="reconciliation observed count"
            ),
            valid=valid,
            reason=reason,
        )
        if result.conflicting_category_count != sum(item.conflict for item in projected):
            raise ForgeError(
                "NATIVE_RECONCILIATION_MISMATCH",
                "native reconciliation conflict count is inconsistent",
            )
        if result.observed_count != sum(item.observed_count for item in projected):
            raise ForgeError(
                "NATIVE_RECONCILIATION_MISMATCH",
                "native reconciliation observed count is inconsistent",
            )
        if result.unsupported_count != sum(item.unsupported_count for item in projected):
            raise ForgeError(
                "NATIVE_RECONCILIATION_MISMATCH",
                "native reconciliation unsupported count is inconsistent",
            )
        self._native_caches["reconciliation"].put(cache_key, result)
        return result

    def readiness_projection(
        self,
        requirements: Mapping[str, Mapping[str, object]],
        *,
        candidate_present: bool,
        policy_valid: bool,
    ) -> NativeReadinessProjection:
        """Project normalized evidence readiness through the MNCS kernel.

        The host supplies records and comparison observations. MNCS owns the
        bounded fold and the precedence of the readiness classification; it
        never sees requirement labels, provider payloads, or custody records.
        """

        if not isinstance(requirements, Mapping):
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN", "native readiness requirements are malformed"
            )
        if not isinstance(candidate_present, bool) or not isinstance(policy_valid, bool):
            raise ForgeError("NATIVE_READINESS_UNKNOWN", "native readiness flags are malformed")
        raw_ordered = sorted(requirements.items())
        if len(raw_ordered) > 16:
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN", "native readiness exceeds the 16-requirement bound"
            )
        normalized_inputs: list[tuple[str, NormalizedReadiness]] = []
        for requirement, raw_normalized in raw_ordered:
            if not isinstance(requirement, str) or not requirement:
                raise ForgeError(
                    "NATIVE_READINESS_UNKNOWN", "native readiness requirement is malformed"
                )
            if not isinstance(raw_normalized, Mapping):
                raise ForgeError(
                    "NATIVE_READINESS_UNKNOWN", "native readiness requirement is malformed"
                )
            raw_records = raw_normalized.get("records")
            if not isinstance(raw_records, Sequence) or isinstance(raw_records, (str, bytes)):
                raise ForgeError(
                    "NATIVE_READINESS_UNKNOWN",
                    f"native readiness records are malformed for requirement {requirement}",
                )
            records: list[Mapping[str, object]] = []
            for index, raw_record in enumerate(raw_records):
                if not isinstance(raw_record, Mapping):
                    raise ForgeError(
                        "NATIVE_READINESS_UNKNOWN",
                        f"native readiness record is malformed for requirement {requirement}",
                    )
                records.append(raw_record)
                if index >= 8:
                    raise ForgeError(
                        "NATIVE_READINESS_UNKNOWN",
                        "native readiness exceeds the eight-record bound for "
                        f"requirement {requirement}",
                    )
            freshness = raw_normalized.get("freshness")
            comparable = raw_normalized.get("comparable")
            environment_match = raw_normalized.get("environment_match")
            policy_match = raw_normalized.get("policy_match")
            authority_match = raw_normalized.get("authority_match")
            if (
                not isinstance(freshness, str)
                or not isinstance(comparable, bool)
                or not isinstance(environment_match, bool)
                or not isinstance(policy_match, bool)
                or not isinstance(authority_match, bool)
            ):
                raise ForgeError(
                    "NATIVE_READINESS_UNKNOWN",
                    "native readiness comparison envelope is malformed for "
                    f"requirement {requirement}",
                )
            normalized_value: NormalizedReadiness = {
                "records": records,
                "freshness": freshness,
                "comparable": comparable,
                "environment_match": environment_match,
                "policy_match": policy_match,
                "authority_match": authority_match,
            }
            normalized_inputs.append((requirement, normalized_value))
        ordered: Sequence[tuple[str, NormalizedReadiness]] = normalized_inputs
        self.ensure_available()
        abi = self.language_owned_abi()
        function_contract = abi.functions["evidence_readiness"]
        input_contract = function_contract["inputs"][0]
        output_contract = function_contract["outputs"][0]
        if (
            not isinstance(input_contract, Mapping)
            or not isinstance(input_contract.get("record"), Mapping)
            or not isinstance(output_contract, Mapping)
            or not isinstance(output_contract.get("record"), Mapping)
        ):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "readiness ABI record contracts are malformed")
        readiness_input_type = input_contract["record"].get("type_identity")
        readiness_result_type = output_contract["record"].get("type_identity")
        if not isinstance(readiness_input_type, str) or not isinstance(readiness_result_type, str):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "readiness ABI record identities are malformed")
        values = [
            self._readiness_requirement_value(requirement, normalized, abi=abi)
            for requirement, normalized in ordered
        ]
        empty = self._readiness_requirement_value(
            "__unused__",
            {
                "records": [],
                "freshness": "NotApplicable",
                "comparable": True,
                "environment_match": True,
                "policy_match": True,
                "authority_match": True,
            },
            abi=abi,
        )
        values.extend(empty for _ in range(16 - len(values)))
        cache_material = [
            {
                "requirement": requirement,
                "records": [record.get("status") for record in normalized["records"]],
                "freshness": normalized["freshness"],
                "comparable": normalized["comparable"],
                "environment_match": normalized["environment_match"],
                "policy_match": normalized["policy_match"],
                "authority_match": normalized["authority_match"],
            }
            for requirement, normalized in ordered
        ]
        cache_key = (
            NATIVE_READINESS_CONTRACT,
            self.semantic_input_identity(),
            json.dumps(
                {
                    "requirements": cache_material,
                    "candidate_present": candidate_present,
                    "policy_valid": policy_valid,
                },
                sort_keys=True,
            ),
        )
        cached = self._native_caches["readiness"].get(cache_key)
        if cached is not None:
            return cached
        request_value = self._record_value(
            readiness_input_type,
            "ReadinessInput",
            {
                "candidate_present": {"boolean": {"value": candidate_present}},
                "policy_valid": {"boolean": {"value": policy_valid}},
                "requirement_count": {"byte": {"value": len(ordered)}},
                "requirements": self._sequence_value(values),
            },
        )
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": "mncs.forge.core.v1", "function": "evidence_readiness"},
            "arguments": [request_value],
            "step_budget": 700_000,
        }
        invocation = self._semantic_invocation(request, request_name="readiness-request.json")
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                "language-owned readiness did not return valid JSON "
                f"(returncode {invocation.returncode})",
            )
        result_fields = self._record_fields(invocation.payload, context="readiness")
        returned = invocation.payload.get("returned")
        if (
            not isinstance(returned, list)
            or len(returned) != 1
            or not isinstance(returned[0], Mapping)
            or not isinstance(returned[0].get("record"), Mapping)
            or returned[0]["record"].get("type_identity") != readiness_result_type
        ):
            raise ForgeError(
                "NATIVE_ABI_MISMATCH", "readiness result type disagrees with language ABI"
            )
        state_type = self._abi_record_type(abi, "ReadinessState", context="ReadinessState")
        projection_type = self._abi_record_type(
            abi, "RequirementProjection", context="RequirementProjection"
        )
        state_fields = self._record_value_fields(
            result_fields.get("state"), state_type, context="readiness state"
        )
        requirement_sequence = state_fields.get("requirements")
        if not isinstance(requirement_sequence, dict) or not isinstance(
            requirement_sequence.get("sequence"), dict
        ):
            raise ForgeError("NATIVE_READINESS_UNKNOWN", "readiness requirements are malformed")
        requirement_items = requirement_sequence["sequence"].get("values")
        if not isinstance(requirement_items, list) or len(requirement_items) != 16:
            raise ForgeError("NATIVE_READINESS_UNKNOWN", "readiness requirements are malformed")
        requirement_count = self._integer(
            state_fields.get("requirement_count"), context="readiness requirement count"
        )
        if requirement_count != len(ordered) or not 0 <= requirement_count <= 16:
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                "readiness requirement count disagrees with the request",
            )
        result_status = self._abi_finite_variant(
            result_fields.get("status"), abi, "Status", context="readiness result status"
        )
        state_status = self._abi_finite_variant(
            state_fields.get("status"), abi, "Status", context="readiness state status"
        )
        reason = self._abi_finite_variant(
            result_fields.get("reason"), abi, "ReadinessReason", context="readiness reason"
        )
        valid = self._boolean(state_fields.get("valid"), context="readiness validity")
        ready = self._boolean(state_fields.get("ready"), context="readiness ready flag")
        if not valid or reason == "Invalid" or state_status != result_status:
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                "language-owned readiness reported an invalid bounded projection",
            )
        expected_by_identity: dict[bytes, tuple[str, NormalizedReadiness]] = {
            self.readiness_requirement_identity(requirement): (requirement, normalized)
            for requirement, normalized in ordered
        }
        if len(expected_by_identity) != len(ordered):
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                "host readiness requirements have duplicate identities",
            )
        zero_identity = bytes(32)
        projected_by_identity: dict[bytes, NativeReadinessRequirement] = {}
        for index, item in enumerate(requirement_items):
            fields = self._record_value_fields(
                item,
                projection_type,
                context="readiness requirement projection",
            )
            identity = self._digest_bytes(
                fields.get("identity"),
                context="readiness requirement identity",
                type_identity=self._abi_record_type(abi, "Digest32", context="Digest32"),
            )
            pass_count = self._integer(fields.get("pass_count"), context="readiness pass count")
            fail_count = self._integer(fields.get("fail_count"), context="readiness fail count")
            unknown_count = self._integer(
                fields.get("unknown_count"), context="readiness unknown count"
            )
            observed_count = self._integer(
                fields.get("observed_count"), context="readiness observed count"
            )
            classification = self._abi_finite_variant(
                fields.get("classification"),
                abi,
                "RequirementClass",
                context="readiness requirement classification",
            )
            stale = self._boolean(fields.get("stale"), context="readiness stale flag")
            noncomparable = self._boolean(
                fields.get("noncomparable"), context="readiness comparability flag"
            )
            valid_item = self._boolean(
                fields.get("valid"), context="readiness requirement validity"
            )
            if index >= requirement_count:
                if identity != zero_identity:
                    raise ForgeError(
                        "NATIVE_READINESS_MISMATCH",
                        "native readiness padding contains an unexpected identity",
                    )
                continue
            if identity == zero_identity:
                raise ForgeError(
                    "NATIVE_READINESS_MISMATCH",
                    "native readiness active requirement has a zero identity",
                )
            if identity not in expected_by_identity:
                raise ForgeError(
                    "NATIVE_READINESS_MISMATCH",
                    "native readiness returned an unknown requirement identity",
                )
            if identity in projected_by_identity:
                raise ForgeError(
                    "NATIVE_READINESS_MISMATCH",
                    "native readiness returned a duplicate requirement identity",
                )
            requirement, normalized = expected_by_identity[identity]
            statuses = [record.get("status") for record in normalized["records"]]
            if (pass_count, fail_count, unknown_count, observed_count) != (
                statuses.count("PASS"),
                statuses.count("FAIL"),
                statuses.count("UNKNOWN"),
                len(statuses),
            ):
                raise ForgeError(
                    "NATIVE_READINESS_MISMATCH",
                    f"native readiness status counts disagree for requirement {requirement}",
                )
            freshness = normalized["freshness"].upper()
            expected_stale = freshness == "STALE"
            expected_noncomparable = (
                freshness in {"NOTAPPLICABLE", "UNKNOWN"}
                or not normalized["comparable"]
                or not normalized["environment_match"]
                or not normalized["policy_match"]
                or not normalized["authority_match"]
            )
            if stale != expected_stale or noncomparable != expected_noncomparable:
                raise ForgeError(
                    "NATIVE_READINESS_MISMATCH",
                    f"native readiness comparison flags disagree for requirement {requirement}",
                )
            projected_by_identity[identity] = NativeReadinessRequirement(
                identity=identity,
                classification=classification,
                pass_count=pass_count,
                fail_count=fail_count,
                unknown_count=unknown_count,
                observed_count=observed_count,
                stale=stale,
                noncomparable=noncomparable,
                valid=valid_item,
            )
        if len(projected_by_identity) != requirement_count:
            raise ForgeError(
                "NATIVE_READINESS_MISMATCH",
                "native readiness returned missing requirement identities",
            )
        projected = [
            projected_by_identity[self.readiness_requirement_identity(requirement)]
            for requirement, _ in ordered
        ]
        if not all(item.valid for item in projected):
            raise ForgeError(
                "NATIVE_READINESS_UNKNOWN",
                "native readiness contains an invalid requirement projection",
            )
        aggregate_fields = {
            "present_count": self._integer(
                state_fields.get("present_count"), context="readiness present count"
            ),
            "missing_count": self._integer(
                state_fields.get("missing_count"), context="readiness missing count"
            ),
            "failed_count": self._integer(
                state_fields.get("failed_count"), context="readiness failed count"
            ),
            "unknown_count": self._integer(
                state_fields.get("unknown_count"), context="readiness unknown count"
            ),
            "stale_count": self._integer(
                state_fields.get("stale_count"), context="readiness stale count"
            ),
            "noncomparable_count": self._integer(
                state_fields.get("noncomparable_count"), context="readiness noncomparable count"
            ),
        }
        expected_aggregate = {
            "present_count": sum(item.observed_count > 0 for item in projected),
            "missing_count": sum(item.classification == "Missing" for item in projected),
            "failed_count": sum(item.classification == "Failed" for item in projected),
            "unknown_count": sum(item.classification == "Unknown" for item in projected),
            "stale_count": sum(item.stale for item in projected),
            "noncomparable_count": sum(item.noncomparable for item in projected),
        }
        if aggregate_fields != expected_aggregate:
            raise ForgeError(
                "NATIVE_READINESS_MISMATCH",
                "native readiness aggregate counts are inconsistent",
            )
        result = NativeReadinessProjection(
            requirements=tuple(projected),
            status=result_status,
            reason=reason,
            present_count=aggregate_fields["present_count"],
            missing_count=aggregate_fields["missing_count"],
            failed_count=aggregate_fields["failed_count"],
            unknown_count=aggregate_fields["unknown_count"],
            stale_count=aggregate_fields["stale_count"],
            noncomparable_count=aggregate_fields["noncomparable_count"],
            ready=ready,
            valid=valid,
        )
        self._native_caches["readiness"].put(cache_key, result)
        return result

    def bundle_precondition_projection(
        self,
        *,
        requested_candidate: str | None,
        current_candidate: str | None,
        candidate_present: bool,
        candidate_matches: bool,
        candidate_current: bool,
        selected: bool,
        frozen: bool,
        freeze_current: bool,
        mode: str,
        request_valid: bool,
        evidence_status: str,
        evidence_ready: bool,
    ) -> NativeBundlePreconditionProjection:
        """Project deterministic bundle authorization through the MNCS kernel."""

        if mode not in {"development", "evaluator"}:
            raise ForgeError("NATIVE_BUNDLE_UNKNOWN", "bundle mode is malformed")
        if evidence_status not in _STATUS_VARIANTS:
            raise ForgeError("NATIVE_BUNDLE_UNKNOWN", "bundle evidence status is malformed")
        flags = {
            "candidate_present": candidate_present,
            "candidate_matches": candidate_matches,
            "candidate_current": candidate_current,
            "selected": selected,
            "frozen": frozen,
            "freeze_current": freeze_current,
            "request_valid": request_valid,
            "evidence_ready": evidence_ready,
        }
        if not all(isinstance(value, bool) for value in flags.values()):
            raise ForgeError("NATIVE_BUNDLE_UNKNOWN", "bundle precondition flags are malformed")
        self.ensure_available()
        abi = self.language_owned_abi()
        function_contract = abi.functions.get("bundle_preconditions")
        if function_contract is None:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "bundle precondition function is absent")
        inputs = function_contract["inputs"]
        outputs = function_contract["outputs"]
        if len(inputs) != 1 or len(outputs) != 1:
            raise ForgeError("NATIVE_ABI_UNKNOWN", "bundle precondition ABI has invalid arity")
        input_contract = inputs[0].get("record")
        output_contract = outputs[0].get("record")
        if not isinstance(input_contract, Mapping) or not isinstance(output_contract, Mapping):
            raise ForgeError("NATIVE_ABI_UNKNOWN", "bundle precondition ABI is not record-based")
        input_type = input_contract.get("type_identity")
        output_type = output_contract.get("type_identity")
        if not isinstance(input_type, str) or not isinstance(output_type, str):
            raise ForgeError(
                "NATIVE_ABI_UNKNOWN", "bundle precondition ABI identities are malformed"
            )
        digest_type = self._abi_record_type(abi, "Digest32", context="Digest32")
        request_identity = (
            requested_candidate if requested_candidate is not None else current_candidate
        )
        request_value = self._record_value(
            input_type,
            "BundleInput",
            {
                "candidate_current": {"boolean": {"value": candidate_current}},
                "candidate_matches": {"boolean": {"value": candidate_matches}},
                "candidate_present": {"boolean": {"value": candidate_present}},
                "current_candidate": self._digest_value(
                    current_candidate, context="bundle current candidate", type_identity=digest_type
                ),
                "evidence_ready": {"boolean": {"value": evidence_ready}},
                "evidence_status": self._abi_finite_value(
                    abi, "Status", evidence_status, context="bundle evidence status"
                ),
                "freeze_current": {"boolean": {"value": freeze_current}},
                "frozen": {"boolean": {"value": frozen}},
                "mode": self._abi_finite_value(
                    abi, "BundleMode", mode.capitalize(), context="bundle mode"
                ),
                "request_valid": {"boolean": {"value": request_valid}},
                "requested_candidate": self._digest_value(
                    request_identity,
                    context="bundle requested candidate",
                    type_identity=digest_type,
                ),
                "selected": {"boolean": {"value": selected}},
            },
        )
        cache_key = (
            NATIVE_BUNDLE_CONTRACT,
            self.semantic_input_identity(),
            json.dumps(
                {
                    "requested_candidate": requested_candidate,
                    "current_candidate": current_candidate,
                    **flags,
                    "mode": mode,
                    "evidence_status": evidence_status,
                },
                sort_keys=True,
            ),
        )
        cached = self._native_caches["bundle"].get(cache_key)
        if cached is not None:
            return cached
        request = {
            "schema_version": NATIVE_SCHEMA_VERSION,
            "target": {"module": _CORE_MODULE, "function": "bundle_preconditions"},
            "arguments": [request_value],
            "step_budget": 100_000,
        }
        invocation = self._semantic_invocation(
            request, request_name="bundle-preconditions-request.json"
        )
        if not invocation.ok or invocation.payload is None:
            raise ForgeError(
                "NATIVE_BUNDLE_UNKNOWN",
                "language-owned bundle preconditions did not return valid JSON "
                f"(returncode {invocation.returncode})",
            )
        result_fields = self._record_fields(invocation.payload, context="bundle preconditions")
        returned = invocation.payload.get("returned")
        if (
            not isinstance(returned, list)
            or len(returned) != 1
            or not isinstance(returned[0], Mapping)
            or not isinstance(returned[0].get("record"), Mapping)
            or returned[0]["record"].get("type_identity") != output_type
        ):
            raise ForgeError(
                "NATIVE_ABI_MISMATCH", "bundle precondition result type disagrees with language ABI"
            )
        state_type = self._abi_record_type(abi, "BundleState", context="BundleState")
        state_fields = self._record_value_fields(
            result_fields.get("state"), state_type, context="bundle precondition state"
        )
        result_status = self._abi_finite_variant(
            result_fields.get("status"), abi, "Status", context="bundle precondition result status"
        )
        state_status = self._abi_finite_variant(
            state_fields.get("status"), abi, "Status", context="bundle precondition state status"
        )
        result_reason = self._abi_finite_variant(
            result_fields.get("reason"),
            abi,
            "BundleReason",
            context="bundle precondition result reason",
        )
        state_reason = self._abi_finite_variant(
            state_fields.get("reason"),
            abi,
            "BundleReason",
            context="bundle precondition state reason",
        )
        valid = self._boolean(state_fields.get("valid"), context="bundle precondition validity")
        ready = self._boolean(state_fields.get("ready"), context="bundle precondition ready flag")
        returned_evidence_status = self._abi_finite_variant(
            state_fields.get("evidence_status"),
            abi,
            "Status",
            context="bundle precondition evidence status",
        )
        returned_evidence_ready = self._boolean(
            state_fields.get("evidence_ready"), context="bundle precondition evidence ready flag"
        )
        expected_ready = result_status == "PASS" and result_reason == "Ready"
        if (
            not valid
            or state_status != result_status
            or state_reason != result_reason
            or ready != expected_ready
            or returned_evidence_status != evidence_status
            or returned_evidence_ready != evidence_ready
        ):
            raise ForgeError(
                "NATIVE_BUNDLE_UNKNOWN",
                "language-owned bundle precondition projection is inconsistent",
            )
        result = NativeBundlePreconditionProjection(
            ready=ready,
            status=result_status,
            reason=result_reason,
            evidence_status=returned_evidence_status,
            evidence_ready=returned_evidence_ready,
            valid=valid,
        )
        self._native_caches["bundle"].put(cache_key, result)
        return result
