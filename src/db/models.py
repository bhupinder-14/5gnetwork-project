from datetime import datetime, timezone
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class FaultInjection(Base):
    __tablename__ = "fault_injections"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), nullable=True, index=True)
    fault_type = Column(String(64), nullable=False, index=True)
    target_node = Column(String(64), nullable=False, index=True)
    params_json = Column(JSON, nullable=False, default=dict)
    started_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    ended_at = Column(DateTime(timezone=True), nullable=True)


class Incident(Base):
    __tablename__ = "incidents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), nullable=True, index=True)
    cluster_key = Column(String(128), nullable=False, index=True)
    root_cause_node = Column(String(64), nullable=False, index=True)
    suspected_fault_class = Column(String(64), nullable=False)
    confidence_score = Column(Float, nullable=False, default=0.0)
    top3_candidates_json = Column(JSON, nullable=False, default=list)
    causal_chain_text = Column(Text, nullable=False, default="")
    raw_alert_count = Column(Integer, nullable=False, default=0)
    suppressed_count = Column(Integer, nullable=False, default=0)
    state = Column(String(32), nullable=False, default="SUSPECT", index=True)
    detected_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    recovered_at = Column(DateTime(timezone=True), nullable=True)
    mttr_seconds = Column(Float, nullable=True)

    raw_alerts = relationship("RawAlert", back_populates="incident")
    remediation_actions = relationship("RemediationAction", back_populates="incident")


class RawAlert(Base):
    __tablename__ = "raw_alerts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    incident_id = Column(Integer, ForeignKey("incidents.id"), nullable=True, index=True)
    node = Column(String(64), nullable=False, index=True)
    metric_name = Column(String(128), nullable=False)
    polarity = Column(String(16), nullable=False)
    observed_value = Column(Float, nullable=False)
    z_score = Column(Float, nullable=False, default=0.0)
    detector_mode = Column(String(32), nullable=False, default="ewma")
    is_suppressed = Column(Boolean, nullable=False, default=False)
    fired_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    cleared_at = Column(DateTime(timezone=True), nullable=True)

    incident = relationship("Incident", back_populates="raw_alerts")


class RemediationAction(Base):
    __tablename__ = "remediation_actions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    incident_id = Column(Integer, ForeignKey("incidents.id"), nullable=False, index=True)
    playbook_name = Column(String(64), nullable=False)
    attempt_num = Column(Integer, nullable=False, default=1)
    pre_qoe_json = Column(JSON, nullable=False, default=dict)
    post_qoe_json = Column(JSON, nullable=False, default=dict)
    status = Column(String(32), nullable=False, index=True)
    executed_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    duration_seconds = Column(Float, nullable=True)
    details = Column(Text, nullable=False, default="")

    incident = relationship("Incident", back_populates="remediation_actions")


class BenchmarkRun(Base):
    __tablename__ = "benchmark_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    suite_name = Column(String(64), nullable=False, index=True)
    mode = Column(String(32), nullable=False, index=True)
    scenario_id = Column(String(64), nullable=False)
    mttd_s = Column(Float, nullable=True)
    mttr_s = Column(Float, nullable=True)
    raw_alerts = Column(Integer, nullable=False, default=0)
    incidents_created = Column(Integer, nullable=False, default=0)
    compression_ratio = Column(Float, nullable=False, default=1.0)
    top1_hit = Column(Boolean, nullable=False, default=False)
    top3_hit = Column(Boolean, nullable=False, default=False)
    false_remediations = Column(Integer, nullable=False, default=0)
    flaps = Column(Integer, nullable=False, default=0)
    packet_loss_pct = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
