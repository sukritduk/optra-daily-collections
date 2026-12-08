"""The end-of-day Telegram summary text."""
from django.conf import settings
from django.urls import reverse

from records.models import Attachment, DailyEntry, DayStatus
from records.services import format_rupees


def clinic_block(clinic, day):
    entry = (DailyEntry.objects.filter(clinic=clinic, date=day)
             .prefetch_related("payments__method", "sessions__therapist").first())
    return entry


def build_summary(day, clinics, heading="Daily summary", corporate=False, expenses=False):
    """Plain-text summary for the given clinics. Totals and therapist names only, never patient data."""
    lines = [f"{heading}, {day:%a %d %b %Y}", ""]
    grand = 0
    total_sessions = 0
    clinic_lines, session_lines, notes, warnings = [], [], [], []
    for clinic in clinics:
        e = clinic_block(clinic, day)
        if e is None:
            lines.append(f"❌ {clinic.name}: MISSING")
            continue
        state = "Late" if e.is_late else "Submitted"
        lines.append(f"✅ {clinic.name}: {state}" + (" (checked)" if e.checked_at else ""))
        lines.append(f"   Photos: {settings.SITE_URL}{reverse('records:entry_detail', args=[e.id])}")
        total = e.total_paise
        grand += total
        parts = ", ".join(f"{p.method.name} {format_rupees(p.amount_paise)}" for p in e.payments.all())
        clinic_lines.append(f"{clinic.name}: {format_rupees(total)}")
        clinic_lines.append(f"   {parts}")
        rows = list(e.sessions.all())
        if rows:
            clinic_sessions = sum(r.total for r in rows)
            total_sessions += clinic_sessions
            session_lines.append(f"{clinic.name}: {clinic_sessions} sessions")
            for r in rows:
                counts = f"30m {r.s30}, 60m {r.s60}, home {r.home}, group {r.group} = {r.total}, new pts {r.new_patients}"
                if r.status == DayStatus.PRESENT:
                    session_lines.append(f"   {r.therapist.name}: {counts}")
                elif r.status == DayStatus.HALF_DAY:
                    session_lines.append(f"   {r.therapist.name}: {counts} (half-day leave)")
                else:
                    session_lines.append(f"   {r.therapist.name}: {r.get_status_display()}")
        if e.note:
            notes.append(f"{clinic.name}: {e.note}")
        for a in Attachment.objects.filter(entry=e, duplicate_of__isnull=False).select_related("type", "duplicate_of__entry"):
            warnings.append(f"{clinic.name}: {a.type.name} is the same file as {a.duplicate_of.entry.date:%d %b}")
    lines += ["", f"Total collection: {format_rupees(grand)}"] + clinic_lines
    if session_lines:
        lines += ["", f"Total sessions: {total_sessions}"] + session_lines
    if expenses:
        from expenses.services import summary_lines as expense_lines
        lines += expense_lines(day, clinics)
    if warnings:
        lines += ["", "⚠️ Same file used before:"] + [f"   {w}" for w in warnings]
    if notes:
        lines += ["", "Notes:"] + [f"   {n}" for n in notes]
    if corporate:
        from corporate.services import summary_lines
        lines += summary_lines(day)
    return "\n".join(lines).strip()
