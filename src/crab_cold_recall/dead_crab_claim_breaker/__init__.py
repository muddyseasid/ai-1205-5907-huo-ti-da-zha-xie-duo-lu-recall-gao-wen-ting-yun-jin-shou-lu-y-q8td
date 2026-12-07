"""M8: Lane-scoped dead-crab claim circuit breaker and fulfillment recovery advisor.

Integrates dead-crab compensation claim signals into the live-crab recall
interface:

* per-``(lake, city)`` lane claim aggregation with Beta shrinkage + Wilson
  bounds so sparse lanes do not false-stop and pooled dilution cannot hide a
  hot lane;
* threshold exceedance publishes ``circuit_open_routes`` through the M6 WAL
  optimistic-lock policy store and config_hash broadcast;
* M4 applies P5 only to open lanes, so concurrent recalls stop only affected
  routes while healthy short-haul lanes remain shippable;
* the recovery advisor turns all-blocked outcomes into concrete reschedule
  times (half-open window release) and gate-verified alternative specs.
"""

from crab_cold_recall.dead_crab_claim_breaker.contracts import (
    AlternativeSpec,
    FulfillmentRemedy,
    RemedyAction,
    RescheduleOption,
    RouteCircuitParams,
    RouteCircuitReport,
    RouteClaimSample,
    RouteRiskAssessment,
)
from crab_cold_recall.dead_crab_claim_breaker.remedy_advisor import build_fulfillment_remedy
from crab_cold_recall.dead_crab_claim_breaker.risk_model import (
    assess_route,
    assess_routes,
    evaluate_route_claim,
    pooled_claim_rate,
    shrunk_claim_rate,
    wilson_interval,
)
from crab_cold_recall.dead_crab_claim_breaker.service import DeadCrabClaimBreakerService
from crab_cold_recall.core.time_utils import (
    InvalidEvaluationTimeError,
    InvalidEvalTimeError,
    InvalidTimestampError,
)

# Descriptive aliases for callers that prefer the "circuit breaker" naming.
RouteCircuitBreakerService = DeadCrabClaimBreakerService
ClaimCircuitBreakerService = DeadCrabClaimBreakerService
DeadCrabClaimCircuitService = DeadCrabClaimBreakerService
build_recovery_advice = build_fulfillment_remedy
suggest_fulfillment_remedy = build_fulfillment_remedy

__all__ = [
    "AlternativeSpec",
    "DeadCrabClaimBreakerService",
    "RouteCircuitBreakerService",
    "ClaimCircuitBreakerService",
    "DeadCrabClaimCircuitService",
    "FulfillmentRemedy",
    "InvalidEvaluationTimeError",
    "InvalidEvalTimeError",
    "InvalidTimestampError",
    "RemedyAction",
    "RescheduleOption",
    "RouteCircuitParams",
    "RouteCircuitReport",
    "RouteClaimSample",
    "RouteRiskAssessment",
    "assess_route",
    "assess_routes",
    "build_fulfillment_remedy",
    "build_recovery_advice",
    "evaluate_route_claim",
    "pooled_claim_rate",
    "shrunk_claim_rate",
    "suggest_fulfillment_remedy",
    "wilson_interval",
]
