from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from src.controller.types import PlaybookResult
import docker
from docker.errors import APIError, NotFound

from src.injector.faults import ALLOWLIST_LINKS, ALLOWLIST_NODES, ALLOWLIST_STALL_NODES


class PlaybookExecutor:
    """Executes strictly allowlisted 5G self-healing playbooks and rollbacks."""

    def __init__(self) -> None:
        self.client = docker.from_env(timeout=5)

    def _exec(self, container_name: str, cmd: list[str], timeout_s: float) -> tuple[int, str]:
        with ThreadPoolExecutor(max_workers=1) as pool:
            def _run():
                c = self.client.containers.get(container_name)
                c.reload()
                if c.status != "running":
                    return 1, f"status={c.status}"
                code, out = c.exec_run(cmd, demux=False)
                return code, (out.decode("utf-8", errors="replace").strip() if out else "")

            fut = pool.submit(_run)
            try:
                return fut.result(timeout=timeout_s)
            except FuturesTimeout:
                return 124, f"Timed out after {timeout_s}s"
            except (NotFound, APIError) as exc:
                return 1, str(exc)

    def select_playbook(self, node: str, fault_class: str) -> str | None:
        if fault_class in {"UPF_CRASH", "UPF_DEGRADATION"} and node in {"upf-1", "upf-2"}:
            return "upf_failover"
        if fault_class == "NF_STALL" and node in ALLOWLIST_STALL_NODES:
            return "nf_restart_or_unpause"
        if fault_class == "LINK_IMPAIRMENT" and node in ALLOWLIST_LINKS:
            return "link_impairment_recover"
        return None

    def execute(self, playbook_name: str, target_node: str) -> PlaybookResult:
        if playbook_name == "upf_failover":
            return self._upf_failover(failed_upf=target_node)
        if playbook_name == "nf_restart_or_unpause":
            return self._nf_restart_or_unpause(node=target_node)
        if playbook_name == "link_impairment_recover":
            return self._link_impairment_recover(link=target_node)
        return PlaybookResult(playbook_name, False, f"Playbook '{playbook_name}' not allowlisted", {})

    def rollback(self, playbook_name: str, target_node: str, ctx: dict) -> str:
        if playbook_name == "upf_failover":
            prev_dnn = ctx.get("previous_dnn", "internet")
            prev_upf = "upf-1" if prev_dnn == "internet" else "upf-2"
            try:
                c = self.client.containers.get(ALLOWLIST_NODES[prev_upf])
                c.reload()
                if c.status == "running":
                    code, out = self._exec("aegis-ue-1", ["/ueransim/switch-upf.sh", prev_dnn], timeout_s=25.0)
                    return f"Rolled back UE path to {prev_dnn} (exit={code}): {out}"
                return f"Rollback skipped: previous {prev_upf} is {c.status}; escalating"
            except Exception as exc:
                return f"Rollback check failed: {exc}"
        if playbook_name == "nf_restart_or_unpause":
            return f"NF {target_node} failed post-recovery check; no state rollback applicable, escalating"
        if playbook_name == "link_impairment_recover":
            return f"Link {target_node} remained degraded after tc reset; escalating"
        return "No rollback handler"

    def _upf_failover(self, failed_upf: str) -> PlaybookResult:
        if failed_upf == "upf-1":
            target_dnn, backup_upf, prev_dnn = "internet-bkp", "upf-2", "internet"
        elif failed_upf == "upf-2":
            target_dnn, backup_upf, prev_dnn = "internet", "upf-1", "internet-bkp"
        else:
            return PlaybookResult("upf_failover", False, f"Invalid UPF target: {failed_upf}", {})

        # Verify backup UPF is actually running before failing over
        try:
            bkp = self.client.containers.get(ALLOWLIST_NODES[backup_upf])
            bkp.reload()
            if bkp.status != "running":
                return PlaybookResult(
                    "upf_failover", False,
                    f"Backup {backup_upf} is {bkp.status}; cannot failover",
                    {"previous_dnn": prev_dnn},
                )
        except Exception as exc:
            return PlaybookResult("upf_failover", False, f"Backup inspect failed: {exc}", {"previous_dnn": prev_dnn})

        code, out = self._exec("aegis-ue-1", ["/ueransim/switch-upf.sh", target_dnn], timeout_s=30.0)
        ok = code == 0 and "SWITCHED" in out
        return PlaybookResult(
            playbook_name="upf_failover",
            success=ok,
            details=f"Failover {failed_upf} -> {backup_upf} ({target_dnn}), exit={code}: {out}",
            rollback_context={"previous_dnn": prev_dnn, "target_dnn": target_dnn},
        )

    def _nf_restart_or_unpause(self, node: str) -> PlaybookResult:
        if node not in ALLOWLIST_STALL_NODES:
            return PlaybookResult("nf_restart_or_unpause", False, f"Node '{node}' not in stall allowlist", {})
        cname = ALLOWLIST_NODES[node]
        try:
            c = self.client.containers.get(cname)
            c.reload()
            if c.status == "paused":
                c.unpause()
                return PlaybookResult("nf_restart_or_unpause", True, f"Unpaused {cname}", {"action": "unpause"})
            if (c.attrs.get("HostConfig") or {}).get("CpuQuota", 0) > 0:
                c.update(cpu_period=100_000, cpu_quota=-1)
                return PlaybookResult("nf_restart_or_unpause", True, f"Removed CPU throttle on {cname}", {"action": "unthrottle"})
            c.restart(timeout=5)
            return PlaybookResult("nf_restart_or_unpause", True, f"Gracefully restarted {cname}", {"action": "restart"})
        except Exception as exc:
            return PlaybookResult("nf_restart_or_unpause", False, f"Failed recovering {cname}: {exc}", {})

    def _link_impairment_recover(self, link: str) -> PlaybookResult:
        if link not in ALLOWLIST_LINKS:
            return PlaybookResult("link_impairment_recover", False, f"Link '{link}' not allowlisted", {})
        cname, iface = ALLOWLIST_LINKS[link]
        code, out = self._exec(cname, ["tc", "qdisc", "del", "dev", iface, "root"], timeout_s=4.0)
        # Note: tc returns exit=2 if qdisc was already cleared (No such file or directory)
        ok = code == 0 or "No such file" in out or "Cannot delete qdisc" in out
        return PlaybookResult(
            playbook_name="link_impairment_recover",
            success=ok,
            details=f"Cleared netem qdisc on {cname}:{iface} (exit={code}): {out or 'ok'}",
            rollback_context={"link": link, "iface": iface},
        )
