from django.contrib import admin

from .models import Investor, InvestorSectorPreference, Startup


class PrefInline(admin.TabularInline):
    model = InvestorSectorPreference
    extra = 0


@admin.register(Investor)
class InvestorAdmin(admin.ModelAdmin):
    list_display = ("full_name", "organization", "designation", "email")
    search_fields = ("full_name", "organization", "email")
    inlines = [PrefInline]


@admin.register(Startup)
class StartupAdmin(admin.ModelAdmin):
    list_display = ("registration_id", "name", "sector", "rounds_completed", "status")
    list_filter = ("status", "sector", "rounds_completed")
    search_fields = ("name", "registration_id")
