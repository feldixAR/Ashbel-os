"""Read-only projections of the existing verified business snapshot."""
import re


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
    if pipeline:
        reason += (f" לפי סטטוס הלידים יש {pipeline['חדש']} חדשות, "
                   f"{pipeline['מעקב']} במעקב ו־{pipeline['הצעה נשלחה']} במצב הצעה נשלחה. "
                   "רשומה חדשה אינה עסקה.")
    return dict(pipeline=pipeline, reported_date=source.get("reported_date"), channels=source.get("channels", {}),
                counts=counts, metrics=metrics, action=action, marketing=reason + " " + action,
                capacity="קיבולת מאומתת" if ready else "קיבולת לא מאושרת",
                experiment="להכין עכשיו דוגמה אחת של השוואת מפרטים ללא פרטי לקוח. לבדוק אם באתר הקיים יש דרך ברורה לשלוח תוכנית. לאחר אישור בלבד, לבחון פוסט אחד בפייסבוק לשבוע ללא תקציב מדיה.",
                measure="לתעד מקור, פניות עם תוכנית, הצעות, סגירות ורווח אחרי עלות שיווק וזמן עבודה. אם אין פנייה מתאימה בשבוע, לעצור ולשנות מסר. אין נתוני המרה מאומתים להשוואת ערוצים.",
                draft="משווים הצעות לחלונות? בדקו אם המחיר כולל את אותו זיגוג, תריסים, רשתות והתקנה. אם יש לכם תוכנית, אפשר להעביר אותה לאסיף אלומיניום לבדיקת המפרט לפני הצעת מחיר.",
                date=context.get("as_of_date_il"), revision=spec["revision"])
