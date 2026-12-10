"""Canonical event model + COM normaliser.

Every adapter consumes a `CanonicalEvent`, never the raw COM payload. This keeps
adapters tiny and shields them from COM schema changes — when COM's format
shifts, you update `normalize()` in one place and all adapters keep working.

Resource types
--------------
COM delivers several webhook resource types. `normalize()` dispatches on the
payload's ``type`` field and currently understands:

* ``compute-ops-mgmt/server`` — a server object (health, hardware, bmc, ...).
  Used for **health-transition** webhooks (raise when health leaves ``OK``,
  clear when it returns).
* ``compute-ops-mgmt/alert`` — an individual COM alert (description, resolution,
  severity, ``cleared``/``clearedAt``). Used for **alert-lifecycle** webhooks.

Anything else falls back to a best-effort generic mapping so no event is lost.

HPE GreenLake (GLP) events arrive as CloudEvents 1.0 (``specversion`` set,
``type`` starting with ``com.hpe.greenlake.``) and are mapped by
`_normalize_glp`: audit-log records get a dedicated mapping, any other GLP type a
generic CloudEvents one. GLP events are one-off facts, not problem/recovery
pairs, so they carry ``severity=normal`` and never a ``clear``.

Note on the type namespace: COM's ``eventFilter`` uses the short form
(``type eq 'compute-ops/server'``) while the delivered payload's ``type`` is the
long form (``compute-ops-mgmt/server``). We match on the suffix so both work.

Lifecycle (raise / clear)
-------------------------
Each event carries an ``action`` of ``raise`` or ``clear`` and a stable
``correlation_key`` that is the **same** for a problem and its later recovery, so
adapters can close/resolve the item they previously opened. ``dedup_key`` stays
per-(problem, action, severity) so repeats are suppressed but a raise and its
clear are never collapsed into one.

Server conditions (multi-attribute monitoring)
----------------------------------------------
A ``.../server`` webhook is a **full-state snapshot**, not a "field X changed"
delta, so "monitor attribute X" means evaluating a predicate over the snapshot on
each delivery. ``normalize()`` returns a **list** of events: it evaluates each
enabled *condition* (health / power / connection / subscription) and emits one
event per condition, each with its own ``correlation_key``
(``server:<serial>:<condition>``) so a raise for one condition is never closed by
the recovery of another. Enable conditions with the ``SERVER_MONITORS`` env var
(comma-separated); the default is ``health`` so existing behaviour is unchanged.
Because snapshots are stateless, a healthy condition emits a ``clear`` on every
delivery — dedup suppresses the steady-state repeats and an adapter close is a
no-op when nothing is open.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone


# Canonical severity scale (targets map from this to their own scales).
SEVERITY_NORMAL = "normal"
SEVERITY_WARNING = "warning"
SEVERITY_MINOR = "minor"
SEVERITY_MAJOR = "major"
SEVERITY_CRITICAL = "critical"

# Lifecycle actions.
ACTION_RAISE = "raise"
ACTION_CLEAR = "clear"


@dataclass
class CanonicalEvent:
    """Normalised, target-agnostic representation of a COM event."""

    event_id: str
    operation: str
    title: str
    severity: str
    resource_serial: str | None
    resource_model: str | None
    mgmt_url: str | None
    time_created: str | None
    tags: dict[str, str] = field(default_factory=dict)
    dedup_key: str = ""
    raw: dict = field(default_factory=dict)

    # --- Lifecycle + enrichment (added for raise/clear support) ----------
    #: 'server' | 'alert' | 'glp' | 'generic' — which resource type this came from.
    source_type: str = "generic"
    #: 'raise' (problem) or 'clear' (recovery/resolution).
    action: str = ACTION_RAISE
    #: Stable key shared by a problem and its later clear (for close-on-clear).
    correlation_key: str = ""
    #: Friendly resource name (server name), when available.
    resource_name: str | None = None
    #: Product/part number parsed from the COM asset id, when available.
    part_number: str | None = None
    #: Longer human-readable detail (alert description / server health detail).
    description: str | None = None
    #: Recommended remediation text (alerts carry this).
    resolution: str | None = None
    #: Coarse classification (e.g. 'hardware', 'Operational').
    category: str | None = None

    # --- AI analysis (filled by an optional enrichment stage) ------------
    # Populated between normalize() and deliver_events() when ENRICHERS selects
    # an enricher (see com_event_core.enrich). They stay None/empty when
    # enrichment is disabled, skipped, or failed — enrichment is fail-open, so
    # every adapter must treat these as optional.
    #: One-paragraph incident summary produced by the analyzer.
    analysis_summary: str | None = None
    #: The analyzer's most probable root cause.
    analysis_root_cause: str | None = None
    #: Analyzer confidence, 0.0-1.0.
    analysis_confidence: float | None = None
    #: Ordered, concrete remediation steps.
    analysis_actions: list[str] = field(default_factory=list)

    # --- HPE Customer Advisories (filled by the optional hpe_advisories --
    # enrichment stage). Both stay empty/None when the enricher is disabled,
    # skipped (no firmware bundle info available), or failed — fail-open, same
    # as the analysis_* fields above.
    #: Small, ticket-renderable set of advisories judged relevant to this
    #: event (conservative keyword match against category/title/description).
    #: Each item: {"status": "open"|"resolved", "id", "title", "component",
    #: "summary", "resolution", "url"}.
    advisory_references: list[dict] = field(default_factory=list)
    #: Full evidence for the analyzer only (not meant for ticket rendering):
    #: {"bundle": {...}, "open": [...], "resolved": [...]}. None when no
    #: firmware bundle could be resolved for this event.
    advisory_evidence: dict | None = None


# Values in a server health block that are NOT problems (so we can list the
# genuinely unhealthy subsystems in the description).
_HEALTHY_VALUES = {"OK", "REDUNDANT", "NOT_PRESENT", "READY", "ENABLED"}


def _dedup(*parts: object) -> str:
    """Stable hash over the given parts."""
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()


def _split_asset_id(asset_id: str | None) -> tuple[str | None, str | None]:
    """Split a COM asset id 'PARTNUMBER+SERIAL' into (part_number, serial).

    e.g. 'P28948-B21+CZ2311004G' -> ('P28948-B21', 'CZ2311004G').
    """
    if asset_id and "+" in asset_id:
        part, _, serial = asset_id.partition("+")
        return (part or None), (serial or None)
    return None, (asset_id or None)


def _map_health_severity(summary: str | None) -> str:
    """Map a COM server hardware health summary to the canonical scale."""
    return {
        "OK": SEVERITY_NORMAL,
        "WARNING": SEVERITY_MINOR,
        "CRITICAL": SEVERITY_CRITICAL,
        "UNKNOWN": SEVERITY_WARNING,
    }.get((summary or "").upper(), SEVERITY_WARNING)


def _map_alert_severity(severity: str | None) -> str:
    """Map a COM alert severity to the canonical scale."""
    return {
        "CRITICAL": SEVERITY_CRITICAL,
        "WARNING": SEVERITY_WARNING,
        "OK": SEVERITY_NORMAL,
        "INFO": SEVERITY_NORMAL,
        "INFORMATIONAL": SEVERITY_NORMAL,
    }.get((severity or "").upper(), SEVERITY_WARNING)


def normalize(payload: dict) -> list[CanonicalEvent]:
    """Convert a raw COM webhook payload into one or more CanonicalEvents.

    Dispatches on the payload ``type`` (server / alert), falling back to a
    generic mapping for any other resource type so nothing is dropped. A
    ``.../server`` snapshot yields one event **per enabled condition** (see
    ``SERVER_MONITORS``); ``.../alert`` and generic payloads yield a single event.
    """
    ptype = str(payload.get("type", "")).lower()
    if payload.get("specversion") and ptype.startswith(_GLP_TYPE_PREFIX):
        return [_normalize_glp(payload)]
    if ptype.endswith("/server"):
        return _normalize_server(payload)
    if ptype.endswith("/alert"):
        return [_normalize_alert(payload)]
    return [_normalize_generic(payload)]


def _normalize_server(payload: dict) -> list[CanonicalEvent]:
    """Map a `compute-ops-mgmt/server` snapshot into one event per enabled monitor.

    Evaluates each condition named in ``SERVER_MONITORS`` (default: ``health``)
    and emits a CanonicalEvent for it — a raise when the condition is a problem,
    a clear when it is healthy — each with its own ``correlation_key`` so
    conditions never close one another's items.
    """
    hw = payload.get("hardware", {}) or {}
    bmc = hw.get("bmc", {}) or {}

    part_from_id, serial_from_id = _split_asset_id(payload.get("id"))
    serial = hw.get("serialNumber") or serial_from_id
    part_number = hw.get("productId") or part_from_id
    name = payload.get("name") or serial or "server"
    operation = str(payload.get("operation", "Updated") or "Updated")
    key_base = f"server:{serial or payload.get('id')}"

    events: list[CanonicalEvent] = []
    for cond in _enabled_monitors():
        res = _SERVER_CONDITIONS[cond](payload, name)
        action = ACTION_RAISE if res.is_problem else ACTION_CLEAR
        correlation_key = f"{key_base}:{cond}"
        events.append(
            CanonicalEvent(
                event_id=str(payload.get("id", "")),
                operation=operation,
                title=res.title,
                severity=res.severity,
                resource_serial=serial,
                resource_model=hw.get("model"),
                mgmt_url=f"https://{bmc.get('ip')}" if bmc.get("ip") else None,
                time_created=payload.get("updatedAt"),
                tags=payload.get("tags", {}) or {},
                dedup_key=_dedup(correlation_key, action, res.severity),
                raw=payload,
                source_type="server",
                action=action,
                correlation_key=correlation_key,
                resource_name=payload.get("name"),
                part_number=part_number,
                description=res.description,
                category=res.category,
            )
        )
    return events


# --- Server monitored conditions -----------------------------------------
# Each monitored aspect of a server snapshot is a *condition* with its own
# evaluator and correlation sub-key. Add a new one by writing an evaluator and
# registering it in _SERVER_CONDITIONS — every adapter then benefits unchanged.

_DEFAULT_MONITORS = ("health",)


@dataclass
class _CondResult:
    """Outcome of evaluating one condition against a server snapshot."""

    is_problem: bool
    severity: str
    title: str
    description: str
    category: str


def _is_past(iso: str | None) -> bool:
    """True if an ISO-8601 timestamp is in the past (unparseable/absent -> False)."""
    if not iso:
        return False
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt < datetime.now(timezone.utc)


def _cond_health(payload: dict, name: str) -> _CondResult:
    """Hardware health: problem when `hardware.health.summary` is not OK."""
    health = (payload.get("hardware", {}) or {}).get("health", {}) or {}
    summary = health.get("summary")
    sev = _map_health_severity(summary)
    problem = sev != SEVERITY_NORMAL
    title = (
        f"Server {name} health {summary or 'not OK'}"
        if problem
        else f"Server {name} returned to healthy (health OK)"
    )
    return _CondResult(
        problem,
        sev if problem else SEVERITY_NORMAL,
        title,
        _server_health_detail(name, summary, health),
        "hardware-health",
    )


def _cond_power(payload: dict, name: str) -> _CondResult:
    """Power: problem when `hardware.powerState` is OFF (server powered down)."""
    power = str((payload.get("hardware", {}) or {}).get("powerState", "") or "").upper()
    problem = power == "OFF"
    title = (
        f"Server {name} is powered OFF" if problem else f"Server {name} is powered ON"
    )
    desc = f"Server: {name}\nPower state: {power or 'unknown'}"
    return _CondResult(
        problem, SEVERITY_WARNING if problem else SEVERITY_NORMAL, title, desc, "power"
    )


def _cond_connection(payload: dict, name: str) -> _CondResult:
    """Connectivity: problem when `state.connected` is explicitly false."""
    state = payload.get("state", {}) or {}
    problem = state.get("connected") is False
    title = (
        f"Server {name} disconnected from COM"
        if problem
        else f"Server {name} connected to COM"
    )
    desc = f"Server: {name}\nConnected: {state.get('connected')}"
    changed = state.get("connectedModifiedAt")
    if changed:
        desc += f"\nConnection changed: {changed}"
    return _CondResult(
        problem,
        SEVERITY_MAJOR if problem else SEVERITY_NORMAL,
        title,
        desc,
        "connectivity",
    )


def _cond_subscription(payload: dict, name: str) -> _CondResult:
    """Subscription: problem when not SUBSCRIBED or the subscription has expired."""
    state = payload.get("state", {}) or {}
    sub = state.get("subscriptionState")
    expires = state.get("subscriptionExpiresAt")
    expired = _is_past(expires)
    not_subscribed = bool(sub) and str(sub).upper() != "SUBSCRIBED"
    problem = not_subscribed or expired
    if problem:
        reason = "expired" if expired else (sub or "not subscribed")
        title = f"Server {name} subscription {str(reason).lower()}"
    else:
        title = f"Server {name} subscription active"
    desc = f"Server: {name}\nSubscription: {sub or 'unknown'}"
    if expires:
        desc += f"\nExpires: {expires}"
    return _CondResult(
        problem,
        SEVERITY_MINOR if problem else SEVERITY_NORMAL,
        title,
        desc,
        "subscription",
    )


# Registry of server conditions: name -> evaluator. Order here is the order
# events are emitted when multiple conditions are enabled.
_SERVER_CONDITIONS = {
    "health": _cond_health,
    "power": _cond_power,
    "connection": _cond_connection,
    "subscription": _cond_subscription,
}


def _enabled_monitors() -> list[str]:
    """Parse ``SERVER_MONITORS`` into an ordered, de-duped list of condition names.

    Unset/empty -> the default (``health``). Unknown names raise ``ValueError`` so
    a typo fails fast (consistent with how ``TARGETS`` is validated).
    """
    raw = os.environ.get("SERVER_MONITORS", "")
    names = [s.strip().lower() for s in raw.split(",") if s.strip()]
    if not names:
        return list(_DEFAULT_MONITORS)
    ordered: dict[str, None] = {}
    for n in names:
        if n not in _SERVER_CONDITIONS:
            raise ValueError(
                f"unknown SERVER_MONITORS entry '{n}'; "
                f"valid: {', '.join(_SERVER_CONDITIONS)}"
            )
        ordered.setdefault(n, None)
    return list(ordered)


def _server_health_detail(name: str, summary: str | None, health: dict) -> str:
    """Compact description listing the subsystems that are not healthy."""
    lines = [f"Server: {name}", f"Health summary: {summary or 'unknown'}"]
    unhealthy = [
        f"{k}={v}"
        for k, v in health.items()
        if k not in ("summary", "healthLED")
        and isinstance(v, str)
        and v.upper() not in _HEALTHY_VALUES
    ]
    if unhealthy:
        lines.append("Components not OK: " + ", ".join(unhealthy))
    return "\n".join(lines)


def _normalize_alert(payload: dict) -> CanonicalEvent:
    """Map a `compute-ops-mgmt/alert` payload (alert-lifecycle webhooks)."""
    device = payload.get("device")
    device = device if isinstance(device, dict) else {}
    part_number, serial = _split_asset_id(device.get("id"))

    severity = _map_alert_severity(payload.get("severity"))
    # An alert is a recovery when COM has cleared/deleted it — regardless of the
    # severity it still carries.
    cleared = bool(payload.get("cleared")) or bool(payload.get("clearedAt"))
    operation = str(payload.get("operation", "") or "")
    action = ACTION_CLEAR if (cleared or operation.lower() == "deleted") else ACTION_RAISE

    alert_id = str(payload.get("id", ""))
    correlation_key = f"alert:{alert_id}"  # same id on create and clear/delete
    description = payload.get("description")
    title = str(description or payload.get("messageId") or "COM alert").splitlines()[0][:200]

    return CanonicalEvent(
        event_id=alert_id,
        operation=operation or ("Deleted" if action == ACTION_CLEAR else "Created"),
        title=title,
        severity=severity,
        resource_serial=serial,
        resource_model=None,
        mgmt_url=None,
        time_created=payload.get("createdAt"),
        tags={},
        dedup_key=_dedup(correlation_key, action, severity),
        raw=payload,
        source_type="alert",
        action=action,
        correlation_key=correlation_key,
        resource_name=serial,
        part_number=part_number,
        description=description,
        resolution=payload.get("resolution"),
        category=payload.get("category") or payload.get("alertType"),
    )


def _normalize_generic(payload: dict) -> CanonicalEvent:
    """Best-effort mapping for any other COM resource type (nothing is lost)."""
    hw = payload.get("hardware", {}) or {}
    bmc = hw.get("bmc", {}) or {}
    event_id = str(payload.get("id", ""))
    operation = str(payload.get("operation", "") or "")
    part_number, serial_from_id = _split_asset_id(payload.get("id"))
    correlation_key = f"generic:{event_id}"

    return CanonicalEvent(
        event_id=event_id,
        operation=operation,
        title=payload.get("name") or "COM event",
        severity=_map_health_severity((hw.get("health", {}) or {}).get("summary")),
        resource_serial=hw.get("serialNumber") or serial_from_id,
        resource_model=hw.get("model"),
        mgmt_url=f"https://{bmc.get('ip')}" if bmc.get("ip") else None,
        time_created=payload.get("updatedAt") or payload.get("createdAt"),
        tags=payload.get("tags", {}) or {},
        dedup_key=_dedup(correlation_key, operation),
        raw=payload,
        source_type="generic",
        action=ACTION_RAISE,
        correlation_key=correlation_key,
        resource_name=payload.get("name"),
        part_number=hw.get("productId") or part_number,
        category=str(payload.get("type", "")) or None,
    )


# --- HPE GreenLake (CloudEvents) ------------------------------------------
_GLP_TYPE_PREFIX = "com.hpe.greenlake."
_GLP_AUDIT_TYPE = "com.hpe.greenlake.audit-log.v1.logs.created"


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _normalize_glp(payload: dict) -> CanonicalEvent:
    """Map a GreenLake CloudEvent. GLP retries redeliver the same ``id``, so
    dedup keys on it and a redelivery is suppressed rather than re-posted."""
    ce_type = str(payload.get("type", ""))
    ce_id = str(payload.get("id", "") or "")
    data = _as_dict(payload.get("data"))
    correlation_key = f"glp:{ce_type}:{ce_id}"

    if ce_type == _GLP_AUDIT_TYPE:
        workspace = _as_dict(data.get("workspace"))
        info = _as_dict(data.get("additional_info"))
        workspace_id = workspace.get("id")
        # GLP leaves workspace_name null in audit events; account_name carries it.
        workspace_name = workspace.get("workspace_name") or info.get("account_name") or workspace_id
        user = _as_dict(data.get("user")).get("username")
        category = data.get("category")
        text = str(data.get("description") or "").strip()
        details = [
            f"Workspace: {workspace_name}" if workspace_name else None,
            f"User: {user}" if user else None,
            f"Category: {category}" if category else None,
            text or None,
        ]
        title = (text.splitlines()[0][:200] if text
                 else f"GreenLake audit log ({category or 'uncategorized'})")
        tags = {k: str(v) for k, v in (("workspace_id", workspace_id), ("audit_category", category)) if v}
        return CanonicalEvent(
            event_id=ce_id,
            operation="Created",
            title=title,
            severity=SEVERITY_NORMAL,
            resource_serial=workspace_id,
            resource_model=None,
            mgmt_url=None,
            time_created=payload.get("time"),
            tags=tags,
            dedup_key=_dedup("glp", ce_id),
            raw=payload,
            source_type="glp",
            action=ACTION_RAISE,
            correlation_key=correlation_key,
            resource_name=workspace_name,
            description="\n".join(d for d in details if d) or None,
            category=category or ce_type,
        )

    # Any other GLP type: name it from the type, e.g. "subscriptions: expiring-subscriptions".
    parts = ce_type[len(_GLP_TYPE_PREFIX):].split(".")
    label = f"{parts[0]}: {parts[-1]}" if len(parts) > 1 else (parts[0] or "event")
    text = data.get("description") or data.get("message")
    return CanonicalEvent(
        event_id=ce_id,
        operation=parts[-1] if parts else "",
        title=f"GreenLake {label}",
        severity=SEVERITY_NORMAL,
        resource_serial=None,
        resource_model=None,
        mgmt_url=None,
        time_created=payload.get("time"),
        tags={},
        dedup_key=_dedup("glp", ce_id),
        raw=payload,
        source_type="glp",
        action=ACTION_RAISE,
        correlation_key=correlation_key,
        description=str(text) if text else None,
        category=ce_type,
    )
