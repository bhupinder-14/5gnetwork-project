# Aegis5G — Autonomous 5G Core Testbed & Self-Healing NOC

**Aegis5G** is a containerized **5G Standalone (SA)** core testbed and closed-loop Network Operations Center (NOC) built on **Open5GS v2.8.0**, **UERANSIM**, **Python**, **FastAPI**, **NetworkX**, **Prometheus**, **PostgreSQL**, and **Grafana**.

Instead of simulating telemetry with synthetic CSVs, Aegis5G passes real **ICMP** and **TCP (`iperf3`)** user-plane traffic through live 3GPP N1/N2/N3/N4/N6 interfaces across dual UPF paths (`upf-1` primary, `upf-2` backup), injects deterministic kernel/container faults (`tc/netem`, `SIGKILL`, `docker pause`), collapses alarm storms into ranked root causes using topology-aware graph reasoning, and executes guarded remediation playbooks with live QoE verification and rollback.

---

## Architecture

```text
+-------------------------------------------------------------------------+
|                     5G SA DATA & CONTROL PLANE                          |
|                                                                         |
|  [UERANSIM: ue-1] ---> [UERANSIM: gnb-1]                                |
|                            |          |                                 |
|                     N2 (NGAP/SCTP)  N3 (GTP-U/UDP)                      |
|                            v          v                                 |
|  [MongoDB] <-> [NRF/SCP/AUSF/UDM/UDR/PCF/BSF/NSSF]   [UPF-1: internet]  |
|                            |       |                 [UPF-2: int-bkp ]  |
|                          [AMF]   [SMF] -- N4 (PFCP) ----^       |       |
|                                                                 v       |
|                                                         [egress-sink]   |
|                                                       (iperf3 / ping)   |
+-------------------------------------------------------------------------+
                                   |
          [Chaos / Fault-Injection Harness (src/injector/)]
          - tc/netem (link-n3 delay, jitter, loss on ogstun)
          - docker kill SIGKILL (upf-1 hard crash)
          - docker pause / CPU quota (amf / smf stall)
          - Logs ground truth to PostgreSQL (fault_injections)
                                   |
                                   v
+-------------------------------------------------------------------------+
|                    OBSERVABILITY & TELEMETRY PLANE                      |
|                                                                         |
|  [Telemetry Exporter :9100] -> polls Docker API, Open5GS :9090 metrics, |
|   live ping RTT/loss, iperf3 throughput, nr-cli status, SMF PFCP logs   |
|               |                                                         |
|               +---> [Prometheus :9090 (2s scrape)] ----+                |
|                                                        v                |
|  [PostgreSQL :5433] <------------------------> [Grafana NOC :3000]      |
+-------------------------------------------------------------------------+
                                   |
                                   v
+-------------------------------------------------------------------------+
|                   INTELLIGENCE & CLOSED-LOOP CONTROL                    |
|                                                                         |
|  1. Streaming EWMA + Residual Z-Score Detector (with baseline freeze)   |
|  2. NetworkX Directed Dependency-Graph RCA Engine (alarm collapse)      |
|  3. FastAPI Controller (:8080) with hysteresis, soak, cooldown,         |
|     circuit breaker, allowlisted playbooks, and ping/iperf3 rollback    |
+-------------------------------------------------------------------------+
```

---

## Verified Benchmark Results (Live Open5GS + UERANSIM)

Evaluated across **15 live trials** (5 deterministic fault scenarios covering `UPF_CRASH`, `LINK_IMPAIRMENT`, and `NF_STALL` on AMF/SMF x 3 operating modes). Neither the EWMA detector nor the NetworkX RCA engine reads the `fault_injections` ground-truth table.

![Aegis5G Benchmark Comparison](benchmarks/comparison.png)

| Mode | Avg MTTD (s) | Avg MTTR (s) | Recovery Rate | Alert Compression | Top-1 RCA Accuracy | False Remediations | Total Flaps | Mean Packet Loss (%) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `static_detect_only` | 1.58 | N/A (manual) | 0/5 (0%) | 1.00x (14 -> 14) | 40.0% (2/5) | 0 | 0 | 32.5% |
| `uncorrelated_restart` | 1.40 | 11.69* | 3/5 (60%) | 1.00x (42 -> 42) | 60.0% (3/5) | **7** | **26** | 14.8% |
| **`aegis5g`** | **5.30** | **18.09** | **5/5 (100%)** | **2.80x (14 -> 5)** *(4.00x on UPF crash)* | **100.0% (5/5)** | **0** | **0** | **21.5%** |

*\*`uncorrelated_restart` MTTR averages only the 3/5 scenarios that recovered; it failed to recover both control-plane stall scenarios (`amf`, `smf`) while triggering 26 unguarded flaps and 7 actions on innocent nodes. `aegis5g` intentionally trades ~4s of EWMA/soak dampening and ~6s of post-action settle + live `ping`/`iperf3` QoE verification for 100% verified recovery and zero flapping.*

Full per-trial CSV and Markdown logs are committed in [`benchmarks/results.csv`](benchmarks/results.csv) and [`benchmarks/summary.md`](benchmarks/summary.md).

---

## Key Engineering Highlights

* **Dual-UPF Redundancy & Honest Failover Mechanics:** Open5GS does not natively perform hitless mid-session GTP-U migration from a crashed UPF. Aegis5G isolates `core_net` (`10.53.1.0/24`) from `dn_net` (`10.54.1.0/24`) so UE traffic can only reach `egress-sink` through a live UPF tunnel, provisions warm-standby dual-DNN PDU sessions (`internet` on `upf-1` `10.45.0.0/16`, `internet-bkp` on `upf-2` `10.46.0.0/16`) with active routing locked to `upf-1`, and shifts user-plane routing to `upf-2` on crash (verified with live `ping` + `iperf3` ~95-119 Mbps).
* **Baseline-Frozen EWMA Detector (`src/detector/ewma.py`):** Tracks per-stream directional z-scores with warm-up, dual-threshold hysteresis ($k_{\text{high}} = 3.5$, $k_{\text{low}} = 1.5$), consecutive-tick soak dampening, and strict **baseline freezing** while anomalous so sustained outages are never absorbed into $\mu_t, \sigma_t$.
* **Topology-Aware NetworkX RCA (`src/rca/`):** Models 5G control/user-plane dependencies as a directed graph $G=(V,E)$ and scores candidate root causes across direct alerts, explained upstream ratio, earliest onset, and causal specificity—collapsing multi-alert UPF crash storms (`4 -> 1`) into ranked root causes with evidence chains.
* **Control-Theoretic Remediation Guardrails (`src/controller/`):** Implements `HEALTHY -> SUSPECT -> SOAK -> DIAGNOSED -> REMEDIATING -> VERIFYING -> RECOVERED / ROLLED_BACK / ESCALATED` with soak dampening, per-node cooldown timers, circuit breaker escalation, strictly allowlisted playbooks (`upf_failover`, `nf_restart_or_unpause`, `link_impairment_recover`), and post-action `ping`/`iperf3` verification.
* **Zero-Click Auto-Provisioned Grafana NOC:** Automatically provisions Prometheus and native PostgreSQL datasources plus a 4-row NOC dashboard (SLA KPI strip, live QoE time series, NF health/resources, and PostgreSQL collapsed-incident & remediation audit tables).

---

## Quickstart (WSL2 Ubuntu / Linux with SCTP & `sch_netem`)

### 1. Prerequisites
Ensure Docker Engine / Docker Desktop is running and load the Linux SCTP kernel module once per reboot:
```bash
sudo modprobe sctp
```

### 2. Build Local 5G & Python Images
```bash
cp .env.example .env
docker build -t aegis5g/open5gs:local -f docker/Dockerfile.open5gs .
docker build -t aegis5g/ueransim:local -f docker/Dockerfile.ueransim .
docker build -t aegis5g/sink:local -f docker/Dockerfile.sink .
docker compose up -d --build
```

### 3. Access Interfaces
| Service | URL | Credentials / Notes |
|---|---|---|
| **Grafana NOC Dashboard** | `http://localhost:3000` | `admin` / `aegis5g_admin` (auto-loaded as home dashboard) |
| **FastAPI Controller & Swagger** | `http://localhost:8080/docs` | REST API for topology, incidents, fault injection, mode switching |
| **Prometheus UI** | `http://localhost:9090` | 2-second scrape across exporter, controller, and Open5GS NFs |
| **PostgreSQL** | `localhost:5433` | DB `aegis5g` / user `aegis5g` |

### 4. Run Tests, Live Demo & Full Benchmark
```bash
# Offline unit tests (EWMA baseline freeze, NetworkX RCA, state machine guardrails)
python -m pytest -v tests/

# Live single-fault self-healing walkthrough (great for side-by-side Grafana viewing)
./scripts/demo_walkthrough.sh

# Full 15-trial A/B/C benchmark suite (writes benchmarks/results.csv & summary.md)
docker exec aegis-controller python -m src.benchmark.runner --suite-name v1_live_suite --warmup-s 24
```

---

## FastAPI Endpoints

* `GET /health/live`, `GET /health/ready` — DB, exporter, and Docker socket readiness
* `GET /metrics` — Controller Prometheus KPI gauges
* `GET /api/v1/topology` — Live NetworkX dependency graph with node health status
* `GET /api/v1/incidents` / `GET /api/v1/incidents/{id}` — Collapsed root-cause incidents, suppressed symptom alerts, and remediation timeline
* `POST /api/v1/faults/inject` — Trigger allowlisted `UPF_CRASH`, `LINK_IMPAIRMENT`, or `NF_STALL`
* `POST /api/v1/faults/reset` — Clear `tc/netem`, restore stopped/paused NFs, failback UE to `upf-1`, reset guardrails
* `POST /api/v1/controller/mode` — Switch between `active`, `detect_only`, `static_detect_only`, and `uncorrelated_restart`
* `GET /api/v1/benchmarks/latest` — Query persisted benchmark trials from PostgreSQL

---

## Honest Scope & v1 Limitations

* **Single-gNB / Single-UE Data Plane in v1:** UERANSIM emulates 1 gNodeB and 1 dual-DNN UE; RF propagation (`RSRP`/`RSRQ`/`SINR`) and multi-UE signaling storms are intentionally deferred to v2 so v1 focuses on real 3GPP core/transport fault engineering.
* **Local Docker Execution Required:** Requires Linux `NET_ADMIN`, `/dev/net/tun`, and kernel `sctp` support, which standard free PaaS tiers block.
* **Warm-Standby Dual-UPF Failover:** `ue-1` pre-establishes both `internet` (`upf-1`) and `internet-bkp` (`upf-2`) PDU sessions at boot while routing egress strictly through `upf-1`; failover switches active tunnel routing to `upf-2` without waiting on SMF's dead-peer PFCP de-association timer.
