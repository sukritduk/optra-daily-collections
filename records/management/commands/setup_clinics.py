"""Create the two starting clinics, their payment methods, attachments and therapists.

Safe to run more than once: it only adds what is missing.
"""
from datetime import date

from django.core.management.base import BaseCommand

from records.models import AttachmentType, Clinic, PaymentMethod, Therapist

CLINICS = [
    {
        "name": "Optra Care Koramangala",
        "has_roster": True,
        "methods": [("Cash", "cash"), ("UPI (BharatPe)", "upi"), ("Card (Axis Bank PoS)", "card")],
        "attachments": [
            "Invoice app screenshot",
            "Axis Bank PoS closing (MDR) report photo",
            "BharatPe UPI day-total screenshot",
            "Session count sheet",
        ],
        "therapists": ["Dr. Sukrit", "Dr. Rajashri", "Dr. Karthik", "Dr. Vignesh", "Dr. Sudhanshi", "Dr. Chhaya"],
    },
    {
        "name": "Dr. Sukrit Debnath",
        "has_roster": False,
        "methods": [("Cash", "cash"), ("UPI (PhonePe)", "upi")],
        "attachments": ["Invoice app screenshot", "PhonePe UPI day-total screenshot"],
        "therapists": [],
    },
]


class Command(BaseCommand):
    help = "Create the starting clinics, payment methods, required attachments and therapists."

    def handle(self, *args, **opts):
        for spec in CLINICS:
            clinic, created = Clinic.objects.get_or_create(
                name=spec["name"], defaults={"has_roster": spec["has_roster"], "cap_home": 5}
            )
            self.stdout.write(f"{'Created' if created else 'Found'} clinic {clinic.name}")
            if not created:
                continue  # never touch a clinic that already exists: renames and removals made in the app stay
            for i, (name, kind) in enumerate(spec["methods"]):
                PaymentMethod.objects.get_or_create(clinic=clinic, name=name, defaults={"kind": kind, "order": i})
            for i, name in enumerate(spec["attachments"]):
                low = name.lower()
                kind = "card" if "pos" in low else "upi" if "upi" in low else None
                method = PaymentMethod.objects.filter(clinic=clinic, kind=kind).first() if kind else None
                AttachmentType.objects.get_or_create(
                    clinic=clinic, name=name, defaults={"order": i, "payment_method": method, "only_on_busy_days": "invoice" in low}
                )
            for name in spec["therapists"]:
                t, _ = Therapist.objects.get_or_create(name=name, defaults={"active_from": date(2020, 1, 1)})
                t.clinics.add(clinic)
        self.stdout.write(self.style.SUCCESS("Clinics are set up."))
