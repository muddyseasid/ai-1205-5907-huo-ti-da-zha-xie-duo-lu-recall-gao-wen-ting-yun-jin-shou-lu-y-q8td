"""Service facade for lane-scoped dead-crab claim circuit breaking.

Coordinates three pieces:

* :class:`RouteClaimStore` -- durable per-lane claim/shipment aggregates (WAL);
* :mod:`risk_model` -- small-sample-robust shrinkage/Wilson assessments;
* :class:`EmbargoPolicyService` (M6) -- publishing tripped lanes into the
  versioned policy payload as ``circuit_open_routes`` with optimistic locking
  and the existing config_hash broadcast to M2/M4/M7.

The recall path itself only *reads* the published route set through the M4
gate; claim ingestion and breaker evaluation are explicit write/evaluation
operations exposed by the CLI and HTTP API.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Any, Iterable

from crab_cold_recall.core.crab_wal_db import CrabWalDatabase, OptimisticLockConflictError
from crab_cold_recall.core.time_utils import parse_evaluation_time
from crab_cold_recall.crab_intent_parser.contracts import CrabQueryIntent
from crab_cold_recall.dead_crab_claim_breaker.claim_store import RouteClaimStore
from crab_cold_recall.dead_crab_claim_breaker.contracts import (
    RouteCircuitParams,
    RouteCircuitReport,
    RouteClaimSample,
)
from crab_cold_recall.dead_crab_claim_breaker.risk_model import assess_routes, utc_now_stamp
from crab_cold_recall.embargo_policy_store.service import EmbargoPolicyService
from crab_cold_recall.heatwave_embargo_gate.contracts import build_route_key


class DeadCrabClaimBreakerService:
    """Ingests route claim samples, evaluates robust lane risk, and trips policy."""

    def __init__(
        self,
        db: CrabWalDatabase,
        policy_service: EmbargoPolicyService,
    ) -> None:
        self._db = db
        self._policy_service = policy_service
        self._store = RouteClaimStore(db)
        self._publish_lock = threading.RLock()

    @property
    def store(self) -> RouteClaimStore:
        """Return the underlying aggregate store (for diagnostics/tests)."""
        return self._store

    # ------------------------------------------------------------------ ingestion

    def add_samples(
        self,
        samples: Iterable[RouteClaimSample | dict[str, Any]],
        *,
        mode: str = "add",
    ) -> tuple[RouteClaimSample, ...]:
        """Validate and persist claim samples; return the full lane aggregate set."""
        parsed: list[RouteClaimSample] = []
        for item in samples:
            if isinstance(item, RouteClaimSample):
                parsed.append(item)
            elif isinstance(item, dict):
                parsed.append(RouteClaimSample.from_dict(item))
            else:
                raise TypeError(f"Unsupported claim sample type: {type(item)!r}")
        self._store.upsert_samples(parsed, mode=mode)
        return self._store.all_samples()

    def report_claim(
        self,
        lake_origin: str,
        dest_city: str,
        *,
        claim_count: int = 1,
        shipment_count: int = 1,
        occurred_at_utc: str = "",
        case_id: str = "",
    ) -> tuple[RouteClaimSample, ...]:
        """Convenience single-lane claim report."""
        sample = RouteClaimSample(
            lake_origin=lake_origin,
            dest_city=dest_city,
            claim_count=int(claim_count),
            shipment_count=int(shipment_count),
            occurred_at_utc=occurred_at_utc,
            case_id=case_id,
        )
        return self.add_samples([sample])

    def list_samples(self) -> tuple[RouteClaimSample, ...]:
        """Return all persisted lane aggregates."""
        return self._store.all_samples()

    def reset_routes(
        self,
        routes: Iterable[str] | None = None,
        *,
        expected_revision: int | None = None,
        note: str = "route_circuit_manual_reset",
    ) -> dict[str, Any]:
        """Close route circuit entries in policy and clear their claim aggregates."""
        with self._publish_lock:
            active = self._policy_service.get_active_policy()
            current = {str(r).strip() for r in active.payload.get("circuit_open_routes", ())}
            target_routes = tuple(r for r in (routes or ()) if str(r).strip())
            if target_routes:
                removed = set(target_routes)
                # Accept bare lake/city fragments by matching known full keys.
                normalized_removed: set[str] = set()
                for key in removed:
                    if "->" in key:
                        normalized_removed.add(key)
                    else:
                        normalized_removed.update(
                            lane for lane in current if key in lane.split("->")
                        )
                remaining = sorted(current - normalized_removed)
            else:
                remaining = []
            receipt = self._policy_service.publish_route_circuit(
                remaining,
                expected_revision=expected_revision if expected_revision is not None else active.revision,
                note=note,
            )
            self._store.reset_routes(target_routes if target_routes else None)
            return {"receipt": receipt.to_dict(), "open_routes": remaining}

    # ------------------------------------------------------------------ evaluation

    def route_parameters(self) -> RouteCircuitParams:
        """Resolve circuit parameters from the active policy payload."""
        active = self._policy_service.get_active_policy()
        return RouteCircuitParams.from_policy(active.payload)

    def assess(self, as_of_utc: str = "") -> RouteCircuitReport:
        """Evaluate every lane against current aggregates without writing policy."""
        if as_of_utc:
            # Strict validation: malformed evaluation time must surface as the
            # same error independent of embargo-window state.
            parse_evaluation_time(as_of_utc, allow_empty=False)
        params = self.route_parameters()
        samples = self._filter_by_as_of(self._store.all_samples(), as_of_utc)
        assessments = tuple(assess_routes(samples, params, evaluated_at_utc=utc_now_stamp()))
        total_claims = sum(a.claim_count for a in assessments)
        total_shipments = sum(a.shipment_count for a in assessments)
        pooled = total_claims / total_shipments if total_shipments > 0 else 0.0
        tripped = tuple(a.route_key for a in assessments if a.tripped)
        return RouteCircuitReport(
            generated_at_utc=utc_now_stamp(),
            as_of_utc=as_of_utc,
            enabled=params.enabled,
            threshold=params.threshold,
            total_claims=total_claims,
            total_shipments=total_shipments,
            pooled_claim_rate=pooled,
            global_rate_above_threshold=pooled >= params.threshold
            and total_shipments >= params.min_global_shipments,
            assessments=assessments,
            tripped_routes=tripped,
        )

    def evaluate_and_trip(
        self,
        *,
        expected_revision: int | None = None,
        auto_publish: bool = True,
        as_of_utc: str = "",
        note: str = "dead_crab_route_claim_spike",
    ) -> RouteCircuitReport:
        """Assess lanes and publish newly tripped routes into the WAL policy."""
        report = self.assess(as_of_utc=as_of_utc)
        if not auto_publish or not report.tripped_routes:
            return report

        with self._publish_lock:
            active = self._policy_service.get_active_policy()
            current_open = {str(r).strip() for r in active.payload.get("circuit_open_routes", ())}
            desired = sorted(current_open | set(report.tripped_routes))
            revision = expected_revision if expected_revision is not None else active.revision
            try:
                receipt = self._policy_service.publish_route_circuit(
                    desired,
                    expected_revision=revision,
                    note=note,
                )
            except OptimisticLockConflictError:
                # Concurrent publisher moved the head: merge against the fresh
                # route set and retry once under the current revision.
                active = self._policy_service.get_active_policy()
                current_open = {
                    str(r).strip() for r in active.payload.get("circuit_open_routes", ())
                }
                desired = sorted(current_open | set(report.tripped_routes))
                receipt = self._policy_service.publish_route_circuit(
                    desired,
                    expected_revision=active.revision,
                    note=f"{note}_optimistic_retry",
                )
            return replace(report, receipt=receipt, auto_published=True)

    # ------------------------------------------------------------------ read views

    def status_snapshot(self, dest_city: str | None = None) -> dict[str, Any]:
        """JSON-ready circuit status combining persisted policy and claim assessment."""
        report = self.assess()
        active = self._policy_service.get_active_policy()
        payload = active.payload
        open_routes = sorted({str(r).strip() for r in payload.get("circuit_open_routes", ())})
        view: dict[str, Any] = {
            "policy_revision": active.revision,
            "config_hash": active.config_hash,
            "enabled": report.enabled,
            "threshold": report.threshold,
            "global_circuit_open": bool(payload.get("circuit_open", False)),
            "open_routes": open_routes,
            "report": report.to_dict(),
        }
        if dest_city:
            view["city_open_routes"] = [r for r in open_routes if r.endswith(f"->{dest_city}")]
        return view

    def recall_view(self, intent: CrabQueryIntent) -> dict[str, Any]:
        """Build the circuit section embedded in every recall pipeline response."""
        snapshot = self.status_snapshot(dest_city=intent.dest_city)
        open_routes = set(snapshot["open_routes"])
        intent_lane = (
            build_route_key(intent.lake_preference, intent.dest_city)
            if intent.lake_preference
            else None
        )
        lane_assessments = [
            item.to_dict()
            for item in self.assess().assessments
            if item.dest_city == intent.dest_city
        ]
        return {
            "enabled": snapshot["enabled"],
            "threshold": snapshot["threshold"],
            "policy_revision": snapshot["policy_revision"],
            "config_hash": snapshot["config_hash"],
            "global_circuit_open": snapshot["global_circuit_open"],
            "open_routes": snapshot["open_routes"],
            "intent_lane": intent_lane,
            "intent_lane_circuit_open": bool(intent_lane and intent_lane in open_routes),
            "city_open_routes": snapshot["city_open_routes"],
            "lane_assessments": lane_assessments,
        }

    # ------------------------------------------------------------------ aliases

    def ingest_claims(
        self,
        samples: Iterable[RouteClaimSample | dict[str, Any]],
        *,
        mode: str = "add",
    ) -> tuple[RouteClaimSample, ...]:
        """Alias for :meth:`add_samples`."""
        return self.add_samples(samples, mode=mode)

    def record_claim_samples(
        self,
        samples: Iterable[RouteClaimSample | dict[str, Any]],
        *,
        mode: str = "add",
    ) -> tuple[RouteClaimSample, ...]:
        """Alias for :meth:`add_samples`."""
        return self.add_samples(samples, mode=mode)

    def evaluate_routes(self, as_of_utc: str = "") -> RouteCircuitReport:
        """Alias for :meth:`assess` (read-only route risk evaluation)."""
        return self.assess(as_of_utc=as_of_utc)

    def evaluate(self, as_of_utc: str = "") -> RouteCircuitReport:
        """Alias for :meth:`assess`."""
        return self.assess(as_of_utc=as_of_utc)

    def trip_routes(
        self,
        *,
        expected_revision: int | None = None,
        auto_publish: bool = True,
        as_of_utc: str = "",
        note: str = "dead_crab_route_claim_spike",
    ) -> RouteCircuitReport:
        """Alias for :meth:`evaluate_and_trip`."""
        return self.evaluate_and_trip(
            expected_revision=expected_revision,
            auto_publish=auto_publish,
            as_of_utc=as_of_utc,
            note=note,
        )

    def get_status(self, dest_city: str | None = None) -> dict[str, Any]:
        """Alias for :meth:`status_snapshot`."""
        return self.status_snapshot(dest_city=dest_city)

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _filter_by_as_of(
        samples: tuple[RouteClaimSample, ...],
        as_of_utc: str,
    ) -> tuple[RouteClaimSample, ...]:
        """Keep observations timestamped at/before ``as_of``; untimed samples always count."""
        if not as_of_utc:
            return samples
        cutoff = parse_evaluation_time(as_of_utc)
        kept: list[RouteClaimSample] = []
        for sample in samples:
            if not sample.occurred_at_utc:
                kept.append(sample)
                continue
            observed_at = parse_evaluation_time(sample.occurred_at_utc)
            if observed_at <= cutoff:
                kept.append(sample)
        return tuple(kept)
