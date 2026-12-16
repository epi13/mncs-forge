from __future__ import annotations

import json
import socket
import sys
import threading
import time
from collections import Counter, OrderedDict
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

from conftest import with_native_latency_allowance

from mncs_forge.adapters import LocalProcessRunner
from mncs_forge.continuous import (
    ContinuousSupervisor,
    LanguageServiceSocket,
    _ContinuousEventIngress,
)
from mncs_forge.engine import Forge
from mncs_forge.execution_observations import ExecutionObservationBuilder
from mncs_forge.mncs_native import NativeForgeAdapter
from mncs_forge.ports import ExecutionResult
from mncs_forge.record_store import LocalRecordStore


def _supervisor() -> ContinuousSupervisor:
    supervisor = object.__new__(ContinuousSupervisor)
    supervisor._resource_semantics = NativeForgeAdapter(Path(__file__).parents[1])
    supervisor._active_job_lock = threading.Lock()
    supervisor.pending = OrderedDict()
    supervisor.pending_overflow_count = 0
    supervisor.pending_overflow_identity = None
    supervisor.cancelled_jobs = 0
    return supervisor


def _event() -> dict[str, object]:
    return {
        "current_generation": 7,
        "current": {"uri": "file:///workspace/src/main.mncs", "identity": "mncs:source:7"},
        "semantic_subjects": [{"identity": "mncs:fn:main", "change": "changed"}],
        "diagnostics": {"added": ["E-MODULE-OLD"], "resolved": []},
        "obligations": {"added": [], "resolved": [], "status_changed": []},
        "impact_complete": True,
        "impact": {
            "complete": True,
            "change_kinds": ["public_contract"],
            "guarantee_domains": ["compatibility"],
            "risk_flags": ["effect_semantics"],
            "nodes": [{"kind": "function"}],
        },
    }


def test_trigger_matching_is_explicit_and_compact() -> None:
    supervisor = _supervisor()
    event = _event()
    assert supervisor._matches(
        {
            "id": "contract-security",
            "action": "security_micro_verifier",
            "maximum_cost": "low",
            "event_kinds": ["public_contract_changed"],
            "change_kinds": ["public_contract"],
            "guarantee_domains": ["compatibility"],
            "subject_kinds": ["function"],
            "diagnostics": ["E-MODULE-*"],
            "risk_flags": ["effect_semantics"],
            "security": True,
        },
        event,
    )
    assert not supervisor._matches(
        {
            "id": "unrelated",
            "action": "micro_verifier",
            "maximum_cost": "low",
            "event_kinds": ["obligation_changed"],
        },
        event,
    )


def test_event_kinds_preserve_security_and_attention_classifications() -> None:
    supervisor = _supervisor()
    kinds = {
        "source_changed",
        "diagnostic_added",
        "semantic_subject_changed",
        "security_boundary_changed",
        "public_contract_changed",
    }
    for kind in kinds:
        assert supervisor._matches(
            {
                "id": "classification",
                "action": "micro_verifier",
                "maximum_cost": "low",
                "event_kinds": [kind],
            },
            _event(),
        )


def test_trigger_can_bind_contract_and_obligation_identities() -> None:
    supervisor = _supervisor()
    event = _event()
    event["obligations"] = {
        "added": ["mncs:obligation:authority-boundary"],
        "resolved": [],
        "status_changed": [],
    }
    event["impact"]["nodes"] = [
        {"kind": "contract", "identity": "mncs:contract:public-api"},
        {"kind": "function", "identity": "mncs:fn:main"},
    ]
    assert supervisor._matches(
        {
            "id": "declared-boundary",
            "action": "security_micro_verifier",
            "maximum_cost": "low",
            "contract_identities": ["mncs:contract:public-*"],
            "obligation_identities": ["mncs:obligation:authority-*"],
        },
        event,
    )
    assert not supervisor._matches(
        {
            "id": "other-boundary",
            "action": "security_micro_verifier",
            "maximum_cost": "low",
            "obligation_identities": ["mncs:obligation:unrelated"],
        },
        event,
    )


def test_debounce_policy_is_bounded_and_trigger_declared() -> None:
    supervisor = _supervisor()
    supervisor.settings = {
        "debounce_ms": 120,
        "triggers": [{"id": "burst", "debounce_ms": 9000}],
    }
    assert supervisor._debounce_ms() == 5000


def test_cursor_reset_does_not_acknowledge_provider_high_water() -> None:
    supervisor = _supervisor()
    supervisor.settings = {"enabled": True, "poll_max_events": 8}
    supervisor.config = SimpleNamespace(continuous_settings={})
    supervisor.stream_identity = "stream-acknowledged"
    supervisor.current_cursor = 2
    supervisor.current_generation = 4
    supervisor.attention = []
    supervisor.status_counts = Counter()
    supervisor.read_status = lambda: {
        "event_stream_identity": "stream-acknowledged",
        "event_cursor": 2,
    }
    supervisor._restore_pending = lambda _prior: None
    written: list[dict[str, object]] = []
    supervisor.status = lambda: {
        "event_stream_identity": supervisor.stream_identity,
        "event_cursor": supervisor.current_cursor,
    }
    supervisor._write_status = lambda value: written.append(dict(value))

    class ResetClient:
        def request(self, method: str, params: dict[str, object] | None = None) -> object:
            if method == "workspace_status":
                return {"stream_identity": "stream-restarted", "generation": 11}
            if method == "poll_events":
                return {
                    "stream_identity": "stream-restarted",
                    "after_cursor": 2,
                    "oldest_cursor": 5,
                    "current_cursor": 9,
                    "reset_required": True,
                    "events": [],
                    "limitations": ["requested cursor belongs to a different stream"],
                }
            return {}

    supervisor._socket = lambda: ResetClient()

    result = supervisor.run(once=True)

    assert result["transport"] == "UNKNOWN"
    assert result["cursor_recovery"]["status"] == "required"
    assert result["cursor_recovery"]["observed_stream_identity"] == "stream-restarted"
    assert result["event_cursor"] == 2
    assert result["event_stream_identity"] == "stream-acknowledged"
    assert written[-1]["event_cursor"] == 2
    assert written[-1]["event_stream_identity"] == "stream-acknowledged"
    assert supervisor.status_counts["UNKNOWN"] == 1


def test_zero_cursor_new_epoch_adopts_only_a_complete_replay() -> None:
    supervisor = _supervisor()
    supervisor.stream_identity = "stream-before-restart"
    events = [
        {"stream_identity": "stream-after-restart", "cursor": cursor} for cursor in range(1, 4)
    ]

    class ReplayClient:
        def __init__(self, *, oldest_cursor: int = 1) -> None:
            self.oldest_cursor = oldest_cursor

        def request(self, method: str, params: dict[str, object] | None = None) -> object:
            assert method == "poll_events"
            assert params == {
                "after_cursor": 0,
                "max_events": 8,
                "stream_identity": "stream-after-restart",
            }
            return {
                "stream_identity": "stream-after-restart",
                "after_cursor": 0,
                "oldest_cursor": self.oldest_cursor,
                "current_cursor": 3,
                "reset_required": False,
                "events": events if self.oldest_cursor == 1 else events[1:],
            }

    reset = {
        "stream_identity": "stream-after-restart",
        "oldest_cursor": 1,
        "current_cursor": 3,
        "reset_required": True,
    }
    replay = supervisor._replay_new_epoch_from_zero(
        ReplayClient(), reset, durable_cursor=0, after_cursor=0, max_events=8
    )
    assert replay is not None
    assert [event["cursor"] for event in replay["events"]] == [1, 2, 3]
    assert supervisor.stream_identity == "stream-after-restart"

    supervisor.stream_identity = "stream-before-restart"
    expired = supervisor._replay_new_epoch_from_zero(
        ReplayClient(oldest_cursor=2), reset, durable_cursor=0, after_cursor=0, max_events=8
    )
    assert expired is None
    assert supervisor.stream_identity == "stream-before-restart"


def test_failed_event_owner_retries_before_cursor_acknowledgement() -> None:
    supervisor = _supervisor()
    supervisor.settings = {"enabled": True, "poll_max_events": 8}
    supervisor.config = SimpleNamespace(continuous_settings={})
    supervisor.stream_identity = "stream-test"
    supervisor.current_cursor = 0
    supervisor.current_generation = 0
    supervisor.attention = []
    supervisor.status_counts = Counter()
    supervisor._restore_pending = lambda _prior: None
    supervisor._debounce_ms = lambda: 0
    calls: list[int] = []
    ack = [False]
    supervisor._process_event = lambda _client, event: (
        calls.append(int(event["cursor"]))
        or {
            "status": "PASS" if ack[0] else "UNKNOWN",
            "acknowledged": ack[0],
            "cursor": event["cursor"],
        }
    )
    durable: dict[str, object] = {
        "event_stream_identity": "stream-test",
        "event_cursor": 0,
    }
    supervisor.read_status = lambda: dict(durable)
    supervisor.status = lambda: {
        "event_stream_identity": supervisor.stream_identity,
        "event_cursor": supervisor.current_cursor,
    }
    supervisor._write_status = lambda value: durable.update(value)
    event = {**_event(), "stream_identity": "stream-test", "cursor": 1}

    class EventClient:
        def request(self, method: str, params: dict[str, object] | None = None) -> object:
            if method == "workspace_status":
                return {"stream_identity": "stream-test", "generation": 7}
            if method == "poll_events":
                after_cursor = int((params or {}).get("after_cursor", 0))
                return {
                    "stream_identity": "stream-test",
                    "after_cursor": after_cursor,
                    "oldest_cursor": 1,
                    "current_cursor": 1,
                    "reset_required": False,
                    "events": [event] if after_cursor == 0 else [],
                }
            return {}

    supervisor._socket = lambda: EventClient()

    failed = supervisor.run(once=True)
    assert failed["cursor_recovery"]["status"] == "owner_retry_required"
    assert failed["event_cursor"] == 0
    assert durable["event_cursor"] == 0

    retried = supervisor.run(once=True)
    assert retried["event_cursor"] == 0
    assert durable["event_cursor"] == 0
    assert calls == [1, 1]

    ack[0] = True
    succeeded = supervisor.run(once=True)
    assert succeeded["event_cursor"] == 1
    assert durable["event_cursor"] == 1
    assert calls == [1, 1, 1]


def test_escalation_policy_controls_attention_without_changing_verdict() -> None:
    supervisor = _supervisor()
    event = _event()
    supervisor.attention = []
    supervisor._escalate(event, {"escalation": "silent"}, "hidden", status="FAIL")
    assert supervisor.attention == []
    supervisor._escalate(event, {"escalation": "unknown"}, "fail-hidden", status="FAIL")
    assert supervisor.attention == []
    supervisor._escalate(event, {"escalation": "unknown"}, "unknown-visible")
    assert len(supervisor.attention) == 1


def test_unknown_action_keeps_reconciled_event_unknown() -> None:
    supervisor = _supervisor()
    supervisor.settings = {
        "triggers": [
            {
                "id": "reconcile",
                "action": "verification_plan",
                "maximum_cost": "low",
                "event_kinds": ["workspace_reconciled"],
            }
        ]
    }
    supervisor.current_generation = 0
    supervisor.current_source_identity = None
    supervisor.current_cursor = 0
    supervisor.stale_jobs = 0
    supervisor.repairs = []
    supervisor.attention = []
    supervisor.statuses = []
    supervisor.selected_test_ids = []
    supervisor.active_tier = "edit-time"
    supervisor._selected_verification = lambda _client, _event, _trigger: {
        "status": "UNKNOWN",
        "reason": "incomplete compiler impact",
    }
    event = {**_event(), "reconciled": True, "impact_complete": False, "impact": None}
    result = supervisor._process_event(
        SimpleNamespace(request=lambda *_args: {"generation": 7}), event
    )
    assert result["status"] == "UNKNOWN"


class _GenerationStatusServer:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.generation = 7
        self.cursor = 7
        self.published_monotonic: float | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.bind(str(path))
        self._socket.listen(4)
        self._socket.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _address = self._socket.accept()
            except TimeoutError:
                continue
            with client:
                while b"\n" not in (data := client.recv(4096)):
                    if not data:
                        break
                try:
                    request = json.loads(data.splitlines()[0])
                    with self._lock:
                        generation = self.generation
                        cursor = self.cursor
                    params = request.get("params", {})
                    after_cursor = int(params.get("after_cursor", 0))
                    event = {
                        **_event(),
                        "cursor": cursor,
                        "current_generation": generation,
                        "current": {
                            "uri": "file:///workspace/src/main.mncs",
                            "identity": f"mncs:source:{generation}",
                        },
                    }
                    result = {
                        "events": [event] if generation > after_cursor else [],
                        "stream_identity": "stream-test",
                        "reset_required": False,
                        "current_cursor": cursor,
                    }
                    client.sendall(
                        (
                            json.dumps({"id": request.get("id"), "ok": True, "result": result})
                            + "\n"
                        ).encode()
                    )
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    return

    def publish(self, generation: int) -> None:
        with self._lock:
            self.generation = generation
            self.cursor = generation
            self.published_monotonic = time.monotonic()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=0.5)
        with suppress(OSError):
            self._socket.close()
        self.path.unlink(missing_ok=True)


def _linux_process_state(pid: int) -> str | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except OSError:
        return None
    return stat[stat.rfind(")") + 2 : stat.rfind(")") + 3]


def test_resource_pressure_defers_next_micro_obligation_natively() -> None:
    supervisor = _supervisor()
    supervisor.current_generation = 7
    supervisor.deferred_jobs = 0
    supervisor.stale_jobs = 0
    event = _event()
    trigger = {"id": "bounded-queue"}
    first = supervisor._native_resource_transition(
        event=event,
        candidate="candidate:test",
        verifier_id="verifier:first",
        outcome="ResourcePressure",
        evidence_status="Unknown",
        has_outcome=True,
        queue_remaining=1,
        resource_outcome_observed=True,
    )
    assert first.disposition == "RemainPendingAndDeferRemaining"
    assert first.retain_current_pending is True
    assert first.defer_remaining is True
    supervisor._remember_micro_pending(
        event,
        trigger,
        "candidate:test",
        "verifier:first",
        "native resource pressure",
        {"status": "UNKNOWN", "resource_evidence": {"resource_outcome": "ResourcePressure"}},
    )
    supervisor.deferred_jobs += 1
    unresolved = supervisor._defer_micro_verifiers(
        event,
        trigger,
        "candidate:test",
        ["verifier:second"],
        "per-event queue capacity",
    )

    assert unresolved == 1
    assert len(supervisor.pending) == 2
    assert supervisor.deferred_jobs == 2
    decision = supervisor._resource_semantics.verification_status_decide(
        ["UNKNOWN"], verification_required=True, unresolved_count=unresolved
    )
    assert decision.status == "UNKNOWN"
    assert decision.escalation_required is True


def test_superseding_generation_cancels_generic_process_tree(tmp_path: Path) -> None:
    supervisor = _supervisor()
    supervisor.current_generation = 7
    supervisor.settings = {"candidate_identity": "candidate:test"}
    supervisor.config = SimpleNamespace(state_dir=None)
    supervisor._native_resource_transition(
        event=_event(),
        candidate="candidate:test",
        verifier_id="warm-session",
        outcome="Unknown",
        evidence_status="NotRun",
        has_outcome=False,
        queue_remaining=0,
    )
    server = _GenerationStatusServer(tmp_path / "generation.sock")
    pid_path = tmp_path / "tree-pids"
    work = _event()
    trigger = {"id": "cancel-on-edit", "verifier_ids": ["verifier:test"]}
    program = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_path)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
        "time.sleep(30)\n"
    )
    native = supervisor._resource_semantics
    runner = LocalProcessRunner(process_capability=native)
    supervisor.forge = SimpleNamespace(_executor=runner)
    supervisor.config = SimpleNamespace(state_dir=None)
    supervisor.current_generation = 7
    supervisor.current_cursor = 7
    supervisor.stream_identity = "stream-test"
    supervisor.settings = {"candidate_identity": "candidate:test"}
    execution: dict[str, object] = {}
    ingress = _ContinuousEventIngress(
        supervisor,
        LanguageServiceSocket(server.path, timeout=0.5),
        after_cursor=7,
        max_events=16,
        poll_interval=0.01,
    )

    def publish_after_launch() -> None:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not pid_path.is_file():
            time.sleep(0.005)
        if pid_path.is_file():
            server.publish(8)

    published = threading.Thread(target=publish_after_launch, daemon=True)
    try:
        ingress.start()
        with supervisor._job_scope(
            work,
            trigger,
            "micro_verifier",
            client=LanguageServiceSocket(server.path, timeout=0.5),
        ):
            published.start()
            execution["session"] = runner.run(
                [sys.executable, "-c", program],
                cwd=tmp_path,
                timeout=20,
                output_cap=1024,
                environment={},  # Both Python executables are explicitly addressed.
            )
    finally:
        ingress.stop()
        published.join(timeout=90)
        server.close()

    session = execution["session"]
    assert session.error_code == "EXECUTION_CANCELLED", session.error_message
    assert session.result is None
    process_facts = session.observation.resource_observations
    assert process_facts["process_status"] == "Cancelled"
    assert process_facts["cancellation_requested"] is True
    assert process_facts["cancellation_complete"] is True
    assert process_facts["tree_empty"] is True
    assert process_facts["launcher_reaped"] is True
    assert process_facts["cleanup_complete"] is True
    cancellation = supervisor.last_cancellation
    assert cancellation["cancellation_generation"] == 8
    assert cancellation["cancellation_event_to_decision_seconds"] < 0.5
    assert cancellation["cancellation_request_to_reaped_seconds"] < 1.5
    assert cancellation["cancellation_request_to_tree_empty_observed_seconds"] < 1.5
    assert cancellation["cancellation_request_to_launcher_reaped_observed_seconds"] < 1.5
    assert cancellation["cancellation_request_to_cleanup_complete_observed_seconds"] < 1.5
    assert server.published_monotonic is not None
    dispatch_latency: list[float] = []
    assert supervisor.current_generation == 8
    next_generation_event = ingress.events.get_nowait()
    assert next_generation_event["current_generation"] == 8
    pids = [int(value) for value in pid_path.read_text(encoding="ascii").split()]
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        states = [_linux_process_state(pid) for pid in pids]
        if all(state in {None, "Z"} for state in states):
            break
        time.sleep(0.01)
    assert all(state in {None, "Z"} for state in states)

    transition = supervisor._native_resource_transition(
        event=work,
        candidate="candidate:test",
        verifier_id="verifier:test",
        outcome="Cancelled",
        evidence_status="Unknown",
        has_outcome=True,
        queue_remaining=0,
        work_generation=7,
        current_generation=8,
    )
    assert transition.disposition == "DiscardStale"
    assert transition.evidence_status == "Unknown"

    verifier_dispatches: list[dict[str, object]] = []

    def dispatch_next_generation(
        verifier_id: str,
        *,
        candidate_identity: str | None = None,
        changed_paths: list[str] | None = None,
        **_kwargs: object,
    ) -> dict[str, object]:
        assert server.published_monotonic is not None
        dispatch_latency.append(time.monotonic() - server.published_monotonic)
        verifier_dispatches.append(
            {
                "verifier_id": verifier_id,
                "candidate_identity": candidate_identity,
                "changed_paths": changed_paths,
            }
        )
        return {"status": "PASS", "dependency_envelope": {"complete": True}}

    supervisor.settings = {
        "candidate_identity": "candidate:test",
        "triggers": [
            {
                "id": "resume-generation-8",
                "action": "micro_verifier",
                "maximum_cost": "low",
                "event_kinds": ["source_changed"],
                "verifier_ids": ["verifier:test"],
            }
        ],
    }
    supervisor.current_source_identity = None
    supervisor.current_cursor = 0
    supervisor.config = SimpleNamespace(
        state_dir=None,
        root=Path("/"),
        verifiers={"verifier:test": SimpleNamespace(cost="low")},
    )
    supervisor.recomputed_evidence = 0
    supervisor.reused_evidence = 0
    supervisor.deferred_jobs = 0
    supervisor.forge = SimpleNamespace(
        _executor=runner,
        verifier_run=dispatch_next_generation,
    )
    supervisor._reusable_result = lambda *_args: None
    next_generation = supervisor._process_event(
        SimpleNamespace(request=lambda *_args: {"generation": 8}),
        next_generation_event,
    )
    assert next_generation["status"] == "PASS"
    assert len(verifier_dispatches) == 1
    assert verifier_dispatches[0]["verifier_id"] == "verifier:test"
    assert dispatch_latency[0] < 1.5
    latency_ms = {
        "event-to-native-decision": cancellation["cancellation_event_to_decision_seconds"] * 1000,
        "decision-to-cancel-request": cancellation["cancellation_decision_to_request_seconds"]
        * 1000,
        "request-to-tree-empty-observed": cancellation[
            "cancellation_request_to_tree_empty_observed_seconds"
        ]
        * 1000,
        "request-to-launcher-reaped-observed": cancellation[
            "cancellation_request_to_launcher_reaped_observed_seconds"
        ]
        * 1000,
        "request-to-cleanup-complete": cancellation[
            "cancellation_request_to_cleanup_complete_observed_seconds"
        ]
        * 1000,
        "generation-8-arrival-to-verifier-dispatch": dispatch_latency[0] * 1000,
    }
    print(
        "supersession latency (ms): "
        + ", ".join(f"{name}={value:.3f}" for name, value in latency_ms.items())
    )


def test_reconciled_security_trigger_runs_bounded_verifier_and_reuses_evidence(
    config, project
) -> None:
    configured = with_native_latency_allowance(
        replace(
            config,
            raw={
                **config.raw,
                "native": {"mode": "off"},
                "continuous": {
                    "enabled": True,
                    "triggers": [
                        {
                            "id": "offline-security",
                            "action": "security_micro_verifier",
                            "maximum_cost": "low",
                            "security": True,
                            "event_kinds": ["security_boundary_changed"],
                            "verifier_ids": ["verify-security-pass"],
                            "complete_dependency_envelope": True,
                        }
                    ],
                },
            },
        )
    )

    # The coordinator's trigger/evidence behavior is exercised with a fixture
    # Runner. Resource-envelope enforcement has separate fake-cgroup tests, so
    # this test never starts a host systemd scope.
    class FixtureRunner(LocalProcessRunner):
        def run(
            self,
            command,
            *,
            cwd,
            timeout,
            output_cap,
            stderr_cap=None,
            environment,
            stdin=b"",
        ):
            request = json.loads(stdin)
            response = {
                "protocol_version": "0.1",
                "type": "analysis_response",
                "request_id": request["request_id"],
                "provider": {
                    "id": "fake-security_pass",
                    "name": "fake-security_pass",
                    "version": "1",
                    "identity": "fake-security_pass",
                },
                "status": "PASS",
                "summary": "bounded fake security verifier",
                "witnesses": [],
                "limitations": [],
                "extensions": {
                    "mncs_forge": {
                        "assumptions": [],
                        "dependency_envelope": {
                            "paths": ["reference/reference.py"],
                            "identities": {},
                            "complete": True,
                        },
                    }
                },
            }
            stdout = json.dumps(response, sort_keys=True, separators=(",", ":")).encode()
            result = ExecutionResult(
                argv=list(command),
                returncode=0,
                stdout=stdout,
                stderr=b"",
                duration_seconds=0.001,
            )
            builder = ExecutionObservationBuilder(
                argv=list(command),
                cwd=cwd,
                timeout=timeout,
                stdout_limit=output_cap,
                stderr_limit=stderr_cap or output_cap,
                environment=environment,
                stdin=stdin,
                capabilities=self.inspect_capabilities(),
                runner_identity=self.runner_identity,
                runner_version="1",
                executable_identity=None,
            )
            builder.process_started()
            builder.feed("stdout", stdout)
            builder.completed(result)
            return builder.session(result, None)

    forge = Forge(
        configured,
        record_store=LocalRecordStore(project / ".local-state"),
        runner=FixtureRunner(),  # type: ignore[arg-type]
    )
    forge.epoch_begin(generator_identity="generator-v1", evaluator_identity="evaluator-v1")
    candidate = forge.candidate_register(
        changed_files=["candidate/main.py"],
        hypothesis="bounded security trigger fixture",
        generator_identity="generator-v1",
        generator_config_identity="generator-config-v1",
    )
    supervisor = ContinuousSupervisor(forge)
    supervisor.settings["candidate_identity"] = str(candidate["candidate_id"])
    event = {
        "current_generation": 2,
        "cursor": 1,
        "reconciled": True,
        "current": {
            "uri": f"file://{project / 'candidate/main.py'}",
            "identity": "mncs:source:offline-edit",
        },
        "semantic_subjects": [],
        "diagnostics": {"added": [], "resolved": []},
        "obligations": {"added": [], "resolved": [], "status_changed": []},
        "impact_complete": False,
        "impact": {"change_kinds": [], "risk_flags": ["effect_semantics"], "nodes": []},
    }
    trigger = supervisor.settings["triggers"][0]
    assert supervisor._matches(trigger, event)  # type: ignore[arg-type]

    client = SimpleNamespace(request=lambda method, _params: {"generation": 2})
    cold = supervisor._process_event(client, event)
    warm = supervisor._process_event(client, {**event, "cursor": 2})
    assert cold["status"] == "PASS"
    assert cold["actions"][0]["result"]["results"][0]["reused"] is False  # type: ignore[index]
    assert warm["status"] == "PASS"
    assert warm["actions"][0]["result"]["results"][0]["reused"] is True  # type: ignore[index]
    assert supervisor.recomputed_evidence == 1
    assert supervisor.reused_evidence == 1

    unrelated = {
        **event,
        "cursor": 2,
        "current": {
            "uri": f"file://{project / 'contract/contract.md'}",
            "identity": "mncs:source:unrelated-edit",
        },
    }
    unrelated_result = supervisor._micro(unrelated, trigger)  # type: ignore[arg-type]
    assert unrelated_result["results"][0]["reused"] is True  # type: ignore[index]
    assert supervisor.reused_evidence == 2

    (project / "reference/reference.py").write_text("VALUE = 2\n", encoding="utf-8")
    dependency_change = {
        **event,
        "cursor": 3,
        "current": {
            "uri": f"file://{project / 'reference/reference.py'}",
            "identity": "mncs:source:dependency-edit",
        },
    }
    invalidated = supervisor._micro(dependency_change, trigger)  # type: ignore[arg-type]
    assert invalidated["results"][0]["reused"] is False  # type: ignore[index]
    assert supervisor.recomputed_evidence == 2


def test_ravel_plan_passes_existing_commons_family_overlay(tmp_path: Path) -> None:
    output_commands: list[list[str]] = []

    class DevelopmentService:
        @staticmethod
        def _validate_verification_plan(_plan: dict[str, object]) -> None:
            return None

    class Config:
        root = tmp_path
        continuous_settings: ClassVar[dict[str, object]] = {
            "library_paths": [],
            "cross_repository": True,
            "family_graph_file": "family/semantic-edges-v1.json",
            "commons_root": "../MNCS-Commons",
            "repository": "mncs-forge",
            "obligation_inventory": "family/obligations.json",
            "current_evidence": "family/evidence.json",
            "obligation_output": "family/verification-plan.json",
        }

        @staticmethod
        def public_commands() -> dict[str, list[str]]:
            return {"ravel_impact": ["ravel"], "mncs": ["mncs"]}

    supervisor = object.__new__(ContinuousSupervisor)
    supervisor.config = Config()
    supervisor.settings = Config.continuous_settings
    supervisor.forge = SimpleNamespace(
        _mncs_development_service=DevelopmentService(),
    )

    def run(command: list[str], *, cwd: Path, timeout: float) -> dict[str, object]:
        del cwd, timeout
        output_commands.append(command)
        output = Path(command[command.index("--output") + 1])
        output.write_text(json.dumps({"selection": {"selected_test_identities": []}}))
        return {"returncode": 0, "stderr": ""}

    supervisor._run_command = run  # type: ignore[method-assign]
    (tmp_path / "run").mkdir()
    plan = supervisor._ravel_plan(
        {
            "impact": {
                "roots": ["mncs:fn:producer"],
                "change_kinds": ["cross_repository_contract"],
            }
        },
        tmp_path / "producer.mncs",
        tmp_path / "run",
    )
    assert plan["selection"]["selected_test_identities"] == []  # type: ignore[index]
    command = output_commands[0]
    assert "--cross-repository" in command
    assert command[command.index("--family-graph") + 1].endswith("family/semantic-edges-v1.json")
    assert command[command.index("--commons-root") + 1].endswith("/MNCS-Commons")
    assert command[command.index("--repository") + 1] == "mncs-forge"
