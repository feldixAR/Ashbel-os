"""No-write production smoke check of the existing CRM and pricing sources.

The result is a dependency readiness report, NOT business acceptance. Never
logs client data, raw Google credentials, financial values or provider bodies.
"""


def _read_calendar_access() -> str:
    """Read-only authenticated Google Calendar API probe. Never insert events."""
    import urllib.error
    import urllib.parse
    import urllib.request

    from services.integrations import calendar
    if not (calendar.GOOGLE_CALENDAR_TOKEN
            or calendar._service_account_calendar_configured()):
        return "not_verified"
    try:
        bearer, calendar_id = calendar._calendar_authorization()
        path = urllib.parse.quote(calendar_id, safe="")
        url = ("https://www.googleapis.com/calendar/v3/calendars/"
               + path + "/events?maxResults=1")
        request = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + bearer,
            "Accept": "application/json",
        })
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.status != 200:
                return "unavailable"
            if len(response.read(5000)) > 5000:
                return "unavailable"
        return "read_ok_write_not_verified"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            return "permission_not_verified"
        return "unavailable"
    except Exception:
        return "unavailable"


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
            if context.get("source_freshness") == "verified_same_version":
                import logging
                coverage = context.get("source_coverage") or {}
                logging.getLogger(__name__).warning(
                    "[App] full_crm_canary version=%s version_kind=%s lead_count=%s work_count=%s coverage_tabs=%s",
                    context.get("source_version"), context.get("source_version_kind"), context.get("lead_count"),
                    context.get("work_count"), len(coverage))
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

    # A token alone is NOT proof of working sync; this checks actual
    # read permission but never performs a write or announces full acceptance.
    result["calendar"] = _read_calendar_access()
    return result
