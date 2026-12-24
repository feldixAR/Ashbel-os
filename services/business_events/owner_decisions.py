"""Read-only projections of the existing verified business snapshot."""
import re


def _public_text(value, limit=700):
    return re.sub(r"https?://\S+|[\w.+-]+@[\w.-]+|0\d[-\d ]{7,12}", "…", str(value))[:limit]


def marketing_plan(context):
    """Project the existing approved work item; never invent a second plan."""
    candidates = [a for a in context.get("actions", [])
                  if a.get("subject") == "תקשורת שיווקית ואימייל עסקי"]
    if len(candidates) != 1:
        return {"status": "unverified", "reason": "missing_or_ambiguous_plan"}
    item = candidates[0]
    evidence = item.get("evidence") or {}
    if (not context.get("snapshot_sha256")
            or evidence.get("snapshot_sha256") != context["snapshot_sha256"]
            or not re.fullmatch(r"'תור עבודה'!A(\d+):H\1", evidence.get("range", ""))
            or not all(isinstance(item.get(k), str) and item[k].strip()
                       for k in ("action", "status", "due", "owner", "disposition"))):
        return {"status": "unverified", "reason": "missing_or_mismatched_evidence"}
    return {"status": "source_recorded_only", "ref": evidence["range"],
            "snapshot_sha256": context["snapshot_sha256"],
            "next_action": _public_text(item["action"]), "recorded_status": _public_text(item["status"]),
            "due": _public_text(item["due"]), "owner": _public_text(item["owner"]),
            "disposition": item["disposition"],
            "outreach_authorized": False, "spend_authorized": False}


def overview(context, spec):
    source = context.get("dashboard_metrics") or {}
    review = context.get("lead_review") or {}
    if (context.get("health") != "read_ok" or not context.get("snapshot_sha256")
            or context.get("source_freshness") != "verified_same_version"
            or spec.get("health") != "read_ok" or not spec.get("revision")
            or "10ג. עומק מקצועי ותצוגת מחלקות" not in spec.get("text", "")
            or source.get("status") != "source_recorded_only"):
        raise ValueError("unverified")
    counts = {key: review.get(key) for key in (
        "active_unclosed_records", "dated_due_today", "dated_overdue",
        "missing_next_action", "missing_followup_date")}
    if any(type(v) is not int or v < 0 for v in counts.values()):
        raise ValueError("missing counts")
    pipeline = context.get("pipeline_counts") or {}
    if (set(pipeline) != {"חדש", "מעקב", "אין מענה", "בטיפול", "הצעה נשלחה", "אחר"}
            or any(type(v) is not int or v < 0 for v in pipeline.values())
            or sum(pipeline.values()) != counts["active_unclosed_records"]):
        pipeline = {}
    paused = context.get("marketing_paused") is not False
    ready = context.get("capacity_state") == "confirmed"
    allowed = not paused and ready and context.get("lead_acquisition_allowed") is True
    due = counts["dated_due_today"] + counts["dated_overdue"]
    action = (f"לבדוק תחילה {due} רשומות שמועדן היום או עבר ולהצליב עם הבטחות ללקוח."
              if due else "לבדוק הצעות פתוחות מול תכולת הספק ועלות ההתקנה לפני הרחבת הצבר.")
    plan = marketing_plan(context)
    if paused:
        reason = "שיווק יזום מושהה. אין לפרסם או לרכוש לידים."
    elif not allowed:
        reason = "אין אישור להרחבת הצבר. לבדוק תחילה קיבולת ייצור והתקנה."
    else:
        reason = "להעדיף ניסוי אורגני קטן לפני קניית מודעות. נדרש אישור לפני פרסום."
    metrics = {}
    for key in ("actual_profit", "monthly_profit_target", "contracts", "collected",
                "cashflow", "revenue", "expected_collection", "target_gap"):
        row = source["metrics"][key]
        metrics[key] = {k: re.sub(r"https?://\S+|[\w.+-]+@[\w.-]+|0\d[-\d ]{7,12}", "…", str(row[k]))[:220]
                        for k in ("label", "value", "ref")}
    reason += (f" יעד רווח חודשי לפי לוח הבקרה: {metrics['monthly_profit_target']['value']}; "
               f"רווח בפועל: {metrics['actual_profit']['value']}; "
               f"פער ליעד: {metrics['target_gap']['value']}. תיעוד מקור בלבד, לא אימות חשבונאי.")
    if pipeline:
        reason += (f" לפי סטטוס הלידים יש {pipeline['חדש']} חדשות, "
                   f"{pipeline['מעקב']} במעקב ו־{pipeline['הצעה נשלחה']} במצב הצעה נשלחה. "
                   "רשומה חדשה אינה עסקה.")
    if plan["status"] == "source_recorded_only":
        reason += (f"\nתוכנית השיווק הקיימת ({plan['ref']}): {plan['recorded_status']}. "
                   f"פעולה רשומה: {plan['next_action']}. אחראי: {plan['owner']}. "
                   f"מועד פנימי: {plan['due']}.")
        if plan["disposition"] == "completed":
            experiment = "הרשומה מסומנת סגורה; לבדוק ראיית קבלה לפני פתיחת שלב נוסף."
        else:
            experiment = "להמשיך מהפעולה הרשומה בתוכנית, בלי להכין מחדש תוצרים שדווחו כקיימים."
        draft = "אין טיוטה חדשה: תחילה לבדוק את התוצרים והראיות הקיימים."
    else:
        reason += " תוכנית השיווק הקיימת לא אומתה באופן חד-משמעי."
        experiment = "לא להקים תוכנית חלופית. לאמת את הרשומה הקיימת בתור העבודה."
        draft = "לא הוכנה טיוטה ללא מקור מאומת."
    if not allowed:
        experiment += " אין להפעיל קמפיין, לפרסם או לבצע פנייה."
    else:
        experiment += " כל פרסום, פנייה או הוצאה מחייבים אישור ממוקד."
    return dict(marketing_plan=plan, pipeline=pipeline, reported_date=source.get("reported_date"), channels=source.get("channels", {}),
                counts=counts, metrics=metrics, action=action, marketing=reason + " " + action,
                capacity="קיבולת מאומתת" if ready else "קיבולת לא מאושרת",
                experiment=experiment,
                measure="לתעד מקור, פניות עם תוכנית, הצעות, סגירות ורווח אחרי עלות שיווק וזמן עבודה. אם אין פנייה מתאימה בשבוע, לעצור ולשנות מסר. אין נתוני המרה מאומתים להשוואת ערוצים.",
                draft=draft,
                date=context.get("as_of_date_il"), revision=spec["revision"])
