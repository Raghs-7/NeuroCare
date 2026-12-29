# NeuroCare OPD · Deployment architecture

**Synthetic-data deployment.** The [runbook](deployment.md) covers implemented profiles, prerequisites and verification. The [current implementation](architecture.md) and [security assumptions](security.md) remain in effect. This design keeps inference on the owner's laptop and targets ₹0 monthly hosting within free quotas. It does not establish production readiness, high availability or permission to use real patient data.

![The browser reaches FastAPI through one HTTPS origin. FastAPI uses speech, PostgreSQL and private laptop inference. Background jobs have a direct route or an optional Kafka route.](images/target-architecture.svg)

[Deployment choices](#deployment-choices) · [Backend](#backend-boundaries) · [Frontend](#frontend-architecture) · [Kafka](#event-delivery) · [Kubernetes](#kubernetes-deployment) · [Rollout](#rollout-and-acceptance-tests)

## Deployment choices

Use **one modular FastAPI application**, one React application, an isolated speech worker and one PostgreSQL database. The hybrid profiles use a separate background worker. Keep the modules in one repository. The API and worker can use the same backend image with different start commands. Isolate work that has a different failure mode or resource requirement.

| Decision | First hosted demo | Kubernetes and Kafka exercise | When usage grows |
|---|---|---|---|
| Runtime | Existing Docker Compose on one Linux VM | Single-node K3s with the same images | Multiple nodes after the state and recovery tests below |
| HTTP entry | Caddy → Nginx → FastAPI | Traefik → Nginx → FastAPI | Multiple API replicas and a shared session authority |
| Storage | Managed PostgreSQL with TLS | Separate synthetic database or schema | Size from measured growth, connection demand and restore targets |
| Background jobs | PostgreSQL outbox and one worker | Relay → Kafka → independent consumer groups | Replicated broker infrastructure if replay or independent consumers justify it |
| Inference | Private laptop GPU via WireGuard | Same gateway or a stub for failure tests | One bounded GPU queue, even with multiple API replicas |

**Free-tier budget.** An [Oracle Always Free A1](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) instance currently allows an equivalent of 2 OCPUs and 12 GB RAM. Availability and idle reclamation are real risks. [K3s requires 2 cores and 2 GB for the server baseline](https://docs.k3s.io/installation/requirements) before application workloads. Running Whisper, Kubernetes, Kafka and a monitoring stack together on this host has no demonstrated performance margin. Run the Kafka exercise separately with synthetic traffic. Do not promise uninterrupted service on one machine.

**Database.** [Supabase Free](https://supabase.com/pricing) currently includes 500 MB of PostgreSQL storage and may pause after a week of inactivity. Use the [direct connection or IPv4 session pooler](https://supabase.com/docs/guides/database/connecting-to-postgres) with certificate verification and a `postgresql+psycopg://` URL. Use a separate migration role and a restricted application role. Disable automatic table exposure through the [Data API](https://supabase.com/docs/guides/api/securing-your-api). Test encrypted [off-site backup and restore](https://supabase.com/docs/guides/database/backups), including a separately protected copy of the report encryption keys. A restore must reapply expiry and withdrawal records before reopening access.

**Deployment files.** The [hybrid overlay](../infra/compose.hybrid.yaml) overrides the original local PostgreSQL and Ollama services and runs a migration job before the API and worker. The [K3s profiles](../infra/k8s/overlays) import locally built images and preload speech weights on a private volume. Check the build on your target CPU architecture. Keep stable JWT and data keys outside Git, the image builds and all `VITE_*` values.

## Backend boundaries

Each module owns its writes. The HTTP adapters validate input and credentials. Application services coordinate the workflow. Domain functions decide transitions and invariants. Provider adapters handle SQL, speech, inference and delivery. Keep these as Python module boundaries until a separate deployment has a measurable benefit.

| Owner | Existing implementation | Target responsibility |
|---|---|---|
| Access and consent | [Security](../backend/app/core/security.py), [sessions](../backend/app/services/sessions.py) | Issue, expire and revoke access. Authorize both a role and a particular record. Clear a chat separately from withdrawing consent. |
| Intake and safety | [Interview](../backend/app/services/interview/engine.py), [safety](../backend/app/services/safety/__init__.py), [languages](../backend/app/services/languages/__init__.py) | Own the current question, response validation, language, safety checks, editable review and turn replay. Keep one engine behind HTTP and WebSocket. |
| Model gateway | [Reader](../backend/app/providers/history.py) | Limit concurrency, restrict eligible inputs, validate quotes, enforce deadlines and fall back to rules. Model output cannot create or authorize a report. |
| Speech | [API](../backend/app/api/speech.py), [worker](../speech/app/main.py) | Handle bounded audio in memory. Return an editable draft and possible warning. Only a confirmed text turn advances the interview. |
| Reports | [Queue](../backend/app/services/queue.py), [renderer](../backend/app/services/reports/__init__.py) | Store one encrypted snapshot per consent. Return summaries scoped to the assigned doctor and generate the PDF from the same snapshot on demand. |
| Reception and booking | [Calendar](../backend/app/services/appointments.py) | Keep directory questions as detours. Use row locks, unique slot and consent constraints, and a previous-time check for concurrent rescheduling. |
| Operations and notices | [Team routes](../backend/app/api/doctor.py), [notifications](../backend/app/api/notifications.py) | Separate aggregate statistics, admin audit access and deletion. Require a distinct patient opt-in per channel before any generic notice. |

### Data ownership

Keep the constraints in the [existing schema](../backend/app/db/models.py). The following relationships distinguish durable records from temporary state. One consent is the deletion boundary for a visit.

| Parent | Dependents | Rule |
|---|---|---|
| `consents` | Up to one each of `clinical_records`, `appointments` and `feedback` | Existing foreign keys cascade on withdrawal. A unique start time also prevents double booking. |
| `users` | Assigned `clinical_records` | Read only under the active doctor and live consent. Keep demographics inside encrypted report content. |
| `clinical_records` | Notice rows in `outbox` | One opt-in per report and channel. Remove outstanding work on withdrawal or expiry. |
| `outbox` | One outcome per event and logical handler | Keep event IDs and outcomes long enough to deduplicate within the replay window. Keep work references separate from clinical content. |
| Independent `audit_events` | Restricted, short-lived access history | Preserve the separate audit retention policy. Treat record and actor IDs as sensitive links. |

### Request path and failure boundaries

1. **Consent.** `POST /api/v1/sessions` creates the consent and visit token. Greet the patient, then ask for optional name, age and gender. Handle these answers, edits and skips locally in the API.
2. **Submit.** `POST /api/v1/turns` takes `turn_id` and confirmed text. Authenticate, check expiry, and serialize changes to this visit. A retry with the same ID and payload returns the prior answer. Conflicting reuse returns `409`. Keep speech previews separate.
3. **Check safety before ordinary work.** Use the current answer and active symptom. An urgent match interrupts profile entry, questioning or edits. Return guidance even when the urgent snapshot cannot be saved within the existing two-second storage budget. Never wait for Kafka or inference here. No staff dispatch is implied.
4. **Resolve the next question.** Localize the input, handle reception, profile and controls, then consider inference. A language switch re-renders the same outstanding question. On model timeout or invalid output, continue with deterministic capture and the existing limited-mode notice.
5. **Review and commit.** Finishing the interview or explicitly asking to finish opens the editable report. Only routine confirmation commits the encrypted report, audit entry and optional queue-refresh outbox row together. A failed routine commit returns a retryable error. A successful commit is visible to the authorized doctor even if the worker is offline.
6. **End or withdraw.** Clearing a completed visit ends browser and API access while preserving the submitted record for its retention period. Withdrawal invalidates access and removes linked reports, appointments, feedback and pending work. Reject late responses and invalidate active views. An external message already sent cannot be recalled.

### Laptop inference

Keep the laptop outside the cluster. Its [WireGuard](https://www.wireguard.com/quickstart/) peer connects to the VM. Allow only the API to reach a private inference proxy on that peer. Limit the proxy to the configured model and inference operation. Bind Ollama to loopback behind it, set `OLLAMA_NO_CLOUD=1`, and block model-management routes. [Ollama's local API has no built-in authentication](https://docs.ollama.com/api/authentication). Never publish the model port or place a model credential in React.

**Privacy boundary.** The cloud still processes the submitted text, audio and records. The existing identifier checks are heuristics. For a strict no-identifier requirement, allow only audited, structured clinical fields from a fixed vocabulary through the gateway. Keep unrestricted quotes, recent observations, profile fields, tokens, report text and audio out. Process uncertain text with the API's local rules. This stricter mode trades some extraction of unfamiliar narratives for a verifiable outbound contract. Test the outbound body with a recording stub and synthetic sentinel values in all three language styles.

**Failure policy.** Start with a short connection deadline and a separately measured total inference deadline. After three consecutive connection failures, skip inference for 30 seconds and allow one probe before resuming. Bound queued work across the entire gateway. Discard expired requests and never replay old patient text when the laptop reconnects. Keep a visible offline/help state if the API itself cannot be reached. The browser cannot guarantee emergency detection during an API outage.

## Frontend architecture

Keep React, TypeScript, Vite and the existing CSS. Serve the compiled app and `/api/v1` from one HTTPS origin. Use [React lazy loading](https://react.dev/reference/react/lazy) to load the team shell only on team routes and the selected dashboard only after authorized sign-in. A separate frontend runtime and microfrontends would add deployment work with little benefit for three routes.

| Route | Screen composition | State lifetime |
|---|---|---|
| `/` | Welcome → consent → optional profile → interview → editable review → confirmation. Reception, appointments, help and feedback remain overlays. Urgent guidance can interrupt any step. | A single visit. A new visitor cannot inherit a previous draft, token or pending response. |
| `/doctor` | Team sign-in → assigned queue → selected report → review or PDF | One doctor login. Fetch details only for the selected report. Clear the previous detail on selection changes. |
| `/staff` | Team sign-in → appointments and usage. Admin permissions add audit and purge controls. | One team login. Never populate a doctor report cache here. |

### Frontend source layout

```text
frontend/src/
  main.tsx                     route selection and lazy imports
  components/                  shared UI, modal, accessible notices and controls
  api/
    transport.ts               same-origin fetch, deadlines, cancellation, typed errors
    contracts.ts               generated from the FastAPI OpenAPI schema
    screening.ts, speech.ts    patient-scoped clients
    team.ts                    sign-in and role-scoped client factory
  features/
    kiosk/
      Kiosk.tsx                visit boundary, consent and overlays
      Screening.tsx            compose screen from the current server prompt
      useIntakeSession.ts      reducer, request lifecycle, expiry and retries
      Transcript.tsx           patient and assistant messages
      Composer.tsx             editable draft, choices and submit action
      Review.tsx               existing summary, edit, add, confirm and preparation
      UrgentNotice.tsx         interruption and accessible alert
      speech/                  capture, editable transcription, playback and cancellation
    reception/                 directory and scheduling, with scoped adapters
    team/                      login, role checks and logout
    doctor/                    queue, selected report and PDF actions
    staff/                     operations, appointments and admin controls
```

### Component and state ownership

```text
Kiosk → Screening → Transcript / Composer / Review / UrgentNotice
              │
              ├─ useSpeech ────────────→ speech client → editable draft
              └─ useIntakeSession ─────→ patient client → server prompt

Portal → authorized team client → Doctor dashboard or Operations
                                    └─ scoped reads and mutations

All clients → shared HTTP transport → /api/v1
```

Keep component imports flowing toward hooks, typed clients and the shared transport. Components receive plain data and callbacks. Patient reception and notifications use [scoped clients](../frontend/src/api/transport.ts) independently of staff authentication.

- **The API owns the interview.** Render `field`, `choices`, `urgent`, `complete`, `limited` and `preparation`. Check `urgent` first because an urgent response may also be complete. Never derive the next clinical question from a local step counter. Keep review controls confined to the appropriate server state.
- **A visit hook owns interaction state.** The [visit reducer](../frontend/src/features/kiosk/useIntakeSession.ts) coordinates requests and draft recovery. Track the active session generation, prompt, message list, draft and pending request. Use explicit request states such as `idle`, `sending`, `retryable`, `switching` and `ended`. Keep microphone stages in [useSpeech](../frontend/src/features/kiosk/speech/useSpeech.ts). Ignore stale results after a switch, reset, logout or withdrawal.
- **Send is the only commit action for a draft.** An uncertain transcript may show an immediate warning without being submitted. Disable competing shortcut taps while a draft exists. Reuse the original text and UUID on retry. A language switch preserves the draft, messages and visit. Keep Hindi and English interface strings together by feature and accept Hinglish input with the existing language contract.
- **Team data is a separate concern.** Start with scoped request hooks. If repeated reads justify a query cache, scope it to one login, keep it in memory, disable persistence and clear on logout, expiry or access change. Invalidate the assigned queue after review and the schedule after booking. A future authenticated event can request a refresh, with manual refresh as fallback.
- **The browser only calls the API.** Centralize no-store, abort, timeout and error behavior without mixing patient and team credentials. Keep sensitive data out of URLs, storage, service-worker caches, analytics and session recording. Preserve keyboard navigation, Hindi text rendering, focus return after dialogs and mobile operation. Route guards improve navigation. FastAPI must enforce access on each read, export and write.

## Event delivery

**The useful first step is a transactional outbox.** Insert a row describing work in the same PostgreSQL transaction as the business change. A worker can claim ready rows with a bounded lease, release the database transaction before network I/O and record the outcome afterwards. This removes the failure window where a report commits and the process crashes before handing off background work. The [outbox pattern](https://microservices.io/patterns/data/transactional-outbox.html) permits duplicate dispatch, so design consumers to handle repeats.

| Event | Written when | Consumer action |
|---|---|---|
| `reports.queue_changed.v1` | A report is committed, reviewed or removed | Signal a scoped queue refresh. The doctor fetches authorized data through the API. |
| `appointments.changed.v1` | A booking transaction succeeds | Refresh availability or a team schedule. The slot is already committed. |
| `notices.requested.v1` | An eligible patient opts in for a particular channel | Check live consent, eligibility and the unique delivery claim before one generic send. Confirmation alone never requests a notice. |

An [outbox row](outbox.md) has an ID, type, work reference, timestamps, attempt count and status. Availability doubles as the claim deadline. Keep any association with consent inside PostgreSQL. The event on the broker is deliberately small.

```json
{
  "event_id": "6da02aaa-8378-4a5c-8822-dc1931a650dc",
  "type": "notices.requested.v1",
  "work_ref": "8d891c5f-fa0a-44b7-97de-7cf8c2435344"
}
```

- **Direct mode.** One worker calls the relevant handler. Start with this on the free VM. A delayed job must resolve its opaque work reference against live state. Deletion cancels pending sends. A queue invalidation after deletion can be a generic refresh hint with no enduring patient link.
- **Kafka mode.** Replace direct dispatch with a relay that marks publication only after broker acknowledgement. Partition by an opaque stable workflow key when ordering matters. Use separate consumer groups for independent subscribers. Process a message, commit its durable result and then acknowledge the offset. Each type has a single logical handler that deduplicates by event ID. Multiple independent effects on the same event would need separate receipts. See [Kafka delivery semantics](https://kafka.apache.org/42/design/design/).
- **External delivery.** Enforce a unique `(report_id, channel)` claim in PostgreSQL. Recheck opt-in, active consent and nonurgent status immediately before sending. Use a provider idempotency key if available. A crash or timeout after a possible send leaves an uncertain result. Never automatically repeat such a send. Define `202` as queued in the new contract and distinguish it from provider acceptance in the UI.
- **Privacy and retention.** Opaque IDs may still be linkable. Restrict broker access, encrypt transport and expire event, retry and deduplication data on a defined schedule. Keep clinical data, transcripts, patient identifiers, contact details, credentials, PDFs and audio out of topics, logs, traces and dead letters. Replaying an event must never recreate a withdrawn visit.

## Kubernetes deployment

The [Kustomize base](../infra/k8s/base) supports `single-node`, `kafka-lab` and `shared` overlays. Keep Compose as the development path.

| Workload | Kubernetes resources | Operational rule |
|---|---|---|
| Web | Nginx Deployment and Service, Traefik Ingress with TLS | Preserve current same-origin proxy, rate limits, bounded audio uploads and WebSocket upgrade. Set trusted proxy addresses explicitly. |
| API | `backend` ClusterIP Service and one FastAPI Deployment | One pod, one Uvicorn worker and `Recreate` during planned upgrades until state is shared. Stop accepting new visits and drain active ones first. |
| Speech | `speech` ClusterIP Service, Deployment and model volume | Prepare weights with a one-time Job. Set CPU and memory limits from measured peaks. A busy worker returns a recoverable error. |
| Background | Worker Deployment, migration Job, cleanup CronJob | Run schema/account initialization once per release. Remove the duplicate container startup migrations and process cleanup loop when the jobs take over. Forbid overlapping cleanup and enforce expiry at read time. |
| Kafka lab | Single combined KRaft broker/controller with isolated storage, relay and consumers | Synthetic data only. [Kafka recommends combined mode for development](https://kafka.apache.org/42/operations/kraft/). Single-node failure takes down every replica on that host. |
| Database and GPU | External managed PostgreSQL and private laptop endpoint | Neither service needs a public Kubernetes endpoint. Only authorized workloads can reach them. |

Use [K3s Traefik ingress](https://docs.k3s.io/networking/networking-services) as the sole owner of ports 80 and 443 in this profile. Keep internal services private with [default-deny network policies](https://kubernetes.io/docs/concepts/services-networking/network-policies/) and explicit DNS, database and gateway allowances. Restrict service accounts and enable [secret encryption at rest](https://kubernetes.io/docs/concepts/configuration/secret/). Mount secrets only where needed.

### Before enabling horizontal scaling

By default [Sessions](../backend/app/services/sessions.py) stores active interviews, locks and reply deduplication in process memory. [Security](../backend/app/core/security.py) also stores issued tokens, revocations and login throttles locally. A second process can reject a valid session or handle a retry differently. Sticky routing leaves this problem on pod failure.

1. The shared profile moves active state into a private, memory-only Redis store with authenticated encrypted transport, encrypted sensitive values, persistence disabled, strict TTLs and no silent eviction. Store the minimum structured visit state, outstanding question, version, replay entries and access state. Never archive raw chats or audio. On state loss, expire visits and require sign-in again.
2. Serialize each visit using a bounded lease plus a version check. Cache replies by visit and turn UUID with an input digest. Do inference outside database locks. After inference, verify the lease, version, token and consent before applying an update. A late writer must lose to withdrawal.
3. Keep PostgreSQL authoritative for committed effects. Lock the live consent row for finalization, constrain one report per consent and record the final turn's deduplication key transactionally. If the process dies after database commit but before shared-state update, recover the acknowledged result from the committed operation. Never recreate a missing consent.
4. Enforce shared login throttling and global inference capacity. Validate two replicas with alternating requests, process kills, duplicate confirmations and withdrawal races before enabling rolling updates or autoscaling. Scale speech by measured contention and workers by oldest pending job age. More API pods cannot add laptop GPU throughput.

## Rollout and acceptance tests

| Stage | Change | Acceptance test |
|---|---|---|
| 1 · Establish a baseline | Run the existing Compose stack with synthetic records and record latency. | Complete Hindi, English and Hinglish intakes, edit a voice draft, interrupt demographics with an emergency, correct and confirm a report, open the assigned doctor PDF, then withdraw. |
| 2 · Separate the frontend | Lazy-load team code, extract the visit reducer, then split rendering and HTTP adapters. Keep the API contract stable. | Existing Vitest and Playwright suites pass. No review shortcut during ordinary chat. Late responses cannot leak into a new visit. |
| 3 · Deploy the hybrid demo | Apply the managed database overlay, TLS, private VPN and inference limits. | Disconnect the laptop mid-visit, overload speech, restore a backup in isolation and verify expired records stay inaccessible. Confirm the model endpoint is unreachable from the public internet. |
| 4 · Introduce background work | Add outbox, worker, channel claims and cancellation. | Stop the worker while confirming. The report is visible immediately. Resume twice and verify no duplicate notice. Withdraw before dispatch and verify no send. |
| 5 · Exercise Kubernetes and Kafka | Deploy the same images to a separate K3s lab, then run the optional relay and consumers. | Kill the broker and replay events. Routine confirmation, booking constraints and urgent guidance remain independent of broker availability. |
| 6 · Scale only after tests | Add shared state and failover-safe finalization. | Alternate turns across replicas, kill one during inference, repeat a final turn, race two bookings and revoke an active clinician. Verify one committed result and no stale access. |

**Capacity and observability.** The current ceiling is 128 open visits, with 15 minutes of inactivity allowed. There are [two concurrent reader requests](../backend/app/providers/history.py), [one transcription and two speech syntheses](../speech/app/main.py), plus [two PDF renders](../backend/app/main.py) per relevant process. These settings cap concurrency. Measure throughput with 2, 5, 10 and 20 active synthetic patients with realistic pauses. Test speech separately and repeat with the laptop offline. Record p50/p95/p99 latency, errors, busy responses, fallback rate, GPU queue age, database connections, outbox lag and memory. Estimate the inference ceiling in visits per hour as measured sustainable model calls per second × 3,600 ÷ measured calls per completed visit. Validate the result against speech and database throughput.

**Operations.** Extend [CI](../.github/workflows/ci.yml) with OpenAPI drift checks, database migration tests, ARM64 image builds, deployment manifest validation and a synthetic smoke test before promotion. Pin images by digest and retain the prior build for rollback. Prefer additive schema changes until old and new releases both work. Use process-only liveness, separate database-dependent readiness and independent model/speech status. The current `/api/health` reports configuration only. Start with bounded metrics and redacted logs, then add Prometheus and Grafana if resources permit. Follow [OWASP logging guidance](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html).

**Before real clinical deployment.** Replace the seeded shared accounts and hardcoded doctor assignment with named identities, strong authentication and explicit care-team assignment. Paginate the queue before decrypting a page, and recheck authorization and consent immediately before releasing a PDF. Validate clinical safety, operating procedures, privacy, retention, disaster recovery and incident response with qualified reviewers. The demo's 24-hour report and 30-day audit windows are implementation choices, not a clinical retention policy.
