"""
COM event bridge — single-box, on-prem, no queue, no cloud.

Folds the whole COM / HPE GreenLake -> target path into ONE process:

  1. Answers the verification handshake: COM on /com/webhook (echoes the
     challenge token), HPE GreenLake on /glp/webhook (HMAC of the challenge).
  2. Authenticates events: COM via a shared-secret header, GreenLake via the
     HPE-Webhook-Signature HMAC over the raw body.
  3. Normalises the payload into a CanonicalEvent.
  4. Delivers it to the selected TARGETS adapter(s), either:
       - DELIVERY_MODE=spool (default): persist to a local on-disk spool, ack COM
                               with 202 immediately, and let a background worker
                               drain + retry (survives target outages, no cloud
                               queue). This is the safe default. It REQUIRES
                               SPOOL_PATH to point at durable storage (a mounted
                               volume); the bridge refuses to start otherwise, so
                               an ephemeral path can't silently lose the backlog
                               on restart.
       - DELIVERY_MODE=sync  : forward inline (opt-in, best-effort). COM webhooks
                               are fire-and-forget (one POST, no retries), so a
                               target failure returns 5xx but the event is LOST.
                               Worse, a down target means sustained 5xx, and 10
                               consecutive webhook failures DISABLE the webhook in
                               COM (all delivery stops until manually re-enabled).

Unlike com-event-relay, this is the PUBLIC edge itself — put a TLS-terminating
reverse proxy (nginx/Caddy) in front and see HARDENING.md.

AI-generated reference implementation. Review and harden before production use.

Run locally:
    pip install -r requirements.txt
    uvicorn app:app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import hmac
import json
import logging
import os

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response

from com_event_core import (
    DedupStore,
    deliver_events,
    get_adapters,
    get_enrichers,
    get_secret,
    normalize,
)
from com_event_core import glp
from core.spool import SpoolFull, SpoolStore, SpoolWorker


# --- Structured (JSON) logging -------------------------------------------
class JsonLogFormatter(logging.Formatter):
    """Emit one JSON object per log line so log pipelines can parse fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key in ("event_id", "event_type", "platform", "status", "bytes", "mode"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload)


_handler = logging.StreamHandler()
_handler.setFormatter(JsonLogFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
log = logging.getLogger("com-event-bridge")

# --- Config (fail fast if anything mandatory is missing) -----------------
# Each webhook source is enabled by its secret; at least one must be configured.
COM_SECRET = get_secret("COM_SHARED_SECRET", required=False) or None
GLP_SECRETS = [s for s in (get_secret("GLP_WEBHOOK_SECRET", required=False),
                           get_secret("GLP_WEBHOOK_SECRET_2", required=False)) if s]
if not COM_SECRET and not GLP_SECRETS:
    raise RuntimeError(
        "No webhook source configured: set COM_SHARED_SECRET and/or GLP_WEBHOOK_SECRET "
        "(or their _FILE forms)."
    )
GLP_ALLOWED_RATE = glp.parse_allowed_rate(os.environ.get("GLP_ALLOWED_RATE"))
SECRET_HEADER = os.environ.get("SHARED_SECRET_HEADER", "x-shim-secret").lower()
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", str(256 * 1024)))  # 256 KB
DELIVERY_MODE = os.environ.get("DELIVERY_MODE", "spool").strip().lower()  # spool | sync

CHALLENGE_HEADER = "x-compute-ops-mgmt-verification-challenge"

if DELIVERY_MODE not in ("sync", "spool"):
    raise ValueError(f"DELIVERY_MODE must be 'sync' or 'spool', got '{DELIVERY_MODE}'.")

# spool mode is the safe default, but it's only durable if SPOOL_PATH lives on
# persistent storage. We refuse to fall back to an ephemeral default: inside a
# container that would silently discard the pending backlog on restart/redeploy,
# giving false durability. Fail fast at startup so the operator makes a choice.
if DELIVERY_MODE == "spool" and not os.environ.get("SPOOL_PATH"):
    raise ValueError(
        "DELIVERY_MODE=spool requires SPOOL_PATH to point at durable storage "
        "(a mounted volume) — e.g. /data/spool.db in the container (mount a volume "
        "at /data) or /var/lib/com-event-bridge/spool.db on bare metal. Refusing "
        "to start with an ephemeral default that would silently lose the spooled "
        "backlog on restart. Set SPOOL_PATH, or set DELIVERY_MODE=sync for "
        "best-effort inline delivery (events are lost if the target is down)."
    )

# Select + validate the target adapter(s) once, at startup. TARGETS (comma-
# separated) fans one event out to several targets; a single name selects one.
adapters = get_adapters()
dedup = DedupStore()

# Optional AI analysis stage (ENRICHERS; empty by default). Validated here so a
# misconfiguration fails at startup rather than on the first event.
enrichers = get_enrichers()

# Enrichment is an AI round-trip: seconds to tens of seconds. In sync mode that
# time is spent while COM waits for its ack, and COM does NOT retry — a timeout
# returns 5xx and the event is simply lost, while sustained 5xx eventually
# DISABLES the webhook. Refuse the combination instead of shipping a mode that
# loses events under load.
if enrichers and DELIVERY_MODE == "sync":
    names = ", ".join(e.name for e in enrichers)
    raise ValueError(
        f"ENRICHERS={names} cannot be used with DELIVERY_MODE=sync. Enrichment "
        "adds an AI round-trip (seconds to tens of seconds) to the request COM "
        "is waiting on; COM never resends a failed event, so a timeout loses it "
        "and sustained 5xx disables the webhook. Use DELIVERY_MODE=spool (the "
        "default): the event is persisted and acked immediately, then enriched "
        "and delivered by the background worker."
    )

# In spool mode, a durable buffer + background drain worker are created at startup.
spool: SpoolStore | None = None
worker: SpoolWorker | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global spool, worker
    if DELIVERY_MODE == "spool":
        spool = SpoolStore()
        worker = SpoolWorker(spool, adapters, dedup, enrichers)
        worker.start()
        log.info("started in spool mode; %s event(s) already pending", spool.pending())
        if enrichers:
            log.info("enrichment enabled: %s", ", ".join(e.name for e in enrichers))
    else:
        targets = ", ".join(a.name for a in adapters)
        log.info("started in sync mode; forwarding inline to target(s)=%s", targets)
    try:
        yield
    finally:
        if worker is not None:
            worker.stop()
        if spool is not None:
            spool.close()
        dedup.close()


app = FastAPI(title="COM event bridge", lifespan=lifespan)


@app.get("/healthz")
def liveness():
    """Liveness: the process is up."""
    return {"status": "ok"}


@app.get("/readyz")
def readiness():
    """Readiness: process is up and (spool mode) the drain worker is alive."""
    if DELIVERY_MODE == "spool" and (worker is None or not worker.is_alive()):
        raise HTTPException(status_code=503, detail="spool worker not running")
    return {"status": "ready", "mode": DELIVERY_MODE}


@app.api_route("/com/webhook", methods=["GET", "POST"])
async def webhook(request: Request):
    if not COM_SECRET:
        raise HTTPException(status_code=404, detail="COM webhooks not enabled")

    # 1) Handshake — respond with the exact body/content-type COM expects.
    challenge = request.headers.get(CHALLENGE_HEADER)
    if challenge is not None:
        log.info("handshake received; echoing verification token")
        return Response(
            content=json.dumps({"verification": challenge}),
            media_type="application/json",
            status_code=200,
        )

    if request.method != "POST":
        raise HTTPException(status_code=400, detail="missing challenge header")

    # 2) Authenticate the event via the shared-secret header (constant-time).
    received = request.headers.get(SECRET_HEADER, "")
    if not received or not hmac.compare_digest(received, COM_SECRET):
        log.warning("rejected event: missing or invalid shared secret",
                    extra={"status": 401})
        raise HTTPException(status_code=401, detail="unauthorized")

    # 3) Enforce a body size limit (public endpoint hardening).
    content_length = request.headers.get("content-length")
    if content_length is not None and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")

    # 4) Parse JSON up front so a malformed body is rejected (not spooled).
    try:
        payload = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="invalid json")

    event_type = request.headers.get("x-compute-ops-mgmt-event-type", "unknown")

    # 5) Deliver according to the configured mode.
    if DELIVERY_MODE == "spool":
        return _accept_to_spool(body, event_type)
    return _forward_sync(payload, event_type)


# --- HPE GreenLake (GLP) webhooks -----------------------------------------
# GLP status rules differ from COM: 3xx, 500 and any 4xx/5xx outside
# {404, 413, 415, 425, 429, 502, 503, 504} DISABLE the webhook instantly, while
# the listed ones are retried (up to 20 times / 12h). So transient failures
# must be 503, never 500, and 401 is reserved for a genuinely bad signature.

@app.options("/glp/webhook")
async def glp_preflight(request: Request):
    if not GLP_SECRETS:
        raise HTTPException(status_code=404, detail="GreenLake webhooks not enabled")
    headers = {
        "Allow": "POST, OPTIONS",
        "WebHook-Allowed-Origin": request.headers.get("webhook-request-origin", "*"),
    }
    if GLP_ALLOWED_RATE:
        headers["WebHook-Allowed-Rate"] = GLP_ALLOWED_RATE
    return Response(status_code=200, headers=headers)


@app.post("/glp/webhook")
async def glp_webhook(request: Request):
    if not GLP_SECRETS:
        raise HTTPException(status_code=404, detail="GreenLake webhooks not enabled")

    content_length = request.headers.get("content-length")
    if content_length is not None and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")

    signatures = [request.headers.get(h) for h in glp.SIGNATURE_HEADERS]
    signed = any(signatures)
    if signed and not glp.verify_signature(body, signatures, GLP_SECRETS):
        log.warning("rejected GLP event: invalid signature",
                    extra={"platform": "glp", "status": 401})
        raise HTTPException(status_code=401, detail="unauthorized")

    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        payload = None
    if not isinstance(payload, dict):
        log.warning("rejected GLP request: body is not a JSON object",
                    extra={"platform": "glp", "status": 400})
        raise HTTPException(status_code=400, detail="expected a CloudEvent JSON object")

    event_type = str(payload.get("type") or "unknown")
    event_id = str(payload.get("id") or "")

    # 1) Verification challenge: answer with HMAC(secret, token), fast.
    if event_type == glp.VERIFICATION_TYPE:
        data = payload.get("data")
        token = data.get("challengeRequest") if isinstance(data, dict) else None
        if not glp.is_valid_challenge_token(token):
            log.warning("rejected GLP challenge: malformed token",
                        extra={"platform": "glp", "event_id": event_id, "status": 400})
            raise HTTPException(status_code=400, detail="invalid challengeRequest")
        log.info("GLP verification challenge answered",
                 extra={"platform": "glp", "event_id": event_id, "status": 200})
        return Response(
            content=json.dumps({"verification": glp.compute_hmac(GLP_SECRETS[0], token)}),
            media_type="application/json",
            status_code=200,
        )

    # 2) Every real event must be signed.
    if not signed:
        log.warning("rejected GLP event: missing signature",
                    extra={"platform": "glp", "event_type": event_type, "status": 401})
        raise HTTPException(status_code=401, detail="unauthorized")

    # 3) Deliver according to the configured mode. GLP retries a 503, unlike COM.
    if DELIVERY_MODE == "spool":
        return _accept_to_spool(body, event_type, platform="glp")
    return _forward_sync(payload, event_type, platform="glp")


def _forward_sync(payload: dict, event_type: str, platform: str = "com") -> Response:
    """Inline delivery (best-effort): forward now. On failure we return 503, but
    COM is fire-and-forget and will NOT resend — the event is lost. A persistently
    down target also means repeated 5xx, and 10 consecutive webhook failures
    DISABLE the webhook in COM (stopping all delivery). Use spool mode if either
    is unacceptable. With multiple targets, each is delivered independently; a
    target that already succeeded is not re-sent, but a failure here is not
    retried (best-effort), so that target's copy is lost. GreenLake does retry a
    503 (up to 20 times / 12h), and dedup on the CloudEvent id suppresses targets
    that already received it."""
    events = normalize(payload)
    event_id = events[0].event_id if events else "unknown"

    try:
        deliver_events(events, adapters, dedup)
    except Exception:
        consequence = "GreenLake will retry" if platform == "glp" else "COM does not retry — event lost"
        log.exception("forward failed; returning 503 (%s)", consequence,
                      extra={"event_id": event_id, "platform": platform,
                             "status": 503, "mode": "sync"})
        raise HTTPException(status_code=503, detail="target temporarily unavailable")

    log.info("event forwarded",
             extra={"event_id": event_id, "event_type": event_type, "platform": platform,
                    "status": 202, "mode": "sync"})
    return Response(status_code=202, headers={"x-bridge-event-id": event_id})


def _accept_to_spool(body: bytes, event_type: str, platform: str = "com") -> Response:
    """Durable delivery: persist and ack immediately; the worker drains + retries.

    If the normal spool is over budget, use the bounded overflow lane and deliver
    that event without enrichment. Return 503 only when both durable lanes are
    full or unavailable, because COM does not resend failed webhook deliveries.
    """
    assert spool is not None  # created in spool mode at startup
    meta = {"event_type": event_type, "source": "com-event-bridge", "platform": platform}
    try:
        row_id = spool.put(body, meta)
    except SpoolFull:
        try:
            row_id = spool.put_overflow(body, meta)
        except SpoolFull:
            consequence = "GreenLake will retry" if platform == "glp" else "COM does not retry, event dropped"
            log.error(
                "spool and overflow lane full; returning 503 (%s)", consequence,
                extra={"platform": platform, "status": 503, "mode": "spool"},
            )
            raise HTTPException(status_code=503, detail="spool and overflow lanes full")

        log.warning(
            "normal spool full; event accepted in overflow lane without enrichment",
            extra={"event_type": event_type, "platform": platform, "bytes": len(body),
                   "status": 202, "mode": "overflow"},
        )
        return Response(status_code=202, headers={"x-bridge-event-id": str(row_id)})

    log.info("event spooled",
             extra={"event_type": event_type, "platform": platform, "bytes": len(body),
                    "status": 202, "mode": "spool"})
    return Response(status_code=202, headers={"x-bridge-event-id": str(row_id)})
