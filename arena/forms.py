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
        fields = ["name", "session_minutes", "extension_minutes", "tables_per_organizer",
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
        fields = ["registration_id", "name", "sector", "assigned_day", "contact_name", "email", "phone", "registered_at"]
        widgets = {"registered_at": forms.DateTimeInput(attrs={"type": "datetime-local"})}

    cofounders_text = forms.CharField(
        label="Co-founders", required=False, widget=forms.Textarea(attrs={"rows": 3}),
        help_text="One per line: name, email, phone")

    event = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cofounders_text"].initial = "\n".join(
            ", ".join(x for x in (p.get("name", ""), p.get("email", ""), p.get("phone", "")) if x)
            for p in (self.instance.cofounders or []))

    def clean_cofounders_text(self):
        people = []
        for line in self.cleaned_data["cofounders_text"].splitlines():
            parts = [x.strip() for x in line.split(",") if x.strip()]
            if not parts:
                continue
            p = {"name": "", "email": "", "phone": ""}
            for x in parts:
                if "@" in x and not p["email"]:
                    p["email"] = x.lower()
                elif sum(c.isdigit() for c in x) >= 6 and not p["phone"]:
                    p["phone"] = x
                elif not p["name"]:
                    p["name"] = x
            people.append(p)
        return people

    def save(self, commit=True):
        self.instance.cofounders = self.cleaned_data.get("cofounders_text", [])
        return super().save(commit)

    def clean_registration_id(self):
        reg = self.cleaned_data["registration_id"].strip()
        if self.event and Startup.objects.filter(event=self.event, registration_id__iexact=reg).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("Another startup already has this registration ID.")
        return reg


def generate_password():
    """A random temporary password that is easy to read out (no 0/O, 1/l/I)."""
    import secrets
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(12))
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"


class StaffUserForm(BootstrapMixin, forms.ModelForm):
    generate = forms.BooleanField(required=False, initial=True, label="Generate a temporary password for me",
                                  help_text="It is shown once after saving. Give it to the person.")
    password = forms.CharField(widget=forms.PasswordInput, required=False, label="Or set the password yourself",
                               help_text="Leave both empty to keep the current password.")

    class Meta:
        model = get_user_model()
        fields = ["first_name", "last_name", "username", "role", "phone", "is_active", "must_change_password"]
        labels = {"first_name": "First name", "last_name": "Last name", "is_active": "Account active (can log in)",
                  "must_change_password": "Must change password at next login"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["generate"].initial = False
            self.fields["generate"].label = "Reset: generate a new temporary password"
        else:
            self.fields["must_change_password"].initial = True
            self.fields["role"].initial = "organizer"
        self.generated_password = None

    def clean(self):
        data = super().clean()
        pw = data.get("password")
        if not self.instance.pk and not pw and not data.get("generate"):
            raise forms.ValidationError("Generate a temporary password or set one for the new account.")
        if pw:
            from django.contrib.auth.password_validation import validate_password
            try:
                validate_password(pw, self.instance)
            except forms.ValidationError as e:
                self.add_error("password", e)
        return data

    def save(self, commit=True):
        user = super().save(commit=False)
        if self.cleaned_data.get("password"):
            user.set_password(self.cleaned_data["password"])
        elif self.cleaned_data.get("generate"):
            self.generated_password = generate_password()
            user.set_password(self.generated_password)
            user.must_change_password = True
        if commit:
            user.save()
        return user


class ImportForm(forms.Form):
    file = forms.FileField(widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".csv,.xlsx"}))
    skip_invalid = forms.BooleanField(required=False, label="Import valid rows and skip invalid ones",
                                      widget=forms.CheckboxInput(attrs={"class": "form-check-input"}))
