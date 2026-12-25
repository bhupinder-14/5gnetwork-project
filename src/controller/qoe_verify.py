import time
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from src.controller.types import QoEResult
import docker
from docker.errors import APIError, NotFound

SINK_IP = os.getenv("EGRESS_SINK_IP", "10.54.1.50")
RTT_RE = re.compile(r"rtt min/avg/max/mdev = [\d.]+/([\d.]+)/")
LOSS_RE = re.compile(r"(\d+(?:\.\d+)?)% packet loss")


class QoEVerifier:
    def __init__(
        self,
        max_loss_pct: float = 5.0,
        max_rtt_ms: float = 120.0,
        min_throughput_mbps: float = 5.0,
    ) -> None:
        self.client = docker.from_env(timeout=5)
        self.max_loss_pct = max_loss_pct
        self.max_rtt_ms = max_rtt_ms
        self.min_throughput_mbps = min_throughput_mbps

    def _exec(self, container_name: str, cmd: list[str], timeout_s: float) -> tuple[int, str]:
        with ThreadPoolExecutor(max_workers=1) as pool:
            def _run():
                c = self.client.containers.get(container_name)
                c.reload()
                if c.status != "running":
                    return 1, f"status={c.status}"
                code, out = c.exec_run(cmd, demux=False)
                return code, (out.decode("utf-8", errors="replace") if out else "")

            fut = pool.submit(_run)
            try:
                return fut.result(timeout=timeout_s)
            except FuturesTimeout:
                return 124, "timeout"
            except (NotFound, APIError) as exc:
                return 1, str(exc)

    def _detect_active_upf(self) -> str:
        c1, addrs = self._exec("aegis-ue-1", ["timeout", "2", "ip", "-o", "-4", "addr", "show"], 3.0)
        c2, route = self._exec("aegis-ue-1", ["timeout", "2", "ip", "route", "show", "10.54.1.0/24"], 3.0)
        if c1 == 0 and c2 == 0:
            m = re.search(r"dev\s+(uesimtun\d+)", route)
            if m:
                dev = m.group(1)
                for line in addrs.splitlines():
                    if f" {dev} " in line:
                        if " 10.46." in line:
                            return "upf-2"
                        if " 10.45." in line:
                            return "upf-1"
        return "unknown"

    def measure(self, check_nf_node: str | None = None) -> QoEResult:
        active_upf = self._detect_active_upf()

        # Optional NF liveness check for control-plane stalls (amf/smf)
        if check_nf_node in {"amf", "smf"}:
            try:
                c = self.client.containers.get(f"aegis-{check_nf_node}")
                c.reload()
                if c.status != "running":
                    return QoEResult(100.0, 999.0, 0.0, active_upf, False, f"{check_nf_node} status={c.status}")
            except Exception as exc:
                return QoEResult(100.0, 999.0, 0.0, active_upf, False, f"{check_nf_node} inspect error: {exc}")

        # 1. Live ICMP ping check (5 packets)
        p_code, p_out = self._exec(
            "aegis-ue-1",
            ["timeout", "4", "ping", "-c", "5", "-i", "0.2", "-W", "1", SINK_IP],
            timeout_s=5.0,
        )
        loss = 100.0
        rtt = 999.0
        m_loss = LOSS_RE.search(p_out)
        if m_loss:
            loss = float(m_loss.group(1))
        m_rtt = RTT_RE.search(p_out)
        if m_rtt and loss < 100.0:
            rtt = float(m_rtt.group(1))

        # 2. Live 2-second iperf3 throughput check (retry up to 3x if server busy with exporter)
        mbps = 0.0
        if loss < 100.0:
            for _ in range(3):
                i_code, i_out = self._exec(
                    "aegis-ue-1",
                    ["timeout", "6", "iperf3", "-c", SINK_IP, "-t", "2", "-J", "--connect-timeout", "1500"],
                    timeout_s=7.0,
                )
                if i_code == 0 and i_out.strip().startswith("{"):
                    try:
                        data = json.loads(i_out)
                        bps = data.get("end", {}).get("sum_received", {}).get("bits_per_second", 0.0)
                        mbps = round(float(bps) / 1e6, 2)
                        if mbps > 0.0:
                            break
                    except Exception:
                        pass
                time.sleep(1.2)

        reasons = []
        if loss > self.max_loss_pct:
            reasons.append(f"loss={loss}% > {self.max_loss_pct}%")
        if rtt > self.max_rtt_ms:
            reasons.append(f"rtt={rtt}ms > {self.max_rtt_ms}ms")
        if mbps < self.min_throughput_mbps:
            reasons.append(f"throughput={mbps}Mbps < {self.min_throughput_mbps}Mbps")

        passed = len(reasons) == 0
        reason = "QoE verified healthy" if passed else "; ".join(reasons)
        return QoEResult(loss_pct=loss, rtt_ms=rtt, throughput_mbps=mbps, active_upf=active_upf, passed=passed, reason=reason)
