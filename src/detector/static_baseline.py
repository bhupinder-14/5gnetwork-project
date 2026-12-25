from datetime import datetime, timezone
from src.detector.ewma import AlertEvent

# Naive static rules — no EWMA adaptation, no hysteresis, no soak, no correlation
STATIC_RULES: dict[str, tuple[str, str, str, float]] = {
    # stream_key: (node, metric_name, polarity, threshold)
    "nf_up:upf-1": ("upf-1", "aegis5g_nf_up", "low", 1.0),
    "nf_up:upf-2": ("upf-2", "aegis5g_nf_up", "low", 1.0),
    "nf_up:amf": ("amf", "aegis5g_nf_up", "low", 1.0),
    "nf_up:smf": ("smf", "aegis5g_nf_up", "low", 1.0),
    "nf_up:gnb-1": ("gnb-1", "aegis5g_nf_up", "low", 1.0),
    "nf_up:egress-sink": ("egress-sink", "aegis5g_nf_up", "low", 1.0),
    "nf_paused:amf": ("amf", "aegis5g_nf_paused", "high", 0.5),
    "nf_paused:smf": ("smf", "aegis5g_nf_paused", "high", 0.5),
    "link_rtt:link-n3": ("link-n3", "aegis5g_link_rtt_ms", "high", 100.0),
    "link_loss:link-n3": ("link-n3", "aegis5g_link_loss_pct", "high", 5.0),
    "ue_throughput:ue-1": ("ue-1", "aegis5g_ue_throughput_mbps", "low", 5.0),
    "ue_registered:ue-1": ("ue-1", "aegis5g_ue_registered", "low", 1.0),
    "pfcp_error:smf": ("smf", "aegis5g_pfcp_error_delta", "high", 2.0),
}


class StaticThresholdDetector:
    def ingest(self, metrics: dict[str, float], ts: datetime | None = None) -> list[AlertEvent]:
        now = ts or datetime.now(timezone.utc)
        alerts: list[AlertEvent] = []
        for key, value in metrics.items():
            rule = STATIC_RULES.get(key)
            if not rule:
                continue
            node, metric_name, polarity, threshold = rule
            val = float(value)
            breached = (val > threshold) if polarity == "high" else (val < threshold)
            if breached:
                alerts.append(
                    AlertEvent(
                        node=node,
                        metric_name=metric_name,
                        polarity=polarity,
                        observed_value=val,
                        z_score=0.0,
                        detector_mode="static_baseline",
                        fired_at=now,
                    )
                )
        return alerts
