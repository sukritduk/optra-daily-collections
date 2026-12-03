"""Corporate log pages: the log for each corporate, corporate settings
(name, visit days, physios, log fields), and the physio's send button."""
from datetime import timedelta
from io import BytesIO

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from accounts.models import audit
from records.models import Therapist
from records.services import therapist_dates
from records.views import _parse_date, feature_required

from .models import WEEKDAYS, Corporate, CorporateField, CorporateLog
from .services import missing_days, parse_log


def _range(request, default_days=30):
    today = timezone.localdate()
    start = _parse_date(request.GET.get("from"), today - timedelta(days=default_days - 1))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    return start, end


# --- viewing -------------------------------------------------------------------

@feature_required("corporate_logs")
def index(request):
    today = timezone.localdate()
    since = today - timedelta(days=13)
    rows = []
    for c in Corporate.objects.prefetch_related("physios"):
        rows.append({
            "c": c,
            "physios": c.current_physios(today),
            "last": c.logs.aggregate(m=Max("date"))["m"],
            "month": c.logs.filter(date__gte=today.replace(day=1), visited=True).count(),
            "missing": missing_days(c, since, today),
            "today": c.visits_on(today),
        })
    return render(request, "corporate/index.html", {"rows": rows, "today": today})


def _columns(corporate, logs):
    """Active fields first, then any removed field that still has values in these logs."""
    cols = [(str(f.id), f.label, f.kind) for f in corporate.active_fields()]
    seen = {k for k, _, _ in cols}
    for l in logs:
        for k, item in l.values.items():
            if k not in seen:
                seen.add(k)
                cols.append((k, item.get("label", "?") + " (removed)", item.get("kind")))
    return cols


@feature_required("corporate_logs")
def detail(request, pk):
    corporate = get_object_or_404(Corporate, pk=pk)
    start, end = _range(request)
    logs = list(corporate.logs.filter(date__gte=start, date__lte=end)
                .select_related("therapist", "submitted_by", "updated_by").order_by("-date", "therapist__sort_order"))
    cols = _columns(corporate, logs)
    if request.GET.get("format") == "xlsx":
        return _xlsx(corporate, logs, cols, start, end)
    rows = []
    for l in logs:
        cells = []
        for k, _label, kind in cols:
            item = l.values.get(k)
            v = item.get("value") if item else None
            cells.append({"v": "" if v is None else v, "num": kind == "number"})
        rows.append({"log": l, "cells": cells})
    totals = []
    for i, (k, _label, kind) in enumerate(cols):
        if kind == "number":
            totals.append(sum(int(r["cells"][i]["v"] or 0) for r in rows if r["log"].visited))
        else:
            totals.append("")
    missing = missing_days(corporate, start, end)
    return render(request, "corporate/detail.html", {
        "corporate": corporate, "rows": rows, "cols": cols, "totals": totals, "missing": missing,
        "start": start, "end": end, "visits": sum(1 for l in logs if l.visited),
        "physios": corporate.current_physios(),
    })


def _xlsx(corporate, logs, cols, start, end):
    wb = Workbook()
    ws = wb.active
    ws.title = corporate.name[:31]
    head = ["Date", "Physio", "Visited"] + [label for _, label, _ in cols] + ["Note", "Sent by", "Sent at"]
    ws.append(head)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for l in sorted(logs, key=lambda l: (l.date, l.therapist.sort_order)):
        vals = []
        for k, _, _ in cols:
            item = l.values.get(k)
            vals.append(item.get("value") if item else None)
        ws.append([l.date, l.therapist.name, "Yes" if l.visited else "No"] + vals
                  + [l.note, str(l.submitted_by), timezone.localtime(l.submitted_at).replace(tzinfo=None)])
    for i in range(1, len(head) + 1):
        ws.column_dimensions[get_column_letter(i)].width = 16
    buf = BytesIO()
    wb.save(buf)
    name = "".join(ch if ch.isalnum() else "-" for ch in corporate.name)
    resp = HttpResponse(buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="corporate-{name}-{start:%Y%m%d}-{end:%Y%m%d}.xlsx"'
    return resp


# --- settings ----------------------------------------------------------------------

def _days_from(post):
    return "".join(str(d) for d, _ in WEEKDAYS if str(d) in post.getlist("days"))


@feature_required("manage_corporates")
def manage(request):
    if request.method == "POST":
        name = (request.POST.get("name") or "").strip()[:120]
        if not name:
            messages.error(request, "Enter the corporate's name.")
        elif Corporate.objects.filter(name__iexact=name).exists():
            messages.error(request, f"{name} is already on the list.")
        else:
            c = Corporate.objects.create(name=name, visit_days=_days_from(request.POST))
            c.add_default_fields()
            audit(request, "corporate_added", target=c.name, new={"days": c.roster_label})
            messages.success(request, f"Added {c.name}. Now assign its physios below.")
            return redirect("corporate:settings", pk=c.pk)
        return redirect("corporate:manage")
    return render(request, "corporate/manage.html", {
        "corporates": Corporate.objects.prefetch_related("physios", "fields"), "weekdays": WEEKDAYS,
    })


def _physio_choices():
    today = timezone.localdate()
    return Therapist.objects.active_on(today).prefetch_related("clinics", "corporates")


@feature_required("manage_corporates")
def corporate_settings(request, pk):
    c = get_object_or_404(Corporate, pk=pk)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "rename":
            new = (request.POST.get("name") or "").strip()[:120]
            if not new:
                messages.error(request, "The name cannot be empty.")
            elif Corporate.objects.filter(name__iexact=new).exclude(pk=c.pk).exists():
                messages.error(request, f"{new} is already on the list.")
            elif new != c.name:
                audit(request, "corporate_renamed", target=c.name, old={"name": c.name}, new={"name": new})
                c.name = new
                c.save(update_fields=["name"])
                messages.success(request, f"Renamed to {new}.")
        elif action == "days":
            old = c.roster_label
            c.visit_days = _days_from(request.POST)
            c.save(update_fields=["visit_days"])
            audit(request, "corporate_days", target=c.name, old={"days": old}, new={"days": c.roster_label})
            messages.success(request, f"Visit days: {c.roster_label}.")
        elif action == "assign":
            t = get_object_or_404(_physio_choices(), pk=request.POST.get("therapist"))
            c.physios.add(t)
            audit(request, "corporate_physio_assigned", target=c.name, new={"physio": t.name})
            messages.success(request, f"{t.name} assigned to {c.name}.")
        elif action == "unassign":
            t = get_object_or_404(c.physios.all(), pk=request.POST.get("therapist"))
            c.physios.remove(t)
            audit(request, "corporate_physio_unassigned", target=c.name, new={"physio": t.name})
            messages.success(request, f"{t.name} unassigned from {c.name}. Their past logs stay.")
        elif action == "new_physio":
            name = (request.POST.get("physio_name") or "").strip()[:120]
            if not name:
                messages.error(request, "Enter the physio's name.")
            else:
                last = Therapist.objects.order_by("-sort_order").values_list("sort_order", flat=True).first() or 0
                t = Therapist.objects.create(name=name, sort_order=last + 10)
                c.physios.add(t)
                audit(request, "corporate_physio_added", target=c.name, new={"physio": t.name})
                messages.success(request, f"Added {t.name} as a corporate physio and assigned to {c.name}.")
        elif action == "field_add":
            label = (request.POST.get("label") or "").strip()[:80]
            kind = request.POST.get("kind") if request.POST.get("kind") in CorporateField.Kind.values else "number"
            if not label:
                messages.error(request, "Enter a name for the box.")
            elif c.fields.filter(label__iexact=label, active=True).exists():
                messages.error(request, f"{label} is already there.")
            else:
                old = c.fields.filter(label__iexact=label).first()
                last = c.fields.aggregate(m=Max("order"))["m"] or 0
                if old:
                    old.active, old.kind, old.order = True, kind, last + 10
                    old.save()
                else:
                    CorporateField.objects.create(corporate=c, label=label, kind=kind, order=last + 10)
                audit(request, "corporate_field_added", target=c.name, new={"label": label, "kind": kind})
                messages.success(request, f"Added the box {label}.")
        elif action in ("field_up", "field_down", "field_remove", "field_rename"):
            f = get_object_or_404(c.fields.filter(active=True), pk=request.POST.get("field"))
            if action == "field_remove":
                f.active = False
                f.save(update_fields=["active"])
                audit(request, "corporate_field_removed", target=c.name, new={"label": f.label})
                messages.success(request, f"Removed {f.label}. Past logs keep their values.")
            elif action == "field_rename":
                new = (request.POST.get("label") or "").strip()[:80]
                kind = request.POST.get("kind")
                if new and not c.fields.filter(label__iexact=new).exclude(pk=f.pk).exists():
                    audit(request, "corporate_field_changed", target=c.name,
                          old={"label": f.label, "kind": f.kind}, new={"label": new, "kind": kind or f.kind})
                    f.label = new
                    if kind in CorporateField.Kind.values:
                        f.kind = kind
                    f.save(update_fields=["label", "kind"])
                    messages.success(request, "Box saved.")
                else:
                    messages.error(request, "That name is empty or already used.")
            else:
                ordered = list(c.active_fields())
                i = ordered.index(f)
                j = i - 1 if action == "field_up" else i + 1
                if 0 <= j < len(ordered):
                    ordered[i], ordered[j] = ordered[j], ordered[i]
                    for n, x in enumerate(ordered):
                        x.order = (n + 1) * 10
                        x.save(update_fields=["order"])
        return redirect("corporate:settings", pk=c.pk)

    assigned = c.current_physios()
    others = _physio_choices().exclude(id__in=c.physios.values("id"))
    return render(request, "corporate/settings.html", {
        "c": c, "weekdays": WEEKDAYS, "chosen_days": c.weekday_list, "assigned": assigned,
        "others": others, "fields": c.active_fields(), "kinds": CorporateField.Kind.choices,
        "log_count": c.logs.count(),
    })


@feature_required("manage_corporates")
def corporate_delete(request, pk):
    c = get_object_or_404(Corporate, pk=pk)
    count = c.logs.count()
    if request.method == "POST":
        if request.POST.get("confirm") != "yes":
            messages.error(request, "Tick the box to confirm.")
            return redirect("corporate:delete", pk=pk)
        with transaction.atomic():
            snap = {"name": c.name, "days": c.roster_label, "physios": [t.name for t in c.physios.all()],
                    "logs": [l.snapshot() for l in c.logs.select_related("therapist")]}
            name = c.name
            c.delete()
            audit(request, "corporate_deleted", target=name, old=snap)
        messages.success(request, f"Deleted {name}" + (f" and its {count} log{'s' if count != 1 else ''}. A copy is kept in the audit log." if count else "."))
        return redirect("corporate:manage")
    return render(request, "corporate/delete.html", {"c": c, "count": count})


# --- logs: physio sends, admin adds / edits / deletes ------------------------------------

def _form_ctx(corporate, post=None, errors=None, log=None):
    post = post or {}
    errors = errors or {}
    cells = []
    for f in corporate.active_fields():
        key = f"f_{f.id}"
        if key in post:
            v = post.get(key)
        elif log is not None:
            v = log.value_for(f)
            v = "" if v is None else v
        else:
            v = ""
        cells.append({"f": f, "name": key, "value": v, "error": errors.get(key)})
    visited = post.get("visited") or ("no" if log is not None and not log.visited else "yes")
    note = post.get("note") if "note" in post else (log.note if log else "")
    return {"cells": cells, "visited": visited, "note": note, "note_error": errors.get("note")}


@require_POST
@feature_required("therapist_self")
def physio_send(request):
    therapist = request.user.therapist
    corporate = get_object_or_404(Corporate, pk=request.POST.get("corporate"), physios=therapist)
    day = _parse_date(request.POST.get("day"))
    if day not in therapist_dates():
        messages.error(request, "You can only send today's or yesterday's log. Please ask an admin.")
        return redirect("records:therapist_home")
    if CorporateLog.objects.filter(corporate=corporate, therapist=therapist, date=day).exists():
        messages.error(request, f"Your {corporate.name} log for {day:%d %b} is already sent. Only an admin can change it now.")
        return redirect("records:therapist_home")
    visited, values, note, errors = parse_log(request.POST, corporate.active_fields())
    if errors:
        from records.therapist_views import therapist_home
        return therapist_home(request, corp_post=(corporate.id, day, request.POST, errors))
    try:
        log = CorporateLog.objects.create(corporate=corporate, therapist=therapist, date=day, visited=visited,
                                          values=values, note=note, submitted_by=request.user)
    except IntegrityError:
        messages.error(request, f"Your {corporate.name} log for {day:%d %b} is already sent.")
        return redirect("records:therapist_home")
    audit(request, "corporate_log_sent", target=str(log), new=log.snapshot())
    messages.success(request, f"Sent: {corporate.name} log for {day:%-d %b}.")
    return redirect("records:therapist_home")


@feature_required("manage_corporates")
def log_new(request, pk):
    corporate = get_object_or_404(Corporate, pk=pk)
    physios = corporate.physios.all()
    today = timezone.localdate()
    errors = {}
    if request.method == "POST":
        day = _parse_date(request.POST.get("day"))
        t = physios.filter(pk=request.POST.get("therapist")).first()
        visited, values, note, errors = parse_log(request.POST, corporate.active_fields())
        if day is None or day > today:
            errors["day"] = "Choose a date, today or earlier."
        if t is None:
            errors["therapist"] = "Choose the physio."
        elif day and CorporateLog.objects.filter(corporate=corporate, therapist=t, date=day).exists():
            errors["day"] = f"{t.name} already has a log for that day. Edit that one instead."
        if not errors:
            log = CorporateLog.objects.create(corporate=corporate, therapist=t, date=day, visited=visited, values=values,
                                              note=note, submitted_by=request.user, from_physio=False)
            audit(request, "corporate_log_added", target=str(log), new=log.snapshot())
            messages.success(request, f"Saved {corporate.name} log for {day:%-d %b}.")
            return redirect("corporate:detail", pk=corporate.pk)
    post = request.POST if request.method == "POST" else {}
    ctx = _form_ctx(corporate, post, errors)
    ctx.update({"corporate": corporate, "physios": physios, "errors": errors, "today": today,
                "day": post.get("day") or request.GET.get("day") or today.isoformat(),
                "therapist_id": post.get("therapist") or request.GET.get("therapist", "")})
    return render(request, "corporate/log_form.html", ctx, status=400 if errors else 200)


@feature_required("manage_corporates")
def log_edit(request, pk):
    log = get_object_or_404(CorporateLog.objects.select_related("corporate", "therapist"), pk=pk)
    corporate = log.corporate
    errors = {}
    if request.method == "POST":
        visited, values, note, errors = parse_log(request.POST, corporate.active_fields())
        if not errors:
            old = log.snapshot()
            # Keep values of boxes removed since this log was sent.
            kept = {k: v for k, v in log.values.items() if k not in values}
            log.visited, log.values, log.note = visited, {**values, **kept}, note
            log.updated_by, log.updated_at = request.user, timezone.now()
            log.save()
            audit(request, "corporate_log_edited", target=str(log), old=old, new=log.snapshot())
            messages.success(request, "Changes saved.")
            return redirect("corporate:detail", pk=corporate.pk)
    ctx = _form_ctx(corporate, request.POST if request.method == "POST" else None, errors, log=log)
    ctx.update({"corporate": corporate, "log": log, "errors": errors})
    return render(request, "corporate/log_form.html", ctx, status=400 if errors else 200)


@feature_required("manage_corporates")
def log_delete(request, pk):
    log = get_object_or_404(CorporateLog.objects.select_related("corporate", "therapist"), pk=pk)
    if request.method == "POST":
        if request.POST.get("confirm") != "yes":
            messages.error(request, "Tick the box to confirm.")
            return redirect("corporate:log_delete", pk=pk)
        cid, label, snap = log.corporate_id, str(log), log.snapshot()
        log.delete()
        audit(request, "corporate_log_deleted", target=label, old=snap)
        messages.success(request, f"Deleted {label}. A copy is kept in the audit log.")
        return redirect("corporate:detail", pk=cid)
    return render(request, "corporate/log_delete.html", {"log": log})
