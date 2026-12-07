"""Small-sample-robust lane claim risk model.

The failure modes the model addresses:

* **Single lane, few samples** -- a raw rate like 2/6 (33%) is noise and would
  cause a false stop. Counts are shrunk with a Beta-Binomial empirical-Bayes
  prior anchored at the fleet-wide pooled rate (effective strength
  ``prior_strength`` shipments), and the primary trip rule requires at least
  ``min_route_shipments`` exposures plus a shrunk rate above the threshold.
* **Pooling dilutes danger** -- every lane is scored independently, so a hot
  lane contributing a small share of the fleet total is not averaged away.
  A severe localized spike can additionally trip through the *hard evidence*
  lane: ``>= min_hard_claims`` claims whose one-sided Wilson lower bound still
  sits above the claim threshold.

Only the Python standard library is used.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Sequence

from crab_cold_recall.dead_crab_claim_breaker.contracts import (
    RouteCircuitParams,
    RouteClaimSample,
    RouteRiskAssessment,
)

# Two-sided normal quantiles for common confidence levels.
_WILSON_Z: dict[float, float] = {
    0.90: 1.6448536269514722,
    0.95: 1.959963984540054,
    0.99: 2.5758293035489004,
}


def utc_now_stamp() -> str:
    """Return current UTC time as the canonical ``...Z`` stamp."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def wilson_interval(
    claims: int,
    shipments: int,
    confidence: float = 0.95,
) -> tuple[float, float]:
    """Return the Wilson score confidence interval ``(lower, upper)`` for a rate."""
    if shipments <= 0:
        return 0.0, 0.0
    z = _WILSON_Z.get(round(confidence, 4), 1.959963984540054)
    z2 = z * z
    p = min(1.0, max(0.0, claims / shipments))
    denom = 1.0 + z2 / shipments
    center = (p + z2 / (2.0 * shipments)) / denom
    margin = (z / denom) * math.sqrt(
        p * (1.0 - p) / shipments + z2 / (4.0 * shipments * shipments)
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def shrunk_claim_rate(
    claims: int,
    shipments: int,
    prior_mean: float,
    prior_strength: float,
) -> float:
    """Beta-Binomial posterior mean with a pseudo-count prior ``prior_mean * k``.

    ``k`` is the effective prior sample size (``prior_strength``). With small
    lane counts the estimate is pulled toward the fleet pooled rate; as lane
    volume grows the raw lane rate dominates.
    """
    k = max(0.0, float(prior_strength))
    mean = min(1.0, max(0.0, float(prior_mean)))
    if shipments + k <= 0:
        return mean
    return (claims + mean * k) / (shipments + k)


def pooled_claim_rate(samples: Sequence[RouteClaimSample]) -> tuple[int, int, float]:
    """Aggregate claim/shipment totals across lanes and return the pooled rate."""
    total_claims = sum(int(s.claim_count) for s in samples)
    total_shipments = sum(int(s.shipment_count) for s in samples)
    rate = total_claims / total_shipments if total_shipments > 0 else 0.0
    return total_claims, total_shipments, rate


def assess_route(
    sample: RouteClaimSample,
    params: RouteCircuitParams,
    pooled_rate: float,
    evaluated_at_utc: str = "",
) -> RouteRiskAssessment:
    """Compute the deterministic risk assessment and trip decision for one lane."""
    claims = int(sample.claim_count)
    shipments = int(sample.shipment_count)
    raw_rate = claims / shipments if shipments > 0 else 0.0
    # Anchor shrinkage at the fleet pooled rate; with no fleet history fall
    # back to the configured safety threshold (a conservative prior).
    prior_mean = pooled_rate if pooled_rate > 0.0 else params.threshold
    shrunk = shrunk_claim_rate(claims, shipments, prior_mean, params.prior_strength)
    wilson_lower, wilson_upper = wilson_interval(
        claims, shipments, confidence=params.wilson_confidence
    )

    sufficient_sample = shipments >= params.min_route_shipments
    hard_evidence = (
        claims >= params.min_hard_claims and wilson_lower > params.threshold
    )
    severe_signal = (
        claims >= params.min_hard_claims
        and shrunk >= params.threshold * params.severe_rate_multiplier
    )

    reasons: list[str] = []
    tripped = False
    decision = "CLOSED"

    if shipments <= 0:
        reasons.append("NO_SHIPMENT_EXPOSURE")
        decision = "NO_DATA"
    elif not params.enabled:
        reasons.append("ROUTE_CIRCUIT_DISABLED")
        decision = "DISABLED"
    elif hard_evidence:
        tripped = True
        decision = "OPEN_HARD_EVIDENCE"
        reasons.append("WILSON_LOWER_BOUND_ABOVE_THRESHOLD")
        reasons.append(f"CLAIMS>={params.min_hard_claims}")
    elif sufficient_sample and shrunk >= params.threshold:
        tripped = True
        decision = "OPEN_SHRUNK_RATE"
        reasons.append("SHRUNK_CLAIM_RATE_ABOVE_THRESHOLD")
        reasons.append(f"SHIPMENTS>={params.min_route_shipments}")
    elif not sufficient_sample:
        decision = "CLOSED_SMALL_SAMPLE"
        reasons.append(
            f"SHIPMENTS_BELOW_MIN_{params.min_route_shipments};_RAW_RATE_NOT_ACTIONABLE"
        )
        if severe_signal:
            reasons.append("SEVERE_RATE_BUT_INSUFFICIENT_CONFIDENCE")
    else:
        decision = "CLOSED_BELOW_THRESHOLD"
        reasons.append("SHRUNK_CLAIM_RATE_BELOW_THRESHOLD")

    if raw_rate >= params.threshold and not tripped and not sufficient_sample:
        reasons.append("RAW_RATE_SPIKE_DAMPED_BY_SHRINKAGE_AND_MIN_SAMPLE")

    return RouteRiskAssessment(
        route_key=sample.route_key,
        lake_origin=sample.lake_origin,
        dest_city=sample.dest_city,
        claim_count=claims,
        shipment_count=shipments,
        raw_claim_rate=raw_rate,
        pooled_claim_rate=pooled_rate,
        shrunk_claim_rate=shrunk,
        wilson_lower=wilson_lower,
        wilson_upper=wilson_upper,
        threshold=params.threshold,
        sufficient_sample=sufficient_sample,
        hard_evidence=hard_evidence,
        severe_signal=severe_signal,
        tripped=tripped,
        decision=decision,
        reasons=tuple(reasons),
        evaluated_at_utc=evaluated_at_utc or utc_now_stamp(),
    )


def assess_routes(
    samples: Sequence[RouteClaimSample],
    params: RouteCircuitParams,
    evaluated_at_utc: str = "",
) -> list[RouteRiskAssessment]:
    """Assess every lane sample independently against the shared pooled prior."""
    _, _, pooled_rate = pooled_claim_rate(samples)
    stamp = evaluated_at_utc or utc_now_stamp()
    return [assess_route(sample, params, pooled_rate, stamp) for sample in samples]


def evaluate_route_claim(
    claim_count: int,
    shipment_count: int,
    *,
    lake_origin: str = "UNKNOWN_LAKE",
    dest_city: str = "UNKNOWN_CITY",
    threshold: float = 0.035,
    min_route_shipments: int = 30,
    min_hard_claims: int = 5,
    prior_strength: float = 40.0,
    pooled_rate: float | None = None,
) -> RouteRiskAssessment:
    """Convenience single-lane numeric evaluation used by direct callers/tests.

    When ``pooled_rate`` is omitted the shrinkage prior is anchored at the
    configured threshold (conservative fleet baseline).
    """
    params = RouteCircuitParams(
        threshold=threshold,
        min_route_shipments=min_route_shipments,
        min_hard_claims=min_hard_claims,
        prior_strength=prior_strength,
    )
    sample = RouteClaimSample(
        lake_origin=lake_origin,
        dest_city=dest_city,
        claim_count=int(claim_count),
        shipment_count=int(shipment_count),
    )
    prior = pooled_rate if pooled_rate is not None and pooled_rate > 0 else threshold
    return assess_route(sample, params, prior)
