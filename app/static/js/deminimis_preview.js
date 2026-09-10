// Live preview for the "Apply De Minimis Exemption" checkbox on
// checker_review.html / audit_review.html / admin_edit.html. Toggling it
// asks the server for a real (but unsaved) recompute -- via
// /claims/<id>/preview-apply-deminimis, which replays the actual tax engine
// and rolls back -- and patches the Computation card (claims/_tax_breakdown.html)
// with the result, so reviewers see the effect immediately instead of only
// after Save. Deliberately does NOT reimplement the ceiling/pool math here;
// see the route's own docstring for why.
(function () {
  "use strict";

  function formatMoney(num) {
    return (num || 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function parseMoney(text) {
    var n = parseFloat((text || "").replace(/,/g, ""));
    return isNaN(n) ? null : n;
  }

  function setCell(prefix, name, value) {
    var el = document.getElementById(prefix + name);
    if (el) el.textContent = formatMoney(value);
  }

  function applyPreview(claimId, snapshot) {
    var prefix = "bd" + claimId;
    var taxAmount = snapshot.tax_amount || 0;

    setCell(prefix, "Tax1", taxAmount);
    setCell(prefix, "Tax2", taxAmount);
    setCell(prefix, "ClaimedAmount2", (snapshot.nontaxable_portion || 0) + (snapshot.taxable_portion || 0));
    setCell(prefix, "NonTaxable", snapshot.nontaxable_portion);
    setCell(prefix, "Taxable", snapshot.taxable_portion);
    setCell(prefix, "Excess", snapshot.excess_over_ceiling);
    setCell(prefix, "Reimbursable", snapshot.net_reimbursable);

    // Remaining After Claim isn't returned directly -- it's Remaining
    // Ceiling minus the Claim/Reimbursable row minus Tax (see
    // _tax_breakdown.html's bd_remaining_after), and only Tax actually
    // moves when just the checkbox is toggled -- so recompute it from the
    // two cells already on the page instead of guessing at the formula
    // twice.
    var remainingAfterEl = document.getElementById(prefix + "RemainingAfter");
    var ceiling = parseMoney((document.getElementById(prefix + "CeilingBefore") || {}).textContent);
    var row2 = parseMoney((document.getElementById(prefix + "Row2Value") || {}).textContent);
    if (remainingAfterEl && ceiling !== null && row2 !== null) {
      remainingAfterEl.textContent = formatMoney(ceiling - row2 - taxAmount);
    }
  }

  function wireToggle(checkbox) {
    checkbox.addEventListener("change", function () {
      var claimId = checkbox.getAttribute("data-claim-id");
      if (!claimId) return;
      checkbox.disabled = true;
      fetch("/claims/" + claimId + "/preview-apply-deminimis", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ apply_deminimis: checkbox.checked }),
      })
        .then(function (resp) { return resp.json(); })
        .then(function (data) {
          if (data && !data.error) applyPreview(claimId, data);
        })
        .catch(function () {
          // Best-effort preview only -- Save still recomputes authoritatively
          // either way, so a failed preview isn't worth surfacing an error for.
        })
        .finally(function () { checkbox.disabled = false; });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var toggles = document.querySelectorAll(".claim-apply-deminimis-toggle");
    Array.prototype.forEach.call(toggles, wireToggle);
  });
})();
