from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from src.controller.types import PlaybookResult, QoEResult


@dataclass
class GuardrailConfig:
    soak_seconds: float = 4.0
    cooldown_seconds: float = 35.0
    circuit_breaker_max_attempts: int = 2
    circuit_breaker_window_seconds: float = 300.0
    settle_seconds: float = 4.0


@dataclass
class TrackedIncident:
    cluster_key: str
    root_cause_node: str
    fault_class: str
    state: str = "SUSPECT"
    first_seen_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_seen_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    recovered_at: datetime | None = None
    attempts: int = 0
    db_incident_id: int | None = None


@dataclass
class ActionRecord:
    cluster_key: str
    playbook_name: str
    attempt_num: int
    status: str  # VERIFIED | ROLLED_BACK | BLOCKED_COOLDOWN | CIRCUIT_OPEN
    pre_qoe: dict
    post_qoe: dict
    duration_seconds: float
    details: str


class ClosedLoopStateMachine:
    """
    Pure, unit-testable incident lifecycle & safety guardrail state machine:
    HEALTHY -> SUSPECT -> SOAK -> DIAGNOSED -> REMEDIATING -> VERIFYING -> RECOVERED
    (or ROLLED_BACK -> retry up to max_attempts -> ESCALATED / CIRCUIT_OPEN)
    """

    def __init__(self, config: GuardrailConfig | None = None) -> None:
        self.cfg = config or GuardrailConfig()
        self.active: dict[str, TrackedIncident] = {}
        self.cooldown_until: dict[str, datetime] = {}
        self.attempt_history: dict[str, deque[datetime]] = {}
        self.circuit_open_keys: set[str] = set()

    def reset_guardrails(self) -> None:
        self.active.clear()
        self.cooldown_until.clear()
        self.attempt_history.clear()
        self.circuit_open_keys.clear()

    def _prune_attempts(self, key: str, now: datetime) -> deque[datetime]:
        hist = self.attempt_history.setdefault(key, deque())
        cutoff = now - timedelta(seconds=self.cfg.circuit_breaker_window_seconds)
        while hist and hist[0] < cutoff:
            hist.popleft()
        return hist

    def is_circuit_open(self, key: str, now: datetime) -> bool:
        hist = self._prune_attempts(key, now)
        if len(hist) >= self.cfg.circuit_breaker_max_attempts:
            self.circuit_open_keys.add(key)
            return True
        self.circuit_open_keys.discard(key)
        return False

    def in_cooldown(self, key: str, now: datetime) -> bool:
        until = self.cooldown_until.get(key)
        return until is not None and now < until

    def clear_resolved_keys(self, current_keys: set[str]) -> None:
        for k in list(self.active.keys()):
            if k not in current_keys and self.active[k].state in {"SUSPECT", "SOAK", "RECOVERED"}:
                del self.active[k]

    def step(
        self,
        cluster_key: str,
        node: str,
        fault_class: str,
        playbook_name: str | None,
        now: datetime,
        execute_fn: Callable[[str, str], PlaybookResult],
        verify_fn: Callable[[str | None], QoEResult],
        rollback_fn: Callable[[str, str, dict], str],
        pre_qoe_fn: Callable[[], dict],
        sleep_fn: Callable[[float], None] | None = None,
        detect_only: bool = False,
    ) -> tuple[TrackedIncident, ActionRecord | None]:
        inc = self.active.get(cluster_key)
        if inc is None:
            inc = TrackedIncident(
                cluster_key=cluster_key,
                root_cause_node=node,
                fault_class=fault_class,
                state="SUSPECT",
                first_seen_at=now,
                last_seen_at=now,
            )
            self.active[cluster_key] = inc
        else:
            inc.last_seen_at = now

        # Already terminal (escalated or recovered while alerts clear)
        if inc.state in {"ESCALATED", "RECOVERED"}:
            return inc, None

        # 1. Soak / dampening window before acting
        elapsed_soak = (now - inc.first_seen_at).total_seconds()
        if elapsed_soak < self.cfg.soak_seconds:
            inc.state = "SOAK"
            return inc, None

        inc.state = "DIAGNOSED"
        if detect_only or not playbook_name:
            return inc, None

        # 2. Circuit breaker check
        if self.is_circuit_open(cluster_key, now):
            inc.state = "ESCALATED"
            return inc, ActionRecord(
                cluster_key=cluster_key,
                playbook_name=playbook_name,
                attempt_num=len(self.attempt_history.get(cluster_key, [])),
                status="CIRCUIT_OPEN",
                pre_qoe={},
                post_qoe={},
                duration_seconds=0.0,
                details=f"Circuit breaker OPEN after {self.cfg.circuit_breaker_max_attempts} attempts in {int(self.cfg.circuit_breaker_window_seconds)}s; escalated to human NOC.",
            )

        # 3. Cooldown timer check
        if self.in_cooldown(cluster_key, now):
            rem = round((self.cooldown_until[cluster_key] - now).total_seconds(), 1)
            return inc, ActionRecord(
                cluster_key=cluster_key,
                playbook_name=playbook_name,
                attempt_num=inc.attempts,
                status="BLOCKED_COOLDOWN",
                pre_qoe={},
                post_qoe={},
                duration_seconds=0.0,
                details=f"Blocked by cooldown guardrail ({rem}s remaining).",
            )

        # 4. Execute allowlisted remediation playbook
        t_start = now
        inc.state = "REMEDIATING"
        hist = self._prune_attempts(cluster_key, now)
        hist.append(now)
        inc.attempts = len(hist)
        pre_qoe = pre_qoe_fn()

        pb_res = execute_fn(playbook_name, node)

        # 5. Post-action settle + live ping/iperf3 QoE verification
        inc.state = "VERIFYING"
        if sleep_fn and self.cfg.settle_seconds > 0:
            sleep_fn(self.cfg.settle_seconds)

        check_nf = node if fault_class == "NF_STALL" else None
        post_qoe_res = verify_fn(check_nf)
        post_qoe = post_qoe_res.to_dict()
        duration_s = round(max(0.0, (datetime.now(timezone.utc) - t_start).total_seconds()), 2)

        if pb_res.success and post_qoe_res.passed:
            inc.state = "RECOVERED"
            inc.recovered_at = datetime.now(timezone.utc)
            self.cooldown_until[cluster_key] = now + timedelta(seconds=self.cfg.cooldown_seconds)
            return inc, ActionRecord(
                cluster_key=cluster_key,
                playbook_name=playbook_name,
                attempt_num=inc.attempts,
                status="VERIFIED",
                pre_qoe=pre_qoe,
                post_qoe=post_qoe,
                duration_seconds=duration_s,
                details=f"{pb_res.details} | Verify: {post_qoe_res.reason}",
            )

        # 6. Verification failed -> automatic rollback + check circuit breaker escalation
        rb_msg = rollback_fn(playbook_name, node, pb_res.rollback_context)
        self.cooldown_until[cluster_key] = now + timedelta(seconds=self.cfg.cooldown_seconds)
        if len(hist) >= self.cfg.circuit_breaker_max_attempts:
            self.circuit_open_keys.add(cluster_key)
            inc.state = "ESCALATED"
        else:
            inc.state = "ROLLED_BACK"

        return inc, ActionRecord(
            cluster_key=cluster_key,
            playbook_name=playbook_name,
            attempt_num=inc.attempts,
            status="ROLLED_BACK",
            pre_qoe=pre_qoe,
            post_qoe=post_qoe,
            duration_seconds=duration_s,
            details=f"{pb_res.details} | Verify FAILED: {post_qoe_res.reason} | {rb_msg}",
        )
