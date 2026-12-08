"""Expense tracker pages: add an expense, the expense list, admin edit and
delete, the bill viewer and the bills zip download."""
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from accounts.models import audit
from records.services import BadFile, format_rupees
from records.views import _parse_date, feature_required

from .models import Expense, ExpenseFile, Mode
from .services import (
    build_zip, clinic_blocks, delete_files, earliest_expense_date, expense_clinics, parse_expense,
    range_queryset, sheet_bytes, sheet_rows, store_files, visible_expenses,
)


def _can_use(user):
    return user.has_feature("submit_expense") or user.has_feature("view_expenses")


def _period(request):
    """Today / Yesterday / This month tabs, or a chosen from-to range."""
    today = timezone.localdate()
    period = request.GET.get("period", "")
    if period == "today":
        return "today", today, today
    if period == "yesterday":
        y = today - timedelta(days=1)
        return "yesterday", y, y
    start = _parse_date(request.GET.get("from"))
    end = _parse_date(request.GET.get("to"))
    if start or end:
        start = start or (end or today).replace(day=1)
        end = end or today
        if start > end:
            start, end = end, start
        return "range", start, end
    return "month", today.replace(day=1), today


@login_required
def index(request):
    user = request.user
    if user.is_therapist or not _can_use(user):
        raise PermissionDenied
    can_add = user.has_feature("submit_expense") and expense_clinics(user).exists()
    if not user.has_feature("view_expenses"):
        # Receptionists: their clinics, last 7 days, read only.
        expenses = list(visible_expenses(user).prefetch_related("files"))
        return render(request, "expenses/recent.html", {
            "expenses": expenses, "can_add": can_add, "days": settings.EXPENSE_HISTORY_DAYS,
        })
    period, start, end = _period(request)
    clinics = list(user.allowed_clinics().filter(active=True))
    cid = request.GET.get("clinic", "")
    if cid.isdigit():
        clinics = [c for c in clinics if c.id == int(cid)]
    expenses = list(range_queryset(user, start, end, clinics).order_by("-date", "clinic__name", "submitted_at"))
    blocks = clinic_blocks(expenses, clinics)
    grand = sum(e.amount_paise for e in expenses)
    return render(request, "expenses/index.html", {
        "blocks": blocks, "period": period, "start": start, "end": end, "grand_fmt": format_rupees(grand),
        "count": len(expenses), "can_add": can_add, "all_clinics": user.allowed_clinics().filter(active=True),
        "clinic_id": cid, "can_edit": user.has_feature("edit_expenses"), "today": timezone.localdate(),
    })


def _form_context(user, parsed=None, post=None, expense=None):
    post = post or {}
    clinics = list(expense_clinics(user))
    if expense is not None and expense.clinic not in clinics:
        clinics.append(expense.clinic)
    today = timezone.localdate()
    if expense is not None:
        values = {"clinic": str(expense.clinic_id), "date": expense.date.isoformat(), "details": expense.details,
                  "amount": f"{expense.amount_paise / 100:g}", "mode": expense.mode, "paid_from": expense.paid_from}
    else:
        values = {"clinic": str(clinics[0].id) if len(clinics) == 1 else "", "date": today.isoformat(),
                  "details": "", "amount": "", "mode": "", "paid_from": ""}
    for k in values:
        if k in post:
            values[k] = post.get(k)
    remove_ids = {str(x) for x in post.getlist("remove_file")} if hasattr(post, "getlist") else set()
    return {
        "clinics": clinics, "values": values, "errors": parsed.errors if parsed else {},
        "modes": Mode.choices, "today": today, "earliest": earliest_expense_date(user),
        "expense": expense, "remove_ids": remove_ids,
        "existing": list(expense.files.all()) if expense is not None else [],
        "bill_from": settings.EXPENSE_BILL_FROM_PAISE // 100, "max_files": settings.EXPENSE_MAX_FILES,
    }


@feature_required("submit_expense")
def new(request):
    if not expense_clinics(request.user).exists():
        messages.error(request, "The expense tracker is not switched on for your clinic.")
        return redirect("records:dashboard")
    if request.method == "POST":
        parsed = parse_expense(request.user, request.POST, request.FILES)
        if parsed.ok:
            try:
                with transaction.atomic():
                    e = Expense.objects.create(
                        clinic=parsed.clinic, date=parsed.date, details=parsed.details,
                        amount_paise=parsed.amount_paise, mode=parsed.mode, paid_from=parsed.paid_from,
                        added_on=timezone.localdate(), submitted_by=request.user,
                    )
                    store_files(request.user, e, parsed.uploads)
            except BadFile as exc:
                parsed.errors["bills"] = str(exc)
            else:
                audit(request, "expense_added", target=e, new=e.snapshot())
                messages.success(request, f"Expense saved: {e.details}, {format_rupees(e.amount_paise)} "
                                          f"for {e.clinic.name}, {e.date:%d %b %Y}.")
                return redirect("expenses:index")
        return render(request, "expenses/form.html", _form_context(request.user, parsed, request.POST))
    return render(request, "expenses/form.html", _form_context(request.user))


@feature_required("edit_expenses")
def edit(request, pk):
    e = get_object_or_404(visible_expenses(request.user), pk=pk)
    if request.method == "POST":
        parsed = parse_expense(request.user, request.POST, request.FILES, expense=e)
        if parsed.ok:
            old = e.snapshot()
            try:
                with transaction.atomic():
                    e.clinic, e.date, e.details = parsed.clinic, parsed.date, parsed.details
                    e.amount_paise, e.mode, e.paid_from = parsed.amount_paise, parsed.mode, parsed.paid_from
                    e.updated_at, e.updated_by = timezone.now(), request.user
                    e.save()
                    store_files(request.user, e, parsed.uploads)
                    removed = list(e.files.filter(id__in=parsed.remove_ids))
            except BadFile as exc:
                parsed.errors["bills"] = str(exc)
            else:
                delete_files(removed)
                audit(request, "expense_edited", target=e, old=old, new=e.snapshot())
                messages.success(request, "Expense updated.")
                nxt = request.POST.get("next", "")
                if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
                    return redirect(nxt)
                return redirect("expenses:index")
        return render(request, "expenses/form.html", _form_context(request.user, parsed, request.POST, expense=e))
    return render(request, "expenses/form.html", _form_context(request.user, expense=e))


@feature_required("edit_expenses")
def delete(request, pk):
    e = get_object_or_404(visible_expenses(request.user), pk=pk)
    if request.method == "POST":
        old = e.snapshot()
        label = str(e)
        with transaction.atomic():
            files = list(e.files.all())
            e.delete()
        for ef in files:
            if ef.file:
                ef.file.delete(save=False)
        audit(request, "expense_deleted", target=label, old=old)
        messages.success(request, "Expense deleted. Its bills stay in the Drive archive.")
        return redirect("expenses:index")
    return render(request, "expenses/delete.html", {"e": e, "amount_fmt": format_rupees(e.amount_paise)})


@login_required
def bill(request, pk):
    ef = get_object_or_404(ExpenseFile.objects.select_related("expense"), pk=pk)
    if not _can_use(request.user) or not visible_expenses(request.user).filter(pk=ef.expense_id).exists():
        raise PermissionDenied
    if not ef.file:
        from automation.jobs import fetch_archived
        try:
            data = fetch_archived(ef)
        except Exception:  # noqa: BLE001 - Drive unreachable or key missing
            data = None
        if data is None:
            raise Http404("This bill is in the archive and could not be fetched right now.")
        resp = HttpResponse(data, content_type=ef.content_type)
    else:
        resp = FileResponse(ef.file.open("rb"), content_type=ef.content_type)
    resp["Content-Disposition"] = "inline"
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@feature_required("view_expenses")
def bills_zip(request):
    from automation.jobs import fetch_archived
    from records.manage_views import _range_and_clinics
    start, end, clinics, _cid = _range_and_clinics(request)
    expenses = list(range_queryset(request.user, start, end, clinics))
    xlsx = sheet_bytes(sheet_rows(expenses))
    out, count, missing = build_zip(expenses, xlsx, fetch_archived)
    audit(request, "export", target="zip expenses", new={
        "from": start.isoformat(), "to": end.isoformat(), "clinics": [c.name for c in clinics],
        "bills": count, "missing": len(missing)})
    resp = FileResponse(out, as_attachment=True, filename=f"optra-expenses-{start:%Y%m%d}-{end:%Y%m%d}.zip",
                        content_type="application/zip")
    resp["Cache-Control"] = "private, no-store"
    return resp



