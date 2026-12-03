"""Business rules for daily entries: dates, amounts, sessions, attachments."""
import hashlib
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.conf import settings
from django.core.files.base import ContentFile
from django.utils import timezone
from PIL import Image, ImageOps

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass

from .models import ZERO_DAY_STATUSES, Attachment, DayStatus, Therapist

MAX_AMOUNT_PAISE = 10_000_000 * 100  # one crore rupees, a sanity limit per method per day

ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "heic", "heif", "webp", "pdf"}


# --- dates -----------------------------------------------------------------

def earliest_allowed_date(user):
    """Oldest date this user may submit for, or None if there is no limit."""
    if user.has_feature("backdate_any"):
        return None
    return timezone.localdate() - timedelta(days=settings.USER_BACKDATE_DAYS)


def check_entry_date(user, day):
    """Return an error message, or None if the date is allowed."""
    today = timezone.localdate()
    if day > today:
        return "You cannot submit an entry for a future date."
    earliest = earliest_allowed_date(user)
    if earliest and day < earliest:
        return (
            f"Entries older than {settings.USER_BACKDATE_DAYS} days can only be added by an admin. "
            f"The oldest date you can submit is {earliest:%d %b %Y}."
        )
    return None


# --- amounts ---------------------------------------------------------------

def parse_rupees(raw):
    """'1,234.50' -> 123450 paise. Returns (paise, error)."""
    raw = (raw or "").strip().replace(",", "").replace("₹", "")
    if raw == "":
        return None, "Enter an amount (0 if none)."
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None, "Enter a number, like 2500 or 2500.50."
    if value < 0:
        return None, "Amount cannot be negative."
    if value != value.quantize(Decimal("0.01")):
        return None, "Use at most 2 decimal places."
    paise = int(value * 100)
    if paise > MAX_AMOUNT_PAISE:
        return None, "That amount looks too large. Please check it."
    return paise, None


def format_rupees(paise):
    """Indian digit grouping: 1234567.5 -> ₹12,34,567.50"""
    if paise is None:
        return ""
    negative = paise < 0
    paise = abs(int(paise))
    rupees, p = divmod(paise, 100)
    s = str(rupees)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups + [tail])
    out = f"₹{s}" + (f".{p:02d}" if p else "")
    return f"-{out}" if negative else out


# --- sessions --------------------------------------------------------------

SESSION_FIELDS = [
    ("s30", "30 min", "cap_30"),
    ("s60", "60 min", "cap_60"),
    ("home", "Home visit", "cap_home"),
    ("group", "Group", "cap_group"),
]


def parse_count(raw, cap):
    raw = (raw or "").strip()
    if raw == "":
        return 0, None
    if not raw.isdigit():
        return None, "Whole numbers only."
    n = int(raw)
    if cap is not None and n > cap:
        return None, f"Maximum is {cap}."
    if n > 99:
        return None, "Maximum is 99."
    return n, None


@dataclass
class ParsedEntry:
    payments: dict = field(default_factory=dict)       # method -> paise
    sessions: list = field(default_factory=list)       # dicts
    files: dict = field(default_factory=dict)          # attachment type -> [UploadedFile]
    note: str = ""
    errors: dict = field(default_factory=dict)         # key -> message
    general_errors: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.errors and not self.general_errors


def therapists_for_form(clinic, day, extra_ids=()):
    """Therapists whose rows appear: the clinic roster on that day, plus any added rows."""
    base = list(clinic.roster_on(day)) if clinic.has_roster else []
    ids = {t.id for t in base}
    extra = [t for t in Therapist.objects.active_on(day).filter(id__in=extra_ids) if t.id not in ids]
    return base + extra


def parse_entry(post, files, clinic, day, existing=None):
    """Validate a submitted daily entry form. Nothing is saved here."""
    result = ParsedEntry()
    result.note = (post.get("note") or "").strip()[:2000]

    for method in clinic.active_methods():
        paise, err = parse_rupees(post.get(f"pay_{method.id}"))
        if err:
            result.errors[f"pay_{method.id}"] = err
        else:
            result.payments[method] = paise

    extra_ids = [int(x) for x in post.getlist("extra_therapist") if str(x).isdigit()]
    for t in therapists_for_form(clinic, day, extra_ids):
        row = {"therapist": t}
        for key, _label, cap_attr in SESSION_FIELDS:
            n, err = parse_count(post.get(f"{key}_{t.id}"), getattr(clinic, cap_attr))
            if err:
                result.errors[f"{key}_{t.id}"] = err
            row[key] = n or 0
        total = row["s30"] + row["s60"] + row["home"] + row["group"]
        status = post.get(f"status_{t.id}") or ""
        if post.get(f"half_{t.id}") in ("on", "1", DayStatus.HALF_DAY):
            row["status"] = DayStatus.HALF_DAY
        elif total == 0:
            if status not in ZERO_DAY_STATUSES:
                result.errors[f"status_{t.id}"] = (
                    f"{t.name} has no sessions. Choose Leave, Week-off, NCNS or Present, no patients."
                )
            row["status"] = status
        else:
            if status and status != DayStatus.PRESENT:
                result.errors[f"status_{t.id}"] = (
                    f"{t.name} has sessions entered but is marked {DayStatus(status).label}. "
                    "Clear the sessions or the status."
                )
            row["status"] = DayStatus.PRESENT
        result.sessions.append(row)

    existing_types = set()
    if existing is not None:
        removed = {int(x) for x in post.getlist("remove_att") if str(x).isdigit()}
        existing_types = set(
            existing.attachments.exclude(id__in=removed).values_list("type_id", flat=True)
        )
    for atype in clinic.active_attachment_types():
        uploaded = [f for f in files.getlist(f"att_{atype.id}") if f]
        for f in uploaded:
            err = check_upload(f)
            if err:
                result.errors[f"att_{atype.id}"] = f"{f.name}: {err}"
        if atype.needed_for(result.payments) and not uploaded and atype.id not in existing_types:
            result.errors[f"att_{atype.id}"] = f"Attach the {atype.name}."
        if uploaded:
            result.files[atype] = uploaded
    return result


# --- attachments -----------------------------------------------------------

def check_upload(f):
    ext = f.name.rsplit(".", 1)[-1].lower() if "." in f.name else ""
    if ext not in ALLOWED_EXTENSIONS:
        return "Only JPG, PNG, HEIC, WEBP or PDF files are accepted."
    if f.size > settings.MAX_UPLOAD_BYTES:
        return "File is larger than 10 MB."
    if f.size == 0:
        return "File is empty."
    return None


def file_sha256(f):
    h = hashlib.sha256()
    for chunk in f.chunks():
        h.update(chunk)
    f.seek(0)
    return h.hexdigest()


def find_duplicates(sha, exclude_entry=None):
    qs = Attachment.objects.filter(sha256=sha).select_related("entry__clinic")
    if exclude_entry is not None and exclude_entry.pk:
        qs = qs.exclude(entry=exclude_entry)
    return qs


class BadFile(Exception):
    pass


def process_upload(f):
    """Return (ContentFile, stored_name, content_type). Images are checked and shrunk."""
    ext = f.name.rsplit(".", 1)[-1].lower()
    data = f.read()
    f.seek(0)
    if ext == "pdf":
        if not data.startswith(b"%PDF"):
            raise BadFile(f"{f.name} is not a real PDF file.")
        return ContentFile(data), "upload.pdf", "application/pdf"
    try:
        img = Image.open(BytesIO(data))
        img.load()
    except Exception as exc:  # noqa: BLE001 - any decode failure means a bad image
        raise BadFile(f"{f.name} could not be opened as an image.") from exc
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        background = Image.new("RGB", img.size, "white")
        if img.mode in ("RGBA", "LA", "P"):
            img = img.convert("RGBA")
            background.paste(img, mask=img.split()[-1])
        else:
            background.paste(img.convert("RGB"))
        img = background
    side = settings.IMAGE_MAX_SIDE
    img.thumbnail((side, side), Image.LANCZOS)
    out = BytesIO()
    img.save(out, format="JPEG", quality=settings.IMAGE_JPEG_QUALITY, optimize=True)
    return ContentFile(out.getvalue()), "upload.jpg", "image/jpeg"
