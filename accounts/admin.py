from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .models import User


@admin.register(User)
class ArenaUserAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (("Arena", {"fields": ("role", "phone")}),)
    list_display = ("username", "first_name", "last_name", "role", "is_active")
    list_filter = ("role", "is_active")
