"""Give every startup a personal QR token. Existing startups get one too; no data is removed."""
import secrets

from django.db import migrations, models

import directory.models


def fill_tokens(apps, schema_editor):
    Startup = apps.get_model("directory", "Startup")
    for s in Startup.objects.filter(qr_token__isnull=True).only("id"):
        Startup.objects.filter(pk=s.pk).update(qr_token=secrets.token_urlsafe(24))


class Migration(migrations.Migration):
    dependencies = [("directory", "0001_initial")]

    operations = [
        migrations.AddField(model_name="startup", name="qr_token", field=models.CharField(max_length=64, null=True)),
        migrations.RunPython(fill_tokens, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="startup",
            name="qr_token",
            field=models.CharField(default=directory.models.new_qr_token, editable=False, max_length=64, unique=True,
                                   help_text="Secret token inside the startup's personal QR code."),
        ),
        migrations.AddField(
            model_name="startup",
            name="qr_emailed_at",
            field=models.DateTimeField(blank=True, null=True, help_text="When the QR code was last emailed."),
        ),
    ]
