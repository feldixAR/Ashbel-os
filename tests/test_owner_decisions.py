import pytest
from api.routes.owner_chat import _domain_roles
from services.business_events.owner_decisions import overview


def test_required_expertise():
    assert set(_domain_roles("איך אביא עוד עבודות?", None, [])) == {"strategy","marketing","finance","sales"}
    assert set(_domain_roles("הנחה על סדרת באוהאוס", None, [])) == {"procurement","engineering","pricing","finance"}


def test_unverified_sources_block():
    with pytest.raises(ValueError):
        overview({}, {})
    with pytest.raises(ValueError):
        overview({"health":"read_ok", "snapshot_sha256":"abc", "source_freshness":"verified_same_version"},
                 {"health":"read_ok", "revision":"r", "text":"outdated"})


def test_revenue_channel_question_routes_to_relevant_business_roles():
    roles = _domain_roles("תן לי פעולות לבתים פרטיים, לבניין מגורים ולשותפי הפניה קבועים", None, [])
    assert set(roles) == {"sales", "marketing", "strategy", "finance"}
