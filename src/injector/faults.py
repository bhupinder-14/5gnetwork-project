import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime, timezone
from typing import Any
import docker
from docker.errors import NotFound, APIError

from src.db.models import FaultInjection
from src.db.session import get_session, init_db

# Strict allowlists — never interpolate arbitrary strings into container/shell calls
ALLOWLIST_NODES: dict[str, str] = {
    "upf-1": "aegis-upf-1",
    "upf-2": "aegis-upf-2",
    "amf": "aegis-amf",
    "smf": "aegis-smf",
    "gnb-1": "aegis-gnb-1",
    "ue-1": "aegis-ue-1",
    "egress-sink": "aegis-egress-sink",
}

ALLOWLIST_LINKS: dict[str, tuple[str, str]] = {
    # link_name: (container_name, interface_name)
    "link-n3": ("aegis-upf-1", "ogstun"),
    "link-egress": ("aegis-egress-sink", "eth0"),
}

ALLOWLIST_STALL_NODES = {"amf", "smf"}
ALLOWLIST_CRASH_NODES = {"upf-1", "upf-2"}


def _exec_with_timeout(container, cmd: list[str], timeout_s: float = 4.0) -> tuple[int, str]:
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(container.exec_run, cmd, demux=False)
        try:
            exit_code, output = fut.result(timeout=timeout_s)
            text = output.decode("utf-8", errors="replace").strip() if output else ""
            return exit_code, text
        except FuturesTimeout:
            return 124, f"Timed out after {timeout_s}s running {cmd}"


class FaultInjector:
    def __init__(self) -> None:
        self.client = docker.from_env(timeout=5)
        init_db()

    def _record_start(
        self, fault_type: str, target_node: str, params: dict[str, Any], run_id: str | None = None
    ) -> int:
        with get_session() as db:
            row = FaultInjection(
                run_id=run_id,
                fault_type=fault_type,
                target_node=target_node,
                params_json=params,
                started_at=datetime.now(timezone.utc),
            )
            db.add(row)
            db.flush()
            return row.id

    def _close_open_faults(self, target_node: str | None = None) -> int:
        now = datetime.now(timezone.utc)
        with get_session() as db:
            q = db.query(FaultInjection).filter(FaultInjection.ended_at.is_(None))
            if target_node:
                q = q.filter(FaultInjection.target_node == target_node)
            rows = q.all()
            for r in rows:
                r.ended_at = now
            return len(rows)

    def inject_link_impairment(
        self,
        link: str = "link-n3",
        delay_ms: int = 180,
        jitter_ms: int = 20,
        loss_pct: float = 15.0,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        if link not in ALLOWLIST_LINKS:
            raise ValueError(f"Link '{link}' not in allowlist: {list(ALLOWLIST_LINKS)}")
        if not (0 <= delay_ms <= 2000 and 0 <= jitter_ms <= 500 and 0.0 <= loss_pct <= 100.0):
            raise ValueError("Impairment parameters out of safe bounds")

        container_name, iface = ALLOWLIST_LINKS[link]
        container = self.client.containers.get(container_name)
        container.reload()
        if container.status != "running":
            raise RuntimeError(f"Cannot impair {link}: container {container_name} is {container.status}")

        cmd = [
            "tc", "qdisc", "replace", "dev", iface, "root", "netem",
            "delay", f"{int(delay_ms)}ms", f"{int(jitter_ms)}ms", "distribution", "normal",
            "loss", f"{float(loss_pct)}%",
        ]
        code, out = _exec_with_timeout(container, cmd, timeout_s=4.0)
        if code != 0:
            raise RuntimeError(f"tc netem failed on {container_name}:{iface} (exit={code}): {out}")

        params = {"iface": iface, "delay_ms": delay_ms, "jitter_ms": jitter_ms, "loss_pct": loss_pct}
        fault_id = self._record_start("LINK_IMPAIRMENT", link, params, run_id=run_id)
        return {"fault_id": fault_id, "fault_type": "LINK_IMPAIRMENT", "target": link, "params": params}

    def clear_link_impairment(self, link: str = "link-n3") -> dict[str, Any]:
        if link not in ALLOWLIST_LINKS:
            raise ValueError(f"Link '{link}' not in allowlist")
        container_name, iface = ALLOWLIST_LINKS[link]
        try:
            container = self.client.containers.get(container_name)
            container.reload()
            if container.status == "running":
                _exec_with_timeout(container, ["tc", "qdisc", "del", "dev", iface, "root"], timeout_s=3.0)
        except (NotFound, APIError):
            pass
        closed = self._close_open_faults(target_node=link)
        return {"cleared": link, "closed_records": closed}

    def inject_upf_crash(self, target: str = "upf-1", run_id: str | None = None) -> dict[str, Any]:
        if target not in ALLOWLIST_CRASH_NODES:
            raise ValueError(f"Crash target '{target}' not in allowlist: {sorted(ALLOWLIST_CRASH_NODES)}")
        container_name = ALLOWLIST_NODES[target]
        container = self.client.containers.get(container_name)
        container.reload()
        if container.status == "paused":
            container.unpause()
        if container.status == "running":
            container.kill(signal="SIGKILL")
        params = {"signal": "SIGKILL", "container": container_name}
        fault_id = self._record_start("UPF_CRASH", target, params, run_id=run_id)
        return {"fault_id": fault_id, "fault_type": "UPF_CRASH", "target": target, "params": params}

    def inject_nf_stall(
        self, target: str = "amf", mode: str = "pause", cpus: float = 0.05, run_id: str | None = None
    ) -> dict[str, Any]:
        if target not in ALLOWLIST_STALL_NODES:
            raise ValueError(f"Stall target '{target}' not in allowlist: {sorted(ALLOWLIST_STALL_NODES)}")
        if mode not in {"pause", "throttle"}:
            raise ValueError("Stall mode must be 'pause' or 'throttle'")

        container_name = ALLOWLIST_NODES[target]
        container = self.client.containers.get(container_name)
        container.reload()

        if mode == "pause":
            if container.status == "running":
                container.pause()
            params = {"mode": "pause", "container": container_name}
        else:
            cpu_period = 100_000
            cpu_quota = max(int(cpus * cpu_period), 5_000)
            container.update(cpu_period=cpu_period, cpu_quota=cpu_quota)
            params = {"mode": "throttle", "cpus": cpus, "container": container_name}

        fault_id = self._record_start("NF_STALL", target, params, run_id=run_id)
        return {"fault_id": fault_id, "fault_type": "NF_STALL", "target": target, "params": params}

    def reset_all(self, restore_primary_upf: bool = True) -> dict[str, Any]:
        actions: list[str] = []

        # 1. Unpause / start / unthrottle all allowlisted containers
        for node, cname in ALLOWLIST_NODES.items():
            try:
                c = self.client.containers.get(cname)
                c.reload()
                if c.status == "paused":
                    c.unpause()
                    actions.append(f"unpaused:{node}")
                elif c.status != "running":
                    c.start()
                    actions.append(f"started:{node}")
                # Reset CPU throttle only if a quota was applied
                if (c.attrs.get("HostConfig") or {}).get("CpuQuota", 0) > 0:
                    c.update(cpu_period=100_000, cpu_quota=-1)
            except (NotFound, APIError) as exc:
                actions.append(f"warn:{node}:{exc}")

        # 2. Clear tc netem qdiscs on all allowlisted links
        for link, (cname, iface) in ALLOWLIST_LINKS.items():
            try:
                c = self.client.containers.get(cname)
                c.reload()
                if c.status == "running":
                    _exec_with_timeout(c, ["tc", "qdisc", "del", "dev", iface, "root"], timeout_s=3.0)
                    actions.append(f"cleared_tc:{link}")
            except (NotFound, APIError):
                pass

        # 3. Restore UE primary path (internet -> upf-1) if requested
        if restore_primary_upf:
            if any(a.startswith("started:upf-1") for a in actions):
                time.sleep(10)  # allow SMF PFCP re-association to upf-1
            try:
                ue = self.client.containers.get("aegis-ue-1")
                ue.reload()
                if ue.status == "running":
                    code, out = _exec_with_timeout(
                        ue, ["/ueransim/switch-upf.sh", "internet"], timeout_s=25.0
                    )
                    actions.append(f"ue_primary(exit={code}):{out}")
                    # Verify data-plane ping; if AMF/SMF was restarted and dropped NGAP, recycle RAN cleanly
                    p_code, _ = _exec_with_timeout(
                        ue, ["timeout", "3", "ping", "-c", "2", "-W", "1", "10.54.1.50"], timeout_s=4.0
                    )
                    if code != 0 or p_code != 0:
                        sink = self.client.containers.get("aegis-egress-sink")
                        sink.reload()
                        if sink.status != "running":
                            sink.start()
                            actions.append("started:egress-sink")
                        gnb = self.client.containers.get("aegis-gnb-1")
                        gnb.restart(timeout=5)
                        time.sleep(9)
                        ue.restart(timeout=5)
                        time.sleep(10)
                        actions.append("recycled_ran_after_cp_restart")
            except (NotFound, APIError) as exc:
                actions.append(f"warn:ue-1:{exc}")

        closed = self._close_open_faults()
        return {"status": "reset_complete", "closed_fault_records": closed, "actions": actions}
