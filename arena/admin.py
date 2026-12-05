from django.contrib import admin

from .models import ActivityLog, InvestorCheckIn, MentorshipSession, OrganizerAssignment, StartupCheckIn, TableAttention


@admin.register(MentorshipSession)
class SessionAdmin(admin.ModelAdmin):
    list_display = ("id", "startup", "investor", "table", "slot", "round_number", "status", "started_at", "ended_at")
    list_filter = ("status", "slot", "round_number")
    search_fields = ("startup__name", "investor__full_name")


@admin.register(ActivityLog)
class ActivityAdmin(admin.ModelAdmin):
    list_display = ("created_at", "action", "actor", "message")
    list_filter = ("action",)
    search_fields = ("message",)


for m in (InvestorCheckIn, OrganizerAssignment, StartupCheckIn, TableAttention):
    admin.site.register(m)
