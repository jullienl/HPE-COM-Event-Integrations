# Deploy the single-box bridge on-prem — end-to-end runbook (GitHub Issues target)

A step-by-step guide to stand up the **single-box `com-event-bridge`** on your own
hardware and take it for a first real-world spin using the **GitHub Issues**
adapter: a COM *server health CRITICAL* opens an issue, and the matching
*recovery* closes it.

This is the on-prem, no-cloud counterpart of the relay runbooks
([Azure](../../com-event-relay/docs/Deploy-End-to-End-to-Azure.md) /
[AWS](../../com-event-relay/docs/Deploy-End-to-End-to-AWS.md)). Instead of a cloud
relay + queue + outbound shim, **one container** does the whole pipeline —
receive, transform, forward — with an on-disk **spool** as the durable buffer.

```
COM   ──webhook──►   [ nginx :443 (TLS) ]  ──►  [ BRIDGE :8080 ]  ──►   spool (SQLite)
    (public HTTPS)    cert + rate-limit         handshake + secret        │
                       (you host this)          normalise + deliver       │ (background worker)
                                                                          ▼
                                                                    GitHub Issues
                                                           (open on raise / close on clear)
```

**What you deploy where — all on one box you own**

| Piece | Role |
|-------|------|
| **nginx** (`:80`/`:443`) | Public TLS edge: terminates HTTPS with a CA-signed cert, rate-limits, proxies to the bridge (`bridge:8080` in the Compose stack, `127.0.0.1:8080` with nginx on the host). |
| **certbot** | Issues + auto-renews the Let's Encrypt certificate (or bring your own corporate CA). |
| **bridge** (`:8080`, internal) | Answers COM's handshake, validates the shared secret, normalises the event, and delivers it — persisting events locally and retrying while spool capacity is available. |
| **spool + dedup** (`/data`) | On-disk SQLite buffer (durable) + de-dup store, on a mounted volume. |

> **The trade-off vs the relay.** Here **you own the public edge**: a public DNS
> name, an inbound `443` open to COM, TLS/cert lifecycle, and host patching. In
> return there's **zero cloud footprint** — everything runs in one box in your
> DMZ. If you can't expose any inbound port, use the
> [cloud relay + outbound shim](../../com-event-relay/docs/Deploy-End-to-End-to-Azure.md)
> instead.

---

## Contents

- [0. Prerequisites](#0-prerequisites)
- [1. Prepare the target application](#1-prepare-the-target-application)
- [2. DNS + firewall (the public edge)](#2-dns--firewall-the-public-edge)
- [3. Configure the bridge](#3-configure-the-bridge)
- [4. Deploy the stack (bridge + nginx + certbot)](#4-deploy-the-stack-bridge--nginx--certbot)
- [5. Verify the bridge before wiring COM](#5-verify-the-bridge-before-wiring-com)
- [6. Configure the COM webhook](#6-configure-the-com-webhook)
- [7. End-to-end test](#7-end-to-end-test)
- [8. Troubleshooting](#8-troubleshooting)
- [9. Tear down](#9-tear-down)

---

## 0. Prerequisites

- **A Linux host in your DMZ** (VM or bare metal) with a **public IP** reachable
  from the internet on **`443`**, and **outbound** internet to your target
  (GitHub here). 1 vCPU / 1 GB RAM is plenty.
- **Docker** on that host. The **Compose plugin** is additionally required for
  Option A:
  ```bash
  docker version        # Server section must print
  docker compose version
  ```
- **Published Bridge image:** `ghcr.io/jullienl/com-event-bridge:1.0.7`.
-  Option B pulls this image directly and does not require a repository
  checkout. Option A requires the repository's Compose, nginx, certbot, and
  environment-template files, but does not build the image locally.
- A **public DNS name** you control (e.g. `com-bridge.example.com`) that you can
  point at the host's public IP (step 2).
- A **GitHub repository** you can create issues in (a throwaway repo is ideal for
  the test) and rights to create a **GitHub Personal Access Token** (step 1).
- Access to configure a **COM webhook** in the HPE GreenLake / Compute Ops
  Management console.

---

## 1. Prepare the target application

This runbook uses **GitHub Issues** as the example target. **Any other target**
(ServiceNow, Slack, Jira, a generic webhook, …) works the same way — only the
credential differs: follow **that application's own documentation** to generate
the API token / key / webhook URL it needs, then set that adapter's env vars in
the bridge `.env` (see [bridge/.env.example](../bridge/.env.example) for every
adapter's variables).

> **Which env vars does my target need?** Each adapter reads its own set of
> variables (URLs, credentials, options). To find exactly which ones — and which
> are required vs optional vs secret — follow the four steps in
> [Finding an adapter's environment variables](../../com-event-core/README.md#finding-an-adapters-environment-variables):
> pick your adapter name for `TARGETS`, open its
> `# --- Target: <Name> (<name>) ---` block in
> [bridge/.env.example](../bridge/.env.example), and set the vars it lists (step 3).

For the GitHub example:

1. Create (or pick) a repository, e.g. `your-org/com-issues`.
2. Create a **fine-grained PAT**: GitHub → *Settings → Developer settings →
   Personal access tokens → Fine-grained tokens → Generate new token*.
   - **Repository access:** *Only select repositories* → pick your repo.
   - **Permissions → Repository permissions → Issues: Read and write.**
   - (Classic PAT alternative: the `repo` scope also works.)
3. Copy the token — you'll put it in the bridge `.env` as `GITHUB_TOKEN` (step 3).

The GitHub adapter reads: `GITHUB_REPO` (required, `owner/repo`), `GITHUB_TOKEN`
(required), and optionally `GITHUB_API_URL` (GitHub Enterprise Server) and
`GITHUB_LABELS` (extra labels on new issues).

---

## 2. DNS + firewall (the public edge)

### Option A: Docker Compose (recommended)

Use the full Compose stack when you want the Bridge, nginx TLS reverse proxy,
and certbot renewal on the same host. It uses the published Bridge image and
requires no local image build. Follow the numbered DNS, configuration, and
certificate steps below, then continue with [step 5: Verify the bridge](#5-verify-the-bridge-before-wiring-com).

Quick command path:

```bash
# From a checkout containing com-event-bridge/docker-compose.yml.
cd com-event-bridge
cp bridge/.env.example bridge/.env
# Edit bridge/.env and deploy/nginx/com-event-bridge-compose.conf with your values.

docker compose -f docker-compose.yml -f docker-compose.bootstrap.yml up -d nginx
docker compose run --rm --entrypoint certbot certbot certonly \
  --webroot -w /var/www/certbot \
  -d <your-fqdn> \
  --email ops@example.com --agree-tos --no-eff-email
docker compose -f docker-compose.yml -f docker-compose.bootstrap.yml stop nginx
docker compose pull bridge
docker compose up -d
```

Then verify the stack and register the COM webhook as described in the detailed
steps below.

Use the quick commands only after completing the DNS, firewall, hostname, and
target configuration prerequisites below. Steps 3 and 4 explain the same
actions in detail.

### Option B: Docker Run behind an existing reverse proxy

Use this path when nginx, Caddy, an enterprise load balancer, or another
TLS-terminating reverse proxy already owns the public hostname and certificate.
This runs only the published Bridge image. The reverse proxy must forward
`/com/webhook` and the health endpoints to `127.0.0.1:8080`, plus `/glp/webhook`
if the Bridge also receives HPE GreenLake events.

Create a host configuration file such as `/etc/com-event-bridge/bridge.env`
using the settings in [step 3](#3-configure-the-bridge), then run:

```bash
docker pull ghcr.io/jullienl/com-event-bridge:1.0.7
docker volume create bridge-data
docker run -d --name com-event-bridge --restart unless-stopped \
  -p 127.0.0.1:8080:8080 \
  -v bridge-data:/data \
  --env-file /etc/com-event-bridge/bridge.env \
  ghcr.io/jullienl/com-event-bridge:1.0.7
```

Do not expose port `8080` publicly. Configure the existing reverse proxy to
forward HTTPS traffic to `http://127.0.0.1:8080`, then continue with [step 5:
Verify the bridge](#5-verify-the-bridge-before-wiring-com). Certificate
issuance, renewal, DNS, and public firewall rules remain the responsibility of
that reverse-proxy deployment. For this path, keep the Bridge settings in
`/etc/com-event-bridge/bridge.env`; the Compose `.env` and nginx files are not
used by the Docker Run command.

The detailed DNS and firewall steps below apply to Option A. For Option B,
verify the equivalent controls in the existing reverse proxy before continuing.

Because the bridge **is** the public endpoint, COM has to reach it over public
HTTPS with a valid certificate. Before deploying:

1. **Point DNS at the host.** Create an `A`/`AAAA` record for your name (e.g.
   `com-bridge.example.com`) → the host's public IP. Confirm it resolves:
   ```bash
   dig +short com-bridge.example.com
   ```
2. **Open inbound `443`** (and `80`, needed once for the ACME HTTP-01 challenge)
   from the internet to the host. Ideally restrict the source to COM's egress
   ranges — but note HPE documents these as **infrastructure-managed and subject
   to change**, so pin them cautiously and revisit:
   [GreenLake webhooks FAQ → source IPs](https://developer.greenlake.hpe.com/docs/greenlake/guides/public/frequently_asked_questions/webhook_faq).
3. **Open outbound `443`** to your target (`api.github.com` here).

> Everything else stays closed — the bridge app is not published on a public port
> (internal to the Compose network, or bound to `127.0.0.1:8080` with Docker Run)
> and is only reachable through nginx.

---

## 3. Configure the bridge

Create the bridge config from the template and fill in the essentials.
Option A uses the repository template:

```bash
cp bridge/.env.example bridge/.env
```

Option B does not require a repository checkout. Create the host file used by
the Docker Run command instead:

```bash
sudo install -d -m 750 /etc/com-event-bridge
sudo touch /etc/com-event-bridge/bridge.env
sudo chmod 600 /etc/com-event-bridge/bridge.env
```

Set the same variables below in either `bridge/.env` or
`/etc/com-event-bridge/bridge.env`.

Edit the selected env file and set at least: `bridge/.env` for Option A, or
`/etc/com-event-bridge/bridge.env` for Option B.

```ini
# --- COM authentication ---------------------------------------------------
# Long random secret COM must present on every event:
#   openssl rand -hex 32
COM_SHARED_SECRET=<paste 64-hex secret>
SHARED_SECRET_HEADER=x-shim-secret

# --- Delivery mode --------------------------------------------------------
# spool (default, durable): persist locally, ack COM immediately, background
# worker drains + retries. Needs a durable SPOOL_PATH — the image defaults it to
# /data/spool.db and the compose stack mounts a volume there, so leave it.
DELIVERY_MODE=spool
SPOOL_PATH=/data/spool.db

# --- Target ---------------------------------------------------------------
TARGETS=github
GITHUB_REPO=your-org/com-issues
GITHUB_TOKEN=<your-fine-grained-PAT>

# --- Server monitored conditions ------------------------------------------
# health (default) / power / connection / subscription — comma-separated.
SERVER_MONITORS=health
```

- **`COM_SHARED_SECRET`** — generate it now and keep it; you'll paste it into the
  COM webhook in step 6. `openssl rand -hex 32` gives a 64-hex value.
- **`DELIVERY_MODE=spool`** is the safe default and the reason to run the bridge:
  it acks COM with `202` immediately and a background worker retries delivery, so
  a GitHub outage does not immediately lose accepted events while configured
  spool capacity is available, and it does not degrade the COM webhook. If both
  spool lanes fill, new events receive `503` and COM does not retry them. It
  **requires** a durable `SPOOL_PATH`; the bridge **refuses to start** if
  `DELIVERY_MODE=spool` and `SPOOL_PATH` is unset (an ephemeral path would
  silently lose the backlog on restart). The image + compose already wire
  `/data/spool.db` on a named volume, so the default just works.
- **`SERVER_MONITORS`** picks which server conditions open/close an item. A
  condition you **don't** list is simply not monitored — and **each one you add
  needs a matching COM webhook** (step 6). See the
  [Env vars reference](#env-vars-reference) below.

> **Secrets from files (vault) — recommended for production.** Every sensitive
> value (`COM_SHARED_SECRET`, `GITHUB_TOKEN`, any adapter token) also accepts a
> **`<NAME>_FILE`** form: point it at a file the bridge reads at startup instead
> of the plain env var. File-backed secrets don't leak via `docker inspect`,
> `/proc/<pid>/environ`, or child processes. The compose file has a commented
> `secrets:` block that mounts them at `/run/secrets/<name>`; full wiring (Docker
> secrets, systemd `LoadCredential`, Vault Agent, K8s CSI) is in the bridge
> README's [Secrets management](../README.md#secrets-management).

### Env vars reference

Key env vars (full list in [bridge/.env.example](../bridge/.env.example)):

| Var | Value here | Notes |
|-----|-----------|-------|
| `COM_SHARED_SECRET` | your 64-hex secret | Also accepts `COM_SHARED_SECRET_FILE`. |
| `SHARED_SECRET_HEADER` | `x-shim-secret` | Header COM sends the secret in; must match the webhook. |
| `MAX_BODY_BYTES` | `262144` (default) | 256 KB body cap → `413` if exceeded (also enforced in nginx). |
| `DELIVERY_MODE` | `spool` | `spool` (durable, default) or `sync` (best-effort, lossy). |
| `SPOOL_PATH` | `/data/spool.db` | **Required in spool mode**; must be on the mounted volume. |
| `SPOOL_MAX_BYTES` | `52428800` (default) | Normal enriched backlog cap (50 MB); when full, the unenriched overflow lane is used. |
| `SPOOL_OVERFLOW_MAX_BYTES` | `10485760` (default) | Unenriched overflow cap (10 MB); `503` only when both lanes are full. |
| `TARGETS` | `github` | One name, or comma-separated without space to fan out (`github,slack`). |
| `GITHUB_REPO` / `GITHUB_TOKEN` | your repo + PAT | `GITHUB_REPO` is the **`owner/repo` slug only**, not a URL. Token needs **Issues: read/write**. |
| `SERVER_MONITORS` | `health` | Watch server health (default). Add more as a **comma-separated** list without space — `health,power,connection,subscription`. **Each monitor you add needs a matching COM webhook** targeting this bridge. **A condition you *don't* list is simply not monitored** — no item opens or closes for it and no error is raised. **On post-only chat targets (`slack`, `teams`) each enabled-but-*healthy* condition posts a `Resolved` message on every delivery** — so a `CRITICAL` health snapshot with `SERVER_MONITORS=health,power` posts a critical *health* message **and** a `Resolved` *power* message. Scope `SERVER_MONITORS` to only what you want alerts on (stateful targets like `github` hide this by searching for an open item first). |
| `DEDUP_TTL_SECONDS` | `3600` (default) | Suppresses duplicate/redelivered events within the window. |

---

## 4. Deploy the stack (bridge + nginx + certbot)

The [docker-compose.yml](../docker-compose.yml) stack runs three services:
**bridge** (internal `:8080`), **nginx** (public `:80`/`:443`, TLS), and
**certbot** (issues + auto-renews the cert). The bridge's spool + dedup live on
the `bridge-data` volume mounted at `/data`.

**1. Set your hostname in the nginx config.** Edit
[deploy/nginx/com-event-bridge-compose.conf](../deploy/nginx/com-event-bridge-compose.conf) and
replace every `com-bridge.example.com` with your DNS name (the `server_name` and
the two `ssl_certificate*` paths). This is the Compose variant: it proxies to the
`bridge` service by name. `com-event-bridge.conf` is for nginx installed on the host.

```bash
sed -i 's/com-bridge.example.com/<your-fqdn>/g' deploy/nginx/com-event-bridge-compose.conf
```

**2. Issue the first certificate (one-time bootstrap, HTTP-01).** nginx must be up
on `:80` to serve the ACME challenge before the cert exists:

```bash
# Start the temporary HTTP-only nginx so it can answer the ACME challenge on :80.
# The normal TLS config references the certificate and cannot start before it exists.
docker compose -f docker-compose.yml -f docker-compose.bootstrap.yml up -d nginx

# Issue the certificate (replace host + email)
docker compose run --rm --entrypoint certbot certbot certonly \
  --webroot -w /var/www/certbot \
  -d <your-fqdn> \
  --email ops@example.com --agree-tos --no-eff-email

# Stop the bootstrap nginx before starting the normal TLS configuration.
docker compose -f docker-compose.yml -f docker-compose.bootstrap.yml stop nginx
```

**3. Pull the published Bridge image and bring up the full stack:**

```bash
docker compose pull bridge
docker compose up -d
```

certbot renews the cert twice daily, but nginx must reload before it serves a
renewed certificate. Add a host scheduler or deployment hook that runs:

```bash
docker compose exec nginx nginx -s reload
```

For example, a host cron entry can reload nginx daily after the certbot service
has had time to renew:

```cron
15 4 * * * cd /opt/com-event-bridge && docker compose exec -T nginx nginx -s reload >> /var/log/com-event-bridge-nginx-reload.log 2>&1
```

Validate the renewal configuration before production:

```bash
docker compose run --rm --entrypoint certbot certbot renew --dry-run
```

> **Corporate CA instead of Let's Encrypt?** Drop the `certbot` service and mount
> your own `fullchain.pem` / `privkey.pem` into the nginx cert paths, then track
> expiry in your own PKI. See [HARDENING.md](../HARDENING.md).

> **Health endpoint exposure.** The sample nginx configuration exposes
> `/healthz` for monitoring. Restrict that location to the monitoring network
> or remove it from the public server before production use; `/com/webhook` is
> the only endpoint COM needs.

Confirm all three services are healthy:

```bash
docker compose ps          # bridge (healthy), nginx, certbot all Up
docker compose logs bridge --tail 20
```

The bridge log should show `started in spool mode; 0 event(s) already pending`.

---

## 5. Verify the bridge before wiring COM

Check the app locally on the host (through nginx and directly), then over public
HTTPS from anywhere.

**Liveness / readiness** (readiness is `503` until the spool worker is alive):

```bash
curl -s https://<your-fqdn>/healthz     # {"status":"ok"}

# Direct to the app, bypassing nginx. Compose stack (port not published on the host):
docker compose exec bridge python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8080/readyz').read().decode())"
# Docker Run behind your own proxy (Option B):
curl -s http://127.0.0.1:8080/readyz    # {"status":"ready"}
```

**Handshake** — COM proves it owns the endpoint via a `GET` with a challenge
header; the bridge echoes it back:

```bash
curl -s https://<your-fqdn>/com/webhook \
  -H "x-compute-ops-mgmt-verification-challenge: hello123"
# → {"verification": "hello123"}
```

**Auth check** — a POST without the secret must be rejected `401`; with the
correct header it returns `202` and spools a message:

```bash
# Expect 401 (no secret)
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<your-fqdn>/com/webhook \
  -H "content-type: application/json" -d '{}'

# Expect 202 (valid secret) — spools a minimal but VALID-JSON test message
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<your-fqdn>/com/webhook \
  -H "content-type: application/json" \
  -H "x-shim-secret: <COM_SHARED_SECRET>" -d '{}'
```

> A malformed body is rejected with `400` (not spooled). The bridge validates the
> secret with a constant-time compare and caps the body at `MAX_BODY_BYTES`
> (default 256 KB → `413`), which nginx also enforces (`client_max_body_size`).
>
> **This `202` test spools one real message.** When the worker runs it delivers
> this `{}`; with no `type` it maps via the normaliser's generic branch to a single
> harmless "COM event" item you can close. (A payload without a `type`/`hardware`
> block is handled on purpose — nothing is dropped. Unlike the cloud relay the
> bridge **parses** the body at ingress, so an invalid one is rejected `400` up
> front and never reaches the spool.)

---

## 6. Configure the COM webhook

> **Webhooks are created via the COM API, not the console UI.** The GreenLake /
> Compute Ops Management console does **not** expose webhook creation today, so
> you register the webhook with a `POST` to the COM webhooks API. The easiest way
> is the ready-made **"Create webhook"** requests in the public Postman
> collection:
>
> [Lionel Jullien's public workspace → HPE Compute Ops Management (v2) → Webhooks](https://www.postman.com/jullienl/lionel-jullien-s-public-workspace/)
>
> Fork/import that collection, set your COM API token, and run one of the
> **Create webhook** calls with the values below.

Postman is optional. Use your organization's approved REST client or the
official COM API documentation with the endpoint and JSON body shown below.
>
> **New to COM's API or Postman?** The collection's **Overview** page includes an
> **initial setup guide** (create an HPE GreenLake API client, get an access
> token, configure the Postman environment) — do that first.
>
> For a deeper walkthrough of COM webhooks — how to create one, the available
> event **filter** options, and the resources they cover — see the blog post
> [Implementing webhooks with COM](https://jullienl.github.io/Implementing-webhooks-with-COM/).

Register a webhook with these settings:

- **Destination URL:** `https://<your-fqdn>/com/webhook`
- **Custom header:** name `x-shim-secret` (your `SHARED_SECRET_HEADER`), value =
  your `COM_SHARED_SECRET`. COM authenticates with a **static header only**.
- **Event filter (`eventFilter`):** scope it to servers so only relevant events
  flow. Filtering happens **server-side at COM**; the bridge forwards whatever COM
  sends. **The resource type you filter on must match the bridge's
  `SERVER_MONITORS` (step 3):** this runbook watches the **server** resource, so
  filter on server events.

A typical **Create webhook** call (replace the destination host with your
`<your-fqdn>` and the secret with your `COM_SHARED_SECRET`):

```http
POST https://<COM-API-base-URL>/compute-ops-mgmt/<webhooks-API-version>/webhooks
```
```json
{
    "name": "On-prem bridge - Webhook event for servers that get unhealthy",
    "destination": "https://com-bridge.example.com/com/webhook",
    "state": "ENABLED",
    "eventFilter": "type eq 'compute-ops/server' and old/hardware/health/summary eq 'OK' and changed/hardware/health/summary eq True",
    "headers": {
        "x-shim-secret": "<your COM_SHARED_SECRET>"
    }
}
```

**Create a second webhook for the recovery (clear).** A COM webhook only fires for
the transition its `eventFilter` selects, so the one above delivers *only* the
**raise** (health left `OK`). To have the bridge **close** the GitHub issue when
the server becomes healthy again, register a **second** webhook pointing at the
**same** bridge URL with the same secret header, filtering on the **opposite**
transition (health returned to `OK`):

```http
POST https://<COM-API-base-URL>/compute-ops-mgmt/<webhooks-API-version>/webhooks
```
```json
{
    "name": "On-prem bridge - Webhook event for servers that recover",
    "destination": "https://com-bridge.example.com/com/webhook",
    "state": "ENABLED",
    "eventFilter": "type eq 'compute-ops/server' and new/hardware/health/summary eq 'OK' and changed/hardware/health/summary eq True",
    "headers": {
        "x-shim-secret": "<your COM_SHARED_SECRET>"
    }
}
```

The difference is `old/...` (raise: was `OK`, so it **left** `OK`) vs `new/...`
(clear: is now `OK`, so it **returned** to `OK`). Both events carry the same
`correlation_key` (`server:<serial>:health`), so the clear closes exactly the
issue the raise opened. **Without the clear webhook, issues open but never close.**

COM first calls `GET` (the handshake in step 5) and only enables the webhook once
it echoes the challenge over public HTTPS with a valid certificate — nginx +
certbot provide that TLS.

**Verify the webhook was created and enabled.** Run the **Get webhooks** call (or
`GET https://<COM-API-base-URL>/compute-ops-mgmt/<webhooks-API-version>/webhooks`).
It should report:

```json
"state": "ENABLED",
"status": "ACTIVE"
```

`ENABLED` means the handshake succeeded; `ACTIVE` means COM will deliver events.
If you see `DISABLED` / `ERROR`, the handshake or recent deliveries failed —
recheck the destination URL, the certificate, and the bridge health (step 5).

> Keep the webhook **healthy**: COM disables a webhook after **10 consecutive
> non-2xx** responses. In `spool` mode the bridge returns `202` as soon as the
> event is persisted, so a slow/broken GitHub target never affects webhook
> health — that decoupling is the whole point of the spool.

> **Multiple webhooks, one bridge.** The bridge exposes a single URL and just
> **accepts whatever COM sends** — it dispatches on each payload's `type`. So you
> can register **several webhooks, each with a different `eventFilter`/resource
> type** (e.g. one on `server`, one on `alert`), **all pointing at this same
> bridge URL** with the same secret header. `SERVER_MONITORS` only tunes the
> `server` branch — an `alert` webhook is unaffected by it.

---

## 7. End-to-end test

**Path A — real COM event.** Trigger (or wait for) a server health change that
matches your `eventFilter`. Within a few seconds you should see:
1. Bridge logs a `202` (event spooled) then the worker logs `event <id> delivered
   from spool`.
2. A new **issue** appears in your repo, labelled `com:server:<serial>:health`.
When the server returns to healthy, COM sends a *clear*; the bridge finds the open
issue by that label and **closes** it (with a recovery comment).

**Path B — synthetic event (no waiting).** Post a sample server snapshot straight
at the bridge to exercise the whole chain: a `raise` snapshot (unhealthy) opens an
issue, a `clear` snapshot (healthy) closes it. The two fixtures are just **static
JSON** — write them with your shell (no Python needed), then POST them. Pick the
block for your shell.

> **These are `server` *health* payloads — not `alert` payloads.** The fixtures
> use `type: compute-ops-mgmt/server` with a `hardware/health` block, so they
> exercise the **server health** condition. That means this test is only valid
> when the bridge runs with `SERVER_MONITORS=health` (step 3) — the default — and
> mirrors a **compute/server** webhook (step 4, `type eq 'compute-ops/server'`),
> **not** an `alert` webhook. An `alert` payload has a completely different shape
> and normalises down a different branch, so it would neither open nor close an
> issue via the health condition. If you changed `SERVER_MONITORS` to something
> without `health`, this snapshot is (correctly) ignored — post a fixture for a
> condition you *do* monitor instead.

> **Replaying the loop? Mind the de-dup window.** The bridge de-duplicates on
> `correlation_key + action + severity`, so posting the **same** `raise.json`
> again within `DEDUP_TTL_SECONDS` (default **3600s / 1 hour**) is suppressed —
> **no new issue** — and each repeat *refreshes* the window. The `clear` is a
> **separate** key (action `clear`), so it always closes the open issue, but it
> does **not** reset the raise key — so a `raise → clear → raise` loop opens once,
> closes, then the second raise is still deduped until the hour elapses. This is
> client-independent (curl, Postman, or a real COM event all hash to the same
> key). To loop freely while testing, set **`DEDUP_TTL_SECONDS=0`** (dedup off) or
> a short window like `DEDUP_TTL_SECONDS=5` in the bridge env; alternatively vary
> the payload (`hardware.serialNumber` / `health.summary`). Leave the `3600`
> default in production — that 1-hour suppression is the intended "don't re-alert
> for the same ongoing problem / ignore queue redeliveries" behaviour.

**Linux/macOS:**

```bash
# 1. Write the two fixtures — a raise (health CRITICAL) and a clear (health OK).
cat > raise.json <<'JSON'
{
  "type": "compute-ops-mgmt/server",
  "id": "P28948-B21+CZ2311004G",
  "name": "ESX-node-01",
  "operation": "Updated",
  "updatedAt": "2025-01-01T10:00:00Z",
  "hardware": {
    "serialNumber": "CZ2311004G",
    "productId": "P28948-B21",
    "model": "ProLiant DL360 Gen11",
    "bmc": { "ip": "10.0.0.5" },
    "health": { "summary": "CRITICAL", "fans": "OK", "powerSupplies": "CRITICAL", "memory": "OK" }
  }
}
JSON

cat > clear.json <<'JSON'
{
  "type": "compute-ops-mgmt/server",
  "id": "P28948-B21+CZ2311004G",
  "name": "ESX-node-01",
  "operation": "Updated",
  "updatedAt": "2025-01-01T10:00:00Z",
  "hardware": {
    "serialNumber": "CZ2311004G",
    "productId": "P28948-B21",
    "model": "ProLiant DL360 Gen11",
    "bmc": { "ip": "10.0.0.5" },
    "health": { "summary": "OK", "fans": "OK", "powerSupplies": "OK" }
  }
}
JSON

# 2. POST the fixtures at the bridge (replace the <placeholders> with your values).
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<your-fqdn>/com/webhook \
  -H "content-type: application/json" -H "x-shim-secret: <COM_SHARED_SECRET>" --data "@raise.json"    # → issue opens
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<your-fqdn>/com/webhook \
  -H "content-type: application/json" -H "x-shim-secret: <COM_SHARED_SECRET>" --data "@clear.json"    # → same issue closes
```

**PowerShell (Windows):**

```powershell
# 1. Write the two fixtures — a raise (health CRITICAL) and a clear (health OK).
@'
{
  "type": "compute-ops-mgmt/server",
  "id": "P28948-B21+CZ2311004G",
  "name": "ESX-node-01",
  "operation": "Updated",
  "updatedAt": "2025-01-01T10:00:00Z",
  "hardware": {
    "serialNumber": "CZ2311004G",
    "productId": "P28948-B21",
    "model": "ProLiant DL360 Gen11",
    "bmc": { "ip": "10.0.0.5" },
    "health": { "summary": "CRITICAL", "fans": "OK", "powerSupplies": "CRITICAL", "memory": "OK" }
  }
}
'@ | Set-Content -Encoding ascii raise.json

@'
{
  "type": "compute-ops-mgmt/server",
  "id": "P28948-B21+CZ2311004G",
  "name": "ESX-node-01",
  "operation": "Updated",
  "updatedAt": "2025-01-01T10:00:00Z",
  "hardware": {
    "serialNumber": "CZ2311004G",
    "productId": "P28948-B21",
    "model": "ProLiant DL360 Gen11",
    "bmc": { "ip": "10.0.0.5" },
    "health": { "summary": "OK", "fans": "OK", "powerSupplies": "OK" }
  }
}
'@ | Set-Content -Encoding ascii clear.json

# 2. POST the fixtures at the bridge (replace the <placeholders> with your values).
curl.exe -s -o NUL -w "%{http_code}`n" -X POST "https://<your-fqdn>/com/webhook" `
  -H "content-type: application/json" -H "x-shim-secret: <COM_SHARED_SECRET>" --data "@raise.json"    # → issue opens
curl.exe -s -o NUL -w "%{http_code}`n" -X POST "https://<your-fqdn>/com/webhook" `
  -H "content-type: application/json" -H "x-shim-secret: <COM_SHARED_SECRET>" --data "@clear.json"    # → same issue closes
```

**What you should see.** The `raise` opens a GitHub issue and the `clear` closes
the **same** issue:

<img src="../../docs/images/com-event-path-b-github-issue.png" alt="Path B result: a GitHub issue titled 'Server ESX-node-01 health CRITICAL', labelled com:server:CZ2311004G:health, opened on the raise and closed as completed with a 'Resolved by COM clear event' comment" width="900" />

The title (**Server ESX-node-01 health CRITICAL**), the
**`com:server:CZ2311004G:health`** label (the correlation key that ties the raise
to the clear), the body listing the non-OK component (`powerSupplies=CRITICAL`),
the **"Resolved by COM clear event"** comment, and the **Closed as completed**
state all come straight from the two fixtures above.

> First *clear* can occasionally race GitHub's search index (~1s lag); if the
> issue isn't found the spool row is rescheduled and the retry closes it — no lost
> events.

---

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| COM won't enable the webhook | Handshake failed | Confirm `GET /com/webhook` echoes the challenge over **public HTTPS** with a valid cert (step 5). Check DNS resolves and the URL ends in `/com/webhook`. |
| Cert issuance fails | `:80` not reachable / DNS wrong | ACME HTTP-01 needs inbound `80` open and DNS pointing at the host. Recheck step 2, then re-run the `certbot certonly` command. |
| Bridge **won't start** | `DELIVERY_MODE=spool` but `SPOOL_PATH` unset | The bridge fails fast by design. Keep `SPOOL_PATH=/data/spool.db` and the `bridge-data:/data` volume (both are defaults), or set `DELIVERY_MODE=sync` for best-effort. |
| Bridge returns `401` | Wrong/missing header | Header **name** must equal `SHARED_SECRET_HEADER` (`x-shim-secret`) and value must equal `COM_SHARED_SECRET`. |
| Bridge returns `413` | Body too large | Raise `MAX_BODY_BYTES` **and** nginx `client_max_body_size` together if you genuinely send large payloads. |
| Bridge returns `503` on POST | Both spool lanes are full, or a `sync` target is down | In spool mode: check `SPOOL_MAX_BYTES`, `SPOOL_OVERFLOW_MAX_BYTES`, and the worker logs. Normal overflow events are accepted with `202` and delivered without enrichment. In sync mode: the target is unreachable and the event is lost, so prefer spool. |
| `/readyz` returns `503` | Spool worker died | Check `docker compose logs bridge`; restart the service. |
| Forward fails with `CERTIFICATE_VERIFY_FAILED` / `unable to get local issuer certificate` | TLS-inspecting corporate proxy re-signs the connection with an internal CA the container doesn't trust (a browser on the same machine works) | Mount a CA bundle (internal CA **+** public roots) and set `SSL_CERT_FILE` to it — no code change needed. Full recipe: [TLS interception (corporate proxy)](../../com-event-core/README.md#tls-interception-corporate-proxy). |
| No GitHub issue appears | Token/repo/scope | Verify `GITHUB_REPO=owner/repo` and the PAT has **Issues: read/write**. Watch the bridge logs for the forward error. |
| Issue opens but never closes | Clear not delivered / label mismatch | Confirm a *clear* event fired; the bridge matches the open issue by its `com:<correlation_key>` label. |
| Webhook shows WARNING/ERROR in COM | Repeated non-2xx from the bridge | In spool mode the bridge returns `202` fast; if you see `5xx`, check the spool/worker — sustained failures **disable** the webhook. |

> **Read the target's status code before the retry count.** The spool worker
> reschedules a failed delivery with backoff whether the cause is transient or
> permanent — it can't tell them apart. A **stable 4xx repeating identically** is
> a config or code problem that retries will never fix (wrong project/repo,
> removed API endpoint); only a varying or `5xx` code indicates a real outage.
> Symptom of the former: a growing spool backlog with the same status logged
> every attempt.

Handy commands:

```bash
# Follow the bridge logs (structured JSON, one object per line)
docker compose logs bridge --follow

# Is the app ready? (spool worker alive)
docker compose exec bridge python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8080/readyz').read().decode())"

# How much local state is stored? This is a disk-usage check, not a database query.
docker compose exec bridge sh -c 'du -h /data/spool.db /data/dedup.db 2>/dev/null || true'
# A growing spool.db means the worker cannot deliver; check the bridge logs above.

# nginx / cert issues
docker compose logs nginx --tail 50
docker compose logs certbot --tail 50
```

> **Not a problem — expected log noise.** These bridge log lines look alarming but
> are healthy:
> - **`event_type": "unknown"` on an accepted event** — the bridge reads the type
>   from COM's `x-compute-ops-mgmt-event-type` header and defaults to `unknown`
>   when it's absent (any synthetic/manual POST, or a caller that omits it). It
>   doesn't affect delivery — the real classification happens in the normaliser
>   from the body. `unknown` + `202` = accepted and spooled correctly.
> - **`GET / HTTP/1.1 404 Not Found`** — the bridge only serves `/com/webhook`,
>   `/healthz`, `/readyz`; hitting the base URL (browser, uptime pinger, port scan)
>   correctly returns `404`. Harmless. (There's no queue/AMQP here, so none of the
>   Service Bus connection-churn spam the Azure relay logs applies.)

---

## 9. Tear down

```bash
docker compose down            # stop the stack, keep the volumes (spool/dedup/certs)
docker compose down -v         # also delete the bridge-data + cert volumes
```

Deleting the volumes removes the spool DB, dedup DB, and the issued certificate.
Then remove the DNS record and close the inbound firewall rules.

---

## Further operations

For production hardening, certificate lifecycle, firewall rules, secrets,
monitoring, backup, and availability guidance, see
[`HARDENING.md`](../HARDENING.md). Target-specific configuration remains in
[`com-event-core`](../../com-event-core/README.md).
