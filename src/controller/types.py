from dataclasses import asdict, dataclass


@dataclass
class QoEResult:
    loss_pct: float
    rtt_ms: float
    throughput_mbps: float
    active_upf: str
    passed: bool
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class PlaybookResult:
    playbook_name: str
    success: bool
    details: str
    rollback_context: dict
