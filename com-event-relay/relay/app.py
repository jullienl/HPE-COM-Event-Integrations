"""
COM cloud relay — container-first, cloud-agnostic.

A thin, stateless public receiver that:
  1. Answers the COM verification handshake (echoes the challenge token) on
     /com/webhook, and the HPE GreenLake (GLP) one (HMAC of the challenge) on
     /glp/webhook.
  2. Authenticates events: COM via a shared-secret header, GLP via the
     HPE-Webhook-Signature HMAC over the raw body.
  3. Enqueues the raw event onto a durable queue for an outbound-only shim
     to drain — on Azure (Service Bus) or AWS (SQS), chosen by QUEUE_BACKEND.

It performs NO payload transformation and does NOT contact any target system.

AI-generated reference implementation. Review and harden before production use.

Run locally:
    pip install -r requirements.txt
    uvicorn app:app --host 0.0.0.0 --port 8080
"""

import hmac
import json
import logging
import os
import time
import uuid

from fastapi import FastAPI, HTTPException, Request, Response

from com_event_core import get_secret
from com_event_core import glp
from core.queue import get_publisher


# --- Structured (JSON) logging -------------------------------------------
class JsonLogFormatter(logging.Formatter):
    """Emit one JSON object per log line so log pipelines can parse fields
    (App Insights / CloudWatch / any OTLP collector)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        # Attach any extra fields passed via logger.*(..., extra={...}).
        for key in ("relay_event_id", "event_type", "event_id", "platform", "status", "bytes"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload)


_handler = logging.StreamHandler()
_handler.setFormatter(JsonLogFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
log = logging.getLogger("com-event-relay")

# The Azure Service Bus AMQP stack logs every connection/session/link state
# change at INFO (idle-connection teardown + reconnect is routine, not an error),
# which floods the relay's own logs. Quiet it to WARNING by default; override with
# AZURE_SDK_LOG_LEVEL (e.g. INFO/DEBUG) when diagnosing Service Bus connectivity.
logging.getLogger("azure.servicebus").setLevel(
    os.environ.get("AZURE_SDK_LOG_LEVEL", "WARNING").upper()
)

# --- Config (fail fast if anything mandatory is missing) -----------------
# Each platform is enabled by its secret; at least one must be configured.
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
# Cap request bodies to protect a public endpoint from oversized-payload abuse.
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", str(256 * 1024)))  # 256 KB

CHALLENGE_HEADER = "x-compute-ops-mgmt-verification-challenge"

# Select + validate the queue backend (servicebus | sqs) once, at startup.
publisher = get_publisher()

app = FastAPI(title="COM event relay")


@app.get("/healthz")
def liveness():
    """Liveness: the process is up. Does not touch the queue backend."""
    return {"status": "ok"}


@app.get("/readyz")
def readiness():
    """Readiness: only 'ready' if the queue backend is reachable, so a broken
    connection stops the platform from routing traffic to this instance."""
    if publisher.health():
        return {"status": "ready"}
    raise HTTPException(status_code=503, detail="queue backend unreachable")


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

    # Only POST carries events beyond this point.
    if request.method != "POST":
        raise HTTPException(status_code=400, detail="missing challenge header")

    # 2) Authenticate the event via the shared-secret header (constant-time).
    received = request.headers.get(SECRET_HEADER, "")
    if not received or not hmac.compare_digest(received, COM_SECRET):
        log.warning("rejected event: missing or invalid shared secret",
                    extra={"status": 401})
        raise HTTPException(status_code=401, detail="unauthorized")

    # 3) Enforce a body size limit — reject early via Content-Length when
    #    present, then hard-guard after reading in case the header lied.
    content_length = request.headers.get("content-length")
    if content_length is not None and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")

    # 4) Stamp a correlation id and enqueue the raw body with metadata.
    #    COM webhooks are fire-and-forget (one POST, no retries), so the relay's
    #    whole job is to capture the event into the durable queue immediately. A
    #    transient enqueue failure returns 503, but COM will NOT resend it AND a
    #    5xx counts against webhook health (10 consecutive failures -> webhook
    #    DISABLED). A highly available managed queue keeps enqueue failures rare.
    relay_event_id = str(uuid.uuid4())
    event_type = request.headers.get("x-compute-ops-mgmt-event-type", "unknown")
    properties = {
        "relay_event_id": relay_event_id,
        "event_type": event_type,
        "received_at": str(int(time.time())),
        "source": "com-event-relay",
    }
    try:
        publisher.publish(body, properties)
    except Exception:
        log.exception("enqueue failed; returning 503 (COM does not retry — event lost)",
                      extra={"relay_event_id": relay_event_id, "status": 503})
        raise HTTPException(status_code=503, detail="temporarily unable to enqueue")

    log.info("event enqueued",
             extra={"relay_event_id": relay_event_id,
                    "event_type": event_type, "bytes": len(body), "status": 202})
    return Response(status_code=202, headers={"x-relay-event-id": relay_event_id})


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

    # 3) Enqueue the raw CloudEvent. GLP retries a 503, unlike COM.
    relay_event_id = str(uuid.uuid4())
    properties = {
        "relay_event_id": relay_event_id,
        "event_type": event_type,
        "event_id": event_id,
        "platform": "glp",
        "received_at": str(int(time.time())),
        "source": "com-event-relay",
    }
    try:
        publisher.publish(body, properties)
    except Exception:
        log.exception("GLP enqueue failed; returning 503 (GreenLake will retry)",
                      extra={"relay_event_id": relay_event_id, "platform": "glp", "status": 503})
        raise HTTPException(status_code=503, detail="temporarily unable to enqueue")

    log.info("GLP event enqueued",
             extra={"relay_event_id": relay_event_id, "platform": "glp", "event_type": event_type,
                    "event_id": event_id, "bytes": len(body), "status": 202})
    return Response(status_code=202, headers={"x-relay-event-id": relay_event_id})
