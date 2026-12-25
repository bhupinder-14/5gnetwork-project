from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import sqrt
from typing import Literal

Polarity = Literal["high", "low"]


@dataclass
class AlertEvent:
    node: str
    metric_name: str
    polarity: Polarity
    observed_value: float
    z_score: float
    detector_mode: str
    fired_at: datetime
    is_active: bool = True


@dataclass
class MetricSpec:
    stream_key: str
    node: str
    metric_name: str
    polarity: Polarity
    sigma_min: float = 0.5
    soak_samples: int = 3
    clear_samples: int = 3
    # Optional hard-fault guardrails for discrete/binary or catastrophic values
    hard_low: float | None = None
    hard_high: float | None = None


@dataclass
class EWMAStreamState:
    spec: MetricSpec
    alpha: float = 0.15
    warmup_samples: int = 20
    k_high: float = 3.5
    k_low: float = 1.5

    warmup_buf: list[float] = field(default_factory=list)
    mean: float = 0.0
    variance: float = 0.0
    is_armed: bool = False

    is_anomalous: bool = False
    suspect_ticks: int = 0
    clear_ticks: int = 0
    fired_at: datetime | None = None
    last_z_score: float = 0.0

    @property
    def std(self) -> float:
        return max(sqrt(max(self.variance, 0.0)), self.spec.sigma_min)

    def _directional_z(self, value: float) -> float:
        residual = value - self.mean
        z = residual / self.std
        return z if self.spec.polarity == "high" else -z

    def _hard_breach(self, value: float) -> bool:
        if self.spec.hard_low is not None and value <= self.spec.hard_low:
            return True
        if self.spec.hard_high is not None and value >= self.spec.hard_high:
            return True
        return False

    def update(self, value: float, ts: datetime | None = None) -> AlertEvent | None:
        now = ts or datetime.now(timezone.utc)

        # Warm-up phase (or immediate hard-breach detection if an NF is already dead)
        if not self.is_armed:
            if self._hard_breach(value):
                self.suspect_ticks += 1
                self.last_z_score = 10.0
                if self.suspect_ticks >= self.spec.soak_samples:
                    self.is_anomalous = True
                    self.fired_at = self.fired_at or now
                    return AlertEvent(
                        node=self.spec.node,
                        metric_name=self.spec.metric_name,
                        polarity=self.spec.polarity,
                        observed_value=value,
                        z_score=self.last_z_score,
                        detector_mode="ewma",
                        fired_at=self.fired_at,
                    )
                return None

            self.suspect_ticks = 0
            self.warmup_buf.append(value)
            if len(self.warmup_buf) >= self.warmup_samples:
                n = len(self.warmup_buf)
                self.mean = sum(self.warmup_buf) / n
                self.variance = sum((x - self.mean) ** 2 for x in self.warmup_buf) / max(1, n)
                self.is_armed = True
            return None

        z_dir = self._directional_z(value)
        hard_hit = self._hard_breach(value)
        if hard_hit and z_dir < self.k_high:
            z_dir = max(z_dir, self.k_high + 2.0)
        self.last_z_score = round(z_dir, 3)

        if not self.is_anomalous:
            if z_dir > self.k_high or hard_hit:
                self.suspect_ticks += 1
                # Baseline-freeze during suspect ticks so sudden faults don't pull the mean
                if self.suspect_ticks >= self.spec.soak_samples:
                    self.is_anomalous = True
                    self.clear_ticks = 0
                    self.fired_at = now
                    return AlertEvent(
                        node=self.spec.node,
                        metric_name=self.spec.metric_name,
                        polarity=self.spec.polarity,
                        observed_value=value,
                        z_score=self.last_z_score,
                        detector_mode="ewma",
                        fired_at=self.fired_at,
                    )
                return None
            else:
                self.suspect_ticks = 0
                # Healthy tick: update EWMA mean & variance
                prev_mean = self.mean
                self.mean = self.alpha * value + (1.0 - self.alpha) * prev_mean
                self.variance = self.alpha * ((value - prev_mean) ** 2) + (1.0 - self.alpha) * self.variance
                return None
        else:
            # Anomalous state: BASELINE STRICTLY FROZEN (never update mean/variance here)
            if z_dir < self.k_low and not hard_hit:
                self.clear_ticks += 1
                if self.clear_ticks >= self.spec.clear_samples:
                    self.is_anomalous = False
                    self.suspect_ticks = 0
                    self.clear_ticks = 0
                    self.fired_at = None
                    return None
            else:
                self.clear_ticks = 0

            return AlertEvent(
                node=self.spec.node,
                metric_name=self.spec.metric_name,
                polarity=self.spec.polarity,
                observed_value=value,
                z_score=self.last_z_score,
                detector_mode="ewma",
                fired_at=self.fired_at or now,
            )


def default_metric_specs() -> list[MetricSpec]:
    return [
        MetricSpec("nf_up:upf-1", "upf-1", "aegis5g_nf_up", "low", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_low=0.5),
        MetricSpec("nf_up:upf-2", "upf-2", "aegis5g_nf_up", "low", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_low=0.5),
        MetricSpec("nf_up:amf", "amf", "aegis5g_nf_up", "low", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_low=0.5),
        MetricSpec("nf_up:smf", "smf", "aegis5g_nf_up", "low", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_low=0.5),
        MetricSpec("nf_up:gnb-1", "gnb-1", "aegis5g_nf_up", "low", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_low=0.5),
        MetricSpec("nf_up:egress-sink", "egress-sink", "aegis5g_nf_up", "low", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_low=0.5),
        MetricSpec("nf_paused:amf", "amf", "aegis5g_nf_paused", "high", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_high=0.5),
        MetricSpec("nf_paused:smf", "smf", "aegis5g_nf_paused", "high", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_high=0.5),
        MetricSpec("link_rtt:link-n3", "link-n3", "aegis5g_link_rtt_ms", "high", sigma_min=5.0, soak_samples=3, clear_samples=3, hard_high=120.0),
        MetricSpec("link_loss:link-n3", "link-n3", "aegis5g_link_loss_pct", "high", sigma_min=1.0, soak_samples=3, clear_samples=3, hard_high=10.0),
        MetricSpec("ue_throughput:ue-1", "ue-1", "aegis5g_ue_throughput_mbps", "low", sigma_min=5.0, soak_samples=3, clear_samples=3, hard_low=2.0),
        MetricSpec("ue_registered:ue-1", "ue-1", "aegis5g_ue_registered", "low", sigma_min=0.1, soak_samples=2, clear_samples=2, hard_low=0.5),
        MetricSpec("pfcp_error:smf", "smf", "aegis5g_pfcp_error_delta", "high", sigma_min=0.5, soak_samples=2, clear_samples=2, hard_high=3.0),
    ]


class EWMADetector:
    def __init__(
        self,
        specs: list[MetricSpec] | None = None,
        alpha: float = 0.15,
        warmup_samples: int = 20,
        k_high: float = 3.5,
        k_low: float = 1.5,
    ) -> None:
        self.streams: dict[str, EWMAStreamState] = {
            s.stream_key: EWMAStreamState(
                spec=s, alpha=alpha, warmup_samples=warmup_samples, k_high=k_high, k_low=k_low
            )
            for s in (specs or default_metric_specs())
        }

    def ingest(self, metrics: dict[str, float], ts: datetime | None = None) -> list[AlertEvent]:
        active: list[AlertEvent] = []
        now = ts or datetime.now(timezone.utc)
        for key, value in metrics.items():
            stream = self.streams.get(key)
            if stream is None:
                continue
            evt = stream.update(float(value), ts=now)
            if evt is not None:
                active.append(evt)
        return active
