"""Admin tools: edit/delete entries, Checked mark, therapists, reports, exports."""
import csv
from collections import OrderedDict
from datetime import timedelta
from io import BytesIO

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from accounts.models import audit

from .models import Attachment, Clinic, DailyEntry, DayStatus, EntryPayment, SessionRow, Therapist, TherapistDay
from .services import BadFile, format_rupees, parse_entry
from .views import _form_context, _parse_date, _store_files, _visible_entries, feature_required


def _entry_for_admin(request, pk):
    entry = get_object_or_404(DailyEntry.objects.select_related("clinic"), pk=pk)
    if not request.user.can_access_clinic(entry.clinic):
        raise PermissionDenied
    return entry


def _initial_from_entry(entry):
    data = {"note": entry.note}
    for p in entry.payments.all():
        rupees, paise = divmod(p.amount_paise, 100)
        data[f"pay_{p.method_id}"] = f"{rupees}.{paise:02d}" if paise else str(rupees)
    for r in entry.sessions.all():
        for key in ("s30", "s60", "home", "group"):
            v = getattr(r, key)
            data[f"{key}_{r.therapist_id}"] = str(v) if v else ""
        data[f"new_{r.therapist_id}"] = str(r.new_patients) if r.new_patients else ""
        if r.status == DayStatus.HALF_DAY:
            data[f"half_{r.therapist_id}"] = "on"
        elif r.status != DayStatus.PRESENT:
            data[f"status_{r.therapist_id}"] = r.status
    return data


# --- edit / delete -----------------------------------------------------------

@require_POST
@feature_required("edit_entries")
def therapist_day_unlock(request, pk):
    """Remove a report a therapist sent, before the clinic's entry exists, so an
    admin can fill that row on the entry form. Once the entry exists, edit the
    entry instead (it wins over the report)."""
    rep = get_object_or_404(TherapistDay.objects.select_related("clinic", "therapist"), pk=pk)
    if not request.user.can_access_clinic(rep.clinic):
        raise PermissionDenied
    entry = DailyEntry.objects.filter(clinic=rep.clinic, date=rep.date).first()
    if entry:
        messages.error(request, "This day's entry is already sent. Edit the entry to change the row.")
        return redirect("records:entry_edit", pk=entry.pk)
    old = {**rep.counts(), "status": rep.status, "clinic": rep.clinic.name,
           "submitted_at": rep.submitted_at.isoformat()}
    label = str(rep)
    rep.delete()
    audit(request, "therapist_day_removed", target=label, old=old)
    messages.success(request, f"Removed {rep.therapist.name}'s report. Fill in the row below. The old values are kept in the audit log.")
    return redirect("records:entry_new", clinic_id=rep.clinic_id, day=rep.date.isoformat())


@feature_required("edit_entries")
def entry_edit(request, pk):
    entry = _entry_for_admin(request, pk)
    clinic, day = entry.clinic, entry.date
    roster_ids = {t.id for t in clinic.roster_on(day)} if clinic.has_roster else set()
    entry_tids = list(entry.sessions.values_list("therapist_id", flat=True))
    if request.method == "POST":
        extra_ids = [int(x) for x in request.POST.getlist("extra_therapist") if x.isdigit()]
        parsed = parse_entry(request.POST, request.FILES, clinic, day, existing=entry)
        if parsed.ok:
            try:
                _save_edit(request, entry, parsed)
            except BadFile as exc:
                parsed.general_errors.append(str(exc))
            else:
                messages.success(request, "Changes saved.")
                return redirect("records:entry_detail", pk=entry.pk)
        ctx = _form_context(clinic, day, request.user, request.POST, parsed, extra_ids, entry=entry)
        ctx["notice"] = "Please fix the items marked in red. New files need to be attached again."
        return render(request, "records/entry_form.html", ctx, status=400)
    extra_ids = [t for t in entry_tids if t not in roster_ids]
    return render(request, "records/entry_form.html",
                  _form_context(clinic, day, request.user, _initial_from_entry(entry), None, extra_ids, entry=entry))


@transaction.atomic
def _save_edit(request, entry, parsed):
    old = entry.snapshot()
    entry.note = parsed.note
    entry.updated_by = request.user
    entry.updated_at = timezone.now()
    for method, paise in parsed.payments.items():
        EntryPayment.objects.update_or_create(entry=entry, method=method, defaults={"amount_paise": paise})
    keep = []
    for row in parsed.sessions:
        SessionRow.objects.update_or_create(
            entry=entry, therapist=row["therapist"],
            defaults={k: row[k] for k in ("s30", "s60", "home", "group", "new_patients", "status")},
        )
        keep.append(row["therapist"].id)
    entry.sessions.exclude(therapist_id__in=keep).delete()
    removed = [int(x) for x in request.POST.getlist("remove_att") if x.isdigit()]
    for att in entry.attachments.filter(id__in=removed):
        att.file.delete(save=False)
        att.delete()
    _store_files(request, entry, parsed.files)
    entry.has_duplicate_file = entry.attachments.filter(duplicate_of__isnull=False).exists()
    # Any change clears the Checked mark: the admin must look again.
    if entry.checked_at:
        entry.checked_at = None
        entry.checked_by = None
        entry.checked_note = ""
    entry.save()
    new = entry.snapshot()
    if old != new:
        audit(request, "entry_edited", target=str(entry), old=old, new=new)


@feature_required("edit_entries")
def entry_delete(request, pk):
    entry = _entry_for_admin(request, pk)
    if request.method == "POST":
        if request.POST.get("confirm") != "yes":
            messages.error(request, "Tick the box to confirm.")
            return redirect("records:entry_delete", pk=pk)
        with transaction.atomic():
            snap = entry.snapshot()
            label = str(entry)
            files = [a.file for a in entry.attachments.all() if a.file]
            entry.delete()
            audit(request, "entry_deleted", target=label, old=snap)
        for f in files:
            f.delete(save=False)
        messages.success(request, f"Deleted {label}. The details are kept in the audit log.")
        return redirect("records:entry_list")
    return render(request, "records/entry_delete.html", {"entry": entry, "total_fmt": format_rupees(entry.total_paise)})


@require_POST
@feature_required("mark_checked")
def entry_check(request, pk):
    entry = _entry_for_admin(request, pk)
    if request.POST.get("undo"):
        entry.checked_at = None
        entry.checked_by = None
        entry.checked_note = ""
        entry.save(update_fields=["checked_at", "checked_by", "checked_note"])
        audit(request, "entry_unchecked", target=str(entry))
        messages.info(request, "Checked mark removed.")
    else:
        entry.checked_at = timezone.now()
        entry.checked_by = request.user
        entry.checked_note = (request.POST.get("note") or "").strip()[:300]
        entry.save(update_fields=["checked_at", "checked_by", "checked_note"])
        audit(request, "entry_checked", target=str(entry), new={"note": entry.checked_note})
        messages.success(request, "Marked as checked.")
    nxt = request.POST.get("next")
    if nxt == "unchecked":
        return redirect("records:unchecked")
    return redirect("records:entry_detail", pk=pk)


@feature_required("mark_checked")
def unchecked(request):
    qs = (_visible_entries(request.user).filter(checked_at__isnull=True)
          .prefetch_related("payments").order_by("date", "clinic__name"))
    rows = [{"entry": e, "total_fmt": format_rupees(e.total_paise)} for e in qs]
    return render(request, "records/unchecked.html", {"rows": rows})


# --- therapists --------------------------------------------------------------

@feature_required("manage_therapists")
def therapist_list(request):
    clinics = request.user.allowed_clinics()
    therapists = Therapist.objects.filter(clinics__in=clinics).distinct().prefetch_related("clinics")
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            name = (request.POST.get("name") or "").strip()
            chosen = clinics.filter(id__in=request.POST.getlist("clinics"))
            start = _parse_date(request.POST.get("active_from"), timezone.localdate())
            if not name or not chosen:
                messages.error(request, "Enter a name and choose at least one clinic.")
            else:
                last = Therapist.objects.order_by("-sort_order").values_list("sort_order", flat=True).first() or 0
                t = Therapist.objects.create(name=name[:120], active_from=start, sort_order=last + 10)
                t.clinics.set(chosen)
                audit(request, "therapist_added", target=t.name, new={"clinics": [c.name for c in chosen], "from": start.isoformat()})
                messages.success(request, f"Added {t.name}.")
            return redirect("records:therapists")
        t = get_object_or_404(therapists, pk=request.POST.get("id"))
        if action in ("up", "down"):
            ordered = list(therapists)
            i = ordered.index(t)
            j = i - 1 if action == "up" else i + 1
            if 0 <= j < len(ordered):
                ordered[i], ordered[j] = ordered[j], ordered[i]
                for n, x in enumerate(ordered):
                    if x.sort_order != (n + 1) * 10:
                        x.sort_order = (n + 1) * 10
                        x.save(update_fields=["sort_order"])
                audit(request, "therapist_reordered", target=t.name, new={"order": [x.name for x in ordered]})
            return redirect("records:therapists")
        if action == "remove":
            end = _parse_date(request.POST.get("active_to"), timezone.localdate() - timedelta(days=1))
            t.active_to = end
            t.save(update_fields=["active_to"])
            audit(request, "therapist_removed", target=t.name, new={"last_day": end.isoformat()})
            messages.success(request, f"{t.name} removed from the form after {end:%d %b %Y}. Past records stay.")
        elif action == "restore":
            t.active_to = None
            t.save(update_fields=["active_to"])
            audit(request, "therapist_restored", target=t.name)
            messages.success(request, f"{t.name} is back on the form.")
        elif action == "rename":
            new = (request.POST.get("name") or "").strip()[:120]
            if new:
                audit(request, "therapist_renamed", target=t.name, old={"name": t.name}, new={"name": new})
                t.name = new
                t.save(update_fields=["name"])
        return redirect("records:therapists")
    return render(request, "records/therapists.html", {
        "therapists": therapists, "clinics": clinics, "today": timezone.localdate(),
    })


# --- reports -----------------------------------------------------------------

def _range_and_clinics(request, default_days=30):
    today = timezone.localdate()
    start = _parse_date(request.GET.get("from"), today - timedelta(days=default_days - 1))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    clinics = request.user.allowed_clinics()
    cid = request.GET.get("clinic", "")
    if cid.isdigit():
        clinics = clinics.filter(id=int(cid))
    return start, end, clinics, cid


@feature_required("reports")
def therapist_report(request):
    start, end, clinics, cid = _range_and_clinics(request)
    rows = (SessionRow.objects.filter(entry__clinic__in=clinics, entry__date__gte=start, entry__date__lte=end)
            .select_related("therapist", "entry"))
    data = OrderedDict()
    for r in sorted(rows, key=lambda r: (r.therapist.sort_order, r.therapist.name)):
        d = data.setdefault(r.therapist, {"s30": 0, "s60": 0, "home": 0, "group": 0, "total": 0, "days": 0, "new_patients": 0,
                                          "leave": 0, "half_day": 0, "week_off": 0, "ncns": 0, "no_patients": 0})
        for k in ("s30", "s60", "home", "group", "new_patients"):
            d[k] += getattr(r, k)
        d["total"] += r.total
        if r.status in (DayStatus.PRESENT, DayStatus.HALF_DAY, DayStatus.NO_PATIENTS):
            d["days"] += 1
        if r.status != DayStatus.PRESENT:
            d[r.status] += 1
    totals = {k: sum(d[k] for d in data.values()) for k in ("s30", "s60", "home", "group", "total", "new_patients")}
    return render(request, "records/report_therapists.html", {
        "data": data, "totals": totals, "start": start, "end": end,
        "clinics": request.user.allowed_clinics(), "clinic_id": cid,
    })


@feature_required("reports")
def leave_report(request):
    today = timezone.localdate()
    start, end, clinics, cid = _range_and_clinics(request)
    if "from" not in request.GET:
        start = today.replace(day=1)
    rows = (SessionRow.objects.filter(entry__clinic__in=clinics, entry__date__gte=start, entry__date__lte=end)
            .exclude(status=DayStatus.PRESENT).select_related("therapist", "entry__clinic")
            .order_by("therapist__sort_order", "therapist__name", "entry__date"))
    data = OrderedDict()
    for r in rows:
        d = data.setdefault(r.therapist, {"leave": 0, "half_day": 0, "week_off": 0, "ncns": 0, "no_patients": 0, "days": []})
        d[r.status] += 1
        d["days"].append(r)
    return render(request, "records/report_leave.html", {
        "data": data, "start": start, "end": end,
        "clinics": request.user.allowed_clinics(), "clinic_id": cid,
    })


# --- export ------------------------------------------------------------------

def _export_rows(start, end, clinics):
    entries = (DailyEntry.objects.filter(clinic__in=clinics, date__gte=start, date__lte=end)
               .select_related("clinic", "submitted_by", "checked_by")
               .prefetch_related("payments__method", "sessions__therapist")
               .order_by("date", "clinic__name"))
    method_names = []
    for e in entries:
        for p in e.payments.all():
            if p.method.name not in method_names:
                method_names.append(p.method.name)
    coll_header = ["Date", "Clinic"] + method_names + ["Total", "Note", "Submitted by", "Submitted at", "Late",
                                                       "Same file warning", "Checked by"]
    coll = []
    sess_header = ["Date", "Clinic", "Therapist", "30 min", "60 min", "Home visit", "Group", "Total",
                   "New patients assigned", "Status"]
    sess = []
    for e in entries:
        amounts = {p.method.name: p.amount_paise / 100 for p in e.payments.all()}
        coll.append([e.date, e.clinic.name] + [amounts.get(m, 0) for m in method_names] + [
            e.total_paise / 100, e.note, str(e.submitted_by),
            timezone.localtime(e.submitted_at).strftime("%Y-%m-%d %H:%M"),
            "Yes" if e.is_late else "", "Yes" if e.has_duplicate_file else "",
            str(e.checked_by) if e.checked_by else "",
        ])
        for r in e.sessions.all():
            sess.append([e.date, e.clinic.name, r.therapist.name, r.s30, r.s60, r.home, r.group, r.total,
                         r.new_patients, r.get_status_display()])
    return (coll_header, coll), (sess_header, sess), len(method_names)


@feature_required("export")
def export(request):
    if "format" not in request.GET:
        today = timezone.localdate()
        return render(request, "records/export.html", {
            "clinics": request.user.allowed_clinics(), "start": today.replace(day=1), "end": today,
        })
    start, end, clinics, cid = _range_and_clinics(request)
    fmt = request.GET.get("format")
    what = request.GET.get("what", "collections")
    (ch, cr), (sh, sr), n_methods = _export_rows(start, end, clinics)
    audit(request, "export", target=f"{fmt} {what}", new={
        "from": start.isoformat(), "to": end.isoformat(), "clinics": [c.name for c in clinics]})
    stem = f"optra-{start:%Y%m%d}-{end:%Y%m%d}"
    with_expenses = request.user.has_feature("view_expenses")
    if with_expenses:
        from expenses.services import SHEET_HEADER, range_queryset, sheet_rows
        eh, er = SHEET_HEADER, sheet_rows(range_queryset(request.user, start, end, clinics))
    if fmt == "csv":
        if what == "expenses" and with_expenses:
            header, rows = eh, er
        else:
            header, rows = (sh, sr) if what == "sessions" else (ch, cr)
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="{stem}-{what}.csv"'
        resp.write("﻿")  # so Excel opens the ₹ and names correctly
        w = csv.writer(resp)
        w.writerow(header)
        for row in rows:
            w.writerow([_csv_safe(v) for v in row])
        return resp
    wb = Workbook()
    ws = wb.active
    ws.title = "Collections"
    _fill_sheet(ws, ch, cr, money_cols=range(3, 4 + n_methods))
    ws2 = wb.create_sheet("Sessions")
    _fill_sheet(ws2, sh, sr, money_cols=())
    if with_expenses:
        _fill_sheet(wb.create_sheet("Expenses"), eh, er, money_cols=(4,))
    buf = BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(),
                        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="{stem}.xlsx"'
    return resp


def _csv_safe(v):
    # Stop spreadsheet formulas sneaking in through notes or names.
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return v


def _fill_sheet(ws, header, rows, money_cols):
    ws.append(header)
    for c in ws[1]:
        c.font = Font(bold=True)
    for row in rows:
        ws.append([_csv_safe(v) for v in row])
    for col in money_cols:
        for cell in ws.iter_cols(min_col=col, max_col=col, min_row=2):
            for c in cell:
                c.number_format = '₹#,##0.00'
    for i, h in enumerate(header, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(12, len(str(h)) + 2)
    ws.column_dimensions["A"].width = 12
    for c in ws["A"][1:]:
        c.number_format = "dd-mmm-yyyy"
    ws.freeze_panes = "A2"
