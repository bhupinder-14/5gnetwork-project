"""
Modeled 3GPP-inspired 5G NR RF Physics Layer (n78 @ 3.5 GHz).

Explicitly a synthetic RF layer whose outputs (RSRP, RSRQ, SINR, PRB load)
are coupled to real Linux tc (netem + tbf) shaping on active gNB interfaces
so RF fade and cell congestion degrade real iperf3/ping user-plane traffic.
"""

from dataclasses import asdict, dataclass
import math
import random

NOISE_FLOOR_DBM = -105.0
FREQ_GHZ = 3.5
TX_REF_EIRP_DBM = 28.0  # Calibrated per-RE reference power for macro cell RSRP scale


@dataclass
class CellRFState:
    gnb_id: str
    distance_m: float = 60.0
    prb_util_pct: float = 20.0
    extra_attenuation_db: float = 0.0  # Non-zero during injected RF_FADE fault
    up: bool = True


@dataclass
class RFSnapshot:
    gnb_id: str
    rsrp_dbm: float
    rsrq_db: float
    sinr_db: float
    prb_util_pct: float
    distance_m: float
    extra_attenuation_db: float

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TCShapingProfile:
    is_degraded: bool
    reason: str
    delay_ms: int
    jitter_ms: int
    loss_pct: float
    rate_mbps: float | None  # None = unthrottled native speed

    def to_dict(self) -> dict:
        return asdict(self)


def compute_path_loss_db(distance_m: float, freq_ghz: float = FREQ_GHZ) -> float:
    """Simplified 3GPP TR 38.901 Urban Macro (UMa) path loss model."""
    d = max(distance_m, 10.0)
    return 32.4 + 20.0 * math.log10(freq_ghz) + 30.0 * math.log10(d)


def _dbm_to_mw(dbm: float) -> float:
    return 10.0 ** (dbm / 10.0)


def compute_cell_rf(
    cell: CellRFState,
    neighbor: CellRFState | None = None,
    shadowing_std_db: float = 0.0,
    rng: random.Random | None = None,
) -> RFSnapshot:
    """Calculates RSRP (dBm), SINR (dB), and RSRQ (dB) for a UE relative to a gNB."""
    if not cell.up:
        return RFSnapshot(
            gnb_id=cell.gnb_id,
            rsrp_dbm=-140.0,
            rsrq_db=-20.0,
            sinr_db=-10.0,
            prb_util_pct=100.0,
            distance_m=cell.distance_m,
            extra_attenuation_db=cell.extra_attenuation_db,
        )

    shadow = (rng.gauss(0.0, shadowing_std_db) if rng else random.gauss(0.0, shadowing_std_db)) if shadowing_std_db > 0 else 0.0
    pl_db = compute_path_loss_db(cell.distance_m)
    rsrp = TX_REF_EIRP_DBM - pl_db - cell.extra_attenuation_db + shadow
    rsrp = max(-140.0, min(-44.0, rsrp))

    p_sig = _dbm_to_mw(rsrp)
    p_noise = _dbm_to_mw(NOISE_FLOOR_DBM)

    p_interf = 0.0
    if neighbor is not None and neighbor.up:
        n_pl = compute_path_loss_db(neighbor.distance_m)
        n_rsrp = TX_REF_EIRP_DBM - n_pl - neighbor.extra_attenuation_db
        # Inter-cell interference scales with neighbor PRB utilization and 10 dB isolation
        load_factor = max(0.0, min(1.0, neighbor.prb_util_pct / 100.0))
        p_interf = load_factor * _dbm_to_mw(n_rsrp - 10.0)

    sinr = 10.0 * math.log10(p_sig / max(p_noise + p_interf, 1e-18))
    sinr = max(-10.0, min(30.0, sinr))

    # 3GPP TS 38.133 RSRQ reporting range [-20, -3] dB
    prb = max(0.0, min(100.0, cell.prb_util_pct))
    rsrq = -3.0 - (0.08 * prb) - (max(0.0, 15.0 - sinr) * 0.45)
    rsrq = max(-20.0, min(-3.0, rsrq))

    return RFSnapshot(
        gnb_id=cell.gnb_id,
        rsrp_dbm=round(rsrp, 2),
        rsrq_db=round(rsrq, 2),
        sinr_db=round(sinr, 2),
        prb_util_pct=round(prb, 1),
        distance_m=round(cell.distance_m, 1),
        extra_attenuation_db=round(cell.extra_attenuation_db, 1),
    )


def rf_to_tc_profile(rf: RFSnapshot) -> TCShapingProfile:
    """
    Translates RF/RAN metrics into real Linux tc (netem + tbf) parameters.
    Healthy cells remain completely unshaped so native throughput stays intact.
    """
    delay_ms = 0
    jitter_ms = 0
    loss_pct = 0.0
    rate_caps: list[float] = []
    reasons: list[str] = []

    # 1. RF Fade / Low-SINR HARQ retransmission penalty
    if rf.sinr_db < 5.0:
        severity = min(1.0, (5.0 - rf.sinr_db) / 10.0)  # 0.0 at 5dB -> 1.0 at -5dB
        delay_ms += int(40 + severity * 140)
        jitter_ms += int(10 + severity * 25)
        loss_pct += round(5.0 + severity * 20.0, 2)
        rate_caps.append(round(max(1.5, 10.0 - severity * 8.5), 2))
        reasons.append(f"low_sinr({rf.sinr_db}dB)")

    # 2. RAN PRB Congestion queueing penalty
    if rf.prb_util_pct >= 85.0:
        load_sev = min(1.0, (rf.prb_util_pct - 85.0) / 15.0)  # 0.0 at 85% -> 1.0 at 100%
        delay_ms += int(35 + load_sev * 115)
        jitter_ms += int(8 + load_sev * 20)
        loss_pct += round(3.0 + load_sev * 12.0, 2)
        rate_caps.append(round(max(2.0, 12.0 - load_sev * 10.0), 2))
        reasons.append(f"high_prb({rf.prb_util_pct}%)")

    if not reasons:
        return TCShapingProfile(
            is_degraded=False,
            reason="healthy",
            delay_ms=0,
            jitter_ms=0,
            loss_pct=0.0,
            rate_mbps=None,
        )

    return TCShapingProfile(
        is_degraded=True,
        reason="+".join(reasons),
        delay_ms=min(delay_ms, 300),
        jitter_ms=min(jitter_ms, 50),
        loss_pct=min(round(loss_pct, 2), 40.0),
        rate_mbps=min(rate_caps),
    )


def recommend_serving_gnb(
    serving: RFSnapshot,
    candidate: RFSnapshot,
    rsrp_hysteresis_db: float = 3.0,
    prb_congestion_threshold: float = 85.0,
    prb_headroom_margin: float = 20.0,
) -> tuple[str, str]:
    """
    3GPP A3-event & load-balancing handover decision with hysteresis
    to prevent ping-ponging between gnb-1 and gnb-2.
    """
    # Rule 1: Load-balancing offload if serving cell is congested and candidate has clear headroom
    if (
        serving.prb_util_pct >= prb_congestion_threshold
        and candidate.prb_util_pct <= serving.prb_util_pct - prb_headroom_margin
        and candidate.sinr_db >= 5.0
    ):
        return (
            candidate.gnb_id,
            f"PRB offload: {serving.gnb_id}={serving.prb_util_pct}% -> {candidate.gnb_id}={candidate.prb_util_pct}%",
        )

    # Rule 2: RF quality handover (A3 event) if candidate RSRP beats serving by > hysteresis
    if (
        candidate.rsrp_dbm >= serving.rsrp_dbm + rsrp_hysteresis_db
        and candidate.sinr_db > serving.sinr_db
        and candidate.prb_util_pct < prb_congestion_threshold
    ):
        return (
            candidate.gnb_id,
            f"A3 RF handover: {candidate.gnb_id} RSRP {candidate.rsrp_dbm}dBm > {serving.gnb_id} {serving.rsrp_dbm}dBm",
        )

    return serving.gnb_id, "stay_on_serving"
