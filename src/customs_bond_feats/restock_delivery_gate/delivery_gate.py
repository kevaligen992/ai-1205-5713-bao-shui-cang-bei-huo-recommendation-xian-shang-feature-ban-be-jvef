"""Delivery gating predicates and per-frame caliber isolation for cut-off packing.

The gate decides, frame by frame, whether a restock feature frame may be delivered
before every customs port has finished preparing its new-version baseline:

* a frame is deliverable only when its target schema version has a *serving* contract,
  a matching baseline under that exact ``schema_hash``, and a baseline record which is
  actually effective at the frame's event instant;
* the tariff version and the port baseline version used inside one frame are recorded
  together and re-checked, so a frame can never mix a new tariff with an old baseline
  (or vice versa) even when old and new batches run concurrently;
* the frame's own content digest is recomputed from the assembled vector, which makes
  a delivered frame reproducible after rollback and restart.
"""

from __future__ import annotations

from customs_bond_feats.port_baseline_fallback.contracts import PortCategoryBaseline
from customs_bond_feats.port_baseline_fallback.port_imputer import is_baseline_active_at


def baseline_caliber_ready(
    baselines: list[PortCategoryBaseline],
    schema_hash: str,
    port_code: str,
    category_code: str,
    event_ts: str,
) -> tuple[bool, str]:
    """Return whether a schema-bound baseline exists and is effective for this frame.

    A baseline is *ready* only when its record carries the same ``schema_hash`` as the
    target tariff contract and its half-open window covers ``event_ts``. Catches the
    two failure modes which must block delivery: missing new-version baseline, and the
    silent fallback to a network prior caused by a still-old baseline window.
    """
    matching = [
        b
        for b in baselines
        if b.schema_hash == schema_hash and b.port_code == port_code and b.category_code == category_code
    ]
    if not matching:
        return False, "BASELINE_NOT_REGISTERED_FOR_SCHEMA"
    active = [b for b in matching if is_baseline_active_at(b, event_ts) and b.sample_count > 0]
    if not active:
        return False, "BASELINE_NOT_EFFECTIVE_AT_EVENT"
    return True, "BASELINE_READY"


def caliber_is_consistent(
    tariff_schema_hash: str,
    baseline_schema_hash: str,
    decision_schema_hash: str,
) -> bool:
    """A delivered frame must use one tariff hash and one baseline hash, all equal."""
    return tariff_schema_hash == baseline_schema_hash == decision_schema_hash


def frame_terms_match(record_terms: dict[str, str], frame_terms: dict[str, str]) -> bool:
    """Compare the schema/baseline terms stamped on a stored record against recomputed ones."""
    return all(record_terms.get(key) == frame_terms.get(key) for key in record_terms)
