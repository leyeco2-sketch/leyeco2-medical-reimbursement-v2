import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.tax import compute_tax_for_employee_year


@dataclass
class FakeClaim:
    id: int
    benefit_type: str
    amount_claimed: float
    prepared_at: datetime


@dataclass
class FakeConfig:
    optical_ceiling: float
    dental_ceiling: float
    shared_medical_hospital_hmo_ceiling: float
    deminimis_pool_ceiling: float


def make_claims(spec, start=None):
    start = start or datetime(2026, 1, 1)
    claims = []
    for i, (benefit_type, amount) in enumerate(spec):
        claims.append(FakeClaim(id=i + 1, benefit_type=benefit_type, amount_claimed=amount,
                                 prepared_at=start + timedelta(days=i)))
    return claims


def test_worked_example_from_plan():
    # Medical Allowance has no reimbursement ceiling of its own -- only
    # Medical, Hospital, and HMO Premium share the 50k tax-inclusive ceiling.
    config = FakeConfig(
        optical_ceiling=3000,
        dental_ceiling=3000,
        shared_medical_hospital_hmo_ceiling=50000,
        deminimis_pool_ceiling=90000,
    )
    claims = make_claims([
        ("medical_allowance", 20000),
        ("optical", 3500),
        ("dental", 3000),
        ("medical", 40000),
        ("hospital", 15000),
        ("hmo_premium", 20000),
    ])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    ma = results[1]
    assert ma["allowable_claim"] == 20000  # no ceiling of its own
    assert ma["net_reimbursable"] == 20000

    optical = results[2]
    assert optical["allowable_claim"] == 3000  # capped at its own ceiling
    assert optical["excess_over_ceiling"] == 500
    assert optical["tax_amount"] == 0
    assert optical["net_reimbursable"] == 3000

    dental = results[3]
    assert dental["allowable_claim"] == 3000
    assert dental["net_reimbursable"] == 3000

    # Medical's 40000 amount_claimed (already grossed up net*(1+rate) at
    # entry -- see compute_gross_benefit) is charged to the shared ceiling
    # at its full raw figure in POSTING order -- the ceiling pass doesn't
    # know yet how much of it the pool will end up sparing tax on. That's
    # what "ceiling_consumed" reflects; only after that, unwound to net
    # (40000/1.20=33333.33), does the pool spare it entirely here.
    medical = results[4]
    assert medical["ceiling_consumed"] == 40000
    assert medical["allowable_claim"] == 33333.33
    assert medical["net_reimbursable"] == 33333.33
    assert medical["tax_amount"] == 0  # pool still covers it fully -- no markup owed

    hospital = results[5]
    # Shared ceiling has 50000-40000=10000 left (posting order: medical's
    # full raw 40000 already locked in ahead of it) -- hospital's 15000 is
    # capped there, then unwound: 10000/1.20 = 8333.33 net.
    assert hospital["ceiling_consumed"] == 10000
    assert hospital["allowable_claim"] == 8333.33
    assert hospital["excess_over_ceiling"] == 5000  # 15000 - 10000 capped-gross
    assert hospital["net_reimbursable"] == 8333.33

    hmo = results[6]
    # Shared ceiling is fully exhausted by posting order (50000-40000-10000=0)
    # before HMO's turn -- it gets nothing, even though the pool math above
    # shows medical/hospital ended up largely non-taxable.
    assert hmo["ceiling_consumed"] == 0
    assert hmo["allowable_claim"] == 0
    assert hmo["net_reimbursable"] == 0

    summary = results["_summary"]
    # pool used: 20000 + 3000 + 3000 + 33333.33 (medical, net) + 8333.33 (hospital, net) + 0 (hmo exempt)
    assert summary["deminimis_pool_remaining"] == 22333.34


def test_pool_exhaustion_creates_taxable_portion():
    config = FakeConfig(
        optical_ceiling=10000,
        dental_ceiling=10000,
        shared_medical_hospital_hmo_ceiling=100000,
        deminimis_pool_ceiling=25000,
    )
    claims = make_claims([
        ("medical_allowance", 20000),
        ("medical", 10000),
    ])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    ma = results[1]
    assert ma["nontaxable_portion"] == 20000
    assert ma["taxable_portion"] == 0

    medical = results[2]
    # 10000 amount_claimed unwinds to net 8333.33; pool has 5000 left ->
    # 5000 nontaxable, 3333.33 taxable, tax = 3333.33 * 20% = 666.67.
    assert medical["nontaxable_portion"] == 5000
    assert medical["taxable_portion"] == 3333.33
    assert medical["tax_amount"] == 666.67
    assert medical["net_reimbursable"] == 8333.33
    assert medical["allowable_claim"] == 9000  # 8333.33 net + 666.67 re-applied tax

    assert results["_summary"]["deminimis_pool_remaining"] == 0


def test_priority_order_independent_of_submission_order():
    """HMO submitted before Medical Allowance should still be processed after it
    in the priority waterfall (medical allowance is priority 1, hmo is priority 6)."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=100000,
        deminimis_pool_ceiling=15000,
    )
    claims = make_claims([
        ("hmo_premium", 10000),
        ("medical_allowance", 15000),
    ])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    ma = results[2]
    assert ma["nontaxable_portion"] == 15000  # medical allowance gets first crack at the pool

    hmo = results[1]
    assert hmo["nontaxable_portion"] == 0
    assert hmo["taxable_portion"] == 10000
    # HMO's claimed amount is tax-exclusive: tax is a straight rate% markup
    # added on top (10000 * 0.20 = 2000), net pay is exactly the claim.
    assert hmo["tax_amount"] == 2000
    assert hmo["net_reimbursable"] == 10000


def test_ceiling_locked_by_posting_order_not_benefit_priority():
    """A lower-priority claim (HMO) posted FIRST must keep its full ceiling
    allocation even when a higher-priority claim (Medical) is posted after
    it -- the ceiling is consumed strictly in posting order, unlike the
    de-minimis pool, which stays in benefit-type priority order. Regression
    test for the bug where a submitted Hospital claim silently displaced an
    already-posted HMO claim's ceiling room just because Hospital outranks
    HMO in the priority waterfall."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=20000,
        deminimis_pool_ceiling=100000,
    )
    claims = make_claims([("hmo_premium", 10000), ("medical", 15000)])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    hmo = results[1]  # posted first
    # Unaffected by the medical claim posted after it, even though medical
    # outranks HMO in benefit-type priority.
    assert hmo["ceiling_consumed"] == 12000  # 10000 * 1.20, uncapped
    assert hmo["net_reimbursable"] == 10000
    assert hmo["tax_amount"] == 2000

    medical = results[2]  # posted second, only gets what's left
    assert medical["ceiling_consumed"] == 8000  # 20000 - 12000 already spoken for
    assert medical["allowable_claim"] == 6666.67  # 8000 / 1.20
    assert medical["excess_over_ceiling"] == 7000  # 15000 - 8000 capped-gross


def test_shared_ceiling_caps_across_medical_hospital_hmo_combined():
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=20000,
        deminimis_pool_ceiling=100000,
    )
    claims = make_claims([
        ("medical", 15000),
        ("hospital", 10000),
        ("hmo_premium", 5000),
    ])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    # Ceiling consumption is locked in by POSTING order at each claim's own
    # raw (already-grossed) amount_claimed -- medical posts first, using
    # 15000 of the 20000 shared ceiling outright.
    assert results[1]["ceiling_consumed"] == 15000
    assert results[1]["allowable_claim"] == 12500  # 15000 unwound net (pool covers it fully)
    # Shared ceiling has 20000-15000=5000 left; hospital's 10000 gross is
    # capped there, then unwound: 5000/1.20 = 4166.67 net.
    assert results[2]["ceiling_consumed"] == 5000
    assert results[2]["allowable_claim"] == 4166.67
    assert results[2]["excess_over_ceiling"] == 5000  # 10000 gross - 5000 capped-gross
    # Shared ceiling is fully exhausted (20000-15000-5000=0) before hmo's turn.
    assert results[3]["ceiling_consumed"] == 0
    assert results[3]["allowable_claim"] == 0


def test_hmo_premium_exempt_from_deminimis_pool():
    """HMO Premium never draws on the de-minimis pool -- its whole allowable
    amount is always taxable, even when the pool is untouched and would
    otherwise easily cover it."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=50000,
        deminimis_pool_ceiling=90000,
    )
    claims = make_claims([("hmo_premium", 5000)])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    hmo = results[1]
    assert hmo["allowable_claim"] == 5000
    assert hmo["nontaxable_portion"] == 0
    assert hmo["taxable_portion"] == 5000
    # Tax-exclusive gross-up: tax = 5000 * 0.20 = 1000, net = the claim itself.
    assert hmo["tax_amount"] == 1000
    assert hmo["net_reimbursable"] == 5000
    assert results["_summary"]["deminimis_pool_remaining"] == 90000  # untouched
    # The shared ceiling is charged the grossed-up total (5000 * 1.20 = 6000),
    # not just the net claim (5000).
    assert results["_summary"]["shared_used"] == 6000


def test_hmo_premium_ceiling_charged_the_grossed_up_amount():
    """The shared ceiling deduction for an HMO Premium claim is the
    grossed-up total (net claim + its gross-up tax), not the raw net claim."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=100000,
        deminimis_pool_ceiling=100000,
    )
    claims = make_claims([("hmo_premium", 15000)])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    hmo = results[1]
    assert hmo["net_reimbursable"] == 15000
    assert hmo["tax_amount"] == 3000  # 15000 * 0.20
    assert hmo["allowable_claim"] == 15000  # reported in net terms, same units as gross_claimed
    assert hmo["ceiling_consumed"] == 18000  # 15000 * 1.20 -- what's actually deducted from the shared ceiling
    assert results["_summary"]["shared_used"] == 18000


def test_hmo_premium_capped_when_grossed_up_exceeds_remaining_ceiling():
    """When the grossed-up total would exceed the remaining shared ceiling,
    the ceiling deduction is capped at what's left, and the net amount
    actually payable is backed out of that capped, grossed-up budget --
    not simply the raw claim capped at the ceiling."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=10000,
        deminimis_pool_ceiling=100000,
    )
    claims = make_claims([("hmo_premium", 15000)])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    hmo = results[1]
    # Only 10000 of shared ceiling is available at all -- that's the cap on
    # the grossed-up total, not on the raw 15000 claim.
    assert hmo["ceiling_consumed"] == 10000
    assert results["_summary"]["shared_used"] == 10000
    # Net/tax are backed out of that capped 10000 budget: net = 10000/1.20=8333.33, tax = 10000-8333.33=1666.67.
    assert hmo["net_reimbursable"] == 8333.33
    assert hmo["tax_amount"] == 1666.67
    assert hmo["allowable_claim"] == 8333.33  # only 8333.33 of the 15000 net claim is actually honored
    assert hmo["excess_over_ceiling"] == 6666.67  # 15000 - 8333.33
