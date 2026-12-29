# Operating the background worker

Use fictional visits. Saving a report, reviewing it, changing a booking and withdrawing consent all commit in PostgreSQL. When background work is enabled, each transaction also stores a small work item in the [outbox](../backend/app/services/outbox.py). The interview and emergency guidance never wait for a broker or a notification provider.

## Choose one mode

Set the same `OPD_OUTBOX_MODE` on the API, maintenance jobs and [workers](../backend/app/worker.py). The supplied deployments start the relevant processes for you.

| Mode | Deployment | Background processes |
| --- | --- | --- |
| `off` | Default local Compose | None. Optional notices run in the API. |
| `direct` | [Hybrid Compose](../infra/compose.hybrid.yaml) and single-node Kubernetes | One worker polls PostgreSQL. |
| `kafka` | [Isolated Kafka lab](../infra/k8s/overlays/kafka-lab) | A relay publishes acknowledged records. One consumer process runs two independent groups. |

For a manual setup, work from `backend/`. Supply the PostgreSQL URL and stable signing and data keys through the private environment. Use the same data key versions on the API and workers. Apply `uv run --frozen alembic upgrade head` once per release with the migration role before using the application role. The worker refuses in-memory storage.

For direct dispatch, use

```sh
OPD_OUTBOX_MODE=direct uv run --frozen python -m app.worker direct
```

For Kafka, configure `OPD_KAFKA_BOOTSTRAP_SERVERS` and mount the broker CA at `OPD_KAFKA_CA_FILE` on both processes. The lab uses `kafka:9092` and `/cert/ca.crt`. The certificate must cover the advertised broker hostname. Omitting the CA selects plaintext, intended only for an isolated loopback test. The lab uses server TLS and network isolation. Keep the broker private and separate from other deployments.

Run each Kafka command in a separate terminal.

```sh
OPD_OUTBOX_MODE=kafka uv run --frozen python -m app.worker relay
OPD_OUTBOX_MODE=kafka uv run --frozen python -m app.worker consume
```

The lab creates topics automatically. Each message contains only a random event ID, its type and a random work reference. Treat even these references as sensitive. The consumer checks the authoritative database row and records the result before acknowledging the offset. One logical handler owns each event type, so the row itself serves as the deduplication receipt.

| Topic | Group | Effect |
| --- | --- | --- |
| `reports.queue_changed.v1` | `opd-refresh-v1` | Send a generic queue refresh hint through PostgreSQL. |
| `appointments.changed.v1` | `opd-refresh-v1` | Send a generic schedule refresh hint through PostgreSQL. |
| `notices.requested.v1` | `opd-notices-v1` | Check opt-in, consent expiry, channel and routine report status before one delivery attempt. |

An operator can run `LISTEN opd_refresh` in a dedicated PostgreSQL session to observe the first two effects. The payload is the topic name. The dashboard still uses manual refresh and reads the authorized view through the API.

[External notices](notifications.md) are disabled in the supplied deployment overlays. For a separate provider test, configure the same authorized test destination in the API and the direct worker or Kafka consumer. In background modes HTTP 202 with `queued` acknowledges storage. In `off` mode HTTP 202 with `accepted` means the provider accepted the message. Neither confirms receipt.

## Check progress and recover

Query counts and ages without printing work references or identifiers.

```sql
SELECT kind, status, count(*) AS jobs, now() - min(created_at) AS oldest
FROM outbox
GROUP BY kind, status
ORDER BY kind, status;
```

| Status | Operator action |
| --- | --- |
| `pending` | Check the worker or relay, database and broker connectivity. A crashed claim becomes eligible again after 45 seconds. |
| `published` | Check consumer health, group lag and broker storage. The lab sets a 12-hour log retention target. Restore consumers promptly. Broker data loss can leave published work incomplete. |
| `done` | No action. A notice reached provider acceptance or a refresh hint committed. |
| `cancelled` | The request is no longer eligible. Leave it cancelled. Withdrawal deletes the linked notice row entirely. |
| `dead` | Inspect broker availability and key configuration. Repeated publication failures stop after six attempts. Unreadable reports fail closed. |
| `uncertain` | An external send is in progress or may already have succeeded. Never requeue it. Withdrawal cannot recall an in-flight send. |

Stop new writes and let `pending` and `published` reach zero before switching modes. Confirm no active sends remain, then stop the old workers. Direct dispatch does not pick up already published jobs. Cleanup removes outbox rows older than 24 hours. Once a row expires or is withdrawn, a replay cannot recreate it.

## Verify with synthetic data

Run the offline checks from `backend/`. These tests mock every external notification attempt.

```sh
uv run --frozen pytest tests/integration/test_outbox.py tests/integration/test_notifications.py
```

The real Kafka test skips by default. Set `OPD_TEST_KAFKA_BOOTSTRAP_SERVERS` to a disposable lab broker and `OPD_KAFKA_CA_FILE` for TLS, then run `uv run --frozen pytest tests/integration/test_outbox.py -k kafka`. The test publishes a synthetic report event, reads it in a fresh group and checks the resulting database state.
