"""Compatibility alias package for the route-scoped claim circuit breaker (M8)."""

from __future__ import annotations

import importlib
import sys

_BASE = "crab_cold_recall.dead_crab_claim_breaker"

for _submodule in ("contracts", "risk_model", "claim_store", "remedy_advisor", "service"):
    sys.modules[f"crab_cold_recall.route_circuit_breaker.{_submodule}"] = importlib.import_module(
        f"{_BASE}.{_submodule}"
    )

from crab_cold_recall.dead_crab_claim_breaker import *  # noqa: E402,F401,F403
from crab_cold_recall.dead_crab_claim_breaker import (  # noqa: E402
    AlternativeSpec,
    DeadCrabClaimBreakerService,
    FulfillmentRemedy,
    RouteCircuitParams,
    RouteCircuitReport,
    RouteClaimSample,
    RouteRiskAssessment,
    assess_routes,
    build_fulfillment_remedy,
    wilson_interval,
)

RouteCircuitBreaker = DeadCrabClaimBreakerService
RouteClaimBreakerService = DeadCrabClaimBreakerService

__all__ = [
    "AlternativeSpec",
    "DeadCrabClaimBreakerService",
    "FulfillmentRemedy",
    "RouteCircuitBreaker",
    "RouteCircuitParams",
    "RouteCircuitReport",
    "RouteClaimBreakerService",
    "RouteClaimSample",
    "RouteRiskAssessment",
    "assess_routes",
    "build_fulfillment_remedy",
    "wilson_interval",
]
