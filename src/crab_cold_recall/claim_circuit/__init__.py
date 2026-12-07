"""Compatibility alias package for the lane-scoped claim circuit (M8).

Canonical implementation lives in
:mod:`crab_cold_recall.dead_crab_claim_breaker`; this package re-exports the
same modules and public API under the shorter ``claim_circuit`` name.
"""

from __future__ import annotations

import importlib
import sys

_BASE = "crab_cold_recall.dead_crab_claim_breaker"

for _submodule in ("contracts", "risk_model", "claim_store", "remedy_advisor", "service"):
    sys.modules[f"crab_cold_recall.claim_circuit.{_submodule}"] = importlib.import_module(
        f"{_BASE}.{_submodule}"
    )

from crab_cold_recall.dead_crab_claim_breaker import *  # noqa: E402,F401,F403
from crab_cold_recall.dead_crab_claim_breaker import (  # noqa: E402
    AlternativeSpec,
    DeadCrabClaimBreakerService,
    FulfillmentRemedy,
    InvalidEvaluationTimeError,
    RouteCircuitParams,
    RouteCircuitReport,
    RouteClaimSample,
    RouteRiskAssessment,
    assess_routes,
    build_fulfillment_remedy,
    evaluate_route_claim,
    wilson_interval,
)

ClaimCircuit = DeadCrabClaimBreakerService
ClaimCircuitService = DeadCrabClaimBreakerService
RouteClaimCircuit = DeadCrabClaimBreakerService

__all__ = [
    "AlternativeSpec",
    "ClaimCircuit",
    "ClaimCircuitService",
    "DeadCrabClaimBreakerService",
    "FulfillmentRemedy",
    "InvalidEvaluationTimeError",
    "RouteCircuitParams",
    "RouteCircuitReport",
    "RouteClaimSample",
    "RouteRiskAssessment",
    "RouteClaimCircuit",
    "assess_routes",
    "build_fulfillment_remedy",
    "evaluate_route_claim",
    "wilson_interval",
]
