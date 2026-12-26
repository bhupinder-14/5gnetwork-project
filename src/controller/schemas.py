from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field


class FaultInjectRequest(BaseModel):
    fault_type: Literal["LINK_IMPAIRMENT", "UPF_CRASH", "NF_STALL"]
    target: str
    params: dict[str, Any] = Field(default_factory=dict)
    run_id: str | None = None


class ControllerModeRequest(BaseModel):
    mode: Literal["active", "detect_only", "static_baseline", "static_detect_only", "uncorrelated_restart"]
    run_id: str | None = None


class ResetRequest(BaseModel):
    restore_primary_upf: bool = True
    clear_guardrails: bool = True


class IncidentSummary(BaseModel):
    id: int
    cluster_key: str
    root_cause_node: str
    suspected_fault_class: str
    confidence_score: float
    raw_alert_count: int
    suppressed_count: int
    state: str
    causal_chain_text: str
    detected_at: datetime
    recovered_at: datetime | None
    mttr_seconds: float | None
