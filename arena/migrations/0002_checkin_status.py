"""Startup check-in status becomes WAITING / ROUND_1 / ROUND_2 / COMPLETED / EXITED.

Existing rows are converted, not deleted:
  waiting, called, dispatched -> waiting      (the Call feature is removed)
  in_session                  -> round_1 or round_2, from the startup's active session
  done                        -> completed (2 rounds) or exited
The check-in also records its current session (table and investor).
"""
import django.db.models.deletion
from django.db import migrations, models


def convert(apps, schema_editor):
    CheckIn = apps.get_model("arena", "StartupCheckIn")
    Session = apps.get_model("arena", "MentorshipSession")
    for c in CheckIn.objects.select_related("startup"):
        old = c.queue_status
        if old in ("waiting", "called", "dispatched"):
            c.queue_status = "waiting"
        elif old == "in_session":
            s = Session.objects.filter(startup_id=c.startup_id, status="active").first()
            if s:
                c.queue_status = "round_2" if s.round_number == 2 else "round_1"
                c.current_session_id = s.id
            else:
                c.queue_status = "waiting"
        elif old == "done":
            c.queue_status = "completed" if c.startup.rounds_completed >= 2 else "exited"
        c.save(update_fields=["queue_status", "current_session"])


def back(apps, schema_editor):
    CheckIn = apps.get_model("arena", "StartupCheckIn")
    CheckIn.objects.filter(queue_status__in=["round_1", "round_2"]).update(queue_status="in_session")
    CheckIn.objects.filter(queue_status__in=["completed", "exited"]).update(queue_status="done")


class Migration(migrations.Migration):
    dependencies = [
        ("arena", "0001_initial"),
        ("directory", "0002_startup_qr_token"),
        ("events", "0002_remove_event_called_timeout_minutes"),
    ]

    operations = [
        migrations.AddField(
            model_name="startupcheckin",
            name="current_session",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name="+", to="arena.mentorshipsession"),
        ),
        migrations.RunPython(convert, back),
        migrations.RemoveIndex(model_name="startupcheckin", name="arena_start_slot_id_66d09c_idx"),
        migrations.RenameField(model_name="startupcheckin", old_name="queue_status", new_name="status"),
        migrations.AlterField(
            model_name="startupcheckin",
            name="status",
            field=models.CharField(
                choices=[("waiting", "WAITING"), ("round_1", "ROUND_1"), ("round_2", "ROUND_2"),
                         ("completed", "COMPLETED"), ("exited", "EXITED")],
                default="waiting", max_length=20),
        ),
        migrations.AddIndex(
            model_name="startupcheckin",
            index=models.Index(fields=["slot", "status", "queue_key"], name="checkin_slot_status_idx"),
        ),
        migrations.RemoveField(model_name="startupcheckin", name="called_for_table"),
        migrations.RemoveField(model_name="startupcheckin", name="called_at"),
        migrations.RemoveField(model_name="startupcheckin", name="called_by"),
    ]
