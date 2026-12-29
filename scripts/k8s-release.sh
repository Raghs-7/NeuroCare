#!/usr/bin/env bash
# Render is offline. Deploy requires an explicit target, release tag and host.
set -euo pipefail
cd "$(dirname "$0")/.."
action=${1:-render}
profile=${2:-single-node}
case "$profile" in single-node|kafka-lab|shared) ;; *) echo "Unknown profile" >&2; exit 2 ;; esac
domain=${OPD_DOMAIN:-opd.example.test}
tag=${OPD_RELEASE:-v1}
[[ $domain =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}$ && $tag =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$ ]] || exit 2
render_release() {
    kubectl kustomize "infra/k8s/overlays/$profile" |
        sed -E "s/opd\.example\.test/$domain/g; s/(image: neurocare-[a-z]+):v1$/\1:$tag/"
}
if [[ $action == render ]]; then
    render_release
    exit
fi
[[ $action == apply && $domain != opd.example.test && -n ${OPD_RELEASE:-} ]] || {
    echo "Use render or supply OPD_DOMAIN and OPD_RELEASE for apply." >&2
    exit 2
}
target=(kubectl --context "${OPD_CONTEXT:?Specify a dedicated K3s context}" -n opd)
manifest=$(mktemp)
trap 'rm -f "$manifest"' EXIT
render_release > "$manifest"
required=(opd-db opd-migration opd-tls)
if [[ $profile != single-node ]]; then required+=(opd-kafka); fi
if [[ $profile == shared ]]; then required+=(opd-redis); fi
"${target[@]}" get secret "${required[@]}" -o name
# Replace only finished preparation jobs. Never interrupt a running migration.
for job in migrate speech-download; do
    if [[ -n $("${target[@]}" get job "$job" --ignore-not-found -o name) ]]; then
        result=$("${target[@]}" get job "$job" -o 'jsonpath={.status.conditions[?(@.status=="True")].type}')
        [[ $result == *Complete* || $result == *Failed* ]] || { echo "Job $job is active." >&2; exit 1; }
        "${target[@]}" delete job "$job" --wait
    fi
done
"${target[@]}" apply -f "$manifest" -l stage=prepare
"${target[@]}" wait --timeout=15m --for=condition=complete job/migrate job/speech-download
"${target[@]}" apply -f "$manifest" -l 'stage!=prepare'
for deployment in backend frontend speech worker; do
    "${target[@]}" rollout status "deployment/$deployment" --timeout=5m
done
if [[ $profile != single-node ]]; then
    "${target[@]}" rollout status statefulset/kafka --timeout=5m
    "${target[@]}" rollout status deployment/consumer --timeout=5m
fi
if [[ $profile == shared ]]; then "${target[@]}" rollout status deployment/redis --timeout=5m; fi
