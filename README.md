# Medical Reimbursement System (MVP)

Flask + SQLite web app for processing employee medical/optical/dental/hospitalization/HMO
reimbursement claims across four roles: Preparer, Audit, Accounting, Admin.

## What's built (MVP)

- Login-first screen, with a Register modal (Complete Name, Position, Department, Role,
  Username, Password) that creates a `pending` account requiring Admin approval.
- Admin: approve/reject registrations; set Benefits Amounts (Optical/Dental ceilings,
  shared Medical+Hospital+HMO ceiling, de-minimis pool ceiling) per year.
- Employee Ledger: enroll employees (name, position, department, tax rate, enrollment
  date); per-employee ledger shows totals/available balance per benefit + claim history.
- Claims: Preparer submits claims with file uploads; Audit reviews/corrects (with
  mandatory reason) and approves; Accounting generates payroll batches and exports CSV;
  Admin can override any claim.
- Dashboard: employees exceeding their benefit ceiling, and totals per benefit category.
- Automated tax engine (`app/tax.py`) implementing the de-minimis pool waterfall
  confirmed with you — see `tests/test_tax.py` for the worked examples it's checked against.

## Running it locally

```bash
cd Medical_Reimbursement_Project
venv/Scripts/python.exe -m pip install -r requirements.txt   # already done once
venv/Scripts/python.exe -c "from app import create_app; from app.extensions import db; app = create_app(); app.app_context().push(); db.create_all()"
venv/Scripts/python.exe -m flask --app run.py create-admin
venv/Scripts/python.exe run.py
```

Then open `http://localhost:5000` in a browser. For co-employees on the same office
network, they can open `http://<your-pc-ip>:5000` instead (find your IP with `ipconfig`).

## Known MVP limitations (by design, see the plan for the full list)

- No password reset flow yet (Admin would need to reset via a script).
- Uploaded files are stored on local disk under `instance/uploads/` — fine for a
  local-server deployment, but won't survive a redeploy on an ephemeral cloud filesystem.
- Payroll export is a plain CSV, not wired to an external payroll system.
- Hospitalization cash-advance reconciliation is a single adjustment line, not a full
  multi-step recovery workflow.
- "Medical Allowance", "HMO Premium", and "Prior-Year" claims default to the same
  net-only tax display as Medical/Hospital, since you only specified display rules for
  Optical/Dental vs. Medical/Hospital explicitly — worth confirming this is right.

## Next steps to discuss

1. Try it out and flag anything the tax engine gets wrong versus your actual BIR rules —
   it's all centralized in `compute_tax_for_employee_year()` in `app/tax.py`, so it's a
   single place to fix.
2. Decide on the actual cloud host (Render, Railway, etc.) since you said cloud-hosted.
   I'd recommend switching from SQLite to Postgres for that deployment so claim data
   survives redeploys — happy to wire that up when you're ready (the code already uses
   SQLAlchemy, so it's a config change, not a rewrite).
3. Anything from the MVP scope cuts above you want prioritized next.
