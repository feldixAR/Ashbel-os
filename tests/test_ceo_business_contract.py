"""Acceptance regressions for PR59's actual rejected CEO decisions (offline)."""
import pytest
from services.business_events import ai_specialists as ai


def source():
    return {"crm_prospecting": {"shortlist_count": 3},
            "allowed_refs": [f"'לידים'!A{i}:AE{i}" for i in range(2, 5)],
            "items": [{"index": i, "ref": f"'לידים'!A{i+1}:AE{i+1}",
                       "lead_id": f"L{i}", "subject": f"Fixture {i}", "stage": "שלד",
                       "history": f"דיווח {i}", "source_verification": "לא מאומת",
                       "contact_permission": "לא מאושר", "action": f"בדוק מפרט {i}"}
                      for i in range(1, 4)]}


def reviews():
    return [{"index": i, "assessment": f"בדיקת התאמה {i}",
             "missing": f"מפרט {i}", "next_action": f"אמת מפרט {i}",
             "basis_field": "action", "basis_quote": f"מפרט {i}"} for i in range(1, 4)]


@pytest.mark.parametrize("indices", [[1], [1, 1, 3], [1, 2, 4], []])
def test_incomplete_or_duplicate_candidate_decision_rejected(indices):
    with pytest.raises(ValueError, match="invalid_ceo_candidate_coverage"):
        ai._candidate_reviews(source(), [dict(reviews()[0], index=i) for i in indices])


def test_complete_candidate_decision_binds_refs_and_no_permission_or_profit():
    result = ai._candidate_reviews(source(), reviews())
    assert [r["ref"] for r in result] == source()["allowed_refs"]
    assert [r["lead_id"] for r in result] == ["L1", "L2", "L3"]
    assert all(r["profit_verified"] is False and r["contact_authorized"] is False for r in result)
    with pytest.raises(ValueError):
        ai._candidate_reviews(source(), [dict(r, assessment="הרווח 500 ₪") for r in reviews()])


def test_first_project_dependency_moves_with_source_gap():
    engineering = ai._project_dependency({"missing": ["מפרט ומידות ייצור מאושרים", "הצעת ספק על מפרט שקול"]})
    procurement = ai._project_dependency({"missing": ["הצעת ספק על מפרט שקול", "תנאי תשלום ומכירה מאומתים"]})
    assert engineering["owner_role"] == "engineering"
    assert procurement["owner_role"] == "procurement"
    assert "מידות" in engineering["next_action"]
    assert "שקול" in procurement["next_action"]


def test_duplicate_contact_route_keeps_distinct_sources_without_duplicate_draft():
    from engines.lead_acquisition_engine import review_public_opportunities
    from tests.test_public_opportunities import SIGNAL, AREA, TODAY, context
    first = {**SIGNAL, "contact_page_url": "https://example.test/vendors",
             "contact_route": "vendor_portal",
             "contact_evidence": SIGNAL["project_name"] + " רכש ספקים"}
    second = {**first, "project_name": "בניין אחר", "source_url": "https://other.test/project",
              "contact_evidence": "בניין אחר רכש ספקים"}
    result = review_public_opportunities(context(), [first, second], AREA, today=TODAY,
        consulted_urls={first["source_url"], second["source_url"], first["contact_page_url"]})
    assert len(result["candidates"]) == 2
    assert all(r["approval_draft"] is None and r["contact_identity_status"] == "shared_route_requires_reconciliation"
               for r in result["candidates"])
    assert sum(r["identity_review_primary"] for r in result["candidates"]) == 1


def test_crm_aliases_do_not_merge_records_or_duplicate_shortlist_action():
    from services.integrations.business_source import _contact_aliases
    from engines.lead_acquisition_engine import screen_existing_prospects
    raw = [{"מזהה ליד":"L1","טלפון":"050-1234567","שם הלקוח":"א","_row":2},
           {"מזהה ליד":"L2","טלפון":"+972501234567","שם הלקוח":"ב","_row":3}]
    aliases = _contact_aliases(raw)
    assert set(aliases) == {"L1", "L2"} and aliases["L1"] == aliases["L2"]
    rows = [{"id": row["מזהה ליד"], "name":row["שם הלקוח"], "city":"פתח תקווה",
             "status":"מעקב","relevance":"חם","stage":"שלד","work_type":"חלונות",
             **aliases[row["מזהה ליד"]]} for row in raw]
    screened = screen_existing_prospects(rows, ["פתח תקווה"])
    assert screened["records_read"] == 2 and len(screened["candidates"]) == 1
    assert len(screened["candidates"][0]["contact_aliases"]) == 2
    assert screened["outreach_authorized"] is False


def test_rejects_one_generic_task_repeated_for_distinct_candidates():
    """The live QA rejected a review missing individual candidate actions."""
    rows = [dict(r, next_action="לאמת צורך באלומיניום בשלב שלד",
                 basis_field="stage", basis_quote="שלד")
            for r in reviews()]
    with pytest.raises(ValueError, match="invalid_ceo_candidate_coverage"):
        ai._candidate_reviews(source(), rows)


# Exact material source gap read from pricing workbook, not a model opinion.
MAOZ_GAP = {
    "part": "9",
    "gap": "סתירת רוחב בעמ׳ 9 בתוכנית, 130 ס״מ בשדה המידות מול 200 ס״מ בשרטוט. גובה 2200 מול 2220; ארגז 0 מול 280",
    "action": "נדרש אישור רוחב מהמתכנן לפני תמחור. לא הוכרע; מידת תכנון אינה מידת ייצור",
    "ref": "פערי מפרט!A12:G12",
}


def test_first_dependency_uses_actual_recorded_designer_blocker():
    result = ai._project_dependency({"missing": ["מפרט ומידות ייצור מאושרים",
                                                "הצעת ספק על מפרט שקול"],
                                     "recorded_gaps": [MAOZ_GAP]})
    assert result["owner_role"] == "engineering"
    assert all(word in result["next_action"] for word in ("פתח 9", "130", "200", "מתכנן"))
    assert "לפני תמחור" in result["followup"]
    assert result["source_ref"] == MAOZ_GAP["ref"]
    assert result["source_gap"] == MAOZ_GAP["gap"]


@pytest.mark.parametrize("change", [
    {"basis_quote": "נתון מומצא", "next_action": "לאמת נתון מומצא"},
    {"basis_quote": "מפרט 2", "next_action": "לאמת מפרט 2"},
    {"basis_quote": "מפרט 1", "next_action": "לבדוק את הרשומה"},
    {"basis_quote": "מפרט 1", "next_action": "לחייג ולקבל מפרט 1"},
])
def test_candidate_task_must_use_own_exact_factual_anchor_and_no_contact(change):
    rows = reviews()
    rows[0].update(change)
    with pytest.raises(ValueError, match="invalid_ceo_candidate_coverage"):
        ai._candidate_reviews(source(), rows)


def test_names_do_not_make_copied_action_distinct():
    rows = [dict(r, next_action=f"לאמת צורך בשלב שלד של Fixture {i}",
                 basis_field="stage", basis_quote="שלד")
            for i, r in enumerate(reviews(), 1)]
    with pytest.raises(ValueError, match="invalid_ceo_candidate_coverage"):
        ai._candidate_reviews(source(), rows)


def test_three_source_bound_actions_are_in_summary_not_only_appendix():
    reviewed = ai._candidate_reviews(source(), reviews())
    summary = ai._candidate_summary(reviewed)
    appendix = ai._candidate_appendix(reviewed)
    for i in range(1, 4):
        assert f"Fixture {i} (L{i}): אמת מפרט {i}" in summary
        assert f"ראיית מועמד {i}" in appendix
        assert f"בסיס לצעד שבסיכום: מפרט {i}" in appendix
    assert "ללא פנייה" in summary


def test_alias_summary_is_one_identity_review_and_preserves_both_refs():
    selected = source()
    selected["items"][0]["contact_aliases"] = [
        {"id": "L1", "name": "Fixture 1", "range": "'לידים'!A1:AE1"},
        {"id": "L4", "name": "Fixture 4", "range": "'לידים'!A4:AE4"},
    ]
    result = ai._candidate_reviews(selected, reviews())
    summary = ai._candidate_summary(result)
    appendix = ai._candidate_appendix(result)
    assert summary.count("זהות ערוץ משותף פעם אחת") == 1
    assert all(ref in appendix for ref in ("'לידים'!A1:AE1", "'לידים'!A4:AE4"))
    assert not any(row["contact_authorized"] for row in result)
