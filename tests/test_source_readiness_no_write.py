"""Source startup probes are read-only and cannot pass full business acceptance."""
from services.integrations.source_readiness import assess_readiness


def test_readiness_requires_real_crm_snapshot_and_exact_pricing_header():
    context = {"health": "read_ok", "snapshot_sha256": "test-fingerprint",
               "actions": []}
    rows = [["פתח", "חבילה", "רוחב", "גובה", "כמות"], ["1", "7000", 1500, 1200, 1]]
    result = assess_readiness(crm_loader=lambda: context,
                              pricing_loader=lambda: rows)
    assert result["crm"] == "read_ok"
    assert result["pricing"] == "read_ok"
    assert result["calendar"] == "not_verified"
    assert result["business_acceptance"] == "not_run"


def test_provider_failure_and_unverified_spreadsheet_do_not_pass():
    def fail():
        raise RuntimeError("private provider details must not leak")

    result = assess_readiness(crm_loader=fail,
                              pricing_loader=lambda: [["unsupported", "header"]])
    assert result["crm"] == "unavailable"
    assert result["pricing"] == "unavailable"
    assert "private provider" not in str(result)
    assert result["business_acceptance"] != "passed"
