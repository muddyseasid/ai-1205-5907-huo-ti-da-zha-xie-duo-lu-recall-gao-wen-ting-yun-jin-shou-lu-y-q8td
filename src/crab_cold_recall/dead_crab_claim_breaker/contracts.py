"""Contracts for lane-scoped dead-crab claim circuit breaking and recovery advice.

A *lane* (线路) is the fulfillment route ``<lake_origin>-><dest_city>``.
Claim risk is aggregated per lane with small-sample shrinkage so a handful of
claims on a low-volume lane cannot trigger a false stop, while a concentrated
severe spike is still detected independently of the fleet-wide pooled rate
(which would otherwise dilute the signal).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from crab_cold_recall.heatwave_embargo_gate.contracts import build_route_key
from crab_cold_recall.embargo_policy_store.contracts import PolicyBroadcastReceipt


@dataclass(frozen=True)
class RouteClaimSample:
    """Aggregated dead-crab claim observations for one fulfillment lane."""

    lake_origin: str
    dest_city: str
    claim_count: int
    shipment_count: int
    occurred_at_utc: str = ""
    case_id: str = ""

    @property
    def route_key(self) -> str:
        """Stable lane identifier ``<湖区>-><目的城市>``."""
        return build_route_key(self.lake_origin, self.dest_city)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RouteClaimSample":
        """Build a sample from flexible claim-ingestion JSON shapes."""
        lake = str(raw.get("lake_origin", raw.get("lake", raw.get("origin_lake", "")))).strip()
        city = str(
            raw.get("dest_city", raw.get("city", raw.get("destination_city", "")))
        ).strip()
        if not lake or not city:
            raise ValueError("RouteClaimSample requires lake_origin and dest_city")

        claims = _first_int(
            raw,
            ("claim_count", "claims", "dead_crab_claims", "dead_claims", "claim_num", "compensation_claims"),
            default=0,
        )
        shipments = _first_int(
            raw,
            (
                "shipment_count",
                "shipments",
                "shipped_units",
                "shipped_boxes",
                "orders",
                "order_count",
                "total_shipments",
                "sample_size",
            ),
            default=0,
        )
        if claims < 0 or shipments < 0:
            raise ValueError("Claim and shipment counts must be non-negative")
        if claims > shipments:
            raise ValueError(
                f"claim_count ({claims}) cannot exceed shipment_count ({shipments}) "
                f"for lane {build_route_key(lake, city)}"
            )
        return cls(
            lake_origin=lake,
            dest_city=city,
            claim_count=claims,
            shipment_count=shipments,
            occurred_at_utc=str(raw.get("occurred_at_utc", raw.get("occurred_at", "")) or ""),
            case_id=str(raw.get("case_id", raw.get("sample_id", "")) or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize sample for API/JSON output."""
        return {
            "route_key": self.route_key,
            "lake_origin": self.lake_origin,
            "dest_city": self.dest_city,
            "claim_count": self.claim_count,
            "shipment_count": self.shipment_count,
            "raw_claim_rate": round(self.claim_count / self.shipment_count, 6)
            if self.shipment_count
            else 0.0,
            "occurred_at_utc": self.occurred_at_utc,
            "case_id": self.case_id,
        }


def _first_int(raw: dict[str, Any], keys: tuple[str, ...], *, default: int) -> int:
    for key in keys:
        if key in raw and raw[key] is not None:
            return int(raw[key])
    return default


@dataclass(frozen=True)
class RouteCircuitParams:
    """Tunable small-sample robust circuit parameters resolved from policy payload."""

    threshold: float = 0.035
    enabled: bool = True
    min_route_shipments: int = 30
    min_hard_claims: int = 5
    prior_strength: float = 40.0
    wilson_confidence: float = 0.95
    severe_rate_multiplier: float = 2.0
    min_global_shipments: int = 200

    @classmethod
    def from_policy(cls, payload: dict[str, Any]) -> "RouteCircuitParams":
        """Resolve parameters from the active embargo policy payload."""
        route_cfg = dict(payload.get("route_circuit", {}) or {})
        threshold = float(payload.get("dead_crab_claim_threshold", 0.035))
        if not 0.0 < threshold <= 1.0:
            raise ValueError("dead_crab_claim_threshold must be within (0, 1]")
        return cls(
            threshold=threshold,
            enabled=bool(route_cfg.get("enabled", True)),
            min_route_shipments=max(1, int(route_cfg.get("min_route_shipments", 30))),
            min_hard_claims=max(1, int(route_cfg.get("min_hard_claims", 5))),
            prior_strength=max(0.0, float(route_cfg.get("prior_strength", 40.0))),
            wilson_confidence=float(route_cfg.get("wilson_confidence", 0.95)),
            severe_rate_multiplier=max(1.0, float(route_cfg.get("severe_rate_multiplier", 2.0))),
            min_global_shipments=max(1, int(route_cfg.get("min_global_shipments", 200))),
        )


@dataclass(frozen=True)
class RouteRiskAssessment:
    """Per-lane claim risk with shrinkage, confidence interval, and trip decision."""

    route_key: str
    lake_origin: str
    dest_city: str
    claim_count: int
    shipment_count: int
    raw_claim_rate: float
    pooled_claim_rate: float
    shrunk_claim_rate: float
    wilson_lower: float
    wilson_upper: float
    threshold: float
    sufficient_sample: bool
    hard_evidence: bool
    severe_signal: bool
    tripped: bool
    decision: str
    reasons: tuple[str, ...] = field(default_factory=tuple)
    evaluated_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize assessment into a JSON-ready dictionary."""
        return {
            "route_key": self.route_key,
            "lake_origin": self.lake_origin,
            "dest_city": self.dest_city,
            "claim_count": self.claim_count,
            "shipment_count": self.shipment_count,
            "raw_claim_rate": round(self.raw_claim_rate, 6),
            "pooled_claim_rate": round(self.pooled_claim_rate, 6),
            "shrunk_claim_rate": round(self.shrunk_claim_rate, 6),
            "wilson_lower": round(self.wilson_lower, 6),
            "wilson_upper": round(self.wilson_upper, 6),
            "threshold": self.threshold,
            "sufficient_sample": self.sufficient_sample,
            "hard_evidence": self.hard_evidence,
            "severe_signal": self.severe_signal,
            "tripped": self.tripped,
            "decision": self.decision,
            "reasons": list(self.reasons),
            "evaluated_at_utc": self.evaluated_at_utc,
        }


@dataclass(frozen=True)
class RouteCircuitReport:
    """Aggregate route assessment plus any policy publish receipt."""

    generated_at_utc: str
    as_of_utc: str
    enabled: bool
    threshold: float
    total_claims: int
    total_shipments: int
    pooled_claim_rate: float
    global_rate_above_threshold: bool
    assessments: tuple[RouteRiskAssessment, ...]
    tripped_routes: tuple[str, ...]
    receipt: PolicyBroadcastReceipt | None = None
    auto_published: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize report for the HTTP API and pipeline response."""
        return {
            "generated_at_utc": self.generated_at_utc,
            "as_of_utc": self.as_of_utc,
            "enabled": self.enabled,
            "threshold": self.threshold,
            "total_claims": self.total_claims,
            "total_shipments": self.total_shipments,
            "pooled_claim_rate": round(self.pooled_claim_rate, 6),
            "global_rate_above_threshold": self.global_rate_above_threshold,
            "assessments": [item.to_dict() for item in self.assessments],
            "tripped_routes": list(self.tripped_routes),
            "auto_published": self.auto_published,
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
        }


@dataclass(frozen=True)
class RescheduleOption:
    """A concrete future time at which a city heatwave stop window releases."""

    dest_city: str
    window_start_utc: str
    window_end_utc: str
    available_after_utc: str
    rule_id: str = "P1_EXTREME_HEATWAVE"
    block_reason: str = "OVERHEAT_EMBARGO"

    def to_dict(self) -> dict[str, Any]:
        """Serialize reschedule option."""
        return {
            "dest_city": self.dest_city,
            "window_start_utc": self.window_start_utc,
            "window_end_utc": self.window_end_utc,
            "available_after_utc": self.available_after_utc,
            "rule_id": self.rule_id,
            "block_reason": self.block_reason,
        }


@dataclass(frozen=True)
class AlternativeSpec:
    """A pond/spec combination re-evaluated through the real gate and confirmed shippable."""

    pond_id: str
    title: str
    lake_origin: str
    route_key: str
    male_liang: float
    female_liang: float
    box_count: int
    gift_tier: str
    proposed_requested_boxes: int
    daily_quota_boxes: int
    quota_adjusted: bool
    transit_hours: float
    ambient_temp_c: float
    ice_pack_required: bool
    gate_verdict: str
    winning_rule_id: str
    shippable_at_utc: str
    match_score: float
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        """Serialize an actually-shippable alternative specification."""
        return {
            "pond_id": self.pond_id,
            "title": self.title,
            "lake_origin": self.lake_origin,
            "route_key": self.route_key,
            "male_liang": self.male_liang,
            "female_liang": self.female_liang,
            "box_count": self.box_count,
            "gift_tier": self.gift_tier,
            "proposed_requested_boxes": self.proposed_requested_boxes,
            "daily_quota_boxes": self.daily_quota_boxes,
            "quota_adjusted": self.quota_adjusted,
            "transit_hours": round(self.transit_hours, 2),
            "ambient_temp_c": round(self.ambient_temp_c, 2),
            "ice_pack_required": self.ice_pack_required,
            "gate_verdict": self.gate_verdict,
            "winning_rule_id": self.winning_rule_id,
            "shippable_at_utc": self.shippable_at_utc,
            "match_score": round(self.match_score, 4),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class RemedyAction:
    """One actionable recovery instruction code with a human-readable message."""

    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        """Serialize action."""
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class FulfillmentRemedy:
    """Combined reschedule-time and/or confirmed alternative-spec recovery advice."""

    status: str
    dest_city: str
    eval_time_utc: str
    blocking_reasons: tuple[str, ...]
    reschedule_options: tuple[RescheduleOption, ...]
    earliest_reschedule_utc: str | None
    alternative_specs: tuple[AlternativeSpec, ...]
    suggested_actions: tuple[RemedyAction, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the complete remedy payload attached to the recall result."""
        return {
            "status": self.status,
            "dest_city": self.dest_city,
            "eval_time_utc": self.eval_time_utc,
            "blocking_reasons": list(self.blocking_reasons),
            "reschedule_options": [item.to_dict() for item in self.reschedule_options],
            "earliest_reschedule_utc": self.earliest_reschedule_utc,
            "alternative_specs": [item.to_dict() for item in self.alternative_specs],
            "suggested_actions": [item.to_dict() for item in self.suggested_actions],
            "summary": self.summary,
        }
