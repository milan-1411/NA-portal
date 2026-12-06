from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("events", "0001_initial")]

    operations = [
        migrations.RemoveField(model_name="event", name="called_timeout_minutes"),
        migrations.AlterField(
            model_name="event",
            name="investor_checkin_requires_phone",
            field=models.BooleanField(default=False, help_text="Investor check-in also asks for the last 4 digits of the investor's phone."),
        ),
    ]
