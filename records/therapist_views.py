"""The therapist's own page: report today's or yesterday's sessions and leave,
and see their own leave for the last 60 days. Nothing else is visible here."""
from datetime import timedelta

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import audit

from .models import THERAPIST_STATUSES, DailyEntry, DayStatus, SessionRow, TherapistDay
from .services import (
    NEW_PATIENTS_MAX, SESSION_FIELDS, day_record, leave_days, parse_therapist_day, therapist_clinics, therapist_dates,
)
from .views import _parse_date, feature_required

LEAVE_WINDOW_DAYS = 60


def _day_card(therapist, clinic, day, post=None, errors=None):
    record = day_record(therapist, day, clinic)
    active = therapist.active_from <= day and (therapist.active_to is None or therapist.active_to >= day)
    post = post or {}
    cells = [{
        "name": key, "label": label, "cap": getattr(clinic, cap_attr) if clinic else None,
        "value": post.get(key, ""), "error": (errors or {}).get(key),
    } for key, label, cap_attr in SESSION_FIELDS]
    return {
        "clinic": clinic, "day": day, "record": record, "active": active, "cells": cells,
        "status": post.get("status", ""), "status_error": (errors or {}).get("status"),
        "new_value": post.get("new_patients", ""), "new_error": (errors or {}).get("new_patients"),
    }


def _corporate_cards(therapist, day, corp_post=None):
    """Corporate log forms for this day: roster corporates first, then the
    physio's other corporates folded away for an extra visit."""
    from corporate.models import CorporateLog
    from corporate.services import corporates_for
    from corporate.views import _form_ctx

    sent = {l.corporate_id: l for l in CorporateLog.objects.filter(therapist=therapist, date=day)}
    out = []
    for c in corporates_for(therapist):
        mine = corp_post and corp_post[0] == c.id and corp_post[1] == day
        card = {"c": c, "day": day, "log": sent.get(c.id), "rostered": c.visits_on(day), "open": bool(mine)}
        if card["log"] is None:
            card.update(_form_ctx(c, corp_post[2], corp_post[3]) if mine else _form_ctx(c))
        out.append(card)
    out.sort(key=lambda x: (not (x["rostered"] or x["log"]), x["c"].name.lower()))
    return out


@feature_required("therapist_self")
def therapist_home(request, post_day=None, post=None, errors=None, corp_post=None, post_clinic=None):
    therapist = request.user.therapist
    clinics = therapist_clinics(therapist)
    today = timezone.localdate()
    cards = []
    for day in therapist_dates(today):
        # One form per clinic: a therapist on two clinics reports each one.
        forms = []
        for clinic in clinics:
            if post_day == day and post_clinic == clinic:
                forms.append(_day_card(therapist, clinic, day, post, errors))
            else:
                forms.append(_day_card(therapist, clinic, day))
        cards.append({"day": day, "clinics": forms, "corporates": _corporate_cards(therapist, day, corp_post)})
    start = today - timedelta(days=LEAVE_WINDOW_DAYS - 1)
    days = leave_days(therapist, start, today)
    counts = {
        "leave": sum(1 for _, s in days if s == DayStatus.LEAVE),
        "half_day": sum(1 for _, s in days if s == DayStatus.HALF_DAY),
        "week_off": sum(1 for _, s in days if s == DayStatus.WEEK_OFF),
    }
    counts["leave_total"] = counts["leave"] + counts["half_day"] / 2
    return render(request, "records/therapist_home.html", {
        "therapist": therapist, "clinics": clinics, "clinic": clinics[0] if clinics else None, "cards": cards,
        "statuses": [(s.value, s.label) for s in THERAPIST_STATUSES], "new_max": NEW_PATIENTS_MAX,
        "leave": [{"date": d, "status": s, "label": DayStatus(s).label} for d, s in days],
        "counts": counts, "since": start, "window": LEAVE_WINDOW_DAYS,
    }, status=400 if (errors or corp_post) else 200)


@require_POST
@feature_required("therapist_self")
def therapist_submit(request):
    therapist = request.user.therapist
    clinics = therapist_clinics(therapist)
    clinic = next((c for c in clinics if str(c.id) == request.POST.get("clinic")), None)
    if clinic is None and not request.POST.get("clinic") and len(clinics) == 1:
        clinic = clinics[0]  # a page loaded before clinics were sent with the form
    day = _parse_date(request.POST.get("day"))
    if day not in therapist_dates():
        messages.error(request, "You can only send today's or yesterday's report. Please ask reception or an admin.")
        return redirect("records:therapist_home")
    if clinic is None or not (therapist.active_from <= day and (therapist.active_to is None or therapist.active_to >= day)):
        messages.error(request, "You are not on the clinic's list for that day. Please ask an admin.")
        return redirect("records:therapist_home")
    if day_record(therapist, day, clinic):
        messages.error(request, f"Your day at {clinic.name} for {day:%d %b} is already recorded. "
                                "Only an admin can change it now.")
        return redirect("records:therapist_home")

    values, errors = parse_therapist_day(request.POST, clinic)
    if errors:
        return therapist_home(request, post_day=day, post=request.POST, errors=errors, post_clinic=clinic)

    try:
        with transaction.atomic():
            rep = TherapistDay.objects.create(
                therapist=therapist, clinic=clinic, date=day, submitted_by=request.user, **values,
            )
            # Reception already sent the clinic's entry for this day without this
            # therapist's row: add it there too, so the entry is complete.
            entry = DailyEntry.objects.filter(clinic=clinic, date=day).first()
            if entry and not entry.sessions.filter(therapist=therapist).exists():
                SessionRow.objects.create(entry=entry, therapist=therapist, from_therapist=True, **values)
    except IntegrityError:
        messages.error(request, f"Your day at {clinic.name} for {day:%d %b} is already recorded.")
        return redirect("records:therapist_home")
    audit(request, "therapist_day_submitted", target=str(rep), new={**values, "clinic": clinic.name})
    where = f"{clinic.name}, " if len(clinics) > 1 else ""
    messages.success(request, f"Sent: {where}{day:%d %b}, {rep.get_status_display()}"
                     + (f", {rep.total} session{'s' if rep.total != 1 else ''}." if rep.total else "."))
    return redirect("records:therapist_home")
