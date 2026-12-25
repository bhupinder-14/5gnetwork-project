from datetime import datetime, timedelta, timezone
from src.detector.ewma import EWMADetector, EWMAStreamState, MetricSpec
from src.detector.static_baseline import StaticThresholdDetector


def test_ewma_baseline_freeze_during_sustained_outage():
    spec = MetricSpec("link_rtt:link-n3", "link-n3", "aegis5g_link_rtt_ms", "high", sigma_min=2.0, soak_samples=3, clear_samples=3, hard_high=120.0)
    stream = EWMAStreamState(spec=spec, alpha=0.2, warmup_samples=20, k_high=3.5, k_low=1.5)
    t0 = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)

    # 20 healthy ticks around 3.0 ms
    for i in range(20):
        assert stream.update(3.0 + (i % 3) * 0.2, ts=t0 + timedelta(seconds=2 * i)) is None
    assert stream.is_armed
    frozen_mean = stream.mean
    frozen_var = stream.variance

    # Sustained 180 ms impairment for 60 consecutive ticks must NEVER drift baseline or self-clear
    alerts = []
    for i in range(60):
        evt = stream.update(180.0, ts=t0 + timedelta(seconds=40 + 2 * i))
        if evt:
            alerts.append(evt)

    assert stream.is_anomalous is True
    assert len(alerts) == 58  # first 2 ticks soak, ticks 3..60 alert
    assert stream.mean == frozen_mean
    assert stream.variance == frozen_var


def test_ewma_ignores_single_transient_spike_due_to_soak():
    spec = MetricSpec("link_rtt:link-n3", "link-n3", "aegis5g_link_rtt_ms", "high", sigma_min=2.0, soak_samples=3, clear_samples=3)
    stream = EWMAStreamState(spec=spec, warmup_samples=10, k_high=3.5, k_low=1.5)
    for _ in range(10):
        stream.update(4.0)

    # 1-tick transient spike should NOT trigger anomaly
    assert stream.update(250.0) is None
    assert stream.is_anomalous is False
    # Returns to normal immediately
    assert stream.update(4.1) is None
    assert stream.suspect_ticks == 0


def test_ewma_hysteresis_requires_k_low_to_clear():
    spec = MetricSpec("link_rtt:link-n3", "link-n3", "aegis5g_link_rtt_ms", "high", sigma_min=5.0, soak_samples=2, clear_samples=2)
    stream = EWMAStreamState(spec=spec, warmup_samples=10, k_high=3.5, k_low=1.5)
    for _ in range(10):
        stream.update(5.0)

    # Trigger anomaly (z = (40-5)/5 = 7.0 > 3.5)
    assert stream.update(40.0) is None
    assert stream.update(40.0) is not None
    assert stream.is_anomalous is True

    # Drops to 18.0 -> z = (18-5)/5 = 2.6 (between k_low=1.5 and k_high=3.5): MUST STAY ANOMALOUS
    assert stream.update(18.0) is not None
    assert stream.update(18.0) is not None
    assert stream.is_anomalous is True

    # Drops to 6.0 -> z = 0.2 < 1.5 for 2 ticks: clears cleanly
    assert stream.update(6.0) is not None  # clear tick 1
    assert stream.update(6.0) is None      # clear tick 2 -> cleared
    assert stream.is_anomalous is False


def test_static_detector_fires_without_soak():
    det = StaticThresholdDetector()
    alerts = det.ingest({"link_rtt:link-n3": 150.0, "nf_up:upf-1": 0.0, "ue_throughput:ue-1": 0.0})
    assert len(alerts) == 3
    assert {a.node for a in alerts} == {"link-n3", "upf-1", "ue-1"}
