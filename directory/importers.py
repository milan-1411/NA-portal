"""Bulk CSV / Excel import for investors and startups.

Rows are validated first. Nothing is written unless every row is valid, or the admin chooses to
skip the invalid rows. Existing records are matched (startups by registration ID; investors by
email, otherwise name + organization) and updated rather than duplicated. On an update, a blank
cell never wipes a value already in the directory, so a second file can fill in missing details.

The E-Summit export formats are accepted as they are:
- startup registration export (id, startup_name, sector, email, contact_number, user_name, ...)
- investor confirmation form (Timestamp, Email Address, Full Name, Contact Number, slots, ...)
Column headers are matched case-insensitively, and "_" counts as a space.
"""
import csv
import io
import re
from dataclasses import dataclass, field
from datetime import datetime

from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook

from events.models import Sector

from .models import Investor, InvestorSectorPreference, Startup

INVESTOR_COLUMNS = {
    "full_name": ["full name", "name", "investor name", "mentor name"],
    "designation": ["designation", "title", "role"],
    "organization": ["organization", "organisation", "company", "firm", "fund"],
    "email": ["email", "email address", "e-mail"],
    "phone": ["phone", "mobile", "phone number", "contact number"],
    "pref1": ["first sector preference", "sector preference 1", "preference 1", "pref1", "sector 1"],
    "pref2": ["second sector preference", "sector preference 2", "preference 2", "pref2", "sector 2"],
    "pref3": ["third sector preference", "sector preference 3", "preference 3", "pref3", "sector 3"],
    "slots": ["slots", "slots attending", "which slot will you be attending?"],
    "notes": ["notes", "remarks", "anything else we should know? (special requests, accompanying team member, etc.)"],
}
INVESTOR_IGNORE = {"timestamp"}

STARTUP_COLUMNS = {
    "registration_id": ["registration id", "reg id", "registration number", "id", "startup id"],
    "name": ["startup name", "name", "company name"],
    "sector": ["sector", "industry", "category"],
    "contact_name": ["contact name", "founder", "contact person", "founder name", "user name"],
    "email": ["email", "email address", "contact email"],
    "phone": ["phone", "mobile", "contact number"],
    "registered_at": ["registration time", "registered at", "registration date", "date created", "timestamp"],
    "assigned_day": ["day", "assigned day", "allocated day", "event day", "allotted day"],
}
# Export columns that are internal to the registration site and not useful at the event.
STARTUP_IGNORE = {"user", "date updated", "registration mail status", "cofounders"}
# Co-founder columns such as "cofounder_1_name", "Co-founder 2 Email", "cofounder 3 contact".
COFOUNDER_COL = re.compile(r"^co ?founder ?(\d+) ?(name|email|contact|phone|mobile)$")


def _cofounders(row):
    """Co-founders from numbered columns, in order; returns (list, the columns used)."""
    people, used = {}, set()
    for k, v in row.items():
        m = COFOUNDER_COL.match((k or "").replace("-", " ").replace("  ", " "))
        if not m:
            continue
        used.add(k)
        field = {"contact": "phone", "mobile": "phone"}.get(m.group(2), m.group(2))
        value = " ".join(str(v).split())
        if field == "phone" and value.endswith(".0"):
            value = value[:-2]
        if field == "email":
            value = value.lower()
        people.setdefault(int(m.group(1)), {"name": "", "email": "", "phone": ""})[field] = value
    return [p for _, p in sorted(people.items()) if p["name"] or p["email"] or p["phone"]], used


@dataclass
class ImportResult:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    merged: int = 0  # duplicate rows in the file merged into one record (last row wins)
    errors: list = field(default_factory=list)  # (row number, message)
    warnings: list = field(default_factory=list)  # (row number, message): imported, but needs attention
    committed: bool = False


def _header(h):
    return " ".join(str(h or "").strip().lower().replace("_", " ").split())


def read_rows(uploaded):
    """Return a list of dicts keyed by normalised header, from .csv or .xlsx."""
    name = uploaded.name.lower()
    if name.endswith((".xlsx", ".xlsm")):
        wb = load_workbook(uploaded, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        headers = [_header(h) for h in rows[0]]
        return [{headers[i]: ("" if v is None else v) for i, v in enumerate(r) if i < len(headers)} for r in rows[1:]
                if any(v not in (None, "") for v in r)]
    if name.endswith(".csv"):
        text = uploaded.read().decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        return [{_header(k): (v or "") for k, v in r.items() if k is not None} for r in reader
                if any((v or "").strip() for v in r.values() if isinstance(v, str))]
    raise ValueError("Upload a .csv or .xlsx file.")


def _pick(row, aliases, key):
    for a in [key.replace("_", " ")] + aliases:
        if a in row and str(row[a]).strip() != "":
            return row[a]
    return ""


def _extras(row, columns, ignore=()):
    known = {a for aliases in columns.values() for a in aliases} | {k.replace("_", " ") for k in columns}
    return {k: str(v).strip() for k, v in row.items() if k and k not in known and k not in ignore and str(v).strip()}


def _parse_dt(value):
    if isinstance(value, datetime):
        return timezone.make_aware(value) if timezone.is_naive(value) else value
    value = str(value).strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M", "%m/%d/%Y %H:%M:%S",
                "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return timezone.make_aware(datetime.strptime(value, fmt))
        except ValueError:
            continue
    raise ValueError(f"Unrecognised date/time '{value}'")


def _set_if_given(obj, fields):
    """Update only the fields that have a value in the file."""
    for k, val in fields.items():
        if val not in ("", None):
            setattr(obj, k, val)


def import_investors(event, uploaded, skip_invalid=False):
    res = ImportResult()
    rows = read_rows(uploaded)
    sectors = list(Sector.objects.all())
    sector_names = ", ".join(s.name for s in sectors)
    parsed = {}  # key -> (row number, values, prefs, extra); a later row replaces an earlier one
    for n, row in enumerate(rows, start=2):
        v = {k: " ".join(str(_pick(row, a, k)).split()) for k, a in INVESTOR_COLUMNS.items()}
        v["email"] = v["email"].lower()
        if v["phone"].endswith(".0"):
            v["phone"] = v["phone"][:-2]
        for k in ("full_name", "designation", "organization", "phone"):
            limit = Investor._meta.get_field(k).max_length
            if len(v[k]) > limit:
                v[k] = v[k][:limit - 1].rstrip() + "…"
                res.warnings.append((n, f"{k.replace('_', ' ')} was longer than {limit} characters and was shortened"))
        errs = []
        if not v["full_name"]:
            errs.append("missing name")
        prefs = []
        for k in ("pref1", "pref2", "pref3"):
            if v[k]:
                s = Sector.lookup(v[k], sectors)
                if not s:
                    errs.append(f"unknown sector '{v[k]}' (valid: {sector_names})")
                elif s in prefs:
                    errs.append(f"sector '{s}' repeated")
                else:
                    prefs.append(s)
        if errs:
            res.errors.append((n, "; ".join(errs)))
            continue
        key = v["email"].lower() or f"{v['full_name'].lower()}|{v['organization'].lower()}"
        if key in parsed:
            res.merged += 1
            old = parsed[key]
            # keep details from the earlier row where the later one left them blank
            for k in v:
                if not v[k] and old[1].get(k):
                    v[k] = old[1][k]
            prefs = prefs or old[2]
        extra = _extras(row, INVESTOR_COLUMNS, INVESTOR_IGNORE)
        if v["slots"]:
            extra["Slots attending"] = v["slots"]
        parsed[key] = (n, v, prefs, extra)
    if res.errors and not skip_invalid:
        return res
    res.skipped = len(res.errors)
    with transaction.atomic():
        for n, v, prefs, extra in parsed.values():
            inv = None
            if v["email"]:
                inv = Investor.objects.filter(event=event, email__iexact=v["email"]).first()
            if not inv:
                inv = Investor.objects.filter(event=event, full_name__iexact=v["full_name"],
                                              organization__iexact=v["organization"]).first()
            fields = dict(full_name=v["full_name"], designation=v["designation"], organization=v["organization"],
                          email=v["email"], phone=v["phone"], notes=v["notes"])
            if inv:
                _set_if_given(inv, fields)
                inv.extra = {**inv.extra, **extra}
                inv.save()
                res.updated += 1
            else:
                inv = Investor.objects.create(event=event, extra=extra, **fields)
                res.created += 1
            if prefs:
                inv.preferences.all().delete()
                InvestorSectorPreference.objects.bulk_create(
                    [InvestorSectorPreference(investor=inv, sector=s, rank=i) for i, s in enumerate(prefs, start=1)])
            missing = [label for label, ok in (("sector preferences", inv.preferences.exists()),
                                               ("designation", inv.designation), ("organization", inv.organization))
                       if not ok]
            if missing:
                res.warnings.append((n, f"{inv.full_name}: no {', '.join(missing)} yet"))
    res.committed = True
    return res


def import_startups(event, uploaded, skip_invalid=False):
    res = ImportResult()
    rows = read_rows(uploaded)
    sectors = list(Sector.objects.all())
    sector_names = ", ".join(s.name for s in sectors)
    parsed, seen, names = [], set(), {}
    for n, row in enumerate(rows, start=2):
        v = {k: _pick(row, a, k) for k, a in STARTUP_COLUMNS.items()}
        reg = str(v["registration_id"]).strip()
        if reg.endswith(".0"):  # Excel numbers
            reg = reg[:-2]
        name = " ".join(str(v["name"]).split())
        errs = []
        if not reg:
            errs.append("missing registration ID")
        if not name:
            errs.append("missing startup name")
        sector = Sector.lookup(str(v["sector"]), sectors)
        if not sector:
            errs.append(f"unknown sector '{v['sector']}' (valid: {sector_names})")
        try:
            reg_at = _parse_dt(v["registered_at"])
        except ValueError as e:
            errs.append(str(e))
            reg_at = None
        try:
            from arena.allocation import parse_day
            day = parse_day(v["assigned_day"])
        except ValueError as e:
            errs.append(str(e))
            day = None
        if reg.lower() in seen:
            errs.append("duplicate registration ID in this file")
        seen.add(reg.lower())
        if errs:
            res.errors.append((n, "; ".join(errs)))
            continue
        key = name.lower()
        if key in names:
            res.warnings.append((n, f"“{name}” is also registered as ID {names[key]}. Both were imported; "
                                    "remove one in the Startup Directory if they are the same startup."))
        names.setdefault(key, reg)
        phone = str(v["phone"]).strip()
        if phone.endswith(".0"):
            phone = phone[:-2]
        cofounders, cf_cols = _cofounders(row)
        parsed.append((reg, name, sector, str(v["contact_name"]).strip(), str(v["email"]).strip(),
                       phone, reg_at, day, cofounders, _extras(row, STARTUP_COLUMNS, STARTUP_IGNORE | cf_cols)))
    if res.errors and not skip_invalid:
        return res
    res.skipped = len(res.errors)
    with transaction.atomic():
        for reg, name, sector, contact, email, phone, reg_at, day, cofounders, extra in parsed:
            obj = Startup.objects.filter(event=event, registration_id__iexact=reg).first()
            fields = dict(name=name, sector=sector, contact_name=contact, email=email, phone=phone, registered_at=reg_at,
                          assigned_day=day)
            if obj:
                _set_if_given(obj, fields)
                obj.extra = {k: val for k, val in {**obj.extra, **extra}.items() if not COFOUNDER_COL.match(k)}
                if cofounders:  # a file without co-founder columns keeps the stored list
                    obj.cofounders = cofounders
                obj.save()
                res.updated += 1
            else:
                Startup.objects.create(event=event, registration_id=reg, extra=extra, cofounders=cofounders,
                                       **{k: val for k, val in fields.items() if val is not None})
                res.created += 1
    res.committed = True
    return res
