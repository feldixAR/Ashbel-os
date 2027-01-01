import json
from services.business_events.research_receipt import public_source_configuration_diagnostic

def test_config_canary_reports_flags_and_public_dns_shape_only(monkeypatch):
    monkeypatch.setenv("ASHBEL_OPENAI_PILOT_ENABLED","false")
    monkeypatch.setenv("ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED","true")
    monkeypatch.setenv("ASHBEL_AI_SPECIALISTS_ENABLED","TRUE")
    monkeypatch.setenv("ASHBEL_MANAGEMENT_AI_ENABLED","private-arbitrary")
    monkeypatch.setenv("OPENAI_API_KEY","PRIVATE-KEY")
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS",
        "www.example.com, https://private.example.com/query?secret, private@sample.com, 127.0.0.1, internal.local")
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_PARTNER_DOMAINS","partners.example.org, private.example.com:8080")
    result=public_source_configuration_diagnostic()
    assert result["ai_flags"]=={"ASHBEL_OPENAI_PILOT_ENABLED":False,"ASHBEL_OPENAI_PILOT_RESEARCH_ENABLED":True,
        "ASHBEL_AI_SPECIALISTS_ENABLED":True,"ASHBEL_MANAGEMENT_AI_ENABLED":False}
    axes=result["configured_public_domains_by_axis"]
    assert axes["private_homes"]["domains"]==["www.example.com"]
    assert axes["residential_buildings"]["domains"]==["www.example.com"]
    assert axes["referral_partners"]["domains"]==["partners.example.org","www.example.com"]
    assert axes["referral_partners"]["invalid_or_nonpublic_shape_count"]==5
    assert result["dns_resolution_verified"] is False and result["source_access_verified"] is False
    assert all(v not in json.dumps(result) for v in ("PRIVATE-KEY","private-arbitrary","private.example.com","private@sample.com","internal.local"))

def test_config_canary_bounds_domain_export(monkeypatch):
    monkeypatch.setenv("ASHBEL_OPPORTUNITY_ALLOWED_DOMAINS",",".join(f"source{i}.example.com" for i in range(60)))
    monkeypatch.delenv("ASHBEL_OPPORTUNITY_PARTNER_DOMAINS",raising=False)
    entry=public_source_configuration_diagnostic()["configured_public_domains_by_axis"]["private_homes"]
    assert len(entry["domains"])==50 and entry["valid_domain_count"]==60 and entry["omitted_valid_count"]==10
