import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime, timezone

import docker
import httpx
from docker.errors import APIError, NotFound
from prometheus_client import Gauge, Counter, start_http_server

logging.basicConfig(level=logging.INFO, format="%(asctime)s [exporter] %(levelname)s %(message)s")
log = logging.getLogger("aegis5g.exporter")

POLL_INTERVAL = float(os.getenv("EXPORTER_POLL_SECONDS", "2.0"))
SINK_IP = os.getenv("EGRESS_SINK_IP", "10.54.1.50")

# Tracked 5G nodes: (node_label, container_name, role, native_metrics_url_or_None)
MONITORED_NODES = [
    ("upf-1", "aegis-upf-1", "user_plane", "http://10.53.1.31:9090/metrics"),
    ("upf-2", "aegis-upf-2", "user_plane", "http://10.53.1.32:9090/metrics"),
    ("amf", "aegis-amf", "control_plane", "http://10.53.1.20:9090/metrics"),
    ("smf", "aegis-smf", "control_plane", "http://10.53.1.21:9090/metrics"),
    ("gnb-1", "aegis-gnb-1", "ran", None),
    ("ue-1", "aegis-ue-1", "ue", None),
    ("egress-sink", "aegis-egress-sink", "data_network", None),
]

LINK_TC_TARGETS = [
    ("link-n3", "aegis-upf-1", "ogstun"),
    ("link-egress", "aegis-egress-sink", "eth0"),
]

# Prometheus Gauges & Counters (exact schema from Section 6.3)
NF_UP = Gauge("aegis5g_nf_up", "1 if NF container is running and responsive, 0 otherwise", ["node", "role"])
NF_PAUSED = Gauge("aegis5g_nf_paused", "1 if NF container is paused", ["node", "role"])
NF_CPU = Gauge("aegis5g_nf_cpu_pct", "Container CPU utilization percentage", ["node"])
NF_MEM = Gauge("aegis5g_nf_mem_mb", "Container memory usage in MB", ["node"])
NF_RESTARTS = Gauge("aegis5g_nf_restarts_total", "Container restart count", ["node"])

LINK_RTT = Gauge("aegis5g_link_rtt_ms", "ICMP ping RTT in ms (999.0 on 100% loss)", ["link", "src", "dst"])
LINK_LOSS = Gauge("aegis5g_link_loss_pct", "ICMP packet loss percentage", ["link", "src", "dst"])
UE_THROUGHPUT = Gauge("aegis5g_ue_throughput_mbps", "Active UE throughput via iperf3 (Mbps)", ["ue", "upf"])
UE_REGISTERED = Gauge("aegis5g_ue_registered", "1 if UE is RM-REGISTERED in UERANSIM", ["ue", "gnb"])
ACTIVE_UPF_INFO = Gauge("aegis5g_active_upf", "1 for the currently routed UPF path", ["ue", "upf"])
PFCP_ERR_DELTA = Gauge("aegis5g_pfcp_error_delta", "PFCP error/timeout log count since last poll", ["node"])
TC_IMPAIRED = Gauge("aegis5g_tc_impaired", "1 if netem qdisc present on interface (verification only)", ["link"])

RTT_REGEX = re.compile(r"rtt min/avg/max/mdev = [\d.]+/([\d.]+)/")
LOSS_REGEX = re.compile(r"(\d+(?:\.\d+)?)% packet loss")


class TelemetryExporter:
    def __init__(self) -> None:
        self.client = docker.from_env(timeout=3)
        self.http = httpx.Client(timeout=1.0)
        self.pool = ThreadPoolExecutor(max_workers=6)
        self.last_smf_log_ts = int(time.time())
        self.active_upf = "upf-1"
        self.latest_loss_pct = 0.0
        self.latest_mbps = 0.0
        self.lock = threading.Lock()
        self.stop_event = threading.Event()

    def _safe_exec(self, container_name: str, cmd: list[str], timeout_s: float = 2.0) -> tuple[int, str]:
        def _run():
            c = self.client.containers.get(container_name)
            c.reload()
            if c.status != "running":
                return 1, f"status={c.status}"
            code, out = c.exec_run(cmd, demux=False)
            return code, (out.decode("utf-8", errors="replace") if out else "")

        fut = self.pool.submit(_run)
        try:
            return fut.result(timeout=timeout_s)
        except FuturesTimeout:
            return 124, "timeout"
        except (NotFound, APIError) as exc:
            return 1, str(exc)

    def _poll_nf_health(self) -> None:
        for node, cname, role, metrics_url in MONITORED_NODES:
            up = 0
            paused = 0
            restarts = 0
            try:
                c = self.client.containers.get(cname)
                c.reload()
                status = c.status
                restarts = int(c.attrs.get("RestartCount", 0))
                if status == "paused":
                    paused = 1
                    up = 0
                elif status == "running":
                    if metrics_url:
                        try:
                            resp = self.http.get(metrics_url)
                            up = 1 if resp.status_code == 200 else 0
                        except Exception:
                            up = 0
                    else:
                        up = 1
            except (NotFound, APIError):
                up = 0

            NF_UP.labels(node=node, role=role).set(up)
            NF_PAUSED.labels(node=node, role=role).set(paused)
            NF_RESTARTS.labels(node=node).set(restarts)

    def _poll_data_plane_ping_and_route(self) -> None:
        # 1. Determine active UPF from UE route -> uesimtun IP prefix
        code, route_out = self._safe_exec(
            "aegis-ue-1", ["timeout", "1.5", "ip", "-o", "-4", "addr", "show"], timeout_s=2.0
        )
        route_code, sink_route = self._safe_exec(
            "aegis-ue-1", ["timeout", "1.5", "ip", "route", "show", "10.54.1.0/24"], timeout_s=2.0
        )
        detected_upf = self.active_upf
        if code == 0 and route_code == 0:
            m_dev = re.search(r"dev\s+(uesimtun\d+)", sink_route)
            if m_dev:
                dev = m_dev.group(1)
                for line in route_out.splitlines():
                    if f" {dev} " in line:
                        if " 10.46." in line:
                            detected_upf = "upf-2"
                        elif " 10.45." in line:
                            detected_upf = "upf-1"
                        break

        with self.lock:
            self.active_upf = detected_upf

        ACTIVE_UPF_INFO.labels(ue="ue-1", upf="upf-1").set(1 if detected_upf == "upf-1" else 0)
        ACTIVE_UPF_INFO.labels(ue="ue-1", upf="upf-2").set(1 if detected_upf == "upf-2" else 0)

        # 2. Fast 3-packet ICMP ping through active 5G GTP-U tunnel
        p_code, p_out = self._safe_exec(
            "aegis-ue-1",
            ["timeout", "2.2", "ping", "-c", "3", "-i", "0.2", "-W", "1", SINK_IP],
            timeout_s=2.8,
        )
        loss = 100.0
        rtt = 999.0
        m_loss = LOSS_REGEX.search(p_out)
        if m_loss:
            loss = float(m_loss.group(1))
        m_rtt = RTT_REGEX.search(p_out)
        if m_rtt and loss < 100.0:
            rtt = float(m_rtt.group(1))
        elif p_code != 0 and not m_loss:
            loss = 100.0
            rtt = 999.0

        with self.lock:
            self.latest_loss_pct = loss
            if loss >= 100.0:
                self.latest_mbps = 0.0

        LINK_RTT.labels(link="link-n3", src="ue-1", dst="egress-sink").set(rtt)
        LINK_LOSS.labels(link="link-n3", src="ue-1", dst="egress-sink").set(loss)

        # Keep throughput gauge updated for both UPF labels
        with self.lock:
            cur_upf = self.active_upf
            cur_mbps = self.latest_mbps
        UE_THROUGHPUT.labels(ue="ue-1", upf="upf-1").set(cur_mbps if cur_upf == "upf-1" else 0.0)
        UE_THROUGHPUT.labels(ue="ue-1", upf="upf-2").set(cur_mbps if cur_upf == "upf-2" else 0.0)

    def _poll_ue_registration(self) -> None:
        code, out = self._safe_exec(
            "aegis-ue-1",
            ["timeout", "1.5", "nr-cli", "imsi-999700000000001", "--exec", "status"],
            timeout_s=2.0,
        )
        registered = 1 if (code == 0 and "RM-REGISTERED" in out) else 0
        UE_REGISTERED.labels(ue="ue-1", gnb="gnb-1").set(registered)

    def _poll_pfcp_errors(self) -> None:
        now = int(time.time())
        err_count = 0
        try:
            smf = self.client.containers.get("aegis-smf")
            smf.reload()
            if smf.status == "running":
                raw = smf.logs(since=self.last_smf_log_ts, until=now).decode("utf-8", errors="replace")
                for line in raw.splitlines():
                    if "[pfcp]" in line and ("WARNING" in line or "ERROR" in line):
                        err_count += 1
                    elif "No Heartbeat from UPF" in line or "PFCP de-associated" in line:
                        err_count += 1
        except (NotFound, APIError):
            pass
        self.last_smf_log_ts = now
        PFCP_ERR_DELTA.labels(node="smf").set(err_count)

    def _poll_tc_state(self) -> None:
        for link, cname, iface in LINK_TC_TARGETS:
            code, out = self._safe_exec(
                cname, ["timeout", "1.2", "tc", "qdisc", "show", "dev", iface], timeout_s=1.8
            )
            impaired = 1 if (code == 0 and "netem" in out) else 0
            TC_IMPAIRED.labels(link=link).set(impaired)

    def _iperf_worker(self) -> None:
        while not self.stop_event.is_set():
            with self.lock:
                is_blackhole = self.latest_loss_pct >= 100.0
            if is_blackhole:
                with self.lock:
                    self.latest_mbps = 0.0
                time.sleep(2.0)
                continue

            code, out = self._safe_exec(
                "aegis-ue-1",
                ["timeout", "3.0", "iperf3", "-c", SINK_IP, "-t", "1", "-J", "--connect-timeout", "1000"],
                timeout_s=3.8,
            )
            mbps = 0.0
            if "the server is busy" in out.lower():
                time.sleep(1.5)
                continue
            if code == 0 and out.strip().startswith("{"):
                try:
                    data = json.loads(out)
                    bps = data.get("end", {}).get("sum_received", {}).get("bits_per_second", 0.0)
                    mbps = round(float(bps) / 1e6, 2)
                except Exception:
                    mbps = 0.0
            with self.lock:
                self.latest_mbps = mbps
            time.sleep(3.0)

    def _docker_stats_worker(self) -> None:
        while not self.stop_event.is_set():
            for node, cname, _, _ in MONITORED_NODES:
                try:
                    c = self.client.containers.get(cname)
                    c.reload()
                    if c.status != "running":
                        NF_CPU.labels(node=node).set(0.0)
                        NF_MEM.labels(node=node).set(0.0)
                        continue
                    stats = c.stats(stream=False)
                    cpu_delta = (
                        stats["cpu_stats"]["cpu_usage"]["total_usage"]
                        - stats["precpu_stats"]["cpu_usage"]["total_usage"]
                    )
                    sys_delta = (
                        stats["cpu_stats"].get("system_cpu_usage", 0)
                        - stats["precpu_stats"].get("system_cpu_usage", 0)
                    )
                    online_cpus = stats["cpu_stats"].get("online_cpus", 1) or 1
                    cpu_pct = (cpu_delta / sys_delta) * online_cpus * 100.0 if sys_delta > 0 else 0.0
                    mem_mb = stats["memory_stats"].get("usage", 0) / (1024 * 1024)
                    NF_CPU.labels(node=node).set(round(cpu_pct, 2))
                    NF_MEM.labels(node=node).set(round(mem_mb, 2))
                except Exception:
                    NF_CPU.labels(node=node).set(0.0)
                    NF_MEM.labels(node=node).set(0.0)
            time.sleep(4.0)

    def run(self) -> None:
        port = int(os.getenv("EXPORTER_PORT", "9100"))
        start_http_server(port)
        log.info("Aegis5G Telemetry Exporter listening on :%d (poll=%.1fs)", port, POLL_INTERVAL)

        threading.Thread(target=self._iperf_worker, daemon=True).start()
        threading.Thread(target=self._docker_stats_worker, daemon=True).start()

        while not self.stop_event.is_set():
            t0 = time.monotonic()
            try:
                self._poll_nf_health()
                self._poll_data_plane_ping_and_route()
                self._poll_ue_registration()
                self._poll_pfcp_errors()
                self._poll_tc_state()
            except Exception as exc:
                log.exception("Poll cycle error: %s", exc)
            elapsed = time.monotonic() - t0
            time.sleep(max(0.2, POLL_INTERVAL - elapsed))


if __name__ == "__main__":
    TelemetryExporter().run()
