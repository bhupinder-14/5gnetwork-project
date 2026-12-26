import argparse
import csv
import json
import os
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import asc

from src.benchmark.scenarios import BENCHMARK_MODES, V1_SCENARIOS, BenchmarkScenario
from src.db.models import BenchmarkRun, FaultInjection, Incident, RawAlert, RemediationAction
from src.db.session import get_session, init_db
from src.rca.metrics_client import fetch_exporter_snapshot

CONTROLLER_URL = os.getenv("CONTROLLER_URL", "http://aegis-controller:8000")
EXPORTER_URL = os.getenv("EXPORTER_URL", "http://aegis-exporter:9100/metrics")
OUT_DIR = Path("/app/benchmarks")


def wait_until_healthy(client: httpx.Client | None = None, timeout_s: int = 40) -> None:
    required_nodes = ("upf-1", "upf-2", "amf", "smf", "gnb-1", "ue-1", "egress-sink")
    for attempt in range(2):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                snap, active_upf = fetch_exporter_snapshot(EXPORTER_URL)
                nodes_ok = all(snap.get(f"nf_up:{n}", 0.0) == 1.0 for n in required_nodes)
                link_ok = (
                    active_upf == "upf-1"
                    and snap.get("link_loss:link-n3", 100.0) <= 5.0
                    and snap.get("link_rtt:link-n3", 999.0) < 50.0
                    and snap.get("ue_throughput:ue-1", 0.0) >= 5.0
                )
                if nodes_ok and link_ok:
                    return
            except Exception:
                pass
            time.sleep(2.0)
        if attempt == 0 and client is not None:
            print("    [health-gate] Data plane not ready; triggering second clean reset...", flush=True)
            client.post(f"{CONTROLLER_URL}/api/v1/faults/reset", json={"restore_primary_upf": True, "clear_guardrails": True}, timeout=60.0)
    raise RuntimeError("5G testbed failed health gate after reset — aborting benchmark to avoid invalid trials.")


def run_single_trial(
    client: httpx.Client,
    suite_name: str,
    mode_label: str,
    controller_mode: str,
    scenario: BenchmarkScenario,
) -> dict:
    run_id = f"{suite_name}:{mode_label}:{scenario.scenario_id}"
    print(f"\n>>> [{mode_label}] Running {scenario.scenario_id} ({scenario.fault_type} -> {scenario.target_node})", flush=True)

    # 1. Switch controller mode & attach run_id
    r = client.post(f"{CONTROLLER_URL}/api/v1/controller/mode", json={"mode": controller_mode, "run_id": run_id})
    r.raise_for_status()
    time.sleep(2.0)

    # 2. Inject ground-truth fault
    t_inject = datetime.now(timezone.utc)
    r_inj = client.post(
        f"{CONTROLLER_URL}/api/v1/faults/inject",
        json={
            "fault_type": scenario.fault_type,
            "target": scenario.target_node,
            "params": scenario.params,
            "run_id": run_id,
        },
    )
    r_inj.raise_for_status()

    # 3. Observe live metrics and incident lifecycle until recovered or window expires
    loss_samples: list[float] = []
    observe_s = 16 if mode_label == "static_detect_only" else (18 if mode_label == "uncorrelated_restart" else scenario.max_wait_s)
    deadline = time.monotonic() + observe_s
    recovered_at_live: datetime | None = None

    while time.monotonic() < deadline:
        try:
            snap, _ = fetch_exporter_snapshot(EXPORTER_URL)
            loss_samples.append(snap.get("link_loss:link-n3", 0.0))
        except Exception:
            pass

        if mode_label == "aegis5g":
            with get_session() as db:
                rec = (
                    db.query(Incident)
                    .filter(Incident.run_id == run_id, Incident.state == "RECOVERED")
                    .first()
                )
                if rec and rec.recovered_at:
                    recovered_at_live = rec.recovered_at
                    # Allow 4s extra to catch any phantom follow-up incident
                    time.sleep(4.0)
                    break

        time.sleep(2.0)

    # 4. Compute exact proof metrics from persisted PostgreSQL tables
    with get_session() as db:
        fault_row = (
            db.query(FaultInjection)
            .filter(FaultInjection.run_id == run_id)
            .order_by(asc(FaultInjection.id))
            .first()
        )
        t_start = fault_row.started_at if fault_row else t_inject

        incidents = (
            db.query(Incident)
            .filter(Incident.run_id == run_id)
            .order_by(asc(Incident.id))
            .all()
        )
        inc_ids = [i.id for i in incidents]

        raw_alerts = (
            db.query(RawAlert).filter(RawAlert.incident_id.in_(inc_ids)).all()
            if inc_ids
            else []
        )
        actions = (
            db.query(RemediationAction)
            .filter(RemediationAction.incident_id.in_(inc_ids))
            .order_by(asc(RemediationAction.id))
            .all()
            if inc_ids
            else []
        )

        # MTTD = first incident detected - fault injected
        mttd_s = None
        if incidents:
            mttd_s = round(max(0.0, (incidents[0].detected_at - t_start).total_seconds()), 2)

        # MTTR = verified recovery - fault injected (None for detect-only or unverified)
        mttr_s = None
        if mode_label == "aegis5g":
            rec_inc = next((i for i in incidents if i.state == "RECOVERED" and i.recovered_at), None)
            if rec_inc:
                mttr_s = round(max(0.0, (rec_inc.recovered_at - t_start).total_seconds()), 2)
        elif mode_label == "uncorrelated_restart":
            # Check if data-plane & target NF actually recovered by end of window
            snap_end, _ = fetch_exporter_snapshot(EXPORTER_URL)
            target_ok = (
                snap_end.get("link_loss:link-n3", 100.0) <= 5.0
                and snap_end.get("link_rtt:link-n3", 999.0) < 80.0
                and (
                    scenario.target_node not in {"amf", "smf"}
                    or snap_end.get(f"nf_up:{scenario.target_node}", 0.0) == 1.0
                )
            )
            if target_ok and actions:
                mttr_s = round(max(0.0, (actions[-1].executed_at - t_start).total_seconds()), 2)

        raw_count = max(len(raw_alerts), sum(i.raw_alert_count for i in incidents))
        inc_count = len(incidents)
        compression = round(raw_count / max(1, inc_count), 2) if raw_count > 0 else 1.0

        # Top-1 & Top-3 RCA accuracy:
        # Must pinpoint target_node as root cause cleanly (single root incident in storm, or top ranked)
        top1_hit = False
        top3_hit = False
        if incidents:
            primary = incidents[0]
            if mode_label == "aegis5g":
                top1_hit = primary.root_cause_node == scenario.target_node
                cands = [c.get("node") for c in (primary.top3_candidates_json or [])]
                top3_hit = scenario.target_node in cands[:3] or top1_hit
            else:
                # Non-RCA modes produce 1 incident per raw alert; only exact single-alert match counts as Top-1
                unique_nodes = {i.root_cause_node for i in incidents}
                top1_hit = (len(unique_nodes) == 1 and scenario.target_node in unique_nodes)
                top3_hit = scenario.target_node in unique_nodes

        # False remediations: actions executed targeting an innocent node != scenario.target_node
        inc_by_id = {i.id: i for i in incidents}
        executed_actions = [a for a in actions if a.status in {"EXECUTED", "VERIFIED", "ROLLED_BACK"}]
        false_remediations = sum(
            1
            for a in executed_actions
            if inc_by_id.get(a.incident_id) and inc_by_id[a.incident_id].root_cause_node != scenario.target_node
        )

        # Flaps: repeated executions against the same target within the single fault trial
        node_exec_counts: dict[str, int] = {}
        for a in executed_actions:
            node = inc_by_id[a.incident_id].root_cause_node if a.incident_id in inc_by_id else "unknown"
            node_exec_counts[node] = node_exec_counts.get(node, 0) + 1
        flaps = sum(max(0, cnt - 1) for cnt in node_exec_counts.values())

        mean_loss = round(sum(loss_samples) / len(loss_samples), 2) if loss_samples else 0.0

        row = BenchmarkRun(
            suite_name=suite_name,
            mode=mode_label,
            scenario_id=scenario.scenario_id,
            mttd_s=mttd_s,
            mttr_s=mttr_s,
            raw_alerts=raw_count,
            incidents_created=inc_count,
            compression_ratio=compression,
            top1_hit=top1_hit,
            top3_hit=top3_hit,
            false_remediations=false_remediations,
            flaps=flaps,
            packet_loss_pct=mean_loss,
        )
        db.add(row)
        db.flush()

        result = {
            "suite_name": suite_name,
            "mode": mode_label,
            "scenario_id": scenario.scenario_id,
            "fault_type": scenario.fault_type,
            "target_node": scenario.target_node,
            "mttd_s": mttd_s,
            "mttr_s": mttr_s,
            "raw_alerts": raw_count,
            "incidents_created": inc_count,
            "compression_ratio": compression,
            "top1_hit": top1_hit,
            "top3_hit": top3_hit,
            "false_remediations": false_remediations,
            "flaps": flaps,
            "packet_loss_pct": mean_loss,
        }

    print(
        f"    Result: MTTD={result['mttd_s']}s | MTTR={result['mttr_s']}s | "
        f"raw={result['raw_alerts']} -> inc={result['incidents_created']} ({result['compression_ratio']}x) | "
        f"Top1={result['top1_hit']} | false_rem={result['false_remediations']} | flaps={result['flaps']} | loss={result['packet_loss_pct']}%",
        flush=True,
    )

    # 5. Pause remediation before resetting so uncorrelated_restart never fights reset_all()
    client.post(f"{CONTROLLER_URL}/api/v1/controller/mode", json={"mode": "detect_only", "run_id": None}).raise_for_status()
    r_rst = client.post(f"{CONTROLLER_URL}/api/v1/faults/reset", json={"restore_primary_upf": True, "clear_guardrails": True}, timeout=60.0)
    r_rst.raise_for_status()
    wait_until_healthy(client=client, timeout_s=40)
    time.sleep(5.0)
    return result


def write_outputs(results: list[dict], suite_name: str) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = OUT_DIR / "results.csv"
    json_path = OUT_DIR / "results.json"
    md_path = OUT_DIR / "summary.md"

    fieldnames = [
        "suite_name", "mode", "scenario_id", "fault_type", "target_node",
        "mttd_s", "mttr_s", "raw_alerts", "incidents_created", "compression_ratio",
        "top1_hit", "top3_hit", "false_remediations", "flaps", "packet_loss_pct",
    ]
    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(results)

    json_path.write_text(json.dumps(results, indent=2))

    # Aggregate summary by mode
    lines = [
        f"# Aegis5G Benchmark Summary (`{suite_name}`)",
        "",
        f"Executed **{len(results)} live trials** (5 deterministic fault scenarios × 3 operating modes) against containerized Open5GS v2.8.0 + UERANSIM.",
        "",
        "## Mode Comparison (Aggregated)",
        "",
        "| Mode | Avg MTTD (s) | Avg MTTR (s) | Alert Compression | Top-1 RCA Accuracy | False Remediations | Total Flaps | Mean Packet Loss (%) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]

    for mode_label, _ in BENCHMARK_MODES:
        rows = [r for r in results if r["mode"] == mode_label]
        if not rows:
            continue
        mttds = [r["mttd_s"] for r in rows if r["mttd_s"] is not None]
        mttrs = [r["mttr_s"] for r in rows if r["mttr_s"] is not None]
        total_raw = sum(r["raw_alerts"] for r in rows)
        total_inc = sum(r["incidents_created"] for r in rows)
        comp = round(total_raw / max(1, total_inc), 2)
        top1_pct = round(100.0 * sum(1 for r in rows if r["top1_hit"]) / len(rows), 1)
        false_rem = sum(r["false_remediations"] for r in rows)
        flaps = sum(r["flaps"] for r in rows)
        loss = round(statistics.mean(r["packet_loss_pct"] for r in rows), 1)

        mttd_str = f"{statistics.mean(mttds):.2f}" if mttds else "N/A"
        mttr_str = f"{statistics.mean(mttrs):.2f}" if mttrs else "N/A (manual)"
        lines.append(
            f"| `{mode_label}` | {mttd_str} | {mttr_str} | {comp:.2f}x ({total_raw} -> {total_inc}) | "
            f"{top1_pct:.1f}% | {false_rem} | {flaps} | {loss:.1f}% |"
        )

    lines.extend([
        "",
        "## Per-Trial Breakdown",
        "",
        "| Mode | Scenario | Fault | Target | MTTD (s) | MTTR (s) | Raw -> Inc | Compression | Top-1 | False Rem. | Flaps | Loss (%) |",
        "|---|---|---|---|---:|---:|---|---:|---|---:|---:|---:|",
    ])
    for r in results:
        lines.append(
            f"| `{r['mode']}` | `{r['scenario_id']}` | `{r['fault_type']}` | `{r['target_node']}` | "
            f"{r['mttd_s'] if r['mttd_s'] is not None else '-'} | "
            f"{r['mttr_s'] if r['mttr_s'] is not None else 'N/A'} | "
            f"{r['raw_alerts']} -> {r['incidents_created']} | {r['compression_ratio']:.2f}x | "
            f"{'YES' if r['top1_hit'] else 'NO'} | {r['false_remediations']} | {r['flaps']} | {r['packet_loss_pct']:.1f}% |"
        )

    md_path.write_text("\n".join(lines) + "\n")
    print(f"\nWrote {csv_path}, {json_path}, and {md_path}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Aegis5G Automated A/B/C Benchmark Runner")
    parser.add_argument("--suite-name", default="v1_live_suite")
    parser.add_argument("--warmup-s", type=int, default=24)
    args = parser.parse_args()

    init_db()
    client = httpx.Client(timeout=60.0)

    print("=== Resetting 5G core to clean healthy baseline before benchmark ===", flush=True)
    client.post(f"{CONTROLLER_URL}/api/v1/controller/mode", json={"mode": "active", "run_id": None}).raise_for_status()
    client.post(f"{CONTROLLER_URL}/api/v1/faults/reset", json={"restore_primary_upf": True, "clear_guardrails": True}).raise_for_status()
    wait_until_healthy(client=client, timeout_s=40)

    print(f"=== Waiting {args.warmup_s}s for EWMA baseline warm-up ===", flush=True)
    time.sleep(args.warmup_s)

    all_results: list[dict] = []
    try:
        for mode_label, controller_mode in BENCHMARK_MODES:
            for scenario in V1_SCENARIOS:
                res = run_single_trial(client, args.suite_name, mode_label, controller_mode, scenario)
                all_results.append(res)
    finally:
        # Always return controller to active self-healing mode even if interrupted
        try:
            client.post(f"{CONTROLLER_URL}/api/v1/controller/mode", json={"mode": "active", "run_id": None}, timeout=10.0)
        except Exception:
            pass
    write_outputs(all_results, args.suite_name)


if __name__ == "__main__":
    main()
