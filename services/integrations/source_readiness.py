"""No-write production smoke check of the existing CRM and pricing sources.

The result is a dependency readiness report, NOT business acceptance. Never
logs client data, raw Google credentials, financial values or provider bodies.
"""


def assess_readiness(*, crm_loader=None, pricing_loader=None):
    if crm_loader is None:
        from services.integrations.business_source import load_business_context
        crm_loader = load_business_context
    if pricing_loader is None:
        from services.integrations.pricing_reference import _load_rows
        pricing_loader = _load_rows

    result = {"crm": "unavailable", "pricing": "unavailable",
              "calendar": "not_verified", "business_acceptance": "not_run"}

    try:
        context = crm_loader()
        if (context.get("health") == "read_ok"
                and context.get("snapshot_sha256")
                and isinstance(context.get("actions"), list)):
            result["crm"] = "read_ok"
    except Exception:
        pass

    try:
        values = pricing_loader()
        if (isinstance(values, list) and values
                and values[0][:5] == ["פתח", "חבילה", "רוחב", "גובה", "כמות"]
                and len(values) > 1):
            result["pricing"] = "read_ok"
    except Exception:
        pass

    # A Calendar token alone is NOT proof of working sync.
    return result
