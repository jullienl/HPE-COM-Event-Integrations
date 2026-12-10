from com_event_core import ACTION_RAISE, normalize
from com_event_core.normalize import SEVERITY_NORMAL

WORKSPACE_ID = "0123456789abcdef0123456789abcdef"


def _audit(event_id="11111111-2222-3333-4444-555555555555", **data_overrides):
    data = {
        "id": event_id,
        "user": {"username": "user@example.com"},
        "workspace": {"id": WORKSPACE_ID, "workspace_name": None, "workspace_type": None},
        "application": {"id": "00000000-0000-0000-0000-000000000000"},
        "category": "user_management",
        "description": "User user@example.com logged out",
        "created_at": 1796723226615,
        "updated_at": 1796723226615,
        "additional_info": {"ip_address": "192.0.2.10", "account_name": "Example Workspace"},
        "has_details": False,
    }
    data.update(data_overrides)
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": "//global.api.greenlake.hpe.com/audit-log",
        "type": "com.hpe.greenlake.audit-log.v1.logs.created",
        "datacontenttype": "application/json",
        "time": "2026-12-08T09:47:06.615Z",
        "data": data,
    }


def test_audit_log_maps_to_one_informational_event():
    [e] = normalize(_audit())
    assert e.source_type == "glp"
    assert e.title == "User user@example.com logged out"
    assert e.severity == SEVERITY_NORMAL
    assert e.action == ACTION_RAISE
    assert e.time_created == "2026-12-08T09:47:06.615Z"
    assert e.category == "user_management"
    assert e.resource_name == "Example Workspace"
    assert e.resource_serial == WORKSPACE_ID
    assert e.tags == {"workspace_id": WORKSPACE_ID, "audit_category": "user_management"}
    assert "User: user@example.com" in e.description
    assert "Workspace: Example Workspace" in e.description
    assert e.raw["data"]["additional_info"]["ip_address"] == "192.0.2.10"


def test_redelivery_of_same_cloudevent_id_has_same_dedup_key():
    assert normalize(_audit())[0].dedup_key == normalize(_audit())[0].dedup_key
    assert normalize(_audit())[0].dedup_key != normalize(_audit(event_id="other"))[0].dedup_key


def test_workspace_name_falls_back_to_workspace_id():
    [e] = normalize(_audit(additional_info={}))
    assert e.resource_name == WORKSPACE_ID


def test_audit_without_description_gets_category_title():
    [e] = normalize(_audit(description=None, category="customer_management"))
    assert e.title == "GreenLake audit log (customer_management)"


def test_malformed_audit_data_does_not_raise():
    payload = _audit()
    payload["data"] = ["not", "a", "dict"]
    [e] = normalize(payload)
    assert e.title == "GreenLake audit log (uncategorized)"
    assert e.resource_name is None


def test_other_glp_type_uses_generic_cloudevent_mapping():
    payload = {
        "specversion": "1.0",
        "id": "abc",
        "type": "com.hpe.greenlake.subscriptions.v1.expiring-subscriptions",
        "time": "2026-12-08T10:00:00Z",
        "data": {"message": "Subscription expires soon"},
    }
    [e] = normalize(payload)
    assert e.source_type == "glp"
    assert e.title == "GreenLake subscriptions: expiring-subscriptions"
    assert e.description == "Subscription expires soon"
    assert e.severity == SEVERITY_NORMAL
    assert e.correlation_key == "glp:com.hpe.greenlake.subscriptions.v1.expiring-subscriptions:abc"


def test_com_payloads_are_not_treated_as_glp():
    [e] = normalize({"type": "compute-ops-mgmt/alert", "id": "a1", "severity": "CRITICAL"})
    assert e.source_type == "alert"
