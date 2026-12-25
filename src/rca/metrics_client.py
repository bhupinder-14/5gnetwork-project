import re
import httpx

METRIC_LINE_RE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)')
LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="([^"]*)"')


def fetch_exporter_snapshot(exporter_url: str = "http://aegis-exporter:9100/metrics") -> tuple[dict[str, float], str]:
    """Parses live Prometheus text metrics into detector stream keys + active_upf."""
    resp = httpx.get(exporter_url, timeout=2.0)
    resp.raise_for_status()

    metrics: dict[str, float] = {}
    active_upf = "upf-1"
    tp_by_upf: dict[str, float] = {}

    for line in resp.text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = METRIC_LINE_RE.match(line)
        if not m:
            continue
        name, raw_labels, raw_val = m.groups()
        val = float(raw_val)
        labels = dict(LABEL_RE.findall(raw_labels or ""))

        if name == "aegis5g_nf_up" and "node" in labels:
            metrics[f"nf_up:{labels['node']}"] = val
        elif name == "aegis5g_nf_paused" and "node" in labels:
            metrics[f"nf_paused:{labels['node']}"] = val
        elif name == "aegis5g_link_rtt_ms" and labels.get("link") == "link-n3":
            metrics["link_rtt:link-n3"] = val
        elif name == "aegis5g_link_loss_pct" and labels.get("link") == "link-n3":
            metrics["link_loss:link-n3"] = val
        elif name == "aegis5g_ue_registered" and labels.get("ue") == "ue-1":
            metrics["ue_registered:ue-1"] = val
        elif name == "aegis5g_pfcp_error_delta" and labels.get("node") == "smf":
            metrics["pfcp_error:smf"] = val
        elif name == "aegis5g_active_upf" and val == 1.0 and "upf" in labels:
            active_upf = labels["upf"]
        elif name == "aegis5g_ue_throughput_mbps" and "upf" in labels:
            tp_by_upf[labels["upf"]] = val

    if active_upf in tp_by_upf:
        metrics["ue_throughput:ue-1"] = tp_by_upf[active_upf]
    elif tp_by_upf:
        metrics["ue_throughput:ue-1"] = max(tp_by_upf.values())

    return metrics, active_upf
