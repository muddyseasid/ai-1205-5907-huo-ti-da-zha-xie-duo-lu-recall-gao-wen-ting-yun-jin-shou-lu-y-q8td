"""Compatibility alias package for :mod:`crab_cold_recall.dead_crab_claim_breaker`.

The lane-scoped dead-crab claim circuit breaker is the M8 subsystem; this
package re-exports the same contracts, risk model, store, advisor, and service
under the shorter ``claim_circuit_breaker`` name so callers/tests can import
either path.
"""

from __future__ import annotations

import importlib
import sys

_BASE = "crab_cold_recall.dead_crab_claim_breaker"

# Alias every concrete submodule so ``from ...claim_circuit_breaker.contracts
# import ...`` resolves to the canonical implementation.
for _submodule in ("contracts", "risk_model", "claim_store", "remedy_advisor", "service"):
    sys.modules[f"crab_cold_recall.claim_circuit_breaker.{_submodule}"] = importlib.import_module(
        f"{_BASE}.{_submodule}"
    )

from crab_cold_recall.dead_crab_claim_breaker import *  # noqa: E402,F401,F403
from crab_cold_recall.dead_crab_claim_breaker import (  # noqa: E402
    AlternativeSpec,
    DeadCrabClaimBreakerService,
    FulfillmentRemedy,
    RemedyAction,
    RescheduleOption,
    RouteCircuitParams,
    RouteCircuitReport,
    RouteClaimSample,
    RouteRiskAssessment,
    assess_route,
    assess_routes,
    build_fulfillment_remedy,
    pooled_claim_rate,
    shrunk_claim_rate,
    wilson_interval,
)

# Convenience aliases matching the package name.
ClaimCircuitBreaker = DeadCrabClaimBreakerService
ClaimCircuitService = DeadCrabClaimBreakerService
RouteClaimCircuitBreaker = DeadCrabClaimBreakerService

__all__ = [
    "AlternativeSpec",
    "ClaimCircuitBreaker",
    "ClaimCircuitService",
    "DeadCrabClaimBreakerService",
    "FulfillmentRemedy",
    "RemedyAction",
    "RescheduleOption",
    "RouteCircuitParams",
    "RouteCircuitReport",
    "RouteClaimSample",
    "RouteRiskAssessment",
    "RouteClaimCircuitBreaker",
    "assess_route",
    "assess_routes",
    "build_fulfillment_remedy",
    "pooled_claim_rate",
    "shrunk_claim_rate",
    "wilson_interval",
]
