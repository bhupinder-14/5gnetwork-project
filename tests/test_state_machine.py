from datetime import datetime, timedelta, timezone
from src.controller.types import PlaybookResult, QoEResult
from src.controller.state_machine import ClosedLoopStateMachine, GuardrailConfig


def _t(sec: float) -> datetime:
    return datetime(2026, 12, 25, 13, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=sec)


def test_soak_then_verified_recovery_and_cooldown_guardrail():
    sm = ClosedLoopStateMachine(GuardrailConfig(soak_seconds=4.0, cooldown_seconds=30.0, circuit_breaker_max_attempts=2, settle_seconds=0.0))
    exec_calls = []

    def exec_fn(pb, node):
        exec_calls.append((pb, node))
        return PlaybookResult(pb, True, "Switched to upf-2", {})

    def ok_verify(_):
        return QoEResult(0.0, 3.0, 95.0, "upf-2", True, "QoE verified healthy")

    # t=0: enters SOAK, does NOT execute playbook
    inc, act = sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(0), exec_fn, ok_verify, lambda *_: "", lambda: {})
    assert inc.state == "SOAK" and act is None and len(exec_calls) == 0

    # t=5: soak elapsed -> executes playbook & verifies -> RECOVERED
    inc, act = sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(5), exec_fn, ok_verify, lambda *_: "", lambda: {})
    assert inc.state == "RECOVERED"
    assert act is not None and act.status == "VERIFIED"
    assert len(exec_calls) == 1

    # Simulate alert clearing and re-appearing inside cooldown window (t=15 < 35)
    sm.clear_resolved_keys(set())
    sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(15), exec_fn, ok_verify, lambda *_: "", lambda: {})
    inc, act = sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(20), exec_fn, ok_verify, lambda *_: "", lambda: {})
    assert act is not None and act.status == "BLOCKED_COOLDOWN"
    assert len(exec_calls) == 1  # No flapping!


def test_failed_qoe_triggers_rollback_then_circuit_breaker_escalation():
    sm = ClosedLoopStateMachine(GuardrailConfig(soak_seconds=2.0, cooldown_seconds=10.0, circuit_breaker_max_attempts=2, settle_seconds=0.0))
    rollbacks = []

    def exec_fn(pb, node):
        return PlaybookResult(pb, True, "Attempted failover", {"previous_dnn": "internet"})

    def bad_verify(_):
        return QoEResult(100.0, 999.0, 0.0, "upf-2", False, "loss=100.0% > 5.0%")

    def rb_fn(pb, node, ctx):
        rollbacks.append((pb, node, ctx))
        return "Rolled back"

    # Attempt 1: t=0 soak, t=3 fails QoE -> ROLLED_BACK
    sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(0), exec_fn, bad_verify, rb_fn, lambda: {})
    inc, act = sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(3), exec_fn, bad_verify, rb_fn, lambda: {})
    assert inc.state == "ROLLED_BACK"
    assert act is not None and act.status == "ROLLED_BACK"
    assert len(rollbacks) == 1

    # Attempt 2 after cooldown (t=15): fails again -> hits max_attempts=2 -> ESCALATED & CIRCUIT_OPEN
    inc, act = sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(15), exec_fn, bad_verify, rb_fn, lambda: {})
    assert inc.state == "ESCALATED"
    assert len(rollbacks) == 2
    assert sm.is_circuit_open("upf-1:UPF_CRASH", _t(20)) is True

    # New incident on same key while circuit open -> blocked with CIRCUIT_OPEN
    sm.active.pop("upf-1:UPF_CRASH", None)
    sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(30), exec_fn, bad_verify, rb_fn, lambda: {})
    inc, act = sm.step("upf-1:UPF_CRASH", "upf-1", "UPF_CRASH", "upf_failover", _t(33), exec_fn, bad_verify, rb_fn, lambda: {})
    assert inc.state == "ESCALATED"
    assert act is not None and act.status == "CIRCUIT_OPEN"
