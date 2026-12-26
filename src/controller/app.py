import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Gauge, generate_latest
from sqlalchemy import desc, text

from src.controller.playbooks import PlaybookExecutor
from src.controller.qoe_verify import QoEVerifier
from src.controller.schemas import ControllerModeRequest, FaultInjectRequest, ResetRequest
from src.controller.state_machine import ClosedLoopStateMachine, GuardrailConfig
from src.db.models import BenchmarkRun, Incident, RawAlert, RemediationAction
from src.db.session import engine, get_session, init_db
from src.detector.ewma import EWMADetector
from src.detector.static_baseline import StaticThresholdDetector
from src.injector.faults import FaultInjector
from src.rca.correlator import RCACorrelator
from src.rca.metrics_client import fetch_exporter_snapshot
from src.rca.topology import build_5g_topology, serialize_topology

logging.basicConfig(level=logging.INFO, format="%(asctime)s [controller] %(levelname)s %(message)s")
log = logging.getLogger("aegis5g.controller")

# Controller KPI gauges scraped by Prometheus for Grafana Row 1
G_ACTIVE_ROOT_CAUSES = Gauge("aegis5g_active_root_causes", "Number of currently active root-cause incidents")
G_SUPPRESSED_ALARMS = Gauge("aegis5g_suppressed_alarms", "Number of symptom alarms suppressed in current cycle")
G_RAW_ALERTS_WINDOW = Gauge("aegis5g_raw_alerts_window", "Total raw alerts active in current cycle")
G_COMPRESSION_RATIO = Gauge("aegis5g_alert_compression_ratio", "Raw alerts divided by root-cause incidents")
G_LAST_MTTR = Gauge("aegis5g_last_mttr_seconds", "Last verified incident MTTR in seconds")
G_CIRCUIT_OPEN = Gauge("aegis5g_circuit_breaker_open", "1 if any circuit breaker is currently open, else 0")
G_SYSTEM_STATE = Gauge("aegis5g_system_state", "0=HEALTHY, 1=DEGRADED_REMEDIATING, 2=ESCALATED")


class ControllerRuntime:
    def __init__(self) -> None:
        self.mode: str = os.getenv("AEGIS_MODE", "active")
        self.poll_seconds = float(os.getenv("CONTROLLER_POLL_SECONDS", "2.0"))
        self.exporter_url = os.getenv("EXPORTER_URL", "http://aegis-exporter:9100/metrics")
        self.active_upf = "upf-1"
        self.latest_snapshot: dict[str, float] = {}
        self.current_run_id: str | None = None
        self.post_recovery_until: datetime | None = None
        self.static_logged_keys: set[tuple[str | None, str, str]] = set()

        self.ewma = EWMADetector(
            alpha=float(os.getenv("EWMA_ALPHA", "0.15")),
            warmup_samples=int(os.getenv("EWMA_WARMUP_SAMPLES", "10")),
            k_high=float(os.getenv("EWMA_K_HIGH", "3.5")),
            k_low=float(os.getenv("EWMA_K_LOW", "1.5")),
        )
        self.static_det = StaticThresholdDetector()
        self.rca = RCACorrelator(window_seconds=15.0)
        self.playbooks = PlaybookExecutor()
        self.verifier = QoEVerifier(
            max_loss_pct=float(os.getenv("QOE_MAX_LOSS_PCT", "5.0")),
            max_rtt_ms=float(os.getenv("QOE_MAX_RTT_MS", "120.0")),
            min_throughput_mbps=float(os.getenv("QOE_MIN_THROUGHPUT_MBPS", "5.0")),
        )
        self.sm = ClosedLoopStateMachine(
            GuardrailConfig(
                soak_seconds=float(os.getenv("SOAK_SECONDS", "4.0")),
                cooldown_seconds=float(os.getenv("COOLDOWN_SECONDS", "35.0")),
                circuit_breaker_max_attempts=int(os.getenv("CIRCUIT_BREAKER_MAX_ATTEMPTS", "2")),
                circuit_breaker_window_seconds=float(os.getenv("CIRCUIT_BREAKER_WINDOW_SECONDS", "300.0")),
                settle_seconds=float(os.getenv("QOE_SETTLE_SECONDS", "4.0")),
            )
        )
        self.injector = FaultInjector()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        init_db()
        G_SYSTEM_STATE.set(0)
        G_ACTIVE_ROOT_CAUSES.set(0)
        G_SUPPRESSED_ALARMS.set(0)
        G_RAW_ALERTS_WINDOW.set(0)
        G_COMPRESSION_RATIO.set(1.0)
        G_CIRCUIT_OPEN.set(0)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        log.info("Closed-loop controller started (mode=%s, poll=%.1fs)", self.mode, self.poll_seconds)

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3.0)

    def reset_detector_state(self, clear_guardrails: bool = True) -> None:
        with self.lock:
            for s in self.ewma.streams.values():
                s.is_anomalous = False
                s.suspect_ticks = 0
                s.clear_ticks = 0
                s.fired_at = None
            self.post_recovery_until = None
            self.static_logged_keys.clear()
            if clear_guardrails:
                self.sm.reset_guardrails()
            G_ACTIVE_ROOT_CAUSES.set(0)
            G_SUPPRESSED_ALARMS.set(0)
            G_RAW_ALERTS_WINDOW.set(0)
            G_COMPRESSION_RATIO.set(1.0)
            G_CIRCUIT_OPEN.set(0)
            G_SYSTEM_STATE.set(0)

    def _pre_qoe_snapshot(self) -> dict:
        return {
            "loss_pct": self.latest_snapshot.get("link_loss:link-n3", 100.0),
            "rtt_ms": self.latest_snapshot.get("link_rtt:link-n3", 999.0),
            "throughput_mbps": self.latest_snapshot.get("ue_throughput:ue-1", 0.0),
            "active_upf": self.active_upf,
        }

    def _persist_cycle(self, rca_inc, tracked, action_rec) -> None:
        with get_session() as db:
            if tracked.db_incident_id is None:
                row = Incident(
                    run_id=self.current_run_id,
                    cluster_key=rca_inc.cluster_key,
                    root_cause_node=rca_inc.root_cause_node,
                    suspected_fault_class=rca_inc.suspected_fault_class,
                    confidence_score=rca_inc.confidence_score,
                    top3_candidates_json=rca_inc.top3_candidates,
                    causal_chain_text=rca_inc.causal_chain_text,
                    raw_alert_count=rca_inc.raw_alert_count,
                    suppressed_count=rca_inc.suppressed_count,
                    state=tracked.state,
                    detected_at=tracked.first_seen_at,
                )
                db.add(row)
                db.flush()
                tracked.db_incident_id = row.id

                suppressed_ids = {id(a) for a in rca_inc.suppressed_alerts}
                for a in rca_inc.raw_alerts:
                    db.add(
                        RawAlert(
                            incident_id=row.id,
                            node=a.node,
                            metric_name=a.metric_name,
                            polarity=a.polarity,
                            observed_value=a.observed_value,
                            z_score=a.z_score,
                            detector_mode=a.detector_mode,
                            is_suppressed=id(a) in suppressed_ids,
                            fired_at=a.fired_at,
                        )
                    )
            else:
                row = db.get(Incident, tracked.db_incident_id)
                if row:
                    row.state = tracked.state
                    if rca_inc.raw_alert_count >= row.raw_alert_count:
                        row.raw_alert_count = rca_inc.raw_alert_count
                        row.suppressed_count = max(row.suppressed_count, rca_inc.suppressed_count)
                        row.causal_chain_text = rca_inc.causal_chain_text
                        row.top3_candidates_json = rca_inc.top3_candidates

                    # Persist any additional symptom alerts that joined the storm during SOAK
                    existing_pairs = {(a.node, a.metric_name) for a in row.raw_alerts}
                    suppressed_ids = {id(a) for a in rca_inc.suppressed_alerts}
                    for a in rca_inc.raw_alerts:
                        if (a.node, a.metric_name) not in existing_pairs:
                            db.add(
                                RawAlert(
                                    incident_id=row.id,
                                    node=a.node,
                                    metric_name=a.metric_name,
                                    polarity=a.polarity,
                                    observed_value=a.observed_value,
                                    z_score=a.z_score,
                                    detector_mode=a.detector_mode,
                                    is_suppressed=id(a) in suppressed_ids,
                                    fired_at=a.fired_at,
                                )
                            )

                    if tracked.recovered_at and row.recovered_at is None:
                        row.recovered_at = tracked.recovered_at
                        row.mttr_seconds = round(
                            max(0.0, (tracked.recovered_at - row.detected_at).total_seconds()), 2
                        )
                        G_LAST_MTTR.set(row.mttr_seconds)

            if action_rec is not None and tracked.db_incident_id is not None:
                # Deduplicate repeated BLOCKED_COOLDOWN rows on consecutive 2s ticks
                skip_dup = False
                if action_rec.status == "BLOCKED_COOLDOWN":
                    last_act = (
                        db.query(RemediationAction)
                        .filter(RemediationAction.incident_id == tracked.db_incident_id)
                        .order_by(desc(RemediationAction.id))
                        .first()
                    )
                    if last_act and last_act.status == "BLOCKED_COOLDOWN":
                        skip_dup = True
                if not skip_dup:
                    db.add(
                        RemediationAction(
                            incident_id=tracked.db_incident_id,
                            playbook_name=action_rec.playbook_name,
                            attempt_num=action_rec.attempt_num,
                            pre_qoe_json=action_rec.pre_qoe,
                            post_qoe_json=action_rec.post_qoe,
                            status=action_rec.status,
                            duration_seconds=action_rec.duration_seconds,
                            details=action_rec.details,
                        )
                    )

    def _run_uncorrelated_restart(self, alerts) -> None:
        """Naive baseline mode: fires unguarded restart/recovery per raw alert without RCA or cooldown."""
        work_items: list[tuple[int, str, str | None]] = []
        with get_session() as db:
            for a in alerts:
                inc = Incident(
                    run_id=self.current_run_id,
                    cluster_key=f"raw:{a.node}:{a.metric_name}",
                    root_cause_node=a.node,
                    suspected_fault_class="UNCORRELATED_ALERT",
                    confidence_score=0.5,
                    top3_candidates_json=[{"node": a.node, "score": 0.5}],
                    causal_chain_text=f"Uncorrelated raw alert: {a.node}:{a.metric_name}={a.observed_value}",
                    raw_alert_count=1,
                    suppressed_count=0,
                    state="REMEDIATING",
                    detected_at=a.fired_at,
                )
                db.add(inc)
                db.flush()
                db.add(
                    RawAlert(
                        incident_id=inc.id,
                        node=a.node,
                        metric_name=a.metric_name,
                        polarity=a.polarity,
                        observed_value=a.observed_value,
                        z_score=0.0,
                        detector_mode="static_baseline",
                        is_suppressed=False,
                        fired_at=a.fired_at,
                    )
                )
                pb = self.playbooks.select_playbook(
                    a.node,
                    "UPF_CRASH" if a.node.startswith("upf") else ("NF_STALL" if a.node in {"amf", "smf"} else "LINK_IMPAIRMENT"),
                )
                work_items.append((inc.id, a.node, pb))

        # Execute unguarded playbooks outside DB transaction so incidents are immediately visible
        for inc_id, node, pb in work_items:
            if not pb or self.mode != "uncorrelated_restart":
                continue
            res = self.playbooks.execute(pb, node)
            with get_session() as db:
                db.add(
                    RemediationAction(
                        incident_id=inc_id,
                        playbook_name=pb,
                        attempt_num=1,
                        pre_qoe_json=self._pre_qoe_snapshot(),
                        post_qoe_json={},
                        status="EXECUTED" if res.success else "ROLLED_BACK",
                        duration_seconds=1.0,
                        details=res.details,
                    )
                )

    def _tick(self) -> None:
        snap, active_upf = fetch_exporter_snapshot(self.exporter_url)
        now = datetime.now(timezone.utc)
        self.latest_snapshot = snap
        self.active_upf = active_upf

        mode = self.mode
        if mode in {"static_baseline", "static_detect_only", "uncorrelated_restart"}:
            alerts = self.static_det.ingest(snap, ts=now)
        else:
            alerts = self.ewma.ingest(snap, ts=now)

        G_RAW_ALERTS_WINDOW.set(len(alerts))

        if mode in {"static_baseline", "static_detect_only"}:
            G_ACTIVE_ROOT_CAUSES.set(len(alerts))
            G_SUPPRESSED_ALARMS.set(0)
            G_COMPRESSION_RATIO.set(1.0)
            G_SYSTEM_STATE.set(1 if alerts else 0)
            if alerts:
                with get_session() as db:
                    for a in alerts:
                        dedup_key = (self.current_run_id, a.node, a.metric_name)
                        if dedup_key in self.static_logged_keys:
                            continue
                        self.static_logged_keys.add(dedup_key)
                        inc = Incident(
                            run_id=self.current_run_id,
                            cluster_key=f"static:{a.node}:{a.metric_name}",
                            root_cause_node=a.node,
                            suspected_fault_class="STATIC_THRESHOLD_BREACH",
                            confidence_score=0.5,
                            top3_candidates_json=[{"node": a.node, "score": 0.5}],
                            causal_chain_text=f"Uncorrelated static alert: {a.node}:{a.metric_name}={a.observed_value}",
                            raw_alert_count=1,
                            suppressed_count=0,
                            state="DETECTED",
                            detected_at=a.fired_at,
                        )
                        db.add(inc)
                        db.flush()
                        db.add(
                            RawAlert(
                                incident_id=inc.id,
                                node=a.node,
                                metric_name=a.metric_name,
                                polarity=a.polarity,
                                observed_value=a.observed_value,
                                z_score=0.0,
                                detector_mode="static_detect_only",
                                is_suppressed=False,
                                fired_at=a.fired_at,
                            )
                        )
            return

        if mode == "uncorrelated_restart":
            G_ACTIVE_ROOT_CAUSES.set(len(alerts))
            G_SUPPRESSED_ALARMS.set(0)
            G_COMPRESSION_RATIO.set(1.0)
            G_SYSTEM_STATE.set(1 if alerts else 0)
            if alerts:
                self._run_uncorrelated_restart(alerts)
            return

        # Active or detect_only mode: NetworkX RCA alarm-storm collapse + guarded state machine
        if self.post_recovery_until and now < self.post_recovery_until:
            alerts = [a for a in alerts if a.node not in {"ue-1", "link-n3"} and a.metric_name != "aegis5g_pfcp_error_delta"]
        rca_incidents = self.rca.correlate(alerts, active_upf=active_upf, now=now)
        current_keys = {i.cluster_key for i in rca_incidents}
        self.sm.clear_resolved_keys(current_keys)

        suppressed_total = sum(i.suppressed_count for i in rca_incidents)
        raw_total = sum(i.raw_alert_count for i in rca_incidents)
        G_ACTIVE_ROOT_CAUSES.set(len(rca_incidents))
        G_SUPPRESSED_ALARMS.set(suppressed_total)
        G_COMPRESSION_RATIO.set(round(raw_total / max(1, len(rca_incidents)), 2) if rca_incidents else 1.0)

        any_escalated = bool(self.sm.circuit_open_keys)
        for rca_inc in rca_incidents:
            pb_name = self.playbooks.select_playbook(rca_inc.root_cause_node, rca_inc.suspected_fault_class)
            tracked, action_rec = self.sm.step(
                cluster_key=rca_inc.cluster_key,
                node=rca_inc.root_cause_node,
                fault_class=rca_inc.suspected_fault_class,
                playbook_name=pb_name,
                now=now,
                execute_fn=self.playbooks.execute,
                verify_fn=self.verifier.measure,
                rollback_fn=self.playbooks.rollback,
                pre_qoe_fn=self._pre_qoe_snapshot,
                sleep_fn=time.sleep,
                detect_only=(mode == "detect_only"),
            )
            self._persist_cycle(rca_inc, tracked, action_rec)
            if action_rec and action_rec.status == "VERIFIED":
                self.post_recovery_until = datetime.now(timezone.utc) + timedelta(seconds=8)
                # Clear residual downstream symptom states after verified recovery so no phantom follow-ups spawn
                for skey in ("link_rtt:link-n3", "link_loss:link-n3", "ue_throughput:ue-1", "ue_registered:ue-1", "pfcp_error:smf"):
                    st = self.ewma.streams.get(skey)
                    if st:
                        st.is_anomalous = False
                        st.suspect_ticks = 0
                        st.clear_ticks = 0
                        st.fired_at = None
            if tracked.state == "ESCALATED":
                any_escalated = True
            if action_rec:
                log.info(
                    "Incident[%s] state=%s playbook=%s status=%s | %s",
                    rca_inc.cluster_key, tracked.state, action_rec.playbook_name, action_rec.status, action_rec.details,
                )

        G_CIRCUIT_OPEN.set(1 if self.sm.circuit_open_keys else 0)
        if any_escalated:
            G_SYSTEM_STATE.set(2)
        elif rca_incidents:
            G_SYSTEM_STATE.set(1)
        else:
            G_SYSTEM_STATE.set(0)

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            t0 = time.monotonic()
            try:
                with self.lock:
                    self._tick()
            except Exception as exc:
                log.warning("Control loop tick error: %s", exc)
            elapsed = time.monotonic() - t0
            self.stop_event.wait(max(0.2, self.poll_seconds - elapsed))


runtime = ControllerRuntime()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    runtime.start()
    yield
    runtime.stop()


app = FastAPI(title="Aegis5G Closed-Loop Self-Healing Controller", version="1.0.0", lifespan=lifespan)


@app.get("/health/live")
def health_live():
    return {"status": "live", "mode": runtime.mode}


@app.get("/health/ready")
def health_ready():
    checks = {"db": False, "exporter": False, "docker": False}
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["db"] = True
    except Exception:
        pass
    try:
        fetch_exporter_snapshot(runtime.exporter_url)
        checks["exporter"] = True
    except Exception:
        pass
    try:
        runtime.playbooks.client.ping()
        checks["docker"] = True
    except Exception:
        pass
    ready = all(checks.values())
    if not ready:
        raise HTTPException(status_code=503, detail=checks)
    return {"status": "ready", "mode": runtime.mode, "active_upf": runtime.active_upf, "checks": checks}


@app.get("/metrics")
def prometheus_metrics():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/api/v1/topology")
def get_topology():
    g = build_5g_topology(active_upf=runtime.active_upf)
    data = serialize_topology(g)
    for n in data["nodes"]:
        nid = n["id"]
        n["up"] = runtime.latest_snapshot.get(f"nf_up:{nid}", 1.0)
    return {"active_upf": runtime.active_upf, **data}


@app.get("/api/v1/incidents")
def list_incidents(limit: int = 50):
    with get_session() as db:
        rows = db.query(Incident).order_by(desc(Incident.id)).limit(limit).all()
        return [
            {
                "id": r.id,
                "cluster_key": r.cluster_key,
                "root_cause_node": r.root_cause_node,
                "suspected_fault_class": r.suspected_fault_class,
                "confidence_score": r.confidence_score,
                "raw_alert_count": r.raw_alert_count,
                "suppressed_count": r.suppressed_count,
                "state": r.state,
                "causal_chain_text": r.causal_chain_text,
                "detected_at": r.detected_at,
                "recovered_at": r.recovered_at,
                "mttr_seconds": r.mttr_seconds,
            }
            for r in rows
        ]


@app.get("/api/v1/incidents/{incident_id}")
def get_incident(incident_id: int):
    with get_session() as db:
        r = db.get(Incident, incident_id)
        if not r:
            raise HTTPException(status_code=404, detail="Incident not found")
        return {
            "id": r.id,
            "cluster_key": r.cluster_key,
            "root_cause_node": r.root_cause_node,
            "suspected_fault_class": r.suspected_fault_class,
            "confidence_score": r.confidence_score,
            "top3_candidates": r.top3_candidates_json,
            "causal_chain_text": r.causal_chain_text,
            "raw_alert_count": r.raw_alert_count,
            "suppressed_count": r.suppressed_count,
            "state": r.state,
            "detected_at": r.detected_at,
            "recovered_at": r.recovered_at,
            "mttr_seconds": r.mttr_seconds,
            "raw_alerts": [
                {
                    "node": a.node,
                    "metric_name": a.metric_name,
                    "observed_value": a.observed_value,
                    "z_score": a.z_score,
                    "is_suppressed": a.is_suppressed,
                    "fired_at": a.fired_at,
                }
                for a in r.raw_alerts
            ],
            "remediation_actions": [
                {
                    "playbook_name": act.playbook_name,
                    "attempt_num": act.attempt_num,
                    "status": act.status,
                    "pre_qoe": act.pre_qoe_json,
                    "post_qoe": act.post_qoe_json,
                    "duration_seconds": act.duration_seconds,
                    "details": act.details,
                    "executed_at": act.executed_at,
                }
                for act in r.remediation_actions
            ],
        }


@app.post("/api/v1/faults/inject")
def inject_fault(req: FaultInjectRequest):
    runtime.current_run_id = req.run_id
    try:
        if req.fault_type == "LINK_IMPAIRMENT":
            return runtime.injector.inject_link_impairment(
                link=req.target,
                delay_ms=int(req.params.get("delay_ms", 180)),
                jitter_ms=int(req.params.get("jitter_ms", 20)),
                loss_pct=float(req.params.get("loss_pct", 15.0)),
                run_id=req.run_id,
            )
        if req.fault_type == "UPF_CRASH":
            return runtime.injector.inject_upf_crash(target=req.target, run_id=req.run_id)
        if req.fault_type == "NF_STALL":
            return runtime.injector.inject_nf_stall(
                target=req.target,
                mode=str(req.params.get("mode", "pause")),
                cpus=float(req.params.get("cpus", 0.05)),
                run_id=req.run_id,
            )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/v1/faults/reset")
def reset_faults(req: ResetRequest | None = None):
    body = req or ResetRequest()
    with runtime.lock:
        res = runtime.injector.reset_all(restore_primary_upf=body.restore_primary_upf)
        for s in runtime.ewma.streams.values():
            s.is_anomalous = False
            s.suspect_ticks = 0
            s.clear_ticks = 0
            s.fired_at = None
        runtime.post_recovery_until = None
        runtime.static_logged_keys.clear()
        if body.clear_guardrails:
            runtime.sm.reset_guardrails()
        G_ACTIVE_ROOT_CAUSES.set(0)
        G_SUPPRESSED_ALARMS.set(0)
        G_RAW_ALERTS_WINDOW.set(0)
        G_COMPRESSION_RATIO.set(1.0)
        G_CIRCUIT_OPEN.set(0)
        G_SYSTEM_STATE.set(0)
    return res


@app.post("/api/v1/controller/mode")
def set_mode(req: ControllerModeRequest):
    runtime.mode = req.mode
    runtime.current_run_id = req.run_id
    runtime.reset_detector_state(clear_guardrails=True)
    return {"mode": runtime.mode, "run_id": runtime.current_run_id, "status": "updated"}


@app.get("/api/v1/benchmarks/latest")
def latest_benchmarks(limit: int = 50):
    with get_session() as db:
        rows = db.query(BenchmarkRun).order_by(desc(BenchmarkRun.id)).limit(limit).all()
        return [
            {
                "id": r.id,
                "suite_name": r.suite_name,
                "mode": r.mode,
                "scenario_id": r.scenario_id,
                "mttd_s": r.mttd_s,
                "mttr_s": r.mttr_s,
                "raw_alerts": r.raw_alerts,
                "incidents_created": r.incidents_created,
                "compression_ratio": r.compression_ratio,
                "top1_hit": r.top1_hit,
                "top3_hit": r.top3_hit,
                "false_remediations": r.false_remediations,
                "flaps": r.flaps,
                "packet_loss_pct": r.packet_loss_pct,
                "created_at": r.created_at,
            }
            for r in rows
        ]
