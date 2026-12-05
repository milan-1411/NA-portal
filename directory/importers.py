"""Bulk CSV / Excel import for investors and startups.

Rows are validated first. Nothing is written unless every row is valid, or
the admin chooses to skip the invalid rows. Existing records are matched
(startups by registration ID; investors by email, otherwise name + organization)
and updated rather than duplicated.
"""
import csv
import io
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
    "notes": ["notes", "remarks"],
}
STARTUP_COLUMNS = {
    "registration_id": ["registration id", "reg id", "registration number", "id", "startup id"],
    "name": ["startup name", "name", "company name"],
    "sector": ["sector", "industry", "category"],
    "contact_name": ["contact name", "founder", "contact person", "founder name"],
    "email": ["email", "email address", "contact email"],
    "phone": ["phone", "mobile", "contact number"],
    "registered_at": ["registration time", "registered at", "registration date", "timestamp"],
}


@dataclass
class ImportResult:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list = field(default_factory=list)  # (row number, message)
    committed: bool = False


def read_rows(uploaded):
    """Return a list of dicts keyed by lower-cased header, from .csv or .xlsx."""
    name = uploaded.name.lower()
    if name.endswith((".xlsx", ".xlsm")):
        wb = load_workbook(uploaded, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        headers = [str(h or "").strip().lower() for h in rows[0]]
        return [{headers[i]: ("" if v is None else v) for i, v in enumerate(r) if i < len(headers)} for r in rows[1:]
                if any(v not in (None, "") for v in r)]
    if name.endswith(".csv"):
        text = uploaded.read().decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        return [{(k or "").strip().lower(): (v or "") for k, v in r.items()} for r in reader
                if any((v or "").strip() for v in r.values())]
    raise ValueError("Upload a .csv or .xlsx file.")


def _pick(row, aliases, key):
    for a in [key.replace("_", " ")] + aliases:
        if a in row and str(row[a]).strip() != "":
            return row[a]
    return ""


def _extras(row, columns):
    known = {a for aliases in columns.values() for a in aliases} | {k.replace("_", " ") for k in columns}
    return {k: str(v) for k, v in row.items() if k and k not in known and str(v).strip()}


def _parse_dt(value):
    if isinstance(value, datetime):
        return timezone.make_aware(value) if timezone.is_naive(value) else value
    value = str(value).strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return timezone.make_aware(datetime.strptime(value, fmt))
        except ValueError:
            continue
    raise ValueError(f"Unrecognised date/time '{value}'")


def import_investors(event, uploaded, skip_invalid=False):
    res = ImportResult()
    rows = read_rows(uploaded)
    sector_names = ", ".join(Sector.objects.values_list("name", flat=True))
    parsed, seen = [], set()
    for n, row in enumerate(rows, start=2):
        v = {k: str(_pick(row, a, k)).strip() for k, a in INVESTOR_COLUMNS.items()}
        errs = []
        if not v["full_name"]:
            errs.append("missing name")
        prefs = []
        for k in ("pref1", "pref2", "pref3"):
            if v[k]:
                s = Sector.lookup(v[k])
                if not s:
                    errs.append(f"unknown sector '{v[k]}' (valid: {sector_names})")
                elif s in prefs:
                    errs.append(f"sector '{s}' repeated")
                else:
                    prefs.append(s)
        if not prefs and not errs:
            errs.append("at least one sector preference is required")
        key = v["email"].lower() or f"{v['full_name'].lower()}|{v['organization'].lower()}"
        if key in seen:
            errs.append("duplicate of an earlier row in this file")
        seen.add(key)
        if errs:
            res.errors.append((n, "; ".join(errs)))
            continue
        parsed.append((v, prefs, _extras(row, INVESTOR_COLUMNS)))
    if res.errors and not skip_invalid:
        return res
    res.skipped = len(res.errors)
    with transaction.atomic():
        for v, prefs, extra in parsed:
            inv = None
            if v["email"]:
                inv = Investor.objects.filter(event=event, email__iexact=v["email"]).first()
            if not inv:
                inv = Investor.objects.filter(event=event, full_name__iexact=v["full_name"],
                                              organization__iexact=v["organization"]).first()
            fields = dict(full_name=v["full_name"], designation=v["designation"], organization=v["organization"],
                          email=v["email"], phone=v["phone"], notes=v["notes"])
            if inv:
                for k, val in fields.items():
                    setattr(inv, k, val)
                inv.extra = {**inv.extra, **extra}
                inv.save()
                res.updated += 1
            else:
                inv = Investor.objects.create(event=event, extra=extra, **fields)
                res.created += 1
            inv.preferences.all().delete()
            InvestorSectorPreference.objects.bulk_create(
                [InvestorSectorPreference(investor=inv, sector=s, rank=i) for i, s in enumerate(prefs, start=1)])
    res.committed = True
    return res


def import_startups(event, uploaded, skip_invalid=False):
    res = ImportResult()
    rows = read_rows(uploaded)
    sector_names = ", ".join(Sector.objects.values_list("name", flat=True))
    parsed, seen = [], set()
    for n, row in enumerate(rows, start=2):
        v = {k: _pick(row, a, k) for k, a in STARTUP_COLUMNS.items()}
        reg = str(v["registration_id"]).strip()
        if reg.endswith(".0"):  # Excel numbers
            reg = reg[:-2]
        errs = []
        if not reg:
            errs.append("missing registration ID")
        if not str(v["name"]).strip():
            errs.append("missing startup name")
        sector = Sector.lookup(str(v["sector"]))
        if not sector:
            errs.append(f"unknown sector '{v['sector']}' (valid: {sector_names})")
        try:
            reg_at = _parse_dt(v["registered_at"])
        except ValueError as e:
            errs.append(str(e))
            reg_at = None
        if reg.lower() in seen:
            errs.append("duplicate registration ID in this file")
        seen.add(reg.lower())
        if errs:
            res.errors.append((n, "; ".join(errs)))
            continue
        parsed.append((reg, str(v["name"]).strip(), sector, str(v["contact_name"]).strip(), str(v["email"]).strip(),
                       str(v["phone"]).strip(), reg_at, _extras(row, STARTUP_COLUMNS)))
    if res.errors and not skip_invalid:
        return res
    res.skipped = len(res.errors)
    with transaction.atomic():
        for reg, name, sector, contact, email, phone, reg_at, extra in parsed:
            obj = Startup.objects.filter(event=event, registration_id__iexact=reg).first()
            fields = dict(name=name, sector=sector, contact_name=contact, email=email, phone=phone)
            if reg_at:
                fields["registered_at"] = reg_at
            if obj:
                for k, val in fields.items():
                    setattr(obj, k, val)
                obj.extra = {**obj.extra, **extra}
                obj.save()
                res.updated += 1
            else:
                Startup.objects.create(event=event, registration_id=reg, extra=extra, **fields)
                res.created += 1
    res.committed = True
    return res
