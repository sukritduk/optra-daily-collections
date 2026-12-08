from collections import OrderedDict
from datetime import date, datetime, timedelta
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from accounts.models import audit

from .models import (
    ZERO_DAY_STATUSES, Attachment, Clinic, DailyEntry, DayStatus, EntryPayment, PaymentMethod,
    SessionRow, Therapist, TherapistDay,
)
from .services import (
    SESSION_FIELDS, BadFile, check_entry_date, earliest_allowed_date, file_sha256, find_duplicates,
    NEW_PATIENTS_MAX, format_rupees, parse_entry, process_upload, therapist_reports_for, therapists_for_form,
)


def feature_required(name):
    def deco(view):
        @wraps(view)
        @login_required
        def wrapper(request, *args, **kwargs):
            if not request.user.has_feature(name):
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return wrapper
    return deco


def _parse_date(raw, default=None):
    if not raw:
        return default
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return default


def _clinic_for(request, clinic_id):
    clinic = get_object_or_404(Clinic, pk=clinic_id, active=True)
    if not request.user.can_access_clinic(clinic):
        raise PermissionDenied
    return clinic


# --- dashboard -------------------------------------------------------------

def month_summary(clinic, start, end):
    """Totals for one clinic between two dates (inclusive)."""
    entries = DailyEntry.objects.filter(clinic=clinic, date__gte=start, date__lte=end)
    by_method = OrderedDict()
    for m in PaymentMethod.objects.filter(clinic=clinic).order_by("order", "id"):
        by_method[m] = 0
    for row in (EntryPayment.objects.filter(entry__in=entries)
                .values("method").annotate(total=Sum("amount_paise"))):
        m = PaymentMethod.objects.get(pk=row["method"])
        by_method[m] = row["total"] or 0
    by_method = OrderedDict((m, v) for m, v in by_method.items() if m.active or v)

    # Session rows of submitted entries, plus therapists' own reports for days
    # reception has not submitted yet (those show up straight away).
    pending = (TherapistDay.objects.filter(clinic=clinic, date__gte=start, date__lte=end)
               .exclude(date__in=entries.values("date")))
    sums = {}
    status_counts = {}
    for qs in (SessionRow.objects.filter(entry__in=entries), pending):
        for r in qs.values("therapist", "s30", "s60", "home", "group", "new_patients", "status"):
            agg = sums.setdefault(r["therapist"], {"therapist": r["therapist"], "s30": 0, "s60": 0, "home": 0, "group": 0,
                                                   "new_patients": 0})
            for k in ("s30", "s60", "home", "group", "new_patients"):
                agg[k] += r[k]
            if r["status"] != DayStatus.PRESENT:
                status_counts.setdefault(r["therapist"], {}).setdefault(r["status"], 0)
                status_counts[r["therapist"]][r["status"]] += 1
    therapist_rows = OrderedDict()
    therapists = {t.id: t for t in Therapist.objects.filter(id__in=list(sums))}
    for tid in sorted(sums, key=lambda i: (therapists[i].sort_order, therapists[i].name)):
        r = sums[tid]
        therapist_rows[therapists[tid]] = {**r, "total": r["s30"] + r["s60"] + r["home"] + r["group"]}
    for t, row in therapist_rows.items():
        sc = status_counts.get(t.id, {})
        row["leave"] = sc.get(DayStatus.LEAVE, 0)
        row["half_day"] = sc.get(DayStatus.HALF_DAY, 0)
        row["week_off"] = sc.get(DayStatus.WEEK_OFF, 0)
        row["ncns"] = sc.get(DayStatus.NCNS, 0)

    total = sum(by_method.values())
    session_totals = {k: sum(r[k] for r in therapist_rows.values())
                      for k in ("s30", "s60", "home", "group", "total", "new_patients")}
    return {
        "clinic": clinic,
        "entry_count": entries.count(),
        "by_method": [(m, v, format_rupees(v)) for m, v in by_method.items()],
        "total": total,
        "total_fmt": format_rupees(total),
        "therapists": therapist_rows,
        "session_totals": session_totals,
    }


def recent_status(user, clinic):
    """Which of the last few days (that this user may still submit) are done or missing."""
    today = timezone.localdate()
    earliest = earliest_allowed_date(user) or (today - timedelta(days=settings.USER_BACKDATE_DAYS))
    days = []
    d = today
    existing = dict(DailyEntry.objects.filter(clinic=clinic, date__gte=earliest, date__lte=today)
                    .values_list("date", "id"))
    while d >= earliest:
        days.append({"date": d, "entry_id": existing.get(d)})
        d -= timedelta(days=1)
    return days


def therapists_today(clinic, day):
    """Each therapist on today's roster and whether they have reported their day yet."""
    if not clinic.has_roster:
        return []
    reports = therapist_reports_for(clinic, day)
    return [{"therapist": t, "report": reports.get(t.id)} for t in clinic.roster_on(day)]


@login_required
def dashboard(request):
    if request.user.is_therapist:
        return redirect("records:therapist_home")
    if not request.user.has_feature("view_dashboard"):
        raise PermissionDenied
    today = timezone.localdate()
    # Quick filters: ?period=today or ?period=yesterday show one day; anything
    # else is the month view (the default).
    period = request.GET.get("period")
    if period not in ("today", "yesterday"):
        period = "month"
    month = request.GET.get("month")
    try:
        start = datetime.strptime(month, "%Y-%m").date() if month else today.replace(day=1)
    except ValueError:
        start = today.replace(day=1)
    if not request.user.has_feature("history_any_range"):
        start = today.replace(day=1)  # receptionists see the current month only
    next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    end = min(next_month - timedelta(days=1), today)
    if period != "month":
        start = end = today if period == "today" else today - timedelta(days=1)

    clinics = request.user.allowed_clinics().filter(active=True)
    summaries = [month_summary(c, start, end) for c in clinics]
    for s in summaries:
        s["recent"] = recent_status(request.user, s["clinic"])
        s["missing_count"] = sum(1 for d in s["recent"] if not d.get("entry_id"))
        if not (s["recent"] and s["recent"][0]["date"] == today and s["recent"][0]["entry_id"]):
            s["therapists_today"] = therapists_today(s["clinic"], today)
    grand = sum(s["total"] for s in summaries)
    prev_month = (start - timedelta(days=1)).replace(day=1)
    expense_blocks = None
    if request.user.has_feature("view_expenses"):
        from expenses.services import clinic_blocks, range_queryset
        clinic_list = list(clinics)
        expense_blocks = clinic_blocks(
            list(range_queryset(request.user, start, end, clinic_list).order_by("-date", "submitted_at")), clinic_list)
    return render(request, "records/dashboard.html", {
        "summaries": summaries,
        "start": start,
        "end": end,
        "grand_fmt": format_rupees(grand),
        "prev_month": prev_month,
        "next_month": next_month if next_month <= today else None,
        "can_browse_months": request.user.has_feature("history_any_range") and period == "month",
        "today": today,
        "period": period,
        "expense_blocks": expense_blocks,
    })


# --- daily entry -----------------------------------------------------------

@feature_required("submit_entry")
def entry_start(request):
    """Pick clinic and date."""
    clinics = list(request.user.allowed_clinics().filter(active=True))
    today = timezone.localdate()
    earliest = earliest_allowed_date(request.user)
    clinic_id = request.GET.get("clinic")
    day = _parse_date(request.GET.get("date"))
    if clinic_id and day:
        return redirect("records:entry_new", clinic_id=clinic_id, day=day.isoformat())
    return render(request, "records/entry_start.html", {
        "clinics": clinics,
        "today": today,
        "earliest": earliest,
    })


def _form_context(clinic, day, user, post=None, parsed=None, extra_ids=(), entry=None, locked=None):
    post = post or {}
    locked = locked or {}
    therapists = therapists_for_form(clinic, day, list(extra_ids) + list(locked))
    rows = []
    for t in therapists:
        if t.id in locked:
            rows.append({"therapist": t, "locked": locked[t.id], "can_unlock": user.has_feature("edit_entries")})
            continue
        cells = []
        for key, label, cap_attr in SESSION_FIELDS:
            name = f"{key}_{t.id}"
            cells.append({
                "name": name, "label": label, "cap": getattr(clinic, cap_attr),
                "value": post.get(name, ""),
                "error": parsed.errors.get(name) if parsed else None,
            })
        rows.append({
            "therapist": t,
            "cells": cells,
            "status": post.get(f"status_{t.id}", ""),
            "half": post.get(f"half_{t.id}") in ("on", "1", "half_day"),
            "status_error": parsed.errors.get(f"status_{t.id}") if parsed else None,
            "is_extra": t.id in extra_ids,
            "new": {"name": f"new_{t.id}", "value": post.get(f"new_{t.id}", ""),
                    "error": parsed.errors.get(f"new_{t.id}") if parsed else None},
        })
    methods = [{
        "method": m, "name": f"pay_{m.id}", "value": post.get(f"pay_{m.id}", ""),
        "error": parsed.errors.get(f"pay_{m.id}") if parsed else None,
    } for m in clinic.active_methods()]
    existing = {}
    if entry is not None:
        removed = {int(x) for x in getattr(post, "getlist", lambda k: [])("remove_att") if str(x).isdigit()}
        for att in entry.attachments.select_related("type"):
            existing.setdefault(att.type_id, []).append({"att": att, "removed": att.id in removed})
    attachments = [{
        "type": a, "name": f"att_{a.id}",
        "error": parsed.errors.get(f"att_{a.id}") if parsed else None,
        "existing": existing.get(a.id, []),
    } for a in clinic.active_attachment_types()]
    addable = Therapist.objects.active_on(day).exclude(id__in=[t.id for t in therapists])
    return {
        "clinic": clinic, "day": day, "rows": rows, "methods": methods, "attachments": attachments,
        "has_busy_only": any(a["type"].only_on_busy_days and a["type"].required for a in attachments),
        "note": post.get("note", ""), "zero_statuses": [(s.value, s.label) for s in ZERO_DAY_STATUSES],
        "addable_therapists": addable, "parsed": parsed, "entry": entry,
        "is_late": day < timezone.localdate(),
        "new_max": NEW_PATIENTS_MAX,
        "caps": {"s30": clinic.cap_30, "s60": clinic.cap_60, "home": clinic.cap_home, "group": clinic.cap_group},
    }


@feature_required("submit_entry")
def entry_new(request, clinic_id, day):
    clinic = _clinic_for(request, clinic_id)
    day = _parse_date(day)
    if day is None:
        raise Http404
    date_error = check_entry_date(request.user, day)
    if date_error:
        messages.error(request, date_error)
        return redirect("records:entry_start")
    existing = DailyEntry.objects.filter(clinic=clinic, date=day).first()
    if existing:
        messages.info(request, f"{clinic.name} already has an entry for {day:%d %b %Y}.")
        return redirect("records:entry_detail", pk=existing.pk)

    extra_ids = [int(x) for x in request.POST.getlist("extra_therapist") if x.isdigit()] if request.method == "POST" else []
    locked = therapist_reports_for(clinic, day)
    if request.method == "POST" and request.POST.get("action") == "add_therapist":
        add_id = request.POST.get("add_therapist_id", "")
        if add_id.isdigit():
            extra_ids.append(int(add_id))
        ctx = _form_context(clinic, day, request.user, request.POST, None, extra_ids, locked=locked)
        ctx["notice"] = "Row added. Attach the files again before submitting."
        return render(request, "records/entry_form.html", ctx)

    if request.method == "POST":
        parsed = parse_entry(request.POST, request.FILES, clinic, day, locked=locked)
        if parsed.ok:
            try:
                entry = _save_new_entry(request, clinic, day, parsed)
            except BadFile as exc:
                parsed.general_errors.append(str(exc))
            except IntegrityError:
                messages.error(request, "Someone else just submitted this day for this clinic.")
                return redirect("records:entry_start")
            else:
                if entry.has_duplicate_file:
                    messages.warning(request, "Saved, but one of the files was already uploaded on another day. An admin will check it.")
                else:
                    messages.success(request, f"Saved: {clinic.name}, {day:%d %b %Y}. Thank you!")
                return redirect("records:entry_detail", pk=entry.pk)
        ctx = _form_context(clinic, day, request.user, request.POST, parsed, extra_ids, locked=locked)
        ctx["notice"] = "Please fix the items marked in red, then attach the files again and submit."
        return render(request, "records/entry_form.html", ctx, status=400)

    return render(request, "records/entry_form.html", _form_context(clinic, day, request.user, locked=locked))


@transaction.atomic
def _save_new_entry(request, clinic, day, parsed):
    today = timezone.localdate()
    entry = DailyEntry.objects.create(
        clinic=clinic, date=day, note=parsed.note, submitted_by=request.user, is_late=day < today,
    )
    for method, paise in parsed.payments.items():
        EntryPayment.objects.create(entry=entry, method=method, amount_paise=paise)
    for row in parsed.sessions:
        SessionRow.objects.create(
            entry=entry, therapist=row["therapist"], s30=row["s30"], s60=row["s60"],
            home=row["home"], group=row["group"], new_patients=row.get("new_patients", 0), status=row["status"],
            from_therapist=row.get("from_therapist", False),
        )
    dup = _store_files(request, entry, parsed.files)
    if dup:
        entry.has_duplicate_file = True
        entry.save(update_fields=["has_duplicate_file"])
    audit(request, "entry_submitted", target=str(entry), new=entry.snapshot())
    return entry


def _store_files(request, entry, files_by_type):
    any_dup = False
    for atype, uploads in files_by_type.items():
        for f in uploads:
            sha = file_sha256(f)
            dup = find_duplicates(sha, exclude_entry=entry).first()
            content, stored_name, ctype = process_upload(f)
            att = Attachment(
                entry=entry, type=atype, original_name=f.name[:255], content_type=ctype,
                sha256=sha, uploaded_by=request.user, duplicate_of=dup,
            )
            att.file.save(stored_name, content, save=False)
            att.size = att.file.size
            att.save()
            any_dup = any_dup or dup is not None
    return any_dup


def _visible_entries(user):
    qs = DailyEntry.objects.select_related("clinic", "submitted_by").filter(clinic__in=user.allowed_clinics())
    if not user.has_feature("history_any_range"):
        since = timezone.localdate() - timedelta(days=settings.USER_HISTORY_DAYS - 1)
        qs = qs.filter(date__gte=since)
    return qs


@feature_required("view_dashboard")
def entry_detail(request, pk):
    entry = get_object_or_404(_visible_entries(request.user), pk=pk)
    payments = [(p.method, format_rupees(p.amount_paise)) for p in entry.payments.select_related("method")]
    return render(request, "records/entry_detail.html", {
        "entry": entry,
        "payments": payments,
        "total_fmt": format_rupees(entry.total_paise),
        "sessions": entry.sessions.select_related("therapist"),
        "attachments": entry.attachments.select_related("type", "duplicate_of__entry__clinic"),
    })


@feature_required("view_dashboard")
def entry_list(request):
    qs = _visible_entries(request.user).prefetch_related("payments", "sessions")
    any_range = request.user.has_feature("history_any_range")
    today = timezone.localdate()
    if any_range:
        start = _parse_date(request.GET.get("from"), today - timedelta(days=29))
        end = _parse_date(request.GET.get("to"), today)
        qs = qs.filter(date__gte=start, date__lte=end)
        clinic_id = request.GET.get("clinic")
        if clinic_id and clinic_id.isdigit():
            qs = qs.filter(clinic_id=int(clinic_id))
    else:
        start, end = today - timedelta(days=settings.USER_HISTORY_DAYS - 1), today
    rows = [{"entry": e, "total_fmt": format_rupees(e.total_paise), "sessions": e.total_sessions} for e in qs]
    return render(request, "records/entry_list.html", {
        "rows": rows, "any_range": any_range, "start": start, "end": end,
        "clinics": request.user.allowed_clinics(), "clinic_id": request.GET.get("clinic", ""),
    })


@login_required
def attachment_file(request, pk):
    att = get_object_or_404(Attachment.objects.select_related("entry"), pk=pk)
    if not _visible_entries(request.user).filter(pk=att.entry_id).exists():
        raise PermissionDenied
    if not att.file:
        from django.http import HttpResponse

        from automation.jobs import fetch_archived
        try:
            data = fetch_archived(att)
        except Exception:  # noqa: BLE001 - Drive unreachable or key missing
            data = None
        if data is None:
            raise Http404("This file is in the archive and could not be fetched right now.")
        resp = HttpResponse(data, content_type=att.content_type)
    else:
        resp = FileResponse(att.file.open("rb"), content_type=att.content_type)
    resp["Content-Disposition"] = "inline"
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@require_GET
@feature_required("submit_entry")
def check_duplicate(request):
    """Browser sends a file fingerprint before upload; we say if we've seen it."""
    sha = (request.GET.get("sha256") or "").lower()
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        return JsonResponse({"error": "bad fingerprint"}, status=400)
    hit = find_duplicates(sha).filter(entry__clinic__in=request.user.allowed_clinics()).first()
    if not hit:
        return JsonResponse({"duplicate": False})
    return JsonResponse({
        "duplicate": True,
        "message": f"This exact file was already attached to {hit.entry.clinic.name}, "
                   f"{hit.entry.date:%d %b %Y} ({hit.type.name}). Are you sure it is the right file?",
    })
