from src.rf_sim.channel import (
    CellRFState,
    compute_cell_rf,
    recommend_serving_gnb,
    rf_to_tc_profile,
)


def test_healthy_cell_produces_good_rf_and_zero_tc_impairment():
    g1 = CellRFState(gnb_id="gnb-1", distance_m=50.0, prb_util_pct=20.0)
    rf = compute_cell_rf(g1)
    assert -80.0 < rf.rsrp_dbm < -55.0
    assert rf.sinr_db >= 15.0
    assert -10.0 <= rf.rsrq_db <= -3.0

    tc = rf_to_tc_profile(rf)
    assert tc.is_degraded is False
    assert tc.delay_ms == 0
    assert tc.loss_pct == 0.0
    assert tc.rate_mbps is None


def test_rf_fade_triggers_severe_tc_shaping():
    g1 = CellRFState(gnb_id="gnb-1", distance_m=50.0, prb_util_pct=25.0, extra_attenuation_db=42.0)
    rf = compute_cell_rf(g1)
    assert rf.rsrp_dbm < -100.0
    assert rf.sinr_db < 0.0

    tc = rf_to_tc_profile(rf)
    assert tc.is_degraded is True
    assert "low_sinr" in tc.reason
    assert tc.delay_ms >= 60
    assert tc.loss_pct >= 10.0
    assert tc.rate_mbps is not None and tc.rate_mbps <= 6.0


def test_prb_congestion_triggers_queue_delay_and_rate_cap():
    g1 = CellRFState(gnb_id="gnb-1", distance_m=50.0, prb_util_pct=95.0)
    rf = compute_cell_rf(g1)
    tc = rf_to_tc_profile(rf)
    assert tc.is_degraded is True
    assert "high_prb" in tc.reason
    assert tc.delay_ms >= 50
    assert tc.loss_pct >= 5.0
    assert tc.rate_mbps is not None and tc.rate_mbps <= 8.0


def test_handover_offloads_congested_gnb1_to_healthy_gnb2():
    g1_rf = compute_cell_rf(CellRFState("gnb-1", distance_m=60.0, prb_util_pct=95.0))
    g2_rf = compute_cell_rf(CellRFState("gnb-2", distance_m=120.0, prb_util_pct=25.0))
    target, reason = recommend_serving_gnb(g1_rf, g2_rf)
    assert target == "gnb-2"
    assert "PRB offload" in reason


def test_handover_hysteresis_prevents_ping_pong():
    g1_rf = compute_cell_rf(CellRFState("gnb-1", distance_m=70.0, prb_util_pct=30.0))
    g2_rf = compute_cell_rf(CellRFState("gnb-2", distance_m=65.0, prb_util_pct=25.0))
    # Difference is < 3 dB hysteresis -> must stay on gnb-1
    target, reason = recommend_serving_gnb(g1_rf, g2_rf)
    assert target == "gnb-1"
    assert reason == "stay_on_serving"
