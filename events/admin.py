from django.contrib import admin

from .models import Event, EventDay, EventSlot, Sector, Table

for m in (Event, EventDay, EventSlot, Sector, Table):
    admin.site.register(m)
