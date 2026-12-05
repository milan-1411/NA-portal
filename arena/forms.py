from django import forms
from django.contrib.auth import get_user_model

from directory.models import Investor, Startup
from events.models import Event, EventDay, EventSlot, Sector


class BootstrapMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            w = f.widget
            if isinstance(w, forms.CheckboxInput):
                w.attrs.setdefault("class", "form-check-input")
            elif isinstance(w, forms.Select):
                w.attrs.setdefault("class", "form-select")
            else:
                w.attrs.setdefault("class", "form-control")


class EventForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Event
        fields = ["name", "session_minutes", "extension_minutes", "tables_per_organizer", "called_timeout_minutes",
                  "attention_overrun_minutes", "investor_checkin_requires_phone", "expected_startups",
                  "expected_investors"]


class DayForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = EventDay
        fields = ["label", "date", "order"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"})}


class SlotForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = EventSlot
        fields = ["day", "name", "order", "starts_at", "ends_at", "session_minutes"]
        widgets = {"starts_at": forms.TimeInput(attrs={"type": "time"}), "ends_at": forms.TimeInput(attrs={"type": "time"})}


class SectorForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Sector
        fields = ["name", "code", "aliases", "order"]


class InvestorForm(BootstrapMixin, forms.ModelForm):
    pref1 = forms.ModelChoiceField(Sector.objects.all(), label="First sector preference")
    pref2 = forms.ModelChoiceField(Sector.objects.all(), label="Second sector preference", required=False)
    pref3 = forms.ModelChoiceField(Sector.objects.all(), label="Third sector preference", required=False)

    class Meta:
        model = Investor
        fields = ["full_name", "designation", "organization", "email", "phone", "notes", "is_active"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            prefs = self.instance.ordered_preferences()
            for i, s in enumerate(prefs[:3], start=1):
                self.initial[f"pref{i}"] = s.pk

    def clean(self):
        data = super().clean()
        chosen = [data.get(k) for k in ("pref1", "pref2", "pref3") if data.get(k)]
        if len(chosen) != len(set(chosen)):
            raise forms.ValidationError("Each sector preference must be different.")
        email = data.get("email")
        if email and self.event:
            dup = Investor.objects.filter(event=self.event, email__iexact=email).exclude(pk=self.instance.pk)
            if dup.exists():
                raise forms.ValidationError(f"Another investor already uses {email}.")
        return data

    event = None


class StartupForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Startup
        fields = ["registration_id", "name", "sector", "contact_name", "email", "phone", "registered_at"]
        widgets = {"registered_at": forms.DateTimeInput(attrs={"type": "datetime-local"})}

    event = None

    def clean_registration_id(self):
        reg = self.cleaned_data["registration_id"].strip()
        if self.event and Startup.objects.filter(event=self.event, registration_id__iexact=reg).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Another startup already has this registration ID.")
        return reg


class StaffUserForm(BootstrapMixin, forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput, required=False,
                               help_text="Leave empty to keep the current password.")

    class Meta:
        model = get_user_model()
        fields = ["username", "first_name", "last_name", "role", "phone", "is_active"]

    def clean_password(self):
        pw = self.cleaned_data.get("password")
        if not self.instance.pk and not pw:
            raise forms.ValidationError("Set a password for the new account.")
        if pw:
            from django.contrib.auth.password_validation import validate_password
            validate_password(pw, self.instance)
        return pw

    def save(self, commit=True):
        user = super().save(commit=False)
        if self.cleaned_data.get("password"):
            user.set_password(self.cleaned_data["password"])
        if commit:
            user.save()
        return user


class ImportForm(forms.Form):
    file = forms.FileField(widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".csv,.xlsx"}))
    skip_invalid = forms.BooleanField(required=False, label="Import valid rows and skip invalid ones",
                                      widget=forms.CheckboxInput(attrs={"class": "form-check-input"}))
