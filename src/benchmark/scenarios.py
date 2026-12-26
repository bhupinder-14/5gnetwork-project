from dataclasses import dataclass, field


@dataclass(frozen=True)
class BenchmarkScenario:
    scenario_id: str
    fault_type: str       # UPF_CRASH | LINK_IMPAIRMENT | NF_STALL
    target_node: str      # upf-1 | link-n3 | amf | smf
    params: dict = field(default_factory=dict)
    max_wait_s: int = 35
    description: str = ""


V1_SCENARIOS: list[BenchmarkScenario] = [
    BenchmarkScenario(
        scenario_id="s1_upf1_crash",
        fault_type="UPF_CRASH",
        target_node="upf-1",
        params={},
        max_wait_s=45,
        description="Hard SIGKILL crash of primary UPF-1 (expected: failover to UPF-2)",
    ),
    BenchmarkScenario(
        scenario_id="s2_link_n3_severe",
        fault_type="LINK_IMPAIRMENT",
        target_node="link-n3",
        params={"delay_ms": 180, "jitter_ms": 20, "loss_pct": 15.0},
        max_wait_s=45,
        description="Severe N3 link impairment via tc/netem (180ms +/-20ms, 15% loss)",
    ),
    BenchmarkScenario(
        scenario_id="s3_amf_stall",
        fault_type="NF_STALL",
        target_node="amf",
        params={"mode": "pause"},
        max_wait_s=30,
        description="AMF control-plane freeze via docker pause",
    ),
    BenchmarkScenario(
        scenario_id="s4_smf_stall",
        fault_type="NF_STALL",
        target_node="smf",
        params={"mode": "pause"},
        max_wait_s=30,
        description="SMF control-plane freeze via docker pause",
    ),
    BenchmarkScenario(
        scenario_id="s5_upf1_crash_repeat",
        fault_type="UPF_CRASH",
        target_node="upf-1",
        params={},
        max_wait_s=45,
        description="Repeat UPF-1 hard crash validating repeatable failover & low MTTR",
    ),
]

BENCHMARK_MODES = [
    ("static_detect_only", "static_detect_only"),
    ("aegis5g", "active"),
    ("uncorrelated_restart", "uncorrelated_restart"),
]
