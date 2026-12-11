# COM Event Relay

A cloud-hosted webhook relay for **HPE Compute Ops Management (COM)** and **HPE GreenLake platform** events that securely receives them, stores them in a durable Azure or AWS queue, and lets you run an **outbound-only on-premises shim** that delivers them to internal ITSM, ITOM, SIEM, ChatOps, incident-response, and observability platforms — **without opening inbound network ports into your environment**.

The Relay exposes one webhook path per source: `/com/webhook` for COM and `/glp/webhook` for GreenLake. Each path uses its own authentication and is enabled by its own secret, so one Relay can serve COM, GreenLake, or both. See [COM and GreenLake webhook contracts](#com-and-greenlake-webhook-contracts) for how they differ, then [Register the webhook in COM](#register-the-webhook-in-com) and [Register a webhook in HPE GreenLake](#register-a-webhook-in-hpe-greenlake).

Use this deployment model when you want the public webhook edge hosted in Azure or AWS while keeping the internal target private.

> **Reference implementation**
>
> This is an open-source reference/sample implementation. Review, validate, and harden it for your own environment before production use.

---

## At a glance

<img src="../docs/images/com-event-relay-architecture.png" alt="COM Event Relay architecture" width="800" />

Cloud mappings:

```text
Azure:
COM / GreenLake -> Azure Container Apps -> Azure Service Bus -> Shim -> Target

AWS:
COM / GreenLake -> AWS App Runner -> Amazon SQS -> Shim -> Target
```

Your on-premises network remains outbound-only:

```text
Your network
    |
    +--> outbound to Azure Service Bus / AWS SQS
    |
    +--> outbound to target platform
```

No inbound connection from COM or GreenLake into your environment is required.

---

## Contents

- [Why use Relay + Shim?](#why-use-relay--shim)
- [When to use the Relay](#when-to-use-the-relay)
- [When a native COM integration is enough](#when-a-native-com-integration-is-enough)
- [Architecture](#architecture)
- [Relay vs Shim responsibilities](#relay-vs-shim-responsibilities)
- [Delivery guarantees](#delivery-guarantees)
- [Queue message outcomes](#queue-message-outcomes)
- [Queue retention and dead-lettering](#queue-retention-and-dead-lettering)
- [Network requirements](#network-requirements)
- [Azure vs AWS](#azure-vs-aws)
- [Shim persistence and scaling](#shim-persistence-and-scaling)
- [Endpoints](#endpoints)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Target adapters](#target-adapters)
- [Secrets management](#secrets-management)
- [Observability](#observability)
- [COM and GreenLake webhook contracts](#com-and-greenlake-webhook-contracts)
- [Register the webhook in COM](#register-the-webhook-in-com)
- [Register a webhook in HPE GreenLake](#register-a-webhook-in-hpe-greenlake)
- [Production checklist](#production-checklist)
- [Project layout](#project-layout)
- [Relationship to com-event-core](#relationship-to-com-event-core)
- [Relationship to com-event-bridge](#relationship-to-com-event-bridge)

---

# Why use Relay + Shim?

COM is a SaaS service and therefore sends webhook events to a publicly reachable HTTPS endpoint.

In many enterprise environments, the actual destination system is private:

```text
ServiceNow MID-connected environment
OpsRamp private endpoint
OpenText OBM
Splunk
internal SIEM
internal webhook target
```

Directly exposing an internal receiver introduces:

- inbound firewall requirements
- public DNS
- public TLS/certificate management
- public-host hardening
- direct dependence between COM and the target
- no durable buffering between receive and deliver

Relay + Shim inserts a managed public edge and durable queue:

```text
COM
 |
 v
Cloud Relay
 |
 v
Durable Queue
 |
 v
Outbound-only Shim
 |
 v
Internal target
```

This separates **webhook reception** from **target delivery**.

---

# When to use the Relay

Use `com-event-relay` when:

- no inbound HTTPS path into your network is allowed
- you want the public edge hosted as a managed Azure or AWS service
- queue-backed durability is preferred
- receive and delivery should be decoupled
- the target may be temporarily unavailable
- you want one shared architecture across several target types
- you need transformation, de-duplication, raise/clear correlation, or fan-out
- the target has no native COM integration

---

# When a native COM integration is enough

If COM already provides a native integration for a target and that native path meets the requirement, it is usually the simplest option.

Use the native integration when:

- the built-in workflow is sufficient
- no extra buffering or transformation layer is needed
- no multi-target fan-out is required
- no shared custom correlation logic is required

Use Relay + Shim when you additionally need:

- outbound-only customer connectivity
- durable queue buffering
- custom payload transformation or enrichment
- shared de-duplication
- raise/clear lifecycle correlation
- fan-out to multiple targets
- a common integration layer across native and non-native targets

---

# Architecture

## Relay path

The Relay is intentionally simple.

```text
COM request
   |
   +--> verification handshake
   |
   +--> shared-secret authentication
   |
   +--> request-size / JSON validation
   |
   +--> add relay metadata
   |
   +--> publish raw COM payload
            |
            v
         Queue
```

The Relay does **not**:

- normalize COM events
- interpret server conditions
- perform target-specific transformation
- correlate raise and clear
- call the final target

Those responsibilities belong to the Shim and `com-event-core`.

---

## Shim path

```text
Queue message
   |
   +--> receive
   |
   +--> normalize COM payload
   |
   +--> CanonicalEvent
   |
   +--> de-duplicate
   |
   +--> correlate raise / clear
   |
   +--> deliver to target adapter(s)
            |
            v
          Target
```

This boundary keeps the public Relay stateless and target-agnostic.

---

# Relay vs Shim responsibilities

| Capability | Relay | Shim |
|---|:---:|:---:|
| Public HTTPS endpoint | ✅ | — |
| COM verification handshake | ✅ | — |
| COM shared-secret validation | ✅ | — |
| Body-size / malformed JSON checks | ✅ | — |
| Add relay metadata | ✅ | — |
| Publish to queue | ✅ | — |
| Consume from queue | — | ✅ |
| Normalize to `CanonicalEvent` | — | ✅ |
| Evaluate `SERVER_MONITORS` | — | ✅ |
| De-duplication | — | ✅ |
| Raise / clear correlation | — | ✅ |
| Target adapter execution | — | ✅ |
| Partial-failure tracking | — | ✅ |
| Retry via queue redelivery | Queue-managed | ✅ |

---

# Delivery guarantees

The Relay architecture has two distinct reliability boundaries.

## Before queue enqueue

```text
COM -> Relay -> Queue
```

If the Relay successfully publishes the event to the queue:

```text
Relay -> 202
```

the event is durably handed off to the queue.

If enqueue fails:

```text
Relay -> 503
```

> **Important**
>
> COM does not retry failed webhook deliveries.
>
> A `503` protects the Relay from falsely acknowledging an event that was not queued, but the COM event itself is lost.

Repeated webhook failures may also cause COM to disable the webhook, so Relay readiness and queue health should be monitored.

---

## After queue enqueue

Once the event is successfully queued:

```text
Queue -> Shim -> Target
```

delivery is **at least once**.

That means the queue may redeliver a message after:

- Shim restart
- transient target failure
- connection interruption
- message-lock expiration
- consumer failure

The Shim uses per-adapter de-duplication from `com-event-core` to avoid repeating target actions unnecessarily.

Conceptually:

```text
queue redelivery
      |
      v
per-adapter dedup
      |
      +--> already delivered -> skip
      |
      +--> not delivered -> forward
```

---

## Queue consumption and delivery latency

A common question is *"how often does the Shim poll the queue?"*

The Shim does **not** poll on a fixed interval (ask → sleep → ask again). It uses **long polling**: it opens a receive call and the queue holds that call open until either a message arrives or a maximum wait window elapses.

```text
fixed-interval polling (NOT used):
  ask -> "nothing" (instant) -> sleep -> ask -> ...
  a message can wait up to one full interval before pickup

long polling (used):
  ask -> queue holds the call open ... -> message arrives -> returned immediately
  if the window elapses empty -> return -> ask again at once
```

Consequences:

- **Delivery is effectively immediate.** A queued event is returned to the Shim the moment it is enqueued — it does not wait for a timer.
- **Fewer idle requests.** While the queue is empty, one long-poll call covers the whole wait window instead of many short "nothing" round-trips (relevant to SQS request cost).

`RECEIVE_MAX_WAIT` sets only the **maximum time the queue holds an *empty* receive call before the Shim loops and re-issues it** — it is a ceiling on *idle waiting*, not a delay applied to real messages. Defaults: **20s** for SQS (the AWS long-poll maximum) and **30s** for Azure Service Bus. Lowering it does **not** speed up delivery (delivery is already immediate); it just makes the idle loop re-issue empty receives more often.

---

# Queue message outcomes

The Shim maps processing results to queue actions.

| Processing result | Queue action |
|---|---|
| All selected adapters succeed | Complete / delete message |
| One or more transient target failures | Abandon / make available for retry |
| Some adapters already succeeded | Skip them through per-adapter de-duplication |
| Invalid or malformed message | Dead-letter where supported/configured |

This supports safe partial failure.

Example:

```text
ServiceNow -> success
Splunk     -> success
PagerDuty  -> failure
```

On redelivery:

```text
ServiceNow -> skipped
Splunk     -> skipped
PagerDuty  -> retried
```

---

# Queue retention and dead-lettering

Durable queueing is not unlimited storage.

Queue configuration determines:

- how long messages can remain pending
- how many delivery attempts are allowed
- when a poison message is dead-lettered
- how long dead-lettered messages are retained

## Azure Service Bus

Review settings such as:

- message TTL
- lock duration
- max delivery count
- dead-letter queue monitoring

A message that exceeds the configured delivery-attempt limit is moved to the Service Bus dead-letter subqueue.

## Amazon SQS

Review settings such as:

- message retention period
- visibility timeout
- max receive count
- redrive policy
- Dead Letter Queue configuration

> SQS dead-letter behavior requires a configured redrive policy and DLQ.

These values determine how long a target can remain unavailable before messages expire or move to dead-letter storage.

---

# Network requirements

## Public side

| Source | Destination | Direction | Port |
|---|---|---|---|
| COM | Cloud Relay | HTTPS | 443 |

## Customer side

| Source | Destination | Direction | Port |
|---|---|---|---|
| Shim | Azure Service Bus | Outbound | 5671 AMQP/TLS or 443 AMQP-over-WebSockets |
| Shim | Amazon SQS | Outbound | 443 |
| Shim | Target platform | Outbound | Usually 443 |

No inbound connection into your environment is required.

If your network only permits HTTPS/443 egress, set `SERVICE_BUS_TRANSPORT=websocket` on the Shim (image `1.0.4` or later) to use AMQP-over-WebSockets on 443.

---

# Azure vs AWS

| Concern | Azure | AWS |
|---|---|---|
| Public Relay | Azure Container Apps | AWS App Runner |
| Durable Queue | Azure Service Bus | Amazon SQS |
| Secret store | Azure Key Vault | AWS Secrets Manager / SSM Parameter Store |
| Workload identity | Managed Identity | IAM role |
| Your on-premises queue access | Service Bus consumer | SQS consumer |
| Public TLS | Managed by platform | Managed by platform |

The architecture is cloud-agnostic:

```text
HTTP receiver
    |
QueuePublisher abstraction
    |
    +--> Azure Service Bus
    |
    +--> Amazon SQS
```

The platform manages the public TLS endpoint, underlying host/OS, and application scaling, significantly reducing public-edge operational overhead.

You still own and operate:

- application configuration
- cloud resource configuration
- identity and permissions
- secrets
- queue settings
- monitoring
- application/container updates
- target integration configuration

---

# Shim persistence and scaling

The Relay itself is stateless and can scale horizontally behind the managed cloud platform.

The Shim requires more care because de-duplication state is local by default.

Typical persistence:

```text
/data
 └── dedup.db
```

If duplicate suppression must survive Shim restarts, mount `DEDUP_DB_PATH` on persistent storage.

Example:

```text
DEDUP_DB_PATH=/data/dedup.db
```

---

## Multiple Shim consumers

Cloud queues support competing consumers:

```text
             +--> Shim A
Queue -------+
             +--> Shim B
```

However, `com-event-core` de-duplication currently uses local SQLite state.

Running several Shim instances without a shared deduplication design can reduce duplicate-suppression consistency across consumers.

Therefore:

> Treat a single persistent Shim instance as the simplest supported operational model unless you deliberately design and validate multi-consumer state behavior.

Horizontal Shim scaling requires a shared de-duplication backend, which is a future enhancement.

---

# Endpoints

The Relay exposes:

| Endpoint | Purpose |
|---|---|
| `GET /com/webhook` | COM verification handshake |
| `POST /com/webhook` | COM event receiver |
| `OPTIONS /glp/webhook` | HPE GreenLake rate-limit preflight |
| `POST /glp/webhook` | HPE GreenLake verification challenge and event receiver |
| `GET /healthz` | Process liveness |
| `GET /readyz` | Readiness including queue publisher availability |

Each webhook path is enabled by its own secret (see [Configuration](#configuration)). A path whose secret is not configured answers `404`.

Typical responses:

| Condition | Response |
|---|---|
| Valid verification challenge | `200` |
| Valid event successfully queued | `202` |
| Invalid shared secret (COM) or signature (GreenLake) | `401` |
| Request body too large | `413` |
| Malformed JSON | `400` |
| Queue enqueue failure | `503` |

A successful `202` means:

> the Relay accepted the event and durably handed it to the configured queue.

It does **not** mean the final target has already received the event.

---

# Quick start

The repository includes end-to-end deployment runbooks for both supported cloud providers.

## Azure

See [Deploy-End-to-End-to-Azure.md](docs/Deploy-End-to-End-to-Azure.md).

Typical flow:

1. Create Azure resource group
2. Create Service Bus namespace + queue
3. Deploy the published Relay image
4. Deploy Relay to Azure Container Apps
5. Configure secrets / Managed Identity
6. Start Shim on-prem
7. Register COM webhook
8. Test raise and clear

---

## AWS

See [Deploy-End-to-End-to-AWS.md](docs/Deploy-End-to-End-to-AWS.md).

Typical flow:

1. Create SQS queue
2. Create IAM roles/policies
3. Deploy the published Relay image
4. Deploy Relay to App Runner
5. Configure secrets
6. Start Shim on-prem
7. Register COM webhook
8. Test raise and clear

---

## Developer path: local development

For contributors and maintainers, the repository also includes
container/compose-oriented development paths. Customers should use the
published images and the Azure or AWS deployment runbooks above.

The important architectural rule remains:

```text
Relay -> queue
Shim  -> target
```

The Relay does not call target adapters directly.

---

# Configuration

Configuration is split by ownership.

---

## Relay-owned settings

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `COM_SHARED_SECRET` | One of the two secrets | — | Secret expected from COM. Enables `/com/webhook` |
| `GLP_WEBHOOK_SECRET` | One of the two secrets | — | HPE GreenLake webhook secret. Enables `/glp/webhook` |
| `GLP_WEBHOOK_SECRET_2` | No | — | Optional extra secret accepted for event signatures only (not the verification challenge). Rarely needed; see [Rotate the GreenLake secret without downtime](#rotate-the-greenlake-secret-without-downtime) |
| `GLP_ALLOWED_RATE` | No | unset | `WebHook-Allowed-Rate` returned to GreenLake: events per minute, or `*`. Unset lets GreenLake use its default. See [Rate limit negotiation](#rate-limit-negotiation-options-preflight) |
| `SHARED_SECRET_HEADER` | No | `x-shim-secret` | Header carrying the COM shared secret |
| `MAX_BODY_BYTES` | No | `262144` | Maximum accepted webhook body (256 KB) |
| `QUEUE_BACKEND` | No | `servicebus` | Queue backend: `servicebus` or `sqs` |
| `SERVICE_BUS_CONNECTION` | servicebus path | — | Service Bus publisher connection if not using identity |
| `QUEUE_NAME` | servicebus path | — | Service Bus queue name (example uses `com-events`) |
| `SQS_QUEUE_URL` | sqs path | — | SQS queue URL |
| `AWS_REGION` | sqs path | — | AWS region |

Where possible, prefer **cloud workload identity** — an Azure Managed Identity or an AWS IAM role attached to the running service — over static connection strings or access keys. The platform issues short-lived, auto-rotating tokens, so there is no long-lived queue secret to store, protect, or leak. Grant the identity least privilege on the one queue (`Send` for the Relay, `Listen` for the Shim). Fall back to a stored connection string / access key (via `SERVICE_BUS_CONNECTION` or AWS keys) only where workload identity is not available, such as local development.

Set `COM_SHARED_SECRET`, `GLP_WEBHOOK_SECRET`, or both. The Relay refuses to start when neither is configured.

---

## Shim-owned settings

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `QUEUE_BACKEND` | No | `servicebus` | Queue backend: `servicebus` or `sqs` (must match the relay) |
| `SERVICE_BUS_CONNECTION` | servicebus path | — | Service Bus consumer connection if not using identity |
| `QUEUE_NAME` | servicebus path | — | Service Bus queue (example uses `com-events`) |
| `SQS_QUEUE_URL` | sqs path | — | SQS queue URL |
| `AWS_REGION` | sqs path | — | AWS region |
| `TARGETS` | No | `webhook` | One or more target adapter names, comma-separated |
| `TARGET_TIMEOUT` | No | `15` | Per-target HTTP timeout, in seconds |
| `SERVICE_BUS_TRANSPORT` | No | `amqp` | Azure Service Bus only. Set to `websocket` to use AMQP over WebSockets (TCP 443) when outbound `5671` is blocked. Needs shim image `1.0.4` or later |
| `RECEIVE_MAX_WAIT` | No | `20` SQS / `30` Azure | Long-poll wait window per receive call, in seconds. Bounds *idle* waiting only — not a poll interval; see [Queue consumption and delivery latency](#queue-consumption-and-delivery-latency) |
| `SERVER_MONITORS` | No | `health` | Server conditions interpreted by Core |
| `DEDUP_DB_PATH` | No | `/data/dedup.db` | SQLite dedup database (container default) |
| `DEDUP_TTL_SECONDS` | No | `3600` | De-duplication retention window, in seconds |

Examples:

```bash
TARGETS=servicenow
```

```bash
TARGETS=servicenow,splunk
```

```bash
TARGETS=sentinel,pagerduty,teams
```

For supported adapters and target-specific variables, see:

[`com-event-core — Supported adapters`](../com-event-core/README.md#supported-adapters)

---

# Target adapters

The Relay project does not own target-specific mapping logic. All target adapters are implemented once in [`com-event-core`](../com-event-core/) and loaded by the Shim after it receives a queued raw COM payload, so adapter behavior is identical to the Bridge.

## Supported platforms

For the full list of supported platforms and their per-adapter details — category, role, authentication, whether COM offers a native integration, how a clear is delivered, and validation status — see the [supported-adapters table in `com-event-core`](../com-event-core/README.md#supported-adapters), the single source of truth.

**Target not listed?** You have two options:

- **Use the generic `webhook` adapter** to POST the `CanonicalEvent` as JSON to any HTTP endpoint — no code required.
- **Add your own adapter** if the target needs a specific API or payload shape — see [adding a new target](../com-event-core/README.md#adding-a-new-target).

## Selecting one or more targets

The Shim selects adapters with the `TARGETS` environment variable. Use one name, or several comma-separated to fan one COM event out to each target:

```bash
TARGETS=servicenow
TARGETS=servicenow,splunk
```

Separate the names with a bare comma and **no space** (`TARGETS=servicenow,splunk`).
An unquoted space makes the shell split the value, so only the first target is
applied — quote the whole assignment if you want the space: `-e "TARGETS=servicenow, splunk"`.

Each adapter also reads its own connection settings (URLs, credentials, tokens)
from environment variables or mounted secret files. To learn exactly which vars a
specific target needs, follow the four steps in
[Finding an adapter's environment variables](../com-event-core/README.md#finding-an-adapters-environment-variables)
— in short: find your adapter's `# --- Target: <Name> (<name>) ---` block in
[`shim/.env.example`](shim/.env.example) (required/optional/secret are flagged in
the comments), or read the adapter's own file in
[`com_event_core/adapters/`](../com-event-core/com_event_core/adapters/).

---

# Secrets management

Sensitive values should not be stored directly in plaintext `.env` files in production.

The shared secret-resolution pattern supports:

```text
NAME_FILE
```

before:

```text
NAME
```

This lets credentials be projected from external secret stores.

Examples:

```text
COM_SHARED_SECRET_FILE=/run/secrets/com_shared_secret
GLP_WEBHOOK_SECRET_FILE=/run/secrets/glp_webhook_secret
SERVICE_BUS_CONNECTION_FILE=/run/secrets/service_bus_connection
```

or target secrets handled through Core.

Supported deployment patterns include:

- Azure Key Vault-backed secret injection
- AWS Secrets Manager / SSM
- Docker secrets
- Kubernetes secret projections
- CSI secret drivers
- systemd credentials
- Vault Agent-rendered files

Use least-privilege credentials.

For Azure Service Bus, separate:

```text
Send
```

and:

```text
Listen
```

permissions between Relay and Shim where possible.

For AWS, use separate IAM policies for:

- Relay `SendMessage`
- Shim receive/delete actions

---

# Observability

The Relay and Shim should both be monitored.

## Relay

Monitor:

- `/healthz`
- `/readyz`
- request rate
- `401`
- `400`
- `413`
- `503`
- queue publish latency/failures
- container restarts

A `503` is particularly important because it means the COM event was not queued.

---

## Queue

Monitor:

- queue depth
- age of oldest message
- dead-letter count
- repeated delivery count
- message expiry risk

Queue depth growth usually indicates target or Shim delivery problems.

---

## Shim

Monitor:

- process health
- queue receive failures
- target HTTP/API failures
- retry frequency
- dedup DB accessibility
- message processing latency

Structured JSON logging is recommended so Relay and Shim logs can be correlated using relay/event metadata.

---

# COM and GreenLake webhook contracts

COM and HPE GreenLake use different webhook contracts. The Relay handles both, and after authentication both feed the same normalization, de-duplication and delivery pipeline.

| | COM | HPE GreenLake |
|---|---|---|
| Path | `/com/webhook` | `/glp/webhook` |
| Enabled by | `COM_SHARED_SECRET` | `GLP_WEBHOOK_SECRET` |
| Payload | COM resource JSON: a full server snapshot or an alert | CloudEvent (`id`, `type`, `source`, `data`) |
| Activation handshake | `GET` with `x-compute-ops-mgmt-verification-challenge`; the Relay echoes the token | Verification CloudEvent with `data.challengeRequest`; the Relay answers its HMAC-SHA256 with the secret |
| Event authentication | Static shared secret in a header (default `x-shim-secret`, set by `SHARED_SECRET_HEADER`). COM does not sign the payload | `HPE-Webhook-Signature: sha256=<hex>`, the HMAC-SHA256 of the raw body |
| Secret rotation | One secret at a time: update the COM webhook header and `COM_SHARED_SECRET` together | Two secrets during rotation (`hpe-webhook-signature2`), with no downtime |
| Rate negotiation | None | `OPTIONS` preflight, answered with `GLP_ALLOWED_RATE` |
| Retries | None: one `POST` per event, and a failed event is lost | Up to 20 times over 12 hours for retryable codes such as `503` |
| What disables the webhook | 10 consecutive failures (about 5 failures in the last 10 shows `WARNING`). A user must re-enable it | Immediately, on a `3xx`, a `500` or any non-retryable `4xx`/`5xx`, including `401` |
| Event lifecycle | Raise and clear: a clear closes the matching ticket | Informational only: never a clear |
| De-duplication key | Correlation key, action and severity, within `DEDUP_TTL_SECONDS` | CloudEvent `id` |

In both cases, acknowledge fast and deliver asynchronously: use `spool` mode on the Bridge, or the Relay and its queue.

---

# Register the webhook in COM

Point COM at the public Relay URL.

Example:

```text
https://com-relay.example.com/com/webhook
```

Configure the shared-secret header:

```text
x-shim-secret: <COM_SHARED_SECRET>
```

COM performs the verification handshake before activating the webhook.

The Relay echoes:

```text
x-compute-ops-mgmt-verification-challenge
```

as:

```json
{"verification":"<token>"}
```

For exact COM webhook filters covering:

- server health
- power
- connection
- subscription
- alert raise
- alert clear

see:

[`com-event-core — COM webhook filters and raise / clear lifecycle`](../com-event-core/README.md#com-webhook-filters-and-raise--clear-lifecycle)

---

# Register a webhook in HPE GreenLake

The Relay also receives **HPE GreenLake platform** webhooks, such as audit logs and expiring subscriptions, on a separate path:

```text
https://com-relay.example.com/glp/webhook
```

The GreenLake path is enabled by `GLP_WEBHOOK_SECRET`. One Relay can serve COM and GreenLake at the same time, or GreenLake only. The Bridge supports the same GreenLake path.

## How the Relay authenticates GreenLake

GreenLake uses a different contract from COM:

| Step | What GreenLake sends | What the Relay does |
|---|---|---|
| Verification | A CloudEvent of type `com.hpe.greenlake.events.v1beta1.webhooks.verification` with `data.challengeRequest` | Answers `200 {"verification": "<HMAC-SHA256(secret, challengeRequest)>"}` |
| Each event | Header `HPE-Webhook-Signature: sha256=<hex>`, the HMAC-SHA256 of the raw body | Verifies the signature before queuing. A missing or wrong signature gets `401` |
| Secret rotation | A second header, `hpe-webhook-signature2`, while the webhook holds two secrets | Accepts the event when either signature matches. See [Rotate the GreenLake secret without downtime](#rotate-the-greenlake-secret-without-downtime) |
| Rate negotiation | `OPTIONS` with `WebHook-Request-Origin` | Answers `200`, with `WebHook-Allowed-Rate` when `GLP_ALLOWED_RATE` is set |

The Relay queues each signed event unchanged. The Shim maps it to a `CanonicalEvent`.

## Rate limit negotiation (`OPTIONS` preflight)

GreenLake lets the receiving endpoint decide how many events per minute it can accept. Before delivering events, and again when the webhook is updated, tested, or health-checked, GreenLake sends an `OPTIONS` request to the webhook URL with the header `WebHook-Request-Origin: https://common.cloud.hpe.com`. The answer tells GreenLake the maximum delivery rate, and GreenLake never sends faster than that.

The Relay answers `200` with:

- `WebHook-Allowed-Origin`, echoing GreenLake's origin, as the CloudEvents webhook specification requires.
- `WebHook-Allowed-Rate`, only when `GLP_ALLOWED_RATE` is set: a positive number of events per minute, or `*` for unlimited.

Leave `GLP_ALLOWED_RATE` unset in most cases. GreenLake then applies its own default rate, and the queue behind the Relay absorbs bursts anyway. Set a value only when something downstream must be protected from bursts, for example a Bridge in `sync` mode that forwards each event inline to a slow target. A rate limit only slows delivery down; no event is dropped.

## Rotate the GreenLake secret without downtime

GreenLake signs every event with the webhook secret, and the Relay rejects any event whose signature it cannot verify with `401`, which **disables the webhook immediately**. With a single secret, changing it creates a gap: between the moment you change it in GreenLake and the moment the Relay has the new value, events are signed with a secret the Relay does not know, and the first one disables the webhook.

To avoid that gap, a GreenLake webhook can hold two secrets. GreenLake then signs each event twice and sends both signatures, in `HPE-Webhook-Signature` and `hpe-webhook-signature2`. The Relay accepts an event when either signature matches its secret.

GreenLake also re-runs the verification challenge every time the webhook is edited. The Relay answers the challenge with `GLP_WEBHOOK_SECRET` only, so that variable must always hold the secret GreenLake currently uses as its **primary**.

Rotation procedure, with the [HPE Compute Ops Management PowerShell library](https://github.com/jullienl/HPE-COM-PowerShell-Library):

```powershell
$NewSecret = Read-Host -AsSecureString "New GreenLake webhook secret"

# 1. Add the new secret as the second secret. GreenLake now signs every event
#    with both secrets; the Relay still verifies them with the current secret.
Set-HPEGLWebhook -Name "COM Event Relay" -SecondarySecret $NewSecret

# 2. On the Relay, set GLP_WEBHOOK_SECRET to the new secret and restart it.
#    Events still carry both signatures, so the new secret verifies them.

# 3. Make the new secret the primary and remove the second one. GreenLake
#    re-verifies the webhook with the new primary, which the Relay now has.
Set-HPEGLWebhook -Name "COM Event Relay" -Secret $NewSecret -SecondarySecret ([securestring]::new())
```

Each step keeps at least one signature the Relay can verify, and every re-verification uses a primary secret the Relay already knows.

`GLP_WEBHOOK_SECRET_2` is optional. It adds a second secret that the Relay accepts for **event signatures only**, never for the verification challenge. Use it only when the new secret must be accepted before GreenLake sends it, for example when several Relay instances are updated one by one. Remove it once the rotation is complete. It is not a way to serve several webhooks with different secrets: every GreenLake webhook that points at the same Relay must use the same secret.

## GreenLake delivery rules

GreenLake handles failures differently from COM, so read the Relay's responses accordingly:

- GreenLake **retries** a failed event up to 20 times over 12 hours, then drops it. A Relay `503` (queue unavailable) is retried.
- A `3xx`, a `500`, or any `4xx`/`5xx` that GreenLake does not list as retryable **disables the webhook immediately**. This includes `401`: a wrong secret on the Relay disables the webhook on the first event. Check the secret before registering the webhook.
- The verification challenge allows three attempts within about 10 seconds.

See the [GreenLake webhooks documentation](https://developer.greenlake.hpe.com/docs/greenlake/services/event/public/webhooks) for the full status-code table.

## Register the webhook

Register the webhook in **Manage Workspace → Automations → Webhooks** in the GreenLake console, or with the [HPE Compute Ops Management PowerShell library](https://github.com/jullienl/HPE-COM-PowerShell-Library). The examples below require `HPECOMCmdlets` 1.0.30 or later (`Update-Module HPECOMCmdlets`).

```powershell
$Secret = Read-Host -AsSecureString "GreenLake webhook secret"
New-HPEGLWebhook -Name "COM Event Relay" `
  -Destination "https://com-relay.example.com/glp/webhook" `
  -Secret $Secret `
  -AuthenticationType "No authentication"
```

Use the same value as the Relay's `GLP_WEBHOOK_SECRET`. The webhook moves from `PENDING` to `ACTIVE` once the Relay answers the verification challenge.

Then subscribe the webhook to event types, for example:

```powershell
Add-HPEGLWebhookSubscription -WebhookName "COM Event Relay" `
  -EventType "Expiring subscriptions"
```

A webhook can have up to five subscriptions, and a workspace up to five webhooks.

## Filter audit logs at the source

Audit logs are **high volume**. A single sign-in produces several records, for example workspace loading (`customer_management`) and session creation (`session_management`), and a sign-out produces a `user_management` record. Subscribing to every audit log quickly floods chat channels and log indexes.

Filter in GreenLake, so unwanted records are never sent. Add an `-EventFilter` on the audit-log category:

```powershell
Add-HPEGLWebhookSubscription -WebhookName "COM Event Relay" `
  -EventType "Audit log created" `
  -EventFilter "category eq 'user_management'"
```

The filter applies to the `category` field of the audit record, written without a `data/` prefix. Categories observed in audit events include `user_management`, `customer_management`, `session_management`, `credential_management` and `unified_eventing`.

A sign-in and a sign-out are recorded in different categories:

- A **sign-in** produces one `session_management` record (`Created Session successfully scoped for workspace…`) and two `customer_management` records (workspace loading). Filter on `session_management` to get one event per sign-in.
- A **sign-out** produces one `user_management` record (`User … logged out`).
- Each connection with the PowerShell library produces two `credential_management` records, because the library deletes and re-creates its temporary API credential (`GLP-COM_PS_Library_Temp_Credential_…`).

To receive both sign-ins and sign-outs, combine the categories:

```powershell
Add-HPEGLWebhookSubscription -WebhookName "COM Event Relay" `
  -EventType "Audit log created" `
  -EventFilter "category eq 'session_management' or category eq 'user_management'"
```

A subscription cannot be edited. To change its filter, remove it with `Remove-HPEGLWebhookSubscription` and add it again.

After creating or changing a filter, verify it: sign out of GreenLake and back in, and check that only the expected categories reach your targets.

## How GreenLake events are delivered

- Each GreenLake event becomes **one informational event** (severity `normal`). GreenLake events are one-off facts, so there is never a matching `clear`.
- An audit record's title is its description, for example `User … logged out`. The resource is the workspace name.
- De-duplication uses the CloudEvent `id`, so a GreenLake retry of the same event is not delivered twice.
- Send GreenLake events to chat, log or SIEM targets, such as Slack, Teams, Splunk, Sentinel, Elastic, Datadog or `webhook`. Ticketing and paging targets would open an item for every event, and nothing would ever close it.
- Audit records contain **personal data**: the user name, and often the client IP address. Check your data-handling requirements before forwarding them.

---

# Production checklist

Before production use, confirm:

- [ ] Relay public URL is reachable from COM
- [ ] Relay TLS is valid
- [ ] `COM_SHARED_SECRET` is configured securely
- [ ] if GreenLake webhooks are used: `GLP_WEBHOOK_SECRET` matches the GreenLake webhook secret, and audit-log subscriptions are filtered
- [ ] `/healthz` is monitored
- [ ] `/readyz` is monitored
- [ ] queue publish failures are alerted
- [ ] `503` behavior is understood
- [ ] webhook disablement after repeated failures is operationally understood
- [ ] queue retention is configured intentionally
- [ ] max delivery count / redrive policy is configured
- [ ] DLQ is configured where required
- [ ] DLQ is monitored
- [ ] Relay uses least-privilege send permissions
- [ ] Shim uses least-privilege receive permissions
- [ ] Shim outbound queue connectivity is verified
- [ ] Shim outbound target connectivity is verified
- [ ] persistent `DEDUP_DB_PATH` is considered
- [ ] raise and clear are tested end-to-end
- [ ] target outage and recovery are tested
- [ ] queue backlog/recovery behavior is tested
- [ ] secrets are not stored in source control
- [ ] logging and alerting are configured

---

# Project layout

```text
com-event-relay/
├── relay/
│   ├── app.py
│   ├── queue publishers
│   ├── Dockerfile
│   └── .env.example
│
├── shim/
│   ├── consumer
│   ├── Dockerfile
│   └── .env.example
│
├── docs/
│   ├── Deploy-End-to-End-to-Azure.md
│   └── Deploy-End-to-End-to-AWS.md
│
├── deploy/
│   ├── azure/
│   └── aws/
│
├── docker-compose.yml
└── README.md
```

The exact filenames may evolve, but the architectural split remains:

```text
relay/
  public receive + queue publish

shim/
  queue consume + com-event-core + target delivery
```

---

# Relationship to com-event-core

[`com-event-core`](../com-event-core/) contains:

- `CanonicalEvent`
- COM normalisation
- `SERVER_MONITORS`
- de-duplication
- raise/clear correlation
- target adapters
- fan-out
- partial-failure handling
- shared secret helpers

The Shim imports this package rather than duplicating it.

Therefore:

```text
adapter fix
   |
   v
com-event-core
   |
   +--> Relay Shim
   |
   +--> Bridge
```

A new adapter added to Core becomes available to both deployment models.

---

# Relationship to com-event-bridge

Both projects solve the same integration problem with different infrastructure boundaries.

```text
Relay
-----
COM -> managed cloud edge -> durable cloud queue -> outbound-only Shim -> Target
```

```text
Bridge
------
COM -> customer-hosted public edge -> local spool -> Target
```

Choose **Relay + Shim** when:

- no inbound customer-network path is allowed
- Azure or AWS is available
- managed public ingress is preferred
- cloud-queue durability is preferred
- public receive and internal delivery should be decoupled

Choose **Bridge** when:

- no managed cloud should be used
- public HTTPS ingress into the Bridge is acceptable
- a single-box deployment is preferred
- local spool durability is sufficient
