"""Rules for the expense tracker: the form check, the bill rule, and the
text and sheets other parts of the app (Telegram summary, downloads) use."""
import io
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.conf import settings
from django.utils import timezone

from records.services import BadFile, check_upload, file_sha256, format_rupees, parse_rupees, process_upload

from .models import Expense, ExpenseFile, Mode

DETAILS_MAX = 300
PAID_FROM_MAX = 120


def expense_clinics(user):
    """Clinics this person may add expenses for: their own, with the tracker on."""
    return user.allowed_clinics().filter(active=True, expenses_enabled=True)


def earliest_expense_date(user):
    if user.has_feature("backdate_any"):
        return None
    return timezone.localdate() - timedelta(days=settings.EXPENSE_BACKDATE_DAYS)


def visible_expenses(user):
    """Admins: every expense at their clinics. Receptionists: their clinics, last 7 days."""
    qs = Expense.objects.filter(clinic__in=user.allowed_clinics()).select_related("clinic", "submitted_by")
    if not user.has_feature("view_expenses"):
        since = timezone.localdate() - timedelta(days=settings.EXPENSE_HISTORY_DAYS - 1)
        qs = qs.filter(date__gte=since)
    return qs


def bill_needed(amount_paise):
    return amount_paise is not None and amount_paise >= settings.EXPENSE_BILL_FROM_PAISE


@dataclass
class ParsedExpense:
    clinic: object = None
    date: object = None
    details: str = ""
    amount_paise: int = None
    mode: str = ""
    paid_from: str = ""
    uploads: list = field(default_factory=list)
    remove_ids: set = field(default_factory=set)
    errors: dict = field(default_factory=dict)

    @property
    def ok(self):
        return not self.errors


def parse_expense(user, post, files, expense=None):
    p = ParsedExpense()
    clinics = expense_clinics(user)
    if expense is not None:
        clinics = clinics | user.allowed_clinics().filter(pk=expense.clinic_id)
    cid = (post.get("clinic") or "").strip()
    p.clinic = clinics.filter(pk=int(cid)).first() if cid.isdigit() else None
    if p.clinic is None:
        p.errors["clinic"] = "Choose the clinic."

    raw_day = (post.get("date") or "").strip()
    try:
        p.date = datetime.strptime(raw_day, "%Y-%m-%d").date()
    except ValueError:
        p.errors["date"] = "Choose the date the money was paid."
    if p.date:
        today = timezone.localdate()
        earliest = earliest_expense_date(user)
        if p.date > today:
            p.errors["date"] = "The date cannot be in the future."
        elif earliest and p.date < earliest and not (expense is not None and p.date == expense.date):
            p.errors["date"] = (f"Expenses older than {settings.EXPENSE_BACKDATE_DAYS} days can only be added by an "
                                f"admin. The oldest date you can choose is {earliest:%d %b %Y}.")

    p.details = " ".join((post.get("details") or "").split())
    if not p.details:
        p.errors["details"] = "Write what the money was paid for."
    elif len(p.details) > DETAILS_MAX:
        p.errors["details"] = f"Keep the details under {DETAILS_MAX} characters."

    raw_amount = (post.get("amount") or "").strip()
    if not raw_amount:
        p.errors["amount"] = "Enter the amount paid."
    else:
        p.amount_paise, err = parse_rupees(raw_amount)
        if err:
            p.errors["amount"] = err
        elif p.amount_paise <= 0:
            p.errors["amount"] = "The amount must be more than ₹0."

    p.mode = post.get("mode") or ""
    if p.mode not in Mode.values:
        p.errors["mode"] = "Choose how it was paid."
    if p.mode == Mode.PERSONAL:
        p.paid_from = " ".join((post.get("paid_from") or "").split())
        if not p.paid_from:
            p.errors["paid_from"] = "Write whose personal account it was paid from."
        elif len(p.paid_from) > PAID_FROM_MAX:
            p.errors["paid_from"] = f"Keep this under {PAID_FROM_MAX} characters."

    # Bills
    kept = []
    if expense is not None:
        p.remove_ids = {int(x) for x in post.getlist("remove_file") if str(x).isdigit()}
        kept = [f for f in expense.files.all() if f.id not in p.remove_ids]
    file_errors = []
    for f in files.getlist("bills"):
        if not f or not f.name:
            continue
        err = check_upload(f)
        if err:
            file_errors.append(f"{f.name}: {err}")
        else:
            p.uploads.append(f)
    if file_errors:
        p.errors["bills"] = " ".join(file_errors)
    elif len(kept) + len(p.uploads) > settings.EXPENSE_MAX_FILES:
        p.errors["bills"] = f"Attach at most {settings.EXPENSE_MAX_FILES} files."
    elif bill_needed(p.amount_paise) and not kept and not p.uploads:
        p.errors["bills"] = "Attach the bill or invoice. It is needed for ₹500 or more."
    return p


def store_files(user, expense, uploads):
    """Check, shrink and save each upload. Raises BadFile before saving anything if one is unreadable."""
    prepared = []
    for f in uploads:
        sha = file_sha256(f)
        content, stored_name, ctype = process_upload(f)
        prepared.append((f.name[:255], sha, content, stored_name, ctype))
    for name, sha, content, stored_name, ctype in prepared:
        ef = ExpenseFile(expense=expense, original_name=name, content_type=ctype, sha256=sha, uploaded_by=user)
        ef.file.save(stored_name, content, save=False)
        ef.size = ef.file.size
        ef.save()


def delete_files(files):
    for ef in files:
        if ef.file:
            ef.file.delete(save=False)
        ef.delete()


# --- totals --------------------------------------------------------------------

def mode_totals(expenses):
    """[(label, paise)] in the fixed order Bank, UPI, Cash, Personal; only modes used."""
    sums = {}
    for e in expenses:
        sums[e.mode] = sums.get(e.mode, 0) + e.amount_paise
    return [(label, sums[value]) for value, label in Mode.choices if value in sums]


def clinic_blocks(expenses, clinics):
    """Group expenses per clinic for the dashboard and expense page."""
    blocks = []
    by_clinic = {}
    for e in expenses:
        by_clinic.setdefault(e.clinic_id, []).append(e)
    for c in clinics:
        items = by_clinic.get(c.id, [])
        if not items and not c.expenses_enabled:
            continue
        total = sum(e.amount_paise for e in items)
        blocks.append({
            "clinic": c, "items": items, "total": total, "total_fmt": format_rupees(total),
            "by_mode": [(label, format_rupees(v)) for label, v in mode_totals(items)],
        })
    return blocks


# --- Telegram ------------------------------------------------------------------

def summary_lines(day, clinics):
    """Expense lines for the end-of-day message: expenses dated `day`, then
    older-dated ones that were added on `day`."""
    clinics = list(clinics)
    ids = [c.id for c in clinics]
    today_items = list(Expense.objects.filter(clinic_id__in=ids, date=day).select_related("clinic"))
    late_items = list(Expense.objects.filter(clinic_id__in=ids, added_on=day, date__lt=day)
                      .select_related("clinic").order_by("date", "clinic__name", "id"))
    shown = [c for c in clinics if c.expenses_enabled or any(e.clinic_id == c.id for e in today_items)]
    if not shown and not late_items:
        return []
    total = sum(e.amount_paise for e in today_items)
    lines = ["", f"Expenses: {format_rupees(total)}"]
    for c in shown:
        items = [e for e in today_items if e.clinic_id == c.id]
        if not items:
            lines.append(f"{c.name}: no expenses")
            continue
        sub = sum(e.amount_paise for e in items)
        lines.append(f"{c.name}: {format_rupees(sub)}")
        lines.append("   " + ", ".join(f"{label} {format_rupees(v)}" for label, v in mode_totals(items)))
        for e in items:
            lines.append(f"   • {e.details}: {format_rupees(e.amount_paise)}, {e.paid_by_label}")
    if late_items:
        lines.append("Added today for earlier dates:")
        for e in late_items:
            lines.append(f"   • {e.clinic.name}, {e.date:%d %b}: {e.details}: {format_rupees(e.amount_paise)}, "
                         f"{e.paid_by_label}")
    return lines


# --- downloads -----------------------------------------------------------------

SHEET_HEADER = ["Date", "Clinic", "Expense details", "Amount", "Paid by", "Whose account", "Bills attached",
                "Added by", "Added at", "Back-dated", "Last changed by"]


def sheet_rows(expenses):
    rows = []
    for e in expenses:
        rows.append([
            e.date, e.clinic.name, e.details, e.amount_paise / 100, e.get_mode_display(), e.paid_from,
            len(e.files.all()), str(e.submitted_by or ""),
            timezone.localtime(e.submitted_at).strftime("%Y-%m-%d %H:%M"),
            "Yes" if e.is_backdated else "", str(e.updated_by or ""),
        ])
    return rows


def range_queryset(user, start, end, clinics):
    return (visible_expenses(user).filter(clinic__in=clinics, date__gte=start, date__lte=end)
            .select_related("updated_by").prefetch_related("files").order_by("date", "clinic__name", "id"))


def _safe(name, limit=40):
    name = re.sub(r"[^A-Za-z0-9 ._&-]+", "", name).strip().replace(" ", "-")
    return (name[:limit].rstrip("-.") or "expense")


def build_zip(expenses, sheet_bytes, fetch_archived):
    """A temp file holding expenses.xlsx and every bill, in Bills/<date>/<clinic>/.
    Bills already moved off the server are fetched back from the Drive archive."""
    out = tempfile.SpooledTemporaryFile(max_size=50 * 1024 * 1024)
    missing = []
    count = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("expenses.xlsx", sheet_bytes)
        n_in_folder = {}
        for e in expenses:
            folder = f"Bills/{e.date:%Y-%m-%d}/{_safe(e.clinic.name)}"
            n_in_folder[folder] = n_in_folder.get(folder, 0) + 1
            for i, ef in enumerate(e.files.all(), start=1):
                stem = f"{n_in_folder[folder]:02d}-{_safe(e.details)}-{int(e.amount_paise // 100)}"
                name = f"{folder}/{stem}-{i}.{ef.extension}"
                data = None
                if ef.file:
                    try:
                        with ef.file.open("rb") as fh:
                            data = fh.read()
                    except OSError:
                        data = None
                if data is None:
                    try:
                        data = fetch_archived(ef)
                    except Exception:  # noqa: BLE001 - Drive unreachable or key missing
                        data = None
                if data is None:
                    missing.append(f"{e.date:%d %b %Y}, {e.clinic.name}: {e.details} ({ef.original_name})")
                    continue
                z.writestr(name, data)
                count += 1
        if missing:
            z.writestr("MISSING-FILES.txt", "These bills could not be fetched right now. Try the download again "
                       "later.\n\n" + "\n".join(missing) + "\n")
    out.seek(0)
    return out, count, missing


def sheet_bytes(rows):
    from openpyxl import Workbook

    from records.manage_views import _fill_sheet
    wb = Workbook()
    ws = wb.active
    ws.title = "Expenses"
    _fill_sheet(ws, SHEET_HEADER, rows, money_cols=(4,))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
