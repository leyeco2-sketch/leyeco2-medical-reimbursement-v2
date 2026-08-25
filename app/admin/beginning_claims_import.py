"""One-time bulk import: turns pre-system-migration Excel/CSV totals (one
row per employee per benefit type, no per-claim detail) into real Claim
records, each dated as of a single cutover date and immediately PAID/locked
-- see admin.import_beginning_claims in routes.py for the two-step
preview/confirm flow this supports.

Expected columns (case-insensitive, in any order): Surname, First Name,
Middle Initial (optional), Benefit Type, Amount. Benefit Type accepts
either the internal value (e.g. "optical") or its display label (e.g.
"Optical Benefit").
"""
import csv
import io

import openpyxl

from app.models import BenefitType, Claim, ClaimStatus, Employee

REQUIRED_COLUMNS = ["surname", "first name", "benefit type", "amount"]

_BENEFIT_TYPE_BY_LABEL = {label.strip().lower(): value for value, label in BenefitType.choices()}
_BENEFIT_TYPE_VALUES = {bt.value for bt in BenefitType}


def normalize_benefit_type(raw):
    if not raw:
        return None
    key = raw.strip().lower()
    if key in _BENEFIT_TYPE_VALUES:
        return key
    return _BENEFIT_TYPE_BY_LABEL.get(key)


class ImportRow:
    def __init__(self, line_no, raw):
        self.line_no = line_no
        self.raw = raw
        self.employee = None
        self.benefit_type = None
        self.amount = None
        self.errors = []
        self.warning = None

    @property
    def is_valid(self):
        return not self.errors and self.warning is None


def _read_rows(file_storage):
    """Yields (line_no, dict-of-lowercased-header-to-cell-value) for either
    a .csv or .xlsx upload."""
    filename = (file_storage.filename or "").lower()
    if filename.endswith(".xlsx"):
        wb = openpyxl.load_workbook(file_storage.stream, read_only=True, data_only=True)
        ws = wb.active
        rows = ws.iter_rows(values_only=True)
        header = [str(h or "").strip().lower() for h in next(rows)]
        for i, row in enumerate(rows, start=2):
            if all(cell is None or str(cell).strip() == "" for cell in row):
                continue
            yield i, dict(zip(header, row))
    else:
        text = io.TextIOWrapper(file_storage.stream, encoding="utf-8-sig", errors="replace")
        reader = csv.DictReader(text)
        header = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
        reader.fieldnames = header
        for i, row in enumerate(reader, start=2):
            if all((v or "").strip() == "" for v in row.values()):
                continue
            yield i, row


def parse_and_validate(file_storage, claim_year):
    """Returns (rows, missing_columns). rows is a list of ImportRow, one per
    non-blank data row, each already checked for a matching active employee,
    a recognized benefit type, a positive amount, and an existing claim for
    that employee/type/year (flagged as a warning, excluded from import --
    this is what makes re-uploading the same file after fixing a few rows
    safe: already-imported rows are skipped, not duplicated)."""
    first_pass = list(_read_rows(file_storage))
    if not first_pass:
        return [], []
    header = set(first_pass[0][1].keys())
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        return [], missing

    rows = []
    for line_no, raw in first_pass:
        row = ImportRow(line_no, raw)

        surname = str(raw.get("surname") or "").strip().upper()
        first_name = str(raw.get("first name") or "").strip().upper()
        middle_initial = str(raw.get("middle initial") or "").strip().upper()
        if not surname or not first_name:
            row.errors.append("Missing surname or first name.")
        else:
            matches = Employee.query.filter(
                Employee.retired_at.is_(None),
                Employee.surname == surname,
                Employee.first_name == first_name,
            ).all()
            if middle_initial:
                matches = [
                    e for e in matches
                    if (e.middle_initial or "").rstrip(".").upper() == middle_initial.rstrip(".")
                ]
            if not matches:
                row.errors.append(f"No active employee found matching '{surname}, {first_name} {middle_initial}'.")
            elif len(matches) > 1:
                row.errors.append(
                    f"'{surname}, {first_name} {middle_initial}' matches {len(matches)} active employees -- "
                    "add a Middle Initial column to disambiguate."
                )
            else:
                row.employee = matches[0]

        bt = normalize_benefit_type(str(raw.get("benefit type") or ""))
        if not bt:
            row.errors.append(f"Unrecognized Benefit Type '{raw.get('benefit type')}'.")
        else:
            row.benefit_type = bt

        amount_raw = str(raw.get("amount") or "").strip().replace(",", "")
        try:
            amount = float(amount_raw)
        except ValueError:
            amount = None
        if amount is None or amount <= 0:
            row.errors.append(f"Invalid Amount '{raw.get('amount')}'.")
        else:
            row.amount = amount

        if row.employee and row.benefit_type and not row.errors:
            existing = Claim.query.filter(
                Claim.employee_id == row.employee.id,
                Claim.benefit_type == row.benefit_type,
                Claim.claim_year == claim_year,
                Claim.status != ClaimStatus.CANCELLED.value,
            ).first()
            if existing:
                row.warning = (
                    f"A claim already exists for {row.employee.full_name} / "
                    f"{dict(BenefitType.choices())[row.benefit_type]} / {claim_year} (#{existing.id}) -- skipped."
                )

        rows.append(row)

    return rows, []
