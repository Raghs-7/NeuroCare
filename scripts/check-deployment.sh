#!/usr/bin/env bash
# Offline rendering apart from kubeconform fetching public Kubernetes schemas.
set -euo pipefail
cd "$(dirname "$0")/.."
export OPD_DATABASE_URL=unused OPD_MIGRATION_URL=unused OPD_METRICS_PASSWORD=unused
docker compose config --quiet
hybrid=(docker compose -f compose.yaml -f infra/compose.hybrid.yaml)
"${hybrid[@]}" config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
assert set(services) == {"backend", "frontend", "speech", "migrate", "worker"}
env = services["backend"]["environment"]
assert env["OPD_LOCAL_ONLY"] == env["OPD_STRUCTURED_INFERENCE"] == env["OPD_REQUIRE_DB_TLS"] == "true"
assert env["OPD_OLLAMA_URL"] == "http://10.77.0.2:11435"
assert env["OPD_OUTBOX_MODE"] == services["worker"]["environment"]["OPD_OUTBOX_MODE"] == "direct"
assert "OPD_DOCTOR_PASSWORD" not in env
assert services["frontend"]["ports"][0]["host_ip"] == "127.0.0.1"
'
"${hybrid[@]}" -f infra/compose.metrics.yaml config --quiet
for profile in single-node kafka-lab shared; do
    echo "Validating $profile"
    ./scripts/k8s-release.sh render "$profile" |
        kubeconform -strict -summary -kubernetes-version 1.34.0
done
