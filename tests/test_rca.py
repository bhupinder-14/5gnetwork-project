from datetime import datetime, timedelta, timezone
from src.detector.ewma import AlertEvent
from src.rca.correlator import RCACorrelator


def _alert(node: str, metric: str, val: float, offset_s: float = 0.0, polarity: str = "high") -> AlertEvent:
    t0 = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
    return AlertEvent(
        node=node,
        metric_name=metric,
        polarity=polarity,
        observed_value=val,
        z_score=8.0,
        detector_mode="ewma",
        fired_at=t0 + timedelta(seconds=offset_s),
    )


def test_rca_collapses_upf1_crash_alarm_storm():
    # Simulated alarm storm when upf-1 dies: upf-1 down + link-n3 100% loss + RTT 999 + UE throughput 0 + SMF PFCP errors
    alerts = [
        _alert("upf-1", "aegis5g_nf_up", 0.0, offset_s=0.0, polarity="low"),
        _alert("link-n3", "aegis5g_link_loss_pct", 100.0, offset_s=1.0),
        _alert("link-n3", "aegis5g_link_rtt_ms", 999.0, offset_s=1.0),
        _alert("ue-1", "aegis5g_ue_throughput_mbps", 0.0, offset_s=2.0, polarity="low"),
        _alert("smf", "aegis5g_pfcp_error_delta", 5.0, offset_s=3.0),
    ]
    incidents = RCACorrelator().correlate(alerts, active_upf="upf-1")
    assert len(incidents) == 1
    inc = incidents[0]
    assert inc.root_cause_node == "upf-1"
    assert inc.suspected_fault_class == "UPF_CRASH"
    assert inc.raw_alert_count == 5
    assert inc.suppressed_count == 4


def test_rca_identifies_link_n3_impairment_without_blaming_upf1():
    # When link-n3 is impaired, upf-1 is healthy (no alert on upf-1)
    alerts = [
        _alert("link-n3", "aegis5g_link_rtt_ms", 190.0, offset_s=0.0),
        _alert("link-n3", "aegis5g_link_loss_pct", 20.0, offset_s=0.0),
        _alert("ue-1", "aegis5g_ue_throughput_mbps", 1.2, offset_s=2.0, polarity="low"),
    ]
    incidents = RCACorrelator().correlate(alerts, active_upf="upf-1")
    assert len(incidents) == 1
    assert incidents[0].root_cause_node == "link-n3"
    assert incidents[0].suspected_fault_class == "LINK_IMPAIRMENT"
    assert incidents[0].suppressed_count == 2


def test_rca_identifies_amf_stall():
    alerts = [
        _alert("amf", "aegis5g_nf_up", 0.0, offset_s=0.0, polarity="low"),
        _alert("amf", "aegis5g_nf_paused", 1.0, offset_s=0.0, polarity="high"),
        _alert("ue-1", "aegis5g_ue_registered", 0.0, offset_s=3.0, polarity="low"),
    ]
    incidents = RCACorrelator().correlate(alerts, active_upf="upf-1")
    assert len(incidents) == 1
    assert incidents[0].root_cause_node == "amf"
    assert incidents[0].suspected_fault_class == "NF_STALL"
    assert incidents[0].suppressed_count == 2


def test_rca_identifies_smf_stall():
    alerts = [
        _alert("smf", "aegis5g_nf_up", 0.0, offset_s=0.0, polarity="low"),
        _alert("smf", "aegis5g_nf_paused", 1.0, offset_s=0.0, polarity="high"),
    ]
    incidents = RCACorrelator().correlate(alerts, active_upf="upf-1")
    assert len(incidents) == 1
    assert incidents[0].root_cause_node == "smf"
    assert incidents[0].suspected_fault_class == "NF_STALL"
