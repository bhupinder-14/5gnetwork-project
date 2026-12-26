# Aegis5G Benchmark Summary (`v1_live_suite`)

Executed **15 live trials** (5 deterministic fault scenarios × 3 operating modes) against containerized Open5GS v2.8.0 + UERANSIM.

## Mode Comparison (Aggregated)

| Mode | Avg MTTD (s) | Avg MTTR (s) | Alert Compression | Top-1 RCA Accuracy | False Remediations | Total Flaps | Mean Packet Loss (%) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `static_detect_only` | 1.58 | N/A (manual) | 1.00x (14 -> 14) | 40.0% | 0 | 0 | 32.5% |
| `aegis5g` | 5.30 | 18.09 | 2.80x (14 -> 5) | 100.0% | 0 | 0 | 21.5% |
| `uncorrelated_restart` | 1.40 | 11.69 | 1.00x (42 -> 42) | 60.0% | 7 | 26 | 14.8% |

## Per-Trial Breakdown

| Mode | Scenario | Fault | Target | MTTD (s) | MTTR (s) | Raw -> Inc | Compression | Top-1 | False Rem. | Flaps | Loss (%) |
|---|---|---|---|---:|---:|---|---:|---|---:|---:|---:|
| `static_detect_only` | `s1_upf1_crash` | `UPF_CRASH` | `upf-1` | 0.98 | N/A | 4 -> 4 | 1.00x | NO | 0 | 0 | 75.0% |
| `static_detect_only` | `s2_link_n3_severe` | `LINK_IMPAIRMENT` | `link-n3` | 0.98 | N/A | 2 -> 2 | 1.00x | NO | 0 | 0 | 0.0% |
| `static_detect_only` | `s3_amf_stall` | `NF_STALL` | `amf` | 3.21 | N/A | 2 -> 2 | 1.00x | YES | 0 | 0 | 0.0% |
| `static_detect_only` | `s4_smf_stall` | `NF_STALL` | `smf` | 1.41 | N/A | 2 -> 2 | 1.00x | YES | 0 | 0 | 0.0% |
| `static_detect_only` | `s5_upf1_crash_repeat` | `UPF_CRASH` | `upf-1` | 1.31 | N/A | 4 -> 4 | 1.00x | NO | 0 | 0 | 87.5% |
| `aegis5g` | `s1_upf1_crash` | `UPF_CRASH` | `upf-1` | 4.51 | 16.41 | 4 -> 1 | 4.00x | YES | 0 | 0 | 50.0% |
| `aegis5g` | `s2_link_n3_severe` | `LINK_IMPAIRMENT` | `link-n3` | 6.98 | 20.24 | 2 -> 1 | 2.00x | YES | 0 | 0 | 9.1% |
| `aegis5g` | `s3_amf_stall` | `NF_STALL` | `amf` | 5.11 | 18.35 | 2 -> 1 | 2.00x | YES | 0 | 0 | 0.0% |
| `aegis5g` | `s4_smf_stall` | `NF_STALL` | `smf` | 5.09 | 16.89 | 2 -> 1 | 2.00x | YES | 0 | 0 | 0.0% |
| `aegis5g` | `s5_upf1_crash_repeat` | `UPF_CRASH` | `upf-1` | 4.79 | 18.54 | 4 -> 1 | 4.00x | YES | 0 | 0 | 48.5% |
| `uncorrelated_restart` | `s1_upf1_crash` | `UPF_CRASH` | `upf-1` | 2.64 | 16.88 | 13 -> 13 | 1.00x | NO | 3 | 9 | 14.8% |
| `uncorrelated_restart` | `s2_link_n3_severe` | `LINK_IMPAIRMENT` | `link-n3` | 1.08 | 1.24 | 1 -> 1 | 1.00x | YES | 0 | 0 | 3.7% |
| `uncorrelated_restart` | `s3_amf_stall` | `NF_STALL` | `amf` | 1.66 | N/A | 5 -> 5 | 1.00x | YES | 0 | 3 | 0.0% |
| `uncorrelated_restart` | `s4_smf_stall` | `NF_STALL` | `smf` | 0.94 | N/A | 14 -> 14 | 1.00x | NO | 4 | 6 | 55.6% |
| `uncorrelated_restart` | `s5_upf1_crash_repeat` | `UPF_CRASH` | `upf-1` | 0.69 | 16.94 | 9 -> 9 | 1.00x | YES | 0 | 8 | 0.0% |
