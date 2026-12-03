from datetime import timedelta

from django.db.models import Q

from .models import Corporate, CorporateField, CorporateLog

MAX_COUNT = 999
MAX_TEXT = 300


def parse_log(post, fields):
    """Validate a corporate log form. Returns (visited, values, note, errors).

    Number boxes left empty count as 0. Text boxes may stay empty.
    """
    errors = {}
    visited = post.get("visited", "yes") != "no"
    note = (post.get("note") or "").strip()[:1000]
    values = {}
    for f in fields:
        raw = (post.get(f"f_{f.id}") or "").strip()
        if not visited:
            raw = ""
        if f.kind == CorporateField.Kind.NUMBER:
            if raw == "":
                n = 0
            elif raw.isdigit() and int(raw) <= MAX_COUNT:
                n = int(raw)
            else:
                errors[f"f_{f.id}"] = "Enter a whole number (0 or more)."
                n = None
            values[str(f.id)] = {"label": f.label, "kind": f.kind, "value": n}
        else:
            if len(raw) > MAX_TEXT:
                errors[f"f_{f.id}"] = f"Keep this under {MAX_TEXT} characters."
            values[str(f.id)] = {"label": f.label, "kind": f.kind, "value": raw[:MAX_TEXT]}
    if not visited and not note:
        errors["note"] = "Write why the visit did not happen."
    return visited, values, note, errors


def corporates_for(therapist):
    return Corporate.objects.filter(physios=therapist).prefetch_related("fields")


def due_on(day, corporates=None):
    """Corporates with a roster visit on this day."""
    qs = corporates if corporates is not None else Corporate.objects.all()
    return [c for c in qs if c.visits_on(day)]


def missing_days(corporate, start, end):
    """Roster days in the range with no log from anyone."""
    logged = set(corporate.logs.filter(date__gte=start, date__lte=end).values_list("date", flat=True))
    out, d = [], start
    while d <= end:
        if corporate.visits_on(d) and d not in logged and d >= corporate.created_at.date():
            out.append(d)
        d += timedelta(days=1)
    return out


def summary_lines(day):
    """Telegram lines for the corporate visits of a day ([] when there are none)."""
    logs = list(CorporateLog.objects.filter(date=day).select_related("corporate", "therapist"))
    corps = {c.id: c for c in Corporate.objects.filter(Q(id__in=[l.corporate_id for l in logs]))}
    for c in Corporate.objects.all():
        if c.visits_on(day) and c.created_at.date() <= day:
            corps[c.id] = c
    if not corps:
        return []
    lines = ["", "Corporate visits"]
    for c in sorted(corps.values(), key=lambda c: c.name.lower()):
        mine = [l for l in logs if l.corporate_id == c.id]
        if not mine:
            who = ", ".join(t.name for t in c.current_physios(day)) or "no physio assigned"
            lines.append(f"❌ {c.name}: no log yet ({who})")
            continue
        for l in mine:
            if not l.visited:
                lines.append(f"➖ {c.name}, {l.therapist.name}: did not visit. {l.note}".rstrip())
                continue
            lines.append(f"🏢 {c.name}, {l.therapist.name}")
            for label, value in l.lines():
                if value == "":
                    value = "-"
                lines.append(f"   {label}: {value}")
            if l.note:
                lines.append(f"   Note: {l.note}")
    return lines
