#!/usr/bin/env bash
set -euo pipefail

API="http://localhost:8080"

echo "=== [t=0s] Aegis5G Healthy Baseline (UPF-1 active) ==="
curl -s "${API}/health/ready" | python3 -m json.tool
sleep 4

echo ""
echo "=== [t=4s] Injecting UPF_CRASH (SIGKILL aegis-upf-1) ==="
curl -s -X POST "${API}/api/v1/faults/inject" \
  -H "Content-Type: application/json" \
  -d '{"fault_type":"UPF_CRASH","target":"upf-1","run_id":"live_demo"}' | python3 -m json.tool

echo ""
echo "=== Watching Autonomous Detection -> NetworkX RCA -> UPF-2 Failover -> QoE Verification ==="
for i in $(seq 1 8); do
  sleep 3
  curl -s "${API}/api/v1/incidents?limit=1" | python3 -c "
import sys, json
rows = json.load(sys.stdin)
if not rows:
    print('  waiting for EWMA soak...')
else:
    r = rows[0]
    print(f\"  [t+{i*3:>2}s] root={r['root_cause_node']} class={r['suspected_fault_class']} state={r['state']} raw={r['raw_alert_count']} suppressed={r['suppressed_count']} mttr={r['mttr_seconds']}s\")
"
done

echo ""
echo "=== Latest Incident Full Evidence Chain ==="
INC_ID=$(curl -s "${API}/api/v1/incidents?limit=1" | python3 -c "import sys,json; print(json.load(sys.stdin)[0]['id'])")
curl -s "${API}/api/v1/incidents/${INC_ID}" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print('Causal Chain :', d['causal_chain_text'])
print('State        :', d['state'], '| MTTR:', d['mttr_seconds'], 's')
for a in d['remediation_actions']:
    print('Action       :', a['playbook_name'], '->', a['status'], '| Post-QoE:', a['post_qoe'])
"
