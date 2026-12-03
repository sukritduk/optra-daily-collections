from django.db import migrations, models


def invoice_only_on_busy_days(apps, schema_editor):
    AttachmentType = apps.get_model("records", "AttachmentType")
    AttachmentType.objects.filter(name__icontains="invoice").update(only_on_busy_days=True)


class Migration(migrations.Migration):

    dependencies = [
        ("records", "0006_new_patients"),
    ]

    operations = [
        migrations.AddField(
            model_name="attachmenttype",
            name="only_on_busy_days",
            field=models.BooleanField(
                default=False,
                help_text="Tick to skip this file on a day with no money collected and no sessions.",
                verbose_name="Only on days with a collection or session",
            ),
        ),
        migrations.RunPython(invoice_only_on_busy_days, migrations.RunPython.noop),
    ]
