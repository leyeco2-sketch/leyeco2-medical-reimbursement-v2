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
    # entry -- see compute_gross_benefit) is unwound back to its net figure
    # ONCE (40000/1.20=33333.33) before splitting against ceiling and pool
    # (see _medical_hospital_split) -- no further unwind/regross round-trip
    # after that. 64000 of pool (90000-20000-3000-3000) is still available
    # when medical's turn comes, well above the 50000 ceiling, so the whole
    # net claim fits entirely within the ceiling, non-taxably -- no markup
    # owed, and the shared ceiling is charged exactly that net figure (no
    # tax to add on top).
    medical = results[4]
    assert medical["ceiling_consumed"] == 33333.33
    assert medical["allowable_claim"] == 33333.33
    assert medical["net_reimbursable"] == 33333.33
    assert medical["tax_amount"] == 0

    hospital = results[5]
    # Shared ceiling has 50000-33333.33=16666.67 left (posting order) --
    # hospital's own net claim (15000/1.20=12500) fits entirely within that
    # and within the pool too, so it also lands non-taxably, using exactly
    # its own net claim from the ceiling.
    assert hospital["ceiling_consumed"] == 12500
    assert hospital["allowable_claim"] == 12500
    assert hospital["excess_over_ceiling"] == 0
    assert hospital["net_reimbursable"] == 12500
    assert hospital["tax_amount"] == 0

    hmo = results[6]
    # Shared ceiling has 50000-33333.33-12500=4166.67 left before HMO's
    # turn -- far less than medical/hospital would have left it under the
    # old worst-case-ceiling model, precisely because they turned out to
    # need much less ceiling room than their raw amount_claimed once tax
    # (here, none) is folded in.
    assert hmo["ceiling_consumed"] == 4166.67
    assert hmo["allowable_claim"] == 3472.23
    assert hmo["net_reimbursable"] == 3472.23
    assert hmo["tax_amount"] == 694.44

    summary = results["_summary"]
    assert summary["deminimis_pool_remaining"] == 18166.67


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
    # 5000 non-taxable, 3333.33 taxable, tax = 3333.33 * 20% = 666.67. Tax
    # is ADDED on top of net_reimbursable (not backed out of it) for the
    # shared ceiling charge: ceiling_consumed/allowable_claim = 8333.33 +
    # 666.67 = 9000.
    assert medical["nontaxable_portion"] == 5000
    assert medical["taxable_portion"] == 3333.33
    assert medical["tax_amount"] == 666.67
    assert medical["net_reimbursable"] == 8333.33
    assert medical["allowable_claim"] == 9000  # 8333.33 net + 666.67 tax

    assert results["_summary"]["deminimis_pool_remaining"] == 0


def test_hmo_premium_pool_exemption_makes_order_irrelevant():
    """HMO Premium never draws on the de-minimis pool (see
    test_hmo_premium_exempt_from_deminimis_pool) -- so even though pool
    allocation is now plain chronological/posting order (no benefit-type
    priority list), an HMO claim posted BEFORE a Medical Allowance claim
    still leaves the pool fully available for Medical Allowance, since
    HMO's own turn never touches it."""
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


def test_ceiling_locked_by_posting_order():
    """A claim posted FIRST must keep its full ceiling allocation even when
    a different-type claim is posted after it -- the shared ceiling is
    consumed strictly in posting order (chronological), never by benefit
    type. Regression test for the bug where a submitted Hospital claim
    silently displaced an already-posted HMO claim's ceiling room."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=20000,
        deminimis_pool_ceiling=100000,
    )
    claims = make_claims([("hmo_premium", 10000), ("medical", 15000)])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    hmo = results[1]  # posted first
    assert hmo["ceiling_consumed"] == 12000  # 10000 * 1.20, uncapped
    assert hmo["net_reimbursable"] == 10000
    assert hmo["tax_amount"] == 2000

    medical = results[2]  # posted second, only gets what's left
    # Shared ceiling has 20000-12000=8000 left. Medical's own net claim
    # (15000/1.20=12500) exceeds that, so it's capped at 8000 -- pool
    # (100000) is nowhere near binding, so that whole capped 8000 lands
    # non-taxably.
    assert medical["ceiling_consumed"] == 8000
    assert medical["allowable_claim"] == 8000
    assert medical["net_reimbursable"] == 8000
    assert medical["tax_amount"] == 0
    assert medical["excess_over_ceiling"] == 4500  # 12500 net claim - 8000 capped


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

    # Ceiling consumption is locked in by POSTING order -- medical posts
    # first. Its own net claim (15000/1.20=12500) fits under the full 20000
    # shared ceiling, and the pool (100000) isn't binding, so it lands
    # non-taxably, using exactly 12500 of the ceiling (not the raw 15000).
    assert results[1]["ceiling_consumed"] == 12500
    assert results[1]["allowable_claim"] == 12500
    assert results[1]["net_reimbursable"] == 12500
    # Shared ceiling has 20000-12500=7500 left; hospital's own net claim
    # (10000/1.20=8333.33) exceeds that, so it's capped at 7500 (non-taxably,
    # pool still isn't binding).
    assert results[2]["ceiling_consumed"] == 7500
    assert results[2]["allowable_claim"] == 7500
    assert results[2]["excess_over_ceiling"] == 833.33  # 8333.33 net claim - 7500 capped
    # Shared ceiling is fully exhausted (20000-12500-7500=0) before hmo's turn.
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


def test_medical_hospital_split_matches_confirmed_normal_claim_example():
    """Single Medical/Hospital claim, no ceiling excess -- verified against
    the user's own worked spreadsheet example: Available Ceiling 75,000,
    Claim (net) 20,000, Non-Taxable (de-minimis) 10,000, Tax rate 25%, Tax
    2,500, Reimbursable Amount 20,000 (the full claim), Remaining Benefit
    After Claim 52,500 (= 75,000 - 20,000 - 2,500 -- the ceiling absorbs the
    reimbursement AND its tax together). The claim is entered/stored the
    way the real system records it -- amount_claimed = net * (1 + rate) =
    20000 * 1.25 = 25000 (see compute_gross_benefit) -- and this engine
    unwinds that back to the 20,000 net claim before splitting it."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=75000,
        deminimis_pool_ceiling=10000,
    )
    claims = make_claims([("hospital", 25000)])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.25)

    hospital = results[1]
    assert hospital["net_reimbursable"] == 20000
    assert hospital["nontaxable_portion"] == 10000
    assert hospital["taxable_portion"] == 10000
    assert hospital["tax_amount"] == 2500
    assert hospital["allowable_claim"] == 22500  # net + tax, together against the ceiling
    assert hospital["excess_over_ceiling"] == 0
    assert hospital["ceiling_consumed"] == 22500
    assert results["_summary"]["shared_used"] == 22500
    assert results["_summary"]["deminimis_pool_remaining"] == 0


def test_medical_hospital_split_with_ceiling_excess():
    """Claim exceeds the ceiling once tax is folded in -- the scenario
    confirmed with the user: an 85,000 (net) Hospital claim against a
    70,000 ceiling with 10,000 of de-minimis still available. g_max =
    (70000 + 0.20*10000) / 1.20 = 60,000 is the largest net claim the
    ceiling can ever fully absorb (reimbursement + tax together); the claim
    is capped there. Stored amount_claimed = 85000 * 1.20 = 102000."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=70000,
        deminimis_pool_ceiling=10000,
    )
    claims = make_claims([("hospital", 102000)])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    hospital = results[1]
    assert hospital["net_reimbursable"] == 60000
    assert hospital["nontaxable_portion"] == 10000
    assert hospital["taxable_portion"] == 50000
    assert hospital["tax_amount"] == 10000
    assert hospital["excess_over_ceiling"] == 25000  # 85000 net claim - 60000
    assert hospital["allowable_claim"] == 70000  # net + tax == the entire ceiling
    assert hospital["ceiling_consumed"] == 70000
    assert results["_summary"]["shared_used"] == 70000


def test_medical_hospital_tax_consumes_ceiling_for_later_claim():
    """A Medical/Hospital claim's tax reduces the ceiling room left for a
    LATER-posted claim, not just its reimbursement -- confirmed with the
    user. The first claim's tax (2500) is charged to the shared ceiling
    right alongside its reimbursement, so the second claim sees
    75000 - 22500 = 52500 of ceiling left, not 75000 - 20000 = 55000. Net
    claims of 20000 then 30000 are stored (per compute_gross_benefit) as
    amount_claimed 25000 and 37500 at the 25% rate used here."""
    config = FakeConfig(
        optical_ceiling=0,
        dental_ceiling=0,
        shared_medical_hospital_hmo_ceiling=75000,
        deminimis_pool_ceiling=10000,
    )
    claims = make_claims([("hospital", 25000), ("medical", 37500)])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.25)

    first = results[1]
    assert first["ceiling_consumed"] == 22500  # 20000 net + 2500 tax

    second = results[2]
    # Ceiling remaining before this claim: 75000 - 22500 = 52500. Pool is
    # already exhausted (10000 fully drawn by the first claim), so the
    # whole 30000 net claim is taxable: tax = 30000 * 0.25 = 7500, using
    # 37500 of the shared ceiling together -- well within the 52500 left.
    assert second["nontaxable_portion"] == 0
    assert second["taxable_portion"] == 30000
    assert second["tax_amount"] == 7500
    assert second["net_reimbursable"] == 30000
    assert second["ceiling_consumed"] == 37500
    assert second["excess_over_ceiling"] == 0


def test_pool_follows_posting_order_not_benefit_type_priority():
    """The de-minimis pool is drawn strictly in posting order now, with no
    benefit-type priority list -- confirmed with the user (plain
    registration/filing order, not a Medical Allowance -> Optical/Dental ->
    Medical/Hospital -> HMO waterfall). Optical posted BEFORE Medical
    Allowance gets first crack at the pool here, even though Medical
    Allowance would have outranked it under the old priority order."""
    config = FakeConfig(
        optical_ceiling=10000,
        dental_ceiling=10000,
        shared_medical_hospital_hmo_ceiling=100000,
        deminimis_pool_ceiling=5000,
    )
    claims = make_claims([
        ("optical", 3000),
        ("medical_allowance", 10000),
    ])
    results = compute_tax_for_employee_year(claims, config, tax_rate=0.20)

    optical = results[1]  # posted first
    assert optical["nontaxable_portion"] == 3000
    assert optical["taxable_portion"] == 0

    ma = results[2]  # posted second, only gets what's left
    assert ma["nontaxable_portion"] == 2000  # 5000 - 3000
    assert ma["taxable_portion"] == 8000
    assert ma["tax_amount"] == 1600  # 8000 * 0.20
