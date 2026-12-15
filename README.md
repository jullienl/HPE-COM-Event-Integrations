# HPE COM Event Integrations

Securely integrate **HPE Compute Ops Management (COM)** and **HPE GreenLake platform** webhook events with **ITSM, ITOM, SIEM, SOAR, ChatOps, incident-response, and observability platforms** such as **HaloITSM**, **Jira Service Management, Splunk, Microsoft Sentinel, OBM, DataDog, Microsoft Teams, Slack, Mattermost, or any webhook-compatible target**.

Two event sources are supported:

| Source | Examples | Webhook path |
|---|---|---|
| **HPE Compute Ops Management** | Server health, power, connection and subscription changes, COM alerts | `/com/webhook` |
| **HPE GreenLake platform** | Audit logs, expiring subscriptions, and other GreenLake CloudEvents | `/glp/webhook` |

Each source keeps its own authentication contract, a shared-secret header for COM and an HMAC signature for GreenLake, and both feed the same normalization, de-duplication and delivery pipeline.

The framework provides webhook validation, authentication, payload normalization, de-duplication, reliable delivery, raise/clear event correlation, and multiple deployment options, including an architecture that requires **no inbound network ports to be opened**.

<img src="docs/images/com-event-integration-diagram.png" alt="COM event integration architecture" width="1000" />

Two deployment scenarios are available:

- **Relay + Shim**: use a managed public cloud edge and keep your network outbound-only.
- **Bridge**: host the public HTTPS endpoint yourself with a single all-in-one receiver.

<img src="docs/images/com-event-integration-2-scenarios-diagram.png" alt="Two COM integration deployment scenarios" width="1000" />

The framework uses a shared `CanonicalEvent` model and a **rich, growing library of pluggable target adapters**: small, reusable components that translate normalized COM and GreenLake events into the API or webhook format expected by each destination. A single event can be **delivered simultaneously to multiple targets**, allowing the same event to trigger different workflows across ITSM, SIEM, monitoring, and collaboration platforms. Source-specific processing is implemented only once, while the same normalization, correlation, retry, and delivery logic is reused across all configured destinations. **New adapters can typically be added in minutes rather than days, with only a small amount of target-specific code.**

It also brings **AI-assisted incident investigation and remediation** to those deliveries: an optional stage where an AI agent analyzes the collected hardware evidence for a COM event and produces a structured incident report, observed facts kept separate from hypothesis, a likely root cause, a confidence assessment, and recommended diagnostic and remediation steps, attached to the ticket or chat message **before it is even created**. This turns event-driven operations from "a server is unhealthy" into "here's what's likely wrong, how sure we are, and what to do next." See [AI-assisted incident investigation and remediation](#ai-assisted-incident-investigation-and-remediation).

It ships as **ready-to-run, multi-architecture container images** published to **GitHub Container Registry (GHCR)** and configured entirely through environment variables and secrets: deploy quickly by passing your own parameters, with no code changes and nothing to build first.

> 📖 **New to the project?** Read the introductory blog post, [HPE COM Event Integrations: From HPE GreenLake and COM Events to AI-Assisted Investigation](https://jullienl.github.io/HPE-COM-Event-Integrations/), for a guided overview with worked examples of a COM server incident and an HPE GreenLake event.


> **Reference implementation**
>
> This repository provides open-source reference/sample implementations for HPE Compute Ops Management and HPE GreenLake event integrations. It is **not an officially supported HPE product**. It is intended to demonstrate, accelerate, and simplify COM integration patterns and can be forked or adapted for specific environments.


---

---

## Contents

- [Why this project?](#why-this-project)
- [What it provides](#what-it-provides)
- [How it works](#how-it-works)
- [Typical use cases](#typical-use-cases)
- [Quick start](#quick-start)
- [At a glance](#at-a-glance)
- [Deployment models](#deployment-models)
- [Which deployment should I choose?](#which-deployment-should-i-choose)
- [Supported integrations](#supported-integrations)
- [AI-assisted incident investigation and remediation](#ai-assisted-incident-investigation-and-remediation)
- [When should I use a native COM integration?](#when-should-i-use-a-native-com-integration)
- [Monitoring resources](#monitoring-resources)
- [Projects in this repository](#projects-in-this-repository)
- [Container images](#container-images)
- [Documentation](#documentation)
- [Roadmap](#roadmap)
- [License](#license)

---

# Why this project?

COM can send server-health transitions and alerts to HTTPS endpoints through webhooks.

In theory, a target that supports webhooks could receive those events directly. In practice, enterprise integrations usually require more than simply forwarding an HTTP payload.

| Challenge | Why direct webhook delivery is often insufficient |
|---|---|
| **Compatibility** | A target may support webhooks without supporting COM's verification handshake, shared-secret authentication, or payload structure. |
| **Payload transformation** | ITSM, ITOM, SIEM, monitoring, and incident-response products usually expect their own API or event schema. |
| **Reliability** | Production delivery commonly requires retry, buffering, retention, de-duplication, and safe handling of target outages. |
| **Event lifecycle** | A fault and its later recovery need to be correlated so the item opened by the raise can be resolved or closed. |
| **Security** | Hosting a public receiver can require inbound firewall access, certificate management, credential protection, and clear operational ownership. |
| **Fan-out** | The same COM event may need to create an incident, feed a SIEM, and notify an operations channel at the same time. |

This repository provides that integration layer once, with shared logic that can be reused across all supported targets.

---

# What it provides

## COM webhook compatibility

The receiver handles the COM webhook contract, including:

- verification handshake
- shared-secret authentication
- request validation and input hardening
- COM payload parsing

## Normalised event model

Every COM event is first converted into a neutral `CanonicalEvent`, and only then handed to a target adapter for delivery:

```text
COM-specific processing
        |
        v
  CanonicalEvent
        |
        v
Target-specific adapter
```

This keeps COM-specific parsing in one place and isolates it from the API details of each destination platform (ServiceNow, Jira, OpsRamp, Splunk, Datadog, and others). Each adapter only needs to understand the `CanonicalEvent`, not the COM webhook format.

## Pluggable adapters

A target adapter is a small component that translates a `CanonicalEvent` into the request expected by a specific destination platform. Adding an integration is primarily that mapping:

```text
CanonicalEvent -> target API
```

The COM receiver does not need to be redesigned for every new target.

## De-duplication

Repeated or redelivered COM events are suppressed so retries do not create duplicate tickets or alerts.

## Raise / clear correlation

A stable `correlation_key` ties a problem event to its recovery event.

Targets that support stateful objects can therefore close or resolve the object opened by the original raise.

## Reliable delivery

Depending on the deployment model:

- **Relay + Shim** uses Azure Service Bus or AWS SQS as the durable queue.
- **Bridge** can use an on-disk spool.

This allows receive and delivery to be decoupled and provides retry when a target is temporarily unavailable.

## Multi-target fan-out

A single COM event can be delivered independently to several different target adapters.

## Ready-to-deploy containerized solution

The Relay, Shim, and Bridge are packaged as ready-to-run container images, so deployment is quick and consistent across environments. All settings are supplied through configuration: the same images run everywhere without code changes.

- **Fast deployment**: prebuilt images start with a single run command; nothing to compile or package first.
- **Consistent runtime**: the same image behaves identically across development, test, and production.
- **Minimal host dependencies**: no language runtime or libraries to install on the host; only a container engine is required.
- **Simple upgrades**: move to a new version by pulling an updated image tag.
- **Easy rollback**: return to a previous version by redeploying an earlier image tag.
- **Portable deployment**: the same images run on-premises or on supported cloud platforms; only the supplied configuration changes.
- **Automation-friendly**: configuration through environment variables and secrets fits naturally into CI/CD and infrastructure-as-code workflows.

All deployment-specific behavior is supplied through configuration, including:

- COM shared secret
- deployment mode
- Azure / AWS queue settings
- target selection
- target credentials
- server conditions to monitor
- de-duplication settings
- delivery and timeout settings


## Secure outbound-only option

With **Relay + Shim**, the public endpoint lives in Azure or AWS and the on-premises shim consumes from the queue using outbound connectivity.

With this model, **no inbound network path is required into your environment**. (The **Bridge** model does require inbound HTTPS, since COM connects to it directly.)

---

# How it works

The core architecture intentionally separates COM-specific logic from target-specific logic.

<img src="docs/images/how-it-works-diagram.png" alt="COM-specific processing separated from target-specific adapters" width="900" />

A new integration generally does **not** require changing the COM webhook receiver.

Instead, a target adapter maps:

<img src="docs/images/target-adapter-map-diagram.png" alt="CanonicalEvent mapped to a target adapter" width="400" />


This keeps the COM contract, de-duplication, correlation, and delivery behavior consistent across adapters.

---

# Typical use cases

- Create or update a ticket, incident, or issue in an ITSM or incident-response platform (ServiceNow, Jira, PagerDuty, GitHub, and others) when a COM-managed server becomes unhealthy.
- Automatically resolve or close that item when COM reports the condition has recovered.
- Forward COM hardware and server events to a SIEM, ITOM/AIOps, or observability platform (Splunk, OpsRamp, Datadog, Dynatrace, Grafana, and others) for search, correlation, audit, or operational monitoring.
- Post operational notifications to a ChatOps channel such as Microsoft Teams, Slack, or Mattermost.
- Integrate COM with a platform that does not natively understand the COM webhook contract.
- Deliver COM events to an internal application **without opening inbound firewall ports**.
- Fan one COM event stream out to several operational systems at once, for example, open a ServiceNow incident, feed the same event to Splunk for audit, and post a Slack notification to the operations channel.
- Insert custom transformation, filtering, authentication, or enrichment between COM and the target.

---

# Quick start

**Need the simplest deployment?**

→ [`com-event-bridge`](com-event-bridge/)

**Need an outbound-only architecture with no inbound port into your network?**

→ [`com-event-relay`](com-event-relay/)

**Want to understand event normalisation or add a target adapter?**

→ [`com-event-core`](com-event-core/)

**Want the fastest path from an empty environment to a working COM-to-target pipeline?**

Follow an end-to-end deployment runbook:

- [Azure relay + on-prem shim](com-event-relay/docs/Deploy-End-to-End-to-Azure.md)
- [AWS relay + on-prem shim](com-event-relay/docs/Deploy-End-to-End-to-AWS.md)
- [Bridge (single-box on-prem)](com-event-bridge/docs/Deploy-End-to-End-On-Prem.md)

---

# Deployment models

## At a glance

<img src="docs/images/at-glance-diagram.png" alt="At glance architecture" width="1000" />

Two deployment models are available:

- **Relay + Shim**: use a managed public cloud edge and keep your network outbound-only.
- **Bridge**: run a single all-in-one receiver when you can expose an HTTPS endpoint that COM can reach.

Both models share the same normalisation, de-duplication, correlation, and target-adapter logic from `com-event-core`.

## 1. Relay + Shim

Recommended when the target resides in your restricted or private network.

<img src="docs/images/com-event-relay-architecture.png" alt="COM Event Relay architecture" width="800" />

### Benefits

- No inbound port into your network
- Cloud-managed public HTTPS edge
- Durable cloud queue
- Receive and delivery are decoupled
- Target outages do not require COM to retry directly
- Public receive and target delivery are decoupled and can be operated independently
- Suitable for private/internal targets

### Trade-offs

- Requires Azure or AWS
- Requires a cloud queue
- Two components are deployed: relay and shim
- Cloud resources introduce some operational cost

See [`com-event-relay`](com-event-relay/) for deployment details and [`end-to-end Azure deployment runbook`](com-event-relay/docs/Deploy-End-to-End-to-Azure.md) and [`end-to-end AWS deployment runbook`](com-event-relay/docs/Deploy-End-to-End-to-AWS.md) for step-by-step instructions to deploy the solution from scratch.

---

## 2. Bridge

Recommended when you can expose a public HTTPS endpoint that COM can reach and want the smallest deployment footprint.

<img src="docs/images/com-event-bridge-architecture.png" alt="COM Event Bridge architecture" width="800" />

The bridge performs the complete pipeline in one process:

```text
receive
  -> authenticate
  -> normalise
  -> de-duplicate
  -> correlate
  -> transform
  -> forward
```

### Benefits

- Single container
- No managed-cloud dependency
- Simple deployment model
- Optional on-disk spool for durable retry
- Full delivery path remains under your control

### Trade-offs

- You operate the public edge
- Requires public DNS
- Requires a CA-signed TLS certificate
- Requires inbound HTTPS connectivity to the bridge
- You own host and certificate lifecycle
- A single bridge does not provide the same queue-level resilience or horizontal receive/deliver scaling as Relay + Shim

The repository includes nginx + certbot support to help operate the public TLS edge.

See [`com-event-bridge`](com-event-bridge/) for deployment details and [`end-to-end deployment runbook`](com-event-bridge/docs/Deploy-End-to-End-On-Prem.md) for step-by-step instructions to deploy the Bridge solution from scratch.


---

# Which deployment should I choose?

<img src="docs/images/com-event-deployment-decision-tree.png" alt="COM Event Deployment Decision Tree" width="900" />

| Option | Use it when |
|---|---|
| **Relay + Shim** | You want the public edge in Azure/AWS, a durable queue, or no inbound network path into your environment. |
| **Bridge** | You can host the public HTTPS endpoint yourself and prefer a single all-in-one deployment. |
| **Native COM integration** | COM already provides a native integration for the target and that integration meets the requirement. |

---

## Why host the relay in Azure or AWS?

COM is a SaaS service and must send its webhook to a publicly reachable HTTPS endpoint.

That endpoint normally requires:

| Requirement | Managed-cloud relay |
|---|---|
| Public HTTPS URL | Provided by the managed application service |
| Valid TLS certificate | Managed by the platform |
| HTTPS ingress | Managed by the platform |
| Public host | Managed service rather than a customer-operated Internet-facing server |
| Scaling | Platform-managed |
| Durable buffering | Azure Service Bus or AWS SQS |

With the **Relay + Shim** architecture, only the cloud relay is publicly exposed. The on-premises shim connects outward to consume queued events and deliver them to the internal target.

This means there is **no inbound connection from COM into your network**.

---

## Which component does what?

| Feature | Bridge | Cloud Relay | On-prem Shim |
|---|---:|---:|---:|
| COM verification handshake | ✅ | ✅ | — |
| Shared-secret validation | ✅ | ✅ | — |
| Request/input hardening | ✅ | ✅ | — |
| Enqueue to durable cloud queue | — | ✅ | — |
| Consume from cloud queue | — | — | ✅ |
| Normalise to `CanonicalEvent` | ✅ | — | ✅ |
| De-duplication | ✅ | — | ✅ |
| Raise / clear correlation | ✅ | Event identity only | ✅ |
| Target adapter execution | ✅ | — | ✅ |
| Retry | ✅ via spool | Queue-driven | ✅ via redelivery |
| Durable buffer | Local spool | Cloud queue | Consumes cloud queue |
| Public HTTPS endpoint | ✅ you operate | ✅ platform-managed | — |
| Inbound customer-network path | Required | — | **Not required** |

For the exact count of queues, spools, and dedup stores per component (and
what changes, or doesn't, when AI enrichment is enabled), see [Durable state:
queues, spools, and dedup
stores](com-event-core/README.md#durable-state-queues-spools-and-dedup-stores)
in `com-event-core`.

---

# Supported integrations

This project ships with a rich set of built-in target adapters spanning **ITSM**, **ITOM / AIOps**, **SIEM**, **observability / monitoring**, and **incident-response / ChatOps**, plus a **generic webhook**, so a single COM event stream can drive service-management, operations, security, and collaboration platforms at the same time.

## Where the adapters live

All target adapters are implemented once in [`com-event-core`](com-event-core/) and reused by both deployment models, `com-event-relay` and `com-event-bridge`, so a fix or new mapping is inherited by both.

## Supported platforms

For the full list of supported platforms and their per-adapter details, category, role, authentication, whether COM offers a native integration, how a clear is delivered, and validation status, see the [supported-adapters table in `com-event-core`](com-event-core/README.md#supported-adapters), the single source of truth.

> ⚠️ **Reference implementations.** Every adapter is fully implemented against its target's API: connectivity, field mapping, authentication, and raise/clear handling are all in place. What is still pending for most is **validation against a live product**: the **GitHub**, **Slack**, **Mattermost**, **Teams**, and **Jira** adapters have been exercised end-to-end against a real target so far (raise *and* clear); the others have not yet been tested against a live instance (standing up every one of these platforms in a lab isn't feasible, and several also require paid licenses). Validate each adapter against your own environment before production use.
>
> 🙋 Contributions and live-tenant validation feedback are welcome. 

> 🚨 If you face any issue with an adapter integration, please [open an issue](https://github.com/jullienl/HPE-COM-Event-Integrations/issues) in the project.


**Target not listed?** You have two options:

- **Use the generic `webhook` adapter** to POST the `CanonicalEvent` as JSON to any HTTP endpoint, no code required.
- **Add your own adapter** if the target needs a specific API or payload shape, see [adding a new target](com-event-core/README.md#adding-a-new-target).


## Selecting one or more targets

Target adapters are selected with the `TARGETS` environment variable. Specify a single adapter or a comma-separated list to deliver each COM event to multiple destinations:

```bash
TARGETS=<name>
TARGETS=<name>,<name>,<name>
```

For example, to deliver events to Splunk, Microsoft Teams, and Jira Service Management:

```bash
TARGETS=splunk,teams,jira
```

Each adapter reads its own connection settings, URLs, credentials, tokens, and other target-specific parameters, from environment variables or mounted secret files. See [`com-event-core`](com-event-core/) and the individual project READMEs for configuration details.

### Multi-target delivery behavior

Each target is processed independently. De-duplication and raise/clear state are tracked per adapter, so the failure of one destination does not cause successful deliveries to be repeated.

If one target is temporarily unavailable:

1. deliveries to the other targets remain successful
2. the failed adapter is retried
3. successful deliveries are not duplicated

For reliable multi-target delivery, use the **Relay + Shim** queue or **Bridge spool mode**. Bridge `sync` mode is best-effort and does not provide durable retry.

> **Current limitation:** Multiple instances of the same adapter type, for example, two generic webhook targets or two Slack destinations, are not yet supported because adapters currently use global environment-variable names. Per-instance adapter configuration is listed in the [Roadmap](#roadmap).

---

# AI-assisted incident investigation and remediation

Optional, **off by default**, and layered on top of every target adapter above: before an event is delivered, an AI agent can analyze the hardware evidence collected for it and produce a structured incident report that lands **inside** the ticket, issue, or chat message at creation, not bolted on afterward.

The primary supported analyzer is the standalone [AI Gateway](https://github.com/jullienl/ai-gateway),
which provides the published `com-rca` agent and can use GitHub Copilot, OpenAI,
Anthropic, or an on-premises OpenAI-compatible model. See the [AI Gateway
Operator Guide](https://github.com/jullienl/ai-gateway/blob/main/GUIDE.md) for
deployment and provider configuration. The AI Gateway owns the agent prompt and
model connection; this project owns the enrichment input and output contract.
Any service implementing that contract can be used instead.

The report keeps **observed facts**, the specific signals found in the data, separate from **hypothesis**: it proposes a likely root cause, assesses its own confidence in that cause, and recommends further diagnostic checks and concrete remediation actions, without presenting an unverified guess as a definitive conclusion. Intelligent, event-driven operations, not just event forwarding.

AI enrichment applies to COM server and alert events only. HPE GreenLake events (audit logs, expiring subscriptions) are informational and carry no server to diagnose, so they are always delivered without analysis.

<img src="docs/images/ai-analysis-diagram.png" alt="AI-assisted incident investigation and enrichment" />

### How the analysis is built

COM provides the event and the affected server's state transition, but the
event alone does not contain the full hardware diagnosis. For an eligible
server raise event, the on-premises shim or bridge uses the iLO address carried
by the event to collect additional evidence from multiple Redfish resources,
including overall server health, thermal sensors, power supplies, memory,
storage and drives. It also reads the Integrated Management Log (IML) and keeps
the relevant non-OK entries.

The collected evidence is bounded to the most relevant component data and IML
messages, then sent to the AI analyzer together with the original COM event.
The analyzer uses this broader hardware context to produce the summary, likely
root cause, confidence, and recommended actions that are added to the ticket,
issue, or chat message. This gives the analysis component-level and historical
evidence that is not available in the COM event by itself.

### Choose an enrichment mode

AI enrichment is optional and disabled by default. When enabled, it adds context to the normalised COM event before delivery:

- `hpe_advisories` adds HPE Customer Advisory and firmware-compliance context.
- `ilo_ai` collects bounded Redfish evidence and sends it with the event to the configured AI analyzer.
- `hpe_advisories,ilo_ai` does both, so the analyzer receives the event, Redfish evidence, and relevant advisory context.

Configure enrichment on the on-premises Shim or Bridge with `ENRICHERS`.

Examples:

```bash
# Baseline delivery; enrichment disabled
unset ENRICHERS

# Advisory context only; no AI call
ENRICHERS=hpe_advisories

# AI analysis from Redfish evidence only
ENRICHERS=ilo_ai

# Advisory context plus AI analysis
ENRICHERS=ilo_ai,hpe_advisories
```

The two enrichers can be listed in either order; the gateway applies them in the required sequence.

Configure delivery destinations separately with `TARGETS`.

For Bridge deployments, AI enrichment requires durable delivery:

```text
DELIVERY_MODE=spool
SPOOL_PATH=/data/spool.db
```

### Available enrichment modes

| Setting | What it does | Required configuration |
|---|---|---|
| Unset or empty | Delivers the normalized event without advisory, iLO, or AI enrichment. | Normal delivery configuration |
| `hpe_advisories` | Adds matching HPE Customer Advisory and firmware-compliance context. It does not call the AI analyzer. | `COM_BASE_URL` plus COM client credentials or `COM_PAT` |
| `ilo_ai` | Collects bounded Redfish evidence and sends it with the event to the configured AI analyzer. | `AI_ANALYZER_URL`, iLO credentials, and a reachable management URL |
| `hpe_advisories,ilo_ai` | Adds advisory context and sends the event, Redfish evidence, and advisory context to the analyzer. | All prerequisites above |

### AI enrichment from Redfish evidence

When `ENRICHERS=ilo_ai`, the on-premises Shim or Bridge collects a bounded set
of Redfish evidence from the affected server and sends it with the COM event to
the configured analyzer. The analyzer returns the summary, likely root cause,
confidence, and recommended actions that adapters can include in the ticket,
issue, or notification.

<img src="docs/images/ai-assisted-investigation-diagram.png" alt="AI-assisted incident investigation and remediation sequence diagram" />

#### What it looks like

Three raise events, each with a different injected hardware fault, delivered with their AI analysis attached at creation:

| Slack — power fault | GitHub — memory fault | Jira — cooling fault |
|---|---|---|
| <img src="docs/images/slack-power-AI-analysis.png" alt="Slack message with AI analysis for a power fault" width="280" /> | <img src="docs/images/github-memory-AI-analysis.png" alt="GitHub issue with AI analysis for a memory fault" width="280" /> | <img src="docs/images/jira-cooling-AI-analysis.png" alt="Jira issue with AI analysis for a cooling fault" width="280" /> |

### AI enrichment with HPE Customer Advisories

When HPE Customer Advisory enrichment is enabled using  `ENRICHERS=ilo_ai,hpe_advisories`, the on-premises Shim or
Bridge retrieves the server's firmware bundle and related advisory data from
COM. It then combines that context with the COM event and bounded Redfish
evidence before sending the complete package to the AI Gateway for analysis.

<img src="docs/images/ai-assisted-investigation-with-CAs-diagram.png" alt="AI-assisted incident investigation with Customer Advisories enrichment" />

#### What it looks like

GitHub issue example: AI-assisted incident investigation with HPE Customer Advisory enrichment

| GitHub: AI + Customer Advisories | Jira: AI + Customer Advisories |
|---|---|
| <img src="docs/images/github-CA-AI-analysis.png" alt="GitHub issue with AI-assisted incident investigation with Customer Advisories enrichment" width="280" /> | <img src="docs/images/jira-CA-AI-analysis.png" alt="Jira issue with AI-assisted incident investigation with Customer Advisories enrichment" width="280" /> |


### To learn more

AI enrichment is fail-open and optional. The [AI analysis enrichment guide](com-event-core/README.md#ai-analysis-enrichment)
covers the full flow, configuration, analyzer contract, returned fields, and
delivery behavior, including analyzer outages, Redfish failures, timeouts,
caching, budget limits, worker latency, queue or spool backpressure, and
condition-level isolation. 

---

# When should I use a native COM integration?

If COM already provides a native integration for the target **and it meets your requirements**, that path is normally the simplest option.

Today, this is particularly relevant for **ServiceNow** and **OpsRamp**.

Use the native integration when:

- the native integration's connectivity and workflow requirements meet your needs
- the native payload and behavior meet your requirements
- you do not need an additional buffering or transformation layer

Use this framework when you need capabilities such as:

- **no inbound firewall port into your environment**
- durable buffering and retry
- custom payload transformation or enrichment
- de-duplication
- raise/clear lifecycle correlation
- fan-out to several targets
- a target without native COM support
- a single shared integration architecture across multiple target products

Even for ServiceNow or OpsRamp, Relay + Shim can be useful when the internal endpoint must remain private.

---

# Monitoring resources

The framework normalises three COM resource families: server snapshots, alert
lifecycle events, and a generic fallback for anything else. Servers are the
richest case: one webhook snapshot can evaluate several independent
conditions at once, each with its own raise/clear lifecycle, controlled by
`SERVER_MONITORS`.

## Description

| Resource | Delivered COM `type` | Behavior |
|---|---|---|
| Server | `compute-ops-mgmt/server` | Evaluates configured conditions such as health, power, connection, and subscription |
| Alert | `compute-ops-mgmt/alert` | Raises on alert creation and clears when the alert is resolved/deleted |
| Generic | Other resource types | Delivered as a generic raise event |

## Server conditions

A COM server webhook delivers the server's **full current state**, not a diff
of what changed. `SERVER_MONITORS` tells the framework which conditions
inside that snapshot to turn into raise/clear events:

```bash
SERVER_MONITORS=health,power,connection,subscription
```

`health` is the default when `SERVER_MONITORS` is unset.

| Condition | Raises when | Clears when | Canonical severity |
|---|---|---|---|
| `health` *(default)* | Hardware health summary leaves `OK` | Health summary returns to `OK` | Mapped from COM's own health value |
| `power` | Server powers off | Server powers back on | `warning` |
| `connection` | Server disconnects from COM | Server reconnects to COM | `major` |
| `subscription` | Subscription leaves `SUBSCRIBED`, or expires | Subscription is `SUBSCRIBED` and not expired | `minor` |

### Monitoring more than one condition at a time

Each enabled condition is evaluated independently and gets its own
correlation identity:

```text
server:<serial>:health
server:<serial>:power
server:<serial>:connection
server:<serial>:subscription
```

So, for example, `SERVER_MONITORS=health,power` on one server raises and
clears a health incident and a power incident independently: recovering
power never closes a health incident, and vice versa.

Because a server webhook is a full-state snapshot, **every enabled condition
is re-evaluated on every delivery**, not only the one that actually changed.
A healthy condition therefore produces a repeated clear candidate on every
snapshot:

- De-duplication suppresses the repeated no-op clears for **stateful**
  targets (ServiceNow, Jira, GitHub, and others): they search for an open
  item to close and silently do nothing when none exists.
- **Post-only chat adapters** (Slack, Mattermost, Teams) have no such lookup: they
  simply post. So with `SERVER_MONITORS=health,power`, a snapshot with
  critical health but healthy power posts both a critical **health** message
  and a `Resolved` **power** message, on every delivery. This is accurate
  (power really is healthy), just noisier in chat.

**Recommendation:** enable only the conditions you actually want alerts on,
rather than all four by default.

### Splitting monitors across multiple deployments

Running one shim/bridge deployment **per monitored condition**, instead of
one deployment with `SERVER_MONITORS=health,power,connection,subscription`,
is a supported pattern. It does not, by itself, reduce total message volume
(see above); it's worth it when you want:

- **Per-condition target routing.** `TARGETS` and every adapter's
  configuration (`SLACK_WEBHOOK_URL`, `GITHUB_REPO`, and so on) apply
  uniformly to every condition a deployment evaluates, and adapters read
  fixed global environment variables, so one process cannot send `health` to
  one Slack channel and `power` to another (see [Current
  limitations](com-event-core/README.md#current-limitations)). Two
  deployments, each with its own `SERVER_MONITORS` and adapter config, can.
- **No cross-condition noise in a shared channel.** If each deployment only
  enables the conditions it should alert on, a post-only chat adapter (Slack,
  Mattermost, Teams) never posts a `Resolved` message for a condition nobody asked that
  channel about.
- **Isolating AI-enrichment latency.** Enrichment runs serially on a single
  worker thread per deployment; a slow analyzer call triggered by one
  condition can delay delivery for every other condition sharing that
  process. Separate deployments isolate that blast radius, see [Latency,
  throughput, and
  concurrency](com-event-core/README.md#latency-throughput-and-concurrency)
  in `com-event-core`.
- **Independent failure domains.** A stuck target, a full spool, or an
  exhausted AI budget for one condition's deployment doesn't affect another.

**What it costs:** each split-out deployment needs COM webhook subscriptions
covering both problems and recoveries for its monitored conditions. Use one
[broader filter](com-event-core/README.md#one-webhook-for-multiple-conditions-and-both-states)
or multiple narrower filters, and route those subscriptions to the Relay for
that workflow. Each workflow also needs its own container/process and secrets.
For example, a health workflow can add `ilo_ai` and deliver to an ITSM target,
while a separate power workflow sends chat notifications without AI enrichment.
For **Relay + Shim**, each split workflow needs its **own Relay instance and
queue**, because each Relay instance is configured to send to one queue. A
Relay can receive multiple COM webhooks when they all feed that same workflow.
Different workflows must use different Relay instances and queues; shims
sharing one queue compete for messages rather than each receiving a copy, so
one can consume and acknowledge a snapshot the other needed. See [Multiple
Shim consumers](com-event-relay/README.md#multiple-shim-consumers) for the
underlying constraint. The **Bridge**'s spool is already local to each process,
so this doesn't apply there.

**When one deployment is enough:** every monitored condition should go to
the same target(s) and you don't need to isolate AI-enrichment latency.
Enabling only the conditions you care about (see above) already removes the
chat-noise problem without splitting anything.

## COM event lifecycle

For lifecycle-aware integrations, configure COM to send both:

1. the **problem transition**
2. the **recovery transition**

to the same relay or bridge endpoint.

The framework then assigns a stable correlation key, conceptually:

```text
server:<serial>:<condition>
```

or:

```text
alert:<id>
```

A later clear can therefore resolve the exact object created by the raise.

De-duplication also includes the event action, so a raise and its clear are never mistaken for the same delivery.

For the exact COM webhook filters and lifecycle examples, see the project documentation and [`com-event-core`](com-event-core/).

---

# Projects in this repository

- [`com-event-relay`](com-event-relay/): cloud relay + outbound-only shim; use when the internal target must **not** be directly reachable from COM.
- [`com-event-bridge`](com-event-bridge/): single-box all-in-one receiver; use when you can host the public HTTPS endpoint yourself and want the smallest footprint.
- [`com-event-core`](com-event-core/): shared package (`CanonicalEvent`, normalisation, de-duplication, raise/clear correlation, all built-in adapters) used by both deployment models, so a fix or new mapping is made once and inherited by both.

---

# Container images

CI builds multi-architecture images for `amd64` and `arm64` and publishes them to GHCR.

```text
ghcr.io/jullienl/com-event-relay
ghcr.io/jullienl/com-event-shim
ghcr.io/jullienl/com-event-bridge
```

The images are self-contained. Building from the repository root includes the local `com-event-core` package, so a separate package publication step is not required.

---

# Documentation

## End-to-end deployment runbooks

Use the deployment runbooks for the fastest path from an empty environment to a working COM-to-target pipeline:

- [`Azure end-to-end deployment`](com-event-relay/docs/Deploy-End-to-End-to-Azure.md): Azure relay + on-prem shim
- [`AWS end-to-end deployment`](com-event-relay/docs/Deploy-End-to-End-to-AWS.md): AWS relay + on-prem shim
- [`Bridge end-to-end deployment`](com-event-bridge/docs/Deploy-End-to-End-On-Prem.md): single-box on-prem deployment

Each flow covers the public receiver, COM webhooks, raise/clear behavior, and target delivery.

## Reference documentation

- [Introductory blog post](https://jullienl.github.io/HPE-COM-Event-Integrations/): guided overview of the project, its architecture, deployment models and AI-assisted investigation, with worked examples
- [`ARCHITECTURE.md`](ARCHITECTURE.md): implementation-level architecture and process mapping
- [`com-event-core/README.md`](com-event-core/README.md): adapter framework and adding new targets
- [`com-event-relay/README.md`](com-event-relay/README.md): relay/shim architecture and configuration
- [`com-event-bridge/README.md`](com-event-bridge/README.md): bridge configuration and deployment
- [`com-event-bridge/HARDENING.md`](com-event-bridge/HARDENING.md): on-prem hardening guidance
- [`AI Gateway`](https://github.com/jullienl/ai-gateway) (separate repo): the ready-to-run analyzer behind `ENRICHERS=ilo_ai` — only needed when [AI-assisted incident investigation](#ai-assisted-incident-investigation-and-remediation) is enabled

---

# Roadmap

Planned or candidate improvements include:

- **Async post-creation AI analysis**  
  Deliver the ticket immediately, run the [AI analysis](com-event-core/README.md#ai-analysis-enrichment) out-of-band, then append it to the already-created item (a comment on the GitHub/Jira issue, a thread reply in Slack/Teams). Removes analysis latency from the delivery path entirely. Needs an `update(event)` addition to the adapter contract for stateful targets.

- **Concurrent AI enrichment**  
  `ENRICHERS` currently runs serially, one raise event at a time, on the same worker thread that drains the Bridge's spool or the Shim's queue (see [Latency, throughput, and concurrency](com-event-core/README.md#latency-throughput-and-concurrency)). A worker pool for enrichment would let a slow analyzer call delay only its own event, without needing to split conditions across separate deployments.

- **Multiple instances of the same adapter type**  
  Add per-instance configuration namespaces so two webhooks, two Slack targets, or two instances of another adapter can coexist.

- **Shared de-duplication backend for horizontal Shim scaling**  
  The Shim's dedup store is local SQLite, so running several Shim instances against the same queue (see [Multiple Shim consumers](com-event-relay/README.md#multiple-shim-consumers)) can reduce duplicate-suppression consistency. Moving dedup state to a shared backend would make multi-consumer Shim scaling safe.

- **Additional live-tenant validation**  
  Exercise more built-in adapters end-to-end against real target environments.

- **More target adapters**  
  New integrations remain small `CanonicalEvent -> target API` mappings in `com-event-core`.

- **Additional shim deployment helpers**  
  Provide ready-made ways to run the on-prem outbound shim as a supervised, auto-restarting service, for example a `systemd` unit for bare-metal/VM hosts and a Compose/Kubernetes manifest for container hosts, so it survives reboots and crashes without manual intervention.

- **Infrastructure-as-code templates**  
  Add declarative templates (Azure Bicep, AWS CloudFormation) that create the cloud relay stack, the receiver, the durable queue, and the required roles, in one reproducible command, plus a simplified parameter-driven entry point instead of running many individual CLI steps.

Contributions and real-world adapter feedback are welcome.

---

# License

MIT: see [`LICENSE`](LICENSE).
