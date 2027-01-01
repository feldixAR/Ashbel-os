"""Direct public-map adapter: evidence-only, never personal data or CRM writes."""
import csv
import datetime as dt
import hashlib
import io
import json
import re
from collections import Counter

ROOT = "https://www.bonim-beisrael.com/"
COLUMNS = ("id", "city", "region", "type", "size_sqm", "stage", "needs", "updated", "status", "slots_left")
# Public map values, not unbounded free-form content.
SAFE_FIELD = re.compile(r"[א-תA-Za-z .,'\u05f3\u05f4()/-]{1,80}")


def advertised_feed_url(value):
    """Only the exact public map path and optional single bounded cache version."""
    from urllib.parse import urlsplit, urljoin, urlunsplit
    if not isinstance(value,str) or len(value)>500 or any(c.isspace() for c in value):
        raise ValueError("invalid_public_map_feed")
    u=urlsplit(urljoin(ROOT,value))
    if (u.scheme!="https" or u.netloc!="www.bonim-beisrael.com" or u.fragment
            or not re.fullmatch(r"/wp-content/uploads/[0-9/]+/projects-map[A-Za-z0-9_-]*\.csv",u.path)
            or (u.query and not re.fullmatch(r"v=[A-Za-z0-9_-]{1,40}",u.query))):
        raise ValueError("invalid_public_map_feed")
    return urlunsplit((u.scheme,u.netloc,u.path,u.query,""))


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _city(value):
    key = re.sub(r"[^א-תa-z]", "", value.casefold()).replace("תקוה", "תקווה")
    aliases = {"שהם": "שוהם", "כפרתפוח": "תפוח",
               "הרצליהפיתוח": "הרצליה", "מודיעיןמכביםרעות": "מודיעין",
               "מכביםרעות": "מודיעין", "רעות": "מודיעין",
               "כוכביאירצוריגאל": "כוכביאיר", "צוריגאל": "כוכביאיר",
               "תלאביביפו": "תלאביב"}
    return aliases.get(key, key)


def service_area_keys(areas):
    """Shared owner-configured region membership and spelling normalization."""
    area_keys = {_city(a): a for a in areas}
    # Source-region group only when the owner configured that explicit region.
    regions = {"שומרון": "אריאל|בית אריה|כפר תפוח|תפוח|יקיר|לשם|עלי זהב|עץ אפרים|צופים|רבבה|שערי תקווה|פדואל|נופים|רחלים|קרני שומרון|אלפי מנשה|קדומים|אבני חפץ|אלון מורה|הר ברכה|חיננית|טל מנשה|מבוא דותן",
               "השרון": "כפר סבא|רעננה|הרצליה|נתניה|כוכב יאיר|צור יגאל",
               "גוש דן": "תל אביב|בני ברק|גבעתיים|רמת גן|פתח תקווה|אור יהודה|בת ים|ראשון לציון"}
    for region, cities in regions.items():
        if _city(region) in area_keys:
            area_keys.update({_city(c): c for c in cities.split("|")})
    return area_keys


def scan(raw, feed_url, areas, today, previous=None):
    """Scan every row of the directly advertised bounded CSV; return only
    sanitized material facts and stable marketplace IDs. Source age and CRM
    linkage remain unresolved; no contact information is retained."""
    reader = csv.DictReader(io.StringIO(raw))
    if not set(COLUMNS).issubset(reader.fieldnames or []):
        raise ValueError("unexpected_public_map_schema")
    counts = Counter()
    rows = {}
    duplicate_ids = set()
    area_keys = service_area_keys(areas)
    for row in reader:
        counts["rows_read"] += 1
        ident = (row.get("id") or "").strip()
        if not re.fullmatch(r"[0-9]{1,12}", ident):
            counts["invalid_id"] += 1
            continue
        if ident in rows:
            duplicate_ids.add(ident)
            continue
        # Only material public properties affect change detection; no manager,
        # customer name, address, phone, email or unspecified columns.
        rows[ident] = {k: (row.get(k) or "").strip() for k in COLUMNS}
    if duplicate_ids:
        counts["duplicate_ids"] = len(duplicate_ids)
    fingerprints = {ident: _hash(row) for ident, row in rows.items() if ident not in duplicate_ids}
    old = (previous or {}).get("row_fingerprints", {})
    candidates = []
    for ident, row in rows.items():
        if ident in duplicate_ids:
            continue
        city = row["city"] if _city(row["city"]) in area_keys else None
        if not city or "אלומיניום וחלונות" not in [x.strip() for x in row["needs"].split(";")]:
            continue
        counts["matched_need_area"] += 1
        if row["status"] != "פנוי":
            continue
        counts["marked_open"] += 1
        try:
            updated = dt.date.fromisoformat(row["updated"])
            slots = int(row["slots_left"])
        except ValueError:
            counts["invalid_metadata"] += 1
            continue
        if updated > today or (today - updated).days > 90 or slots < 1:
            continue
        stage = row["stage"]
        if not SAFE_FIELD.fullmatch(stage):
            counts["invalid_metadata"] += 1
            continue
        # Numeric identifier is source metadata, not a guessed customer name.
        candidates.append({"external_source_key": "bonim:" + ident, "city": city,
                           "project_stage": stage, "source_updated_date": updated.isoformat(),
                           "available_slots_as_reported": slots, "material_sha256": fingerprints[ident],
                           "material_changed": old.get(ident) != fingerprints[ident]})
    order = {"טיח": 0, "סוף שלד": 1, "אמצע שלד": 2, "גמר": 3, "תחילת שלד": 4, "יסודות": 5, "היתרים": 6}
    candidates.sort(key=lambda r: (order.get(r["project_stage"], 9), -dt.date.fromisoformat(r["source_updated_date"]).toordinal(), r["external_source_key"]))
    fingerprint = _hash(fingerprints)
    return {"source_url": ROOT, "feed_url": feed_url, "status": "structured_source_scanned",
            "observed_date": today.isoformat(), "counts": dict(counts),
            "area_coverage": list(areas), "source_sha256": fingerprint,
            "material_changed": fingerprint != (previous or {}).get("source_sha256"),
            "row_fingerprints": fingerprints, "candidates": candidates}


def review(batch, records, today):
    """One CRM-screen result: exact IDs reconcile; missing IDs are not
    evidence of uniqueness. An old/open badge is not verified demand today."""
    existing = {}
    for row in records:
        existing.setdefault(str(row.get("external_source_key") or "").strip().casefold(), []).append(row)
    result = []
    for item in batch.get("candidates", []):
        ident = item["external_source_key"]
        name="בונים בישראל — פרויקט "+ident.split(":")[1]
        known=existing.get(ident.casefold(), [])
        continuation=None
        if known:
            if len(known)!=1:
                continue
            from services.business_events.phase2_registration import registered_continuation_identity
            continuation=registered_continuation_identity(known[0],records=records,
                project_name=name,city=item["city"],source_url=ROOT,revenue_axis="private_homes",
                external_source_key=ident)
            if not continuation:
                continue
        updated = dt.date.fromisoformat(item["source_updated_date"])
        if not 0 <= (today - updated).days <= 90:
            continue
        result.append({"project_name": name, **(continuation or {}),
                       "city": item["city"], "project_stage": item["project_stage"],
                       "category": "private_home_prospect", "revenue_axis": "private_homes",
                       "source_url": ROOT, "source_sha256": item["material_sha256"],
                       "external_source_key": ident, "published_date": updated.isoformat(),
                       "observed_date": batch["observed_date"], "deadline": None,
                       "evidence_status": "structured_public_listing_unconfirmed",
                       "dedup_status": ("exact_registered_structured_source_continuation" if continuation
                                        else "external_id_not_matched_crm_reconciliation_required"),
                       "score": 0, "first_building_fit": False, "recorded_units": None,
                       "demand_status": "unproven", "phase1_decision": "HOLD", "ready_for_approval": False,
                       "phase1_missing_gates": ["current_open_demand", "canonical_crm_identity", "verified_contact_permission", "commercial_fit_and_quality_review"],
                       "contact_route": {"status": "unverified", "permission_verified": False, "can_send": False},
                       "approval_required": True, "approval_draft": None, "draft_eligible": False,
                       "verified_public_rfq": False, "internal_review_ready": False, "internal_task": None,
                       "material_changed": item["material_changed"],
                       "next_action": ("רשומה קיימת אומתה. נדרש מקור מורשה לעדכון צורך פתוח, התאמה והרשאת פנייה; אין לפנות."
                                       if continuation else "אמת מזהה מול CRM, זמינות וצורך עדכני דרך מקור מורשה, והרשאת פנייה. אין לפנות.")})
    return result
