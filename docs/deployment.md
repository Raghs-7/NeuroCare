# Deploying the OPD demo

Use **synthetic visits only**. The browser, API, speech service and database still process sensitive information. Only inference runs on your laptop in the hybrid profiles. The app never needs a cloud model key. The repository provisions no cloud resources, domains, paid APIs or external notifications.

## Pick one profile

| Profile | Where to run it | What it starts |
| --- | --- | --- |
| [Local Compose](../compose.yaml) | The laptop itself | Nginx and React, FastAPI, PostgreSQL, speech and local Ollama. The [quick start](../README.md#quick-start) needs no hosting account. |
| [Hybrid Compose](../infra/compose.hybrid.yaml) | A Linux host you already have | Web, API, speech, one migration job and one direct outbox worker. PostgreSQL is external. |
| [single-node](../infra/k8s/overlays/single-node) | A dedicated single-node K3s context | The hybrid services plus TLS ingress, network policies, model preparation and a retention CronJob. |
| [kafka-lab](../infra/k8s/overlays/kafka-lab) | A separate K3s lab | Replaces direct dispatch with a TLS Kafka broker, a relay and two consumer groups. |
| [shared](../infra/k8s/overlays/shared) | The full K3s lab | Adds authenticated TLS Redis for encrypted visits, expiring access, throttling, turn leases and replay. Starts one API replica. |

For no hosting bill, use existing hardware and local storage. For a public demo, verify compute, database, backups, DNS, bandwidth and certificate costs with the provider before creating anything. Quotas, capacity and availability can change. The manifests use ClusterIP services and K3s local-path volumes. They create no cloud load balancer. The host must already have enough free capacity. One node, one database and one laptop have no failover guarantee.

## 1. Connect the laptop privately

Skip this section for laptop-only Compose. For the other profiles use a dedicated [WireGuard](https://www.wireguard.com/quickstart/) tunnel. Generate separate keys on each endpoint. Keep the private files outside the repository with mode 0600. The example uses a reachable server and a laptop behind NAT. Check that the subnet is unused.

On the API host configure the peer with

```ini
[Interface]
Address = 10.77.0.1/32
PrivateKey = <server-private-key>
ListenPort = 51820

[Peer]
PublicKey = <laptop-public-key>
AllowedIPs = 10.77.0.2/32
```

On the laptop configure

```ini
[Interface]
Address = 10.77.0.2/32
PrivateKey = <laptop-private-key>

[Peer]
PublicKey = <server-public-key>
Endpoint = <server-host>:51820
AllowedIPs = 10.77.0.1/32
PersistentKeepalive = 25
```

Bring up the tunnel on both machines. Permit the server UDP listener and HTTPS ingress. Restrict the laptop's TCP 11435 listener to the tunnel and source 10.77.0.1. The server must route and source-NAT container traffic to that address. Verify this from the API workload. Keep the model, database, Redis, Kafka, worker and metrics ports off public interfaces. Never forward 11434 or 18084.

Choose **one** laptop engine. For Ollama set `OLLAMA_NO_CLOUD=1` and `OLLAMA_HOST=127.0.0.1:11434` **on the Ollama process itself**. Restart it and verify the selected model is installed locally. For llama.cpp use the [offline reference server](model-comparison.md#reproduce) with Qwen 2.5 3B on 127.0.0.1 port 18084. Start exactly one gateway process from the laptop checkout.

```sh
cd backend
uv sync --frozen --no-dev
# For llama.cpp, uncomment the next line. Ollama defaults to llama3.2:3b.
# export OPD_LAPTOP_ENGINE=llamacpp OPD_OLLAMA_MODEL=qwen2.5:3b
uv run --frozen --no-dev uvicorn app.laptop_gateway:app \
  --host 10.77.0.2 --port 11435 --workers 1 --no-proxy-headers --no-access-log
```

The [gateway](../backend/app/laptop_gateway.py) accepts only `POST /v1/next-topic` from the server peer. It enforces a two-request limit and a ten-second model deadline. It builds a new prompt from fixed symptom labels. No free text, audio, profile data, report content, browser tokens or model URLs are forwarded. An answer can prioritize course, episode, trigger or impact. Unknown descriptions stay with API rules for patient review. This reduces extraction detail for complex narratives. After three failed reads the API skips inference for 30 seconds before probing again. Restarting a laptop never replays old messages.

Verify from the server with a synthetic label. Also confirm that an unknown label returns 422 and model-management paths return 404.

```sh
curl --fail -H 'Content-Type: application/json' -d '{"symptoms":["headache"]}' \
  http://10.77.0.2:11435/v1/next-topic
```

## 2. Prepare external PostgreSQL

Choose an isolated demo database. Use a PostgreSQL session endpoint on port 5432 with a trusted server certificate. Disable any automatic HTTP exposure of tables. The policies assume public IPv4 egress on that port. For a private endpoint, replace the database rule in [policies.yaml](../infra/k8s/base/policies.yaml) with the appropriate private address. Restrict database firewall access to the host.

Run `./scripts/setup-env.sh` in a fresh deployment checkout. Keep the generated secrets. Add the following two values to the protected `.env` using different credentials and the **same database and schema**. URL-encode credentials. Both URLs must use `postgresql+psycopg` and `sslmode=verify-full`. For a private CA mount its public certificate in every database client and change the path. Avoid printing resolved Compose configurations.

```dotenv
OPD_DATABASE_URL=postgresql+psycopg://opd_app:<password>@<db-host>:5432/opd?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt
OPD_MIGRATION_URL=postgresql+psycopg://opd_migrate:<password>@<db-host>:5432/opd?sslmode=verify-full&sslrootcert=/etc/ssl/certs/ca-certificates.crt
```

Create the two database roles through the database administrator. The migration role owns the dedicated schema, runs Alembic and seeds demo accounts once. The runtime role needs schema usage and read/write access to the app's tables. For a fresh dedicated database using `public`, run this as the owner before migrating. Adapt the role names to your service.

```sql
GRANT USAGE ON SCHEMA public TO opd_app;
GRANT USAGE, CREATE ON SCHEMA public TO opd_migrate;
ALTER DEFAULT PRIVILEGES FOR ROLE opd_migrate IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO opd_app;
```

For existing tables, grant the same privileges separately. Protect the data keys independently of the database. The migration is additive. Back up before upgrading. Restore a dump into an isolated database, verify the active and previous keys, reapply withdrawals since the backup and run `python -m app.maintenance cleanup` before allowing access. Never restart consumers against an old copy of pending work.

## 3. Run hybrid Compose

Use a Compose release supporting `!override`. The existing local PostgreSQL password generated by setup satisfies base file interpolation even though the hybrid profile excludes the local database. Use an isolated host or Compose project so old local services cannot keep running in this project.

```sh
hybrid_compose() {
  docker compose -p opd-hybrid -f compose.yaml -f infra/compose.hybrid.yaml "$@"
}
hybrid_compose config --quiet
hybrid_compose run --rm --build speech-download
hybrid_compose up -d --build
hybrid_compose ps -a
python3 scripts/smoke.py http://127.0.0.1:8080
```

Wait for the migration to exit successfully and the API to become healthy. The browser uses one origin. Use an SSH tunnel to the loopback port for a private demo. For public HTTPS set `OPD_DOMAIN` on the Caddy process and run the [Caddyfile](../infra/Caddyfile) on the host with DNS already pointing there. Prevent access to any other web listener. Keep the proxy rate limits in mind when several kiosks share one source address.

Optional monitoring uses [Prometheus and Grafana](../infra/compose.metrics.yaml). Set an independent `OPD_METRICS_PASSWORD` and run `hybrid_compose -f infra/compose.metrics.yaml up -d prometheus grafana`. Access ports 9090 and 3000 via loopback. In Grafana Explore select Intake. Try `sum by (outcome) (rate(opd_inference_total[5m]))` or `histogram_quantile(0.95, sum by (le) (rate(opd_http_request_seconds_bucket[5m])))`. These process metrics use bounded labels. The Nginx app proxy forwards only API routes. Monitor overdue jobs with the [outbox queries](outbox.md).

## 4. Run K3s instead of host Compose

Use a dedicated context with working Traefik, CoreDNS, local-path storage, enforced network policies and encrypted secrets at rest. Use a fresh lab for each profile. The release script doesn't prune resources from a different profile. Disable other public workloads on this host. Build the images on a machine of the same architecture as the node. Use a new tag every release and retain the previous images. Run from the repository root on the build host, transferring the image archive privately if the node is elsewhere.

```sh
export OPD_CONTEXT=your-lab-context OPD_DOMAIN=your-existing-domain.example
export OPD_RELEASE=demo-001
for service in backend frontend speech; do
  docker build -t "neurocare-$service:$OPD_RELEASE" "$service"
done
docker save "neurocare-backend:$OPD_RELEASE" "neurocare-frontend:$OPD_RELEASE" \
  "neurocare-speech:$OPD_RELEASE" | sudo k3s ctr images import -
kubectl --context "$OPD_CONTEXT" create namespace opd
```

Install a matching ingress certificate. From the fresh deployment checkout prepare secrets using the simple unquoted single-line `.env` values above. Keep any actual private key outside this directory. Include existing data key versions when migrating encrypted records. Create the secrets once and rotate through a controlled rollout.

```sh
opd_kubectl() { kubectl --context "$OPD_CONTEXT" -n opd "$@"; }
opd_kubectl create secret tls opd-tls --cert=/private/fullchain.pem --key=/private/site.key
umask 077
grep -E '^OPD_(DATABASE_URL|DATA_KEY|KEY_ID|PREVIOUS_KEYS|JWT_SECRET)=' .env > .env.runtime
grep -E '^OPD_(DATA_KEY|KEY_ID|PREVIOUS_KEYS|JWT_SECRET|DOCTOR_PASSWORD|STAFF_PASSWORD|ADMIN_PASSWORD)=' .env > .env.migration
sed -n 's/^OPD_MIGRATION_URL=/OPD_DATABASE_URL=/p' .env >> .env.migration
opd_kubectl create secret generic opd-db --from-env-file=.env.runtime
opd_kubectl create secret generic opd-migration --from-env-file=.env.migration
rm .env.runtime .env.migration
```

Pick one profile. For `kafka-lab` or `shared`, run `./scripts/lab-certificates.sh kafka`. For `shared` also run `./scripts/lab-certificates.sh redis`. These create private lab credentials valid for 90 days. Plan a coordinated certificate rotation before expiry. Kafka client access is limited by namespace network policy and clients validate the broker certificate. The controller listens on broker loopback. The lab uses a single combined broker/controller and one disk. Redis has persistence disabled and refuses eviction.

```sh
profile=single-node
./scripts/k8s-release.sh render "$profile" | kubeconform -strict -summary -kubernetes-version 1.34.0
./scripts/k8s-release.sh apply "$profile"
opd_kubectl get pods,jobs,cronjobs,svc,ingress
```

The [release script](../scripts/k8s-release.sh) waits for migrations and verified speech downloads before starting the application. For updates, drain visits and background work first. Check failed Jobs, pods, volumes, image architecture, DNS and the API-to-laptop connection. Verify the certificate and same-origin API before opening access. To roll back an additive release, use the previous compatible checkout, manifests and image tag. Avoid schema downgrade while new records exist. Workload readiness alone cannot prove broker delivery or model reachability.

On the shared profile alone, after testing, exercise two API replicas with `opd_kubectl scale deployment/backend --replicas=2`. A failed worker may delay retry up to 15 seconds. Retry the original turn ID and answer. Redis loss ends active sessions and requires fresh sign-in. Committed records remain in PostgreSQL. The next release restores a single replica. Keep autoscaling disabled until the target host has passed capacity tests.

## 5. Verify each phase

- Run `./scripts/check-deployment.sh` after setup with Docker Compose, kubectl and kubeconform installed. It renders every profile without making cluster changes. Inspect the generated workloads for correct domain, image tags and private addresses.
- Run `cd backend && uv run --frozen pytest` with `redis-server` on PATH. For the live Kafka test use only an isolated broker as described in [worker operations](outbox.md). Check contract drift using `uv run --frozen python ../frontend/scripts/generate_contracts.py --check` from the backend directory.
- Run frontend unit and browser checks as in the [development guide](../README.md). Use a disposable database with synthetic credentials. Exercise urgent messages during demographics, editable voice drafts, switched languages, correction, confirmation, PDF, booking and withdrawal. Repeat with the laptop offline. Check that no unrecognized text reaches the gateway.
- Forward the isolated lab API with `opd_kubectl port-forward service/backend 8000:8000` or run Uvicorn directly on loopback. Run `python3 scripts/load-smoke.py --port 8000 --pause 1 --rounds 2` from the root. This bypasses ingress throttling. Repeat for live inference and fallback separately. Use the real host and speech workload before deciding on a user limit.

### Local verification sample

This is a short development-machine measurement to help choose an initial demo size. One Uvicorn process used PostgreSQL 16, TLS Redis, a TLS Kafka 4.2.1 broker, the relay and both consumer groups. Local llama.cpp served Qwen 2.5 3B Q4_K_M on CPU with two slots, a 12-second API deadline and structured input. The load script ran one round with 300 ms between answers. Each visit used one familiar symptom, finished early, confirmed, rated the visit and withdrew. The test called the API and model on loopback. It excluded the VPN, ingress, microphone, speech inference and PDF load.

| Concurrent visits | Completed and withdrawn | Visits with limited mode | p95 turn latency |
| ---: | ---: | ---: | ---: |
| 2 | 2 | 0 | 1.90 s |
| 5 | 5 | 0 | 3.38 s |
| 10 | 10 | 0 | 6.61 s |
| 20 | 20 | 6 | 12.02 s |

All 37 visits completed. At 20 concurrent visits six model calls timed out. In a separate two-round test with a disconnected model, all 74 visits completed using rules. The 128-session setting limits open visits. It cannot predict how many people can ask questions at once. The laptop gateway immediately declines excess work when both slots are occupied, so a network deployment may fall back sooner than this direct model test.
