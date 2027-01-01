"""Shared conservative interpretation of public demand, not contact consent."""
import re

_ALUMINUM = r"(?:אלומיניום|alumini?um|aluminum)"
_PRODUCT = r"(?:חלונ\w*|תריס\w*|ויטרינ\w*|דלת\w*|windows?|shutters?|doors?)"
_REQUEST = r"(?:דרוש(?:ים|ות)?|נדרש(?:ת|ים|ות)?|יש צורך|מבקש(?:ים|ות)?|מחפש(?:ים|ות)?|בקשת הצעות|הגשת הצעות|מכרז(?: פתוח)?|open tender|request for quotation|seeking|rfq)"
_PARTNER = r"(?:מפקח|פיקוח|ניהול פרויקט|אדריכל|אדריכלות|עיצוב פנים|קבלן|contractor|architect|supervision|project management|interior design)"
_NEGATED = r"(?:לא\s+(?:דרוש|מבקש|מחפש|נדרש|פתוח)|אין\s+(?:צורך|דרישה|קבלת)|אינ(?:ו|ם|ה|ן)\s+(?:פתוח|כלול|פעיל|עוסק|מקבל)|אינם\s+כלולים|לא\s+כלול|ללא\s+צורך|not\s+(?:required|needed|included|open)|no\s+(?:need|longer))"
_COMPLETED = r"(?:כבר\s+(?:הוזמנ[וה]|הותקנ[וה]|בוצע[וה]|נבחר)|ההתקשרות\s+הושלמ[הו]|העבודה\s+כבר\s+הוזמנ[וה]|נבחר\s+ספק|הקבלן\s+מבצע|already\s+(?:ordered|installed|awarded|completed)|contract\s+awarded)"
_CLOSED = r"(?:מכרז|בקשה|בקשת הצעות|tender|rfq).{0,35}(?:בוטל|נסגר|הסתיים|אינה פתוחה|אינו פתוח|cancelled|canceled|closed|expired)"
_HISTORICAL = r"(?:בעבר\s+(?:היו\s+)?(?:דרוש|מבקש|מחפש|נדרש)|formerly\s+(?:needed|seeking)|previously\s+(?:required|needed))"
_INACTIVE = r"(?:(?:החברה|הפעילות)\s+נסגרה|המשרד\s+נסגר|חדל(?:ה|ו)?\s+מפעילות|אינ(?:ו|ם|ה|ן|נו)\s+(?:פעיל|עוסק)|אין\s+(?:כרגע\s+)?קבלת\s+שותפים|לא\s+מקבל(?:ים|ת)?\s+שותפים|no\s+longer\s+(?:active|operating|accepting)|ceased\s+operations|permanently\s+closed)"
# A request for another trade must not be joined to an unrelated aluminum
# mention, even if a source parser collapsed line breaks.
_OTHER_TRADE = r"(?:חשמלאים|עבודות חשמל|טייחים|טיח בלבד|אינסטלטורים|אינסטלציה|ריצוף|electricians?|electrical|plumbers?|plumbing|plasterers?)"


def public_demand_status(text, kind):
    """Return active, contradicted or unproven from the actual scoped text.

    Explicit adverse evidence wins over a nearby positive phrase. This is a
    fail-closed gate for internal advancement, not a language-model substitute
    for ambiguous commercial facts.
    """
    text = " ".join(str(text or "").split())
    if kind == "referral_partner":
        if re.search(_INACTIVE, text, re.I):
            return "contradicted"
        return "active" if re.search(_PARTNER, text, re.I) else "unproven"
    if re.search(r"דרושים?\s+(?:עובדים|מתקינים|מתקיני)|מחפשים?\s+עובדי|כשכירים|יד שנייה|יד שניה|second.hand|used windows|hiring",text,re.I):
        return "contradicted"
    if re.search(_CLOSED, text, re.I):
        return "contradicted"
    # Use clauses, not independent document-wide word matches.
    clauses = re.split(r"[.!?;\n]|(?<!\d),(?!\d)", text)
    positive = False
    for clause in clauses:
        aluminum = re.search(_ALUMINUM, clause, re.I)
        product = re.search(_PRODUCT, clause, re.I)
        if aluminum or product:
            if any(re.search(p, clause, re.I) for p in (_NEGATED, _COMPLETED, _HISTORICAL)):
                return "contradicted"
            if aluminum and product and re.search(_REQUEST, clause, re.I):
                if not re.search(_OTHER_TRADE, clause, re.I) or re.search(r"(?:קבלן|ספק)\s+(?:ל)?(?:חלונ|תריס|ויטרינ|דלת)", clause, re.I):
                    positive = True
        elif re.search(_COMPLETED, clause, re.I) and re.search(r"העבודה|ההתקשרות|contract|supplier", clause, re.I):
            return "contradicted"
    return "active" if positive else "unproven"


def public_date_evidenced(text, value):
    """Corroborate an exact calendar date in its ordinary ISO or Israeli
    D/M/YYYY or D.M.YYYY form (zero padding optional). No partial substring or
    unrelated numeric token can establish the date.
    """
    import datetime as dt
    if not isinstance(value, dt.date):
        return False
    day, month, year = value.day, value.month, value.year
    d = f"0?{day}" if day < 10 else str(day)
    m = f"0?{month}" if month < 10 else str(month)
    pattern = rf"(?<![0-9])(?:{re.escape(value.isoformat())}|{d}(?P<sep>[./]){m}(?P=sep){year})(?![0-9])"
    return bool(re.search(pattern, str(text or "")))
