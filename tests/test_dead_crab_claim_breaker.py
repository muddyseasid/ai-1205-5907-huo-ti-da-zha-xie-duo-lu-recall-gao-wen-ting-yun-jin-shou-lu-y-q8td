"""Tests for M8 lane-scoped dead-crab claim circuit breaker and recovery remedy.

Covers the acceptance scenarios:

* sparse per-lane samples do not false-stop (shrinkage + minimum exposure);
* pooling across lanes cannot dilute a concentrated hot lane;
* threshold exceedance publishes route-scoped policy via WAL optimistic lock
  and config_hash broadcast;
* concurrent recalls block only affected ``<lake>-><city>`` lanes while
  healthy short-haul lanes stay shippable;
* malformed evaluation time raises one stable error inside and outside windows;
* all-blocked results carry a concrete window-release reschedule time and/or
  gate-verified alternative specs (including quota adjustments).
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from crab_cold_recall.cli import (
    build_crab_runtime,
    execute_recall_pipeline,
    main as cli_main,
)
from crab_cold_recall.core.crab_wal_db import CrabWalDatabase
from crab_cold_recall.core.time_utils import InvalidEvaluationTimeError
from crab_cold_recall.dead_crab_claim_breaker import (
    DeadCrabClaimBreakerService,
    RouteClaimSample,
    build_fulfillment_remedy,
    wilson_interval,
)
from crab_cold_recall.dead_crab_claim_breaker.risk_model import assess_routes, shrunk_claim_rate
from crab_cold_recall.embargo_policy_store import EmbargoPolicyService, PolicyUpdateCommand
from crab_cold_recall.heatwave_embargo_gate import HeatwaveEmbargoGateService
from crab_cold_recall.crab_intent_parser import CrabIntentParserService
from crab_cold_recall.crab_recall_ledger import CrabRecallLedgerService
from crab_cold_recall.lake_origin_recall import CrabPondProfile, LakeOriginRecallService
from crab_cold_recall.server import create_crab_http_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_policy() -> dict:
    return json.loads(
        (PROJECT_ROOT / "configs" / "crab_embargo_policies.json").read_text(encoding="utf-8")
    )


def _make_pond(
    pond_id: str = "XH-DUOTIAN-06",
    lake: str = "兴化",
    city: str = "上海",
    *,
    oxygen: float = 6.5,
    water_temp: float = 25.1,
    quota: int = 350,
    transit: float = 11.0,
) -> CrabPondProfile:
    return CrabPondProfile(
        pond_id=pond_id,
        title="测试塘 公4.0两 母3.0两 10只",
        lake_origin=lake,
        sub_area="测试圩区",
        male_liang=4.0,
        female_liang=3.0,
        box_count=10,
        gift_tier="尊享礼盒",
        cold_chain_grade=0.9,
        dissolved_oxygen_mg_l=oxygen,
        water_temp_c=water_temp,
        daily_quota_boxes=quota,
        transit_hours_by_city={city: transit},
        hist_clicks=100,
        hist_impressions=500,
        hist_pos=1,
        tags=(lake, "公4.0两"),
    )


class TestRouteRiskModel(unittest.TestCase):
    """Pure small-sample robust rate model."""

    def test_wilson_interval_contains_rate_and_shrinks_with_n(self) -> None:
        low, high = wilson_interval(2, 5, 0.95)
        self.assertLessEqual(low, 0.4)
        self.assertGreaterEqual(high, 0.4)
        self.assertGreaterEqual(low, 0.0)
        self.assertLessEqual(high, 1.0)
        # More samples -> narrower interval for the same observed rate.
        wide = wilson_interval(2, 5)
        narrow = wilson_interval(20, 50)
        self.assertLess(narrow[1] - narrow[0], wide[1] - wide[0])

    def test_shrinkage_pulls_tiny_sample_toward_prior(self) -> None:
        raw_tiny = 2 / 5
        shrunk = shrunk_claim_rate(2, 5, prior_mean=0.035, prior_strength=40.0)
        self.assertLess(shrunk, raw_tiny)
        self.assertGreater(shrunk, 0.035)
        # With huge volume the raw rate dominates the prior.
        shrunk_large = shrunk_claim_rate(200, 5000, prior_mean=0.035, prior_strength=40.0)
        self.assertAlmostEqual(shrunk_large, 0.04, delta=0.002)

    def test_sparse_noisy_lane_does_not_trip(self) -> None:
        from crab_cold_recall.dead_crab_claim_breaker.contracts import RouteCircuitParams

        p = RouteCircuitParams(threshold=0.035)
        samples = [RouteClaimSample("洪泽湖", "杭州", claim_count=2, shipment_count=5)]
        assessment = assess_routes(samples, p)[0]
        self.assertFalse(assessment.tripped)
        self.assertEqual(assessment.decision, "CLOSED_SMALL_SAMPLE")
        self.assertFalse(assessment.sufficient_sample)
        self.assertFalse(assessment.hard_evidence)

    def test_high_volume_hot_lane_trips_on_shrunk_rate(self) -> None:
        from crab_cold_recall.dead_crab_claim_breaker.contracts import RouteCircuitParams

        p = RouteCircuitParams(threshold=0.035)
        samples = [RouteClaimSample("兴化", "上海", claim_count=14, shipment_count=200)]
        assessment = assess_routes(samples, p)[0]
        self.assertTrue(assessment.sufficient_sample)
        self.assertGreaterEqual(assessment.shrunk_claim_rate, p.threshold)
        self.assertTrue(assessment.tripped)

    def test_severe_spike_with_moderate_samples_trips_via_hard_evidence(self) -> None:
        from crab_cold_recall.dead_crab_claim_breaker.contracts import RouteCircuitParams

        p = RouteCircuitParams(threshold=0.035, min_route_shipments=30, min_hard_claims=5)
        samples = [RouteClaimSample("高邮湖", "重庆", claim_count=8, shipment_count=24)]
        assessment = assess_routes(samples, p)[0]
        self.assertFalse(assessment.sufficient_sample)  # 24 < 30
        self.assertTrue(assessment.hard_evidence)
        self.assertGreater(assessment.wilson_lower, p.threshold)
        self.assertTrue(assessment.tripped)
        self.assertEqual(assessment.decision, "OPEN_HARD_EVIDENCE")

    def test_pooling_does_not_dilute_concentrated_hot_lane(self) -> None:
        """Many healthy lanes pooled with one hot lane must not suppress the hot trip."""
        from crab_cold_recall.dead_crab_claim_breaker.contracts import RouteCircuitParams

        p = RouteCircuitParams(threshold=0.035)
        samples = [
            RouteClaimSample("兴化", "上海", 14, 200),       # hot lane
            RouteClaimSample("阳澄湖", "上海", 1, 200),      # healthy
            RouteClaimSample("固城湖", "南京", 2, 120),       # healthy
            RouteClaimSample("太湖", "北京", 1, 180),         # healthy
            RouteClaimSample("洪泽湖", "武汉", 2, 150),       # healthy
        ]
        assessments = {a.route_key: a for a in assess_routes(samples, p)}
        self.assertTrue(assessments["兴化->上海"].tripped)
        self.assertFalse(assessments["阳澄湖->上海"].tripped)
        self.assertFalse(assessments["固城湖->南京"].tripped)
        # Pooled rate is mildly elevated but route decisions stay independent.
        self.assertGreater(assessments["兴化->上海"].pooled_claim_rate, 0.0)

    def test_sample_from_dict_accepts_aliases_and_rejects_bad_counts(self) -> None:
        sample = RouteClaimSample.from_dict(
            {"lake": "兴化", "city": "上海", "claims": "7", "shipments": "200"}
        )
        self.assertEqual(sample.route_key, "兴化->上海")
        self.assertEqual(sample.claim_count, 7)
        # Missing lane identity is a hard validation error.
        with self.assertRaises(ValueError):
            RouteClaimSample.from_dict({"lake_origin": "兴化"})
        with self.assertRaises(ValueError):
            RouteClaimSample.from_dict({})
        # Omitted counts default to zero exposures (accepted, assessed as NO_DATA).
        zero = RouteClaimSample.from_dict({"lake_origin": "兴化", "dest_city": "上海"})
        self.assertEqual((zero.claim_count, zero.shipment_count), (0, 0))
        # claim_count > shipment_count is rejected.
        with self.assertRaises(ValueError):
            RouteClaimSample.from_dict(
                {"lake_origin": "兴化", "dest_city": "上海", "claim_count": 9, "shipment_count": 2}
            )


class TestClaimBreakerPolicyIntegration(unittest.TestCase):
    """M8 -> M6 WAL optimistic publish + broadcast -> M4 route-scoped enforcement."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = CrabWalDatabase(self.tmp / "claim_policy.db")
        self.policy = _load_policy()
        self.lake_recall = LakeOriginRecallService()
        self.gate = HeatwaveEmbargoGateService(initial_policy=self.policy)
        self.ledger = CrabRecallLedgerService(self.db)
        self.policy_store = EmbargoPolicyService(
            db=self.db,
            lake_recall=self.lake_recall,
            embargo_gate=self.gate,
            recall_ledger=self.ledger,
            snapshot_path=self.tmp / "policy_snapshot.json",
        )
        self.receipt = self.policy_store.bootstrap(self.policy)
        self.breaker = DeadCrabClaimBreakerService(db=self.db, policy_service=self.policy_store)
        self.parser = CrabIntentParserService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _intent(self, query: str, city: str, at: str) -> object:
        return self.parser.parse_raw(query, dest_city=city, eval_time_utc=at)

    def test_trip_publishes_route_set_and_broadcasts_hash(self) -> None:
        self.breaker.add_samples([{"lake_origin": "兴化", "dest_city": "上海",
                                   "claim_count": 14, "shipment_count": 200}])
        report = self.breaker.evaluate_and_trip(expected_revision=1)
        self.assertTrue(report.tripped_routes == ("兴化->上海",))
        self.assertTrue(report.auto_published)
        self.assertIsNotNone(report.receipt)
        assert report.receipt is not None
        self.assertEqual(report.receipt.revision, 2)
        self.assertTrue(report.receipt.all_synchronized())
        active = self.policy_store.get_active_policy()
        self.assertEqual(active.payload["circuit_open_routes"], ["兴化->上海"])
        self.assertFalse(active.payload["circuit_open"])
        self.assertEqual(self.gate.bound_config_hash, report.receipt.config_hash)

    def test_gate_blocks_only_open_route_healthy_short_route_allows(self) -> None:
        self.breaker.add_samples([{"lake_origin": "兴化", "dest_city": "上海",
                                   "claim_count": 14, "shipment_count": 200}])
        self.breaker.evaluate_and_trip(expected_revision=1)

        hot_pond = _make_pond("XH-DUOTIAN-06", "兴化", "上海")
        hot_intent = self._intent("兴化 公4.0两 母3.0两 10只", "上海", "2026-09-14T08:00:00Z")
        hot_outcome = self.gate.evaluate_ponds([hot_pond], hot_intent)  # type: ignore[arg-type]
        self.assertEqual(len(hot_outcome.shippable_pond_ids), 0)
        block = hot_outcome.block_orders[0]
        self.assertEqual(block.winning_rule_id, "P5_CIRCUIT_BREAKER_HOLD")
        self.assertEqual(block.block_reason, "CIRCUIT_BREAKER_BLOCK")
        self.assertEqual(block.route_key, "兴化->上海")
        self.assertEqual(block.circuit_scope, "ROUTE")

        healthy_pond = _make_pond("YCH-EAST-01", "阳澄湖", "上海", transit=6.0)
        healthy_intent = self._intent("阳澄湖 公4.0两 母3.0两 8只", "上海", "2026-09-14T08:00:00Z")
        healthy_outcome = self.gate.evaluate_ponds([healthy_pond], healthy_intent)  # type: ignore[arg-type]
        self.assertEqual(healthy_outcome.shippable_pond_ids, ("YCH-EAST-01",))
        self.assertEqual(healthy_outcome.block_orders, ())

    def test_global_switch_still_blocks_every_route(self) -> None:
        self.breaker.add_samples([{"lake_origin": "兴化", "dest_city": "上海",
                                   "claim_count": 14, "shipment_count": 200}])
        self.breaker.evaluate_and_trip(expected_revision=1)
        self.policy_store.update_embargo_policy(
            PolicyUpdateCommand(expected_revision=2, circuit_open=True, note="global_kill_switch")
        )
        pond = _make_pond("YCH-EAST-01", "阳澄湖", "上海", transit=6.0)
        intent = self._intent("阳澄湖 公4.0两 母3.0两 8只", "上海", "2026-09-14T08:00:00Z")
        outcome = self.gate.evaluate_ponds([pond], intent)  # type: ignore[arg-type]
        self.assertEqual(outcome.block_orders[0].block_reason, "CIRCUIT_BREAKER_BLOCK")
        self.assertEqual(outcome.block_orders[0].circuit_scope, "GLOBAL")


class TestRecallPipelineCircuitAndRemedy(unittest.TestCase):
    """Full runtime integration: pipeline contract, time errors, concurrency, remedy."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.runtime = build_crab_runtime(db_path=self.tmp / "feature.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _trip_two_lanes(self) -> None:
        self.runtime.claim_breaker.add_samples(
            [
                {"lake_origin": "兴化", "dest_city": "上海", "claim_count": 14, "shipment_count": 200},
                {"lake_origin": "阳澄湖", "dest_city": "上海", "claim_count": 1, "shipment_count": 200},
            ],
            mode="replace",
        )
        report = self.runtime.claim_breaker.evaluate_and_trip()
        self.assertIn("兴化->上海", report.tripped_routes)
        self.assertNotIn("阳澄湖->上海", report.tripped_routes)

    def test_malformed_eval_time_raises_same_error_inside_and_outside_window(self) -> None:
        signatures = []
        for city in ("重庆", "上海"):
            with self.assertRaises(InvalidEvaluationTimeError) as ctx:
                execute_recall_pipeline(
                    self.runtime,
                    "阳澄湖 公4.0两 母3.0两 8只",
                    dest_city=city,
                    eval_time_utc="not-a-valid-timestamp",
                    trace_id=f"BAD-TS-{city}",
                )
            self.assertEqual(ctx.exception.error_code, "INVALID_EVALUATION_TIME")
            self.assertEqual(ctx.exception.field_name, "eval_time_utc")
            signatures.append(str(ctx.exception))
        # Identical raw input -> identical error text regardless of window state.
        self.assertEqual(signatures[0], signatures[1])

    def test_empty_eval_time_keeps_safe_now_default(self) -> None:
        res = execute_recall_pipeline(
            self.runtime,
            "阳澄湖 公4.0两 母3.0两 8只 中秋礼盒",
            dest_city="上海",
            requested_boxes=1,
            eval_time_utc="",
            trace_id="EMPTY-TS",
        )
        self.assertEqual(res["fusion"]["status"], "SHIPPABLE")

    def test_route_scoped_blocking_under_concurrent_recalls(self) -> None:
        self._trip_two_lanes()

        def affected(i: int) -> dict:
            return execute_recall_pipeline(
                self.runtime,
                "兴化 公4.0两 母3.0两 10只 家庭中秋礼盒",
                dest_city="上海",
                requested_boxes=1,
                eval_time_utc="2026-09-14T08:00:00Z",
                trace_id=f"CONC-XH-{i}",
            )

        def healthy(i: int) -> dict:
            return execute_recall_pipeline(
                self.runtime,
                "阳澄湖 公4.0两 母3.0两 8只 中秋礼盒",
                dest_city="上海",
                requested_boxes=2,
                eval_time_utc="2026-09-14T08:00:00Z",
                trace_id=f"CONC-YCH-{i}",
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(affected, i) for i in range(6)]
            futures += [pool.submit(healthy, i) for i in range(6)]
            results = [f.result(timeout=60) for f in futures]

        affected_results = results[:6]
        healthy_results = results[6:]
        for res in healthy_results:
            self.assertEqual(res["fusion"]["status"], "SHIPPABLE")
            self.assertEqual(res["fusion"]["ranked_ponds"][0]["pond_id"], "YCH-EAST-01")
            self.assertFalse(res["claim_circuit"]["intent_lane_circuit_open"])
        for res in affected_results:
            circuit_blocks = [
                bo
                for bo in res["fusion"]["block_orders"]
                if bo["pond_id"] == "XH-DUOTIAN-06"
                and bo["block_reason"] == "CIRCUIT_BREAKER_BLOCK"
                and bo["route_key"] == "兴化->上海"
            ]
            self.assertEqual(len(circuit_blocks), 1)
            self.assertIn("兴化->上海", res["claim_circuit"]["open_routes"])

    def test_chongqing_all_blocked_remedy_gives_window_release_and_alternatives(self) -> None:
        res = execute_recall_pipeline(
            self.runtime,
            "阳澄湖 公4.0两 母3.0两 8只",
            dest_city="重庆",
            requested_boxes=1,
            eval_time_utc="2026-09-14T12:00:00Z",
            trace_id="REMEDY-CQ",
        )
        self.assertEqual(res["fusion"]["status"], "ALL_EMBARGO_BLOCKED")
        remedy = res["remedy"]
        self.assertIsNotNone(remedy)
        assert remedy is not None
        self.assertEqual(remedy["earliest_reschedule_utc"], "2026-09-18T16:00:00Z")
        self.assertEqual(
            remedy["reschedule_options"][0]["available_after_utc"], "2026-09-18T16:00:00Z"
        )
        alts = remedy["alternative_specs"]
        self.assertGreaterEqual(len(alts), 1)
        self.assertEqual(alts[0]["pond_id"], "YCH-EAST-01")
        self.assertEqual(alts[0]["shippable_at_utc"], "2026-09-18T16:00:00Z")
        for alt in alts:
            self.assertIn(alt["gate_verdict"], ("ALLOW", "ALLOW_WITH_ICE_PACK"))
        # The remedy is also embedded in the serialized fusion outcome/ledger payload.
        self.assertIsNotNone(res["fusion"]["remedy"])
        action_codes = {a["code"] for a in remedy["suggested_actions"]}
        self.assertIn("RESCHEDULE_AFTER_WINDOW_END", action_codes)
        self.assertIn("CHOOSE_ALTERNATIVE_SPEC", action_codes)

    def test_quota_shortfall_remedy_proposes_quota_feasible_spec(self) -> None:
        res = execute_recall_pipeline(
            self.runtime,
            "兴化 公4.0两 母3.0两 10只",
            dest_city="上海",
            requested_boxes=500,
            eval_time_utc="2026-09-14T09:00:00Z",
            trace_id="REMEDY-QUOTA-SH",
        )
        self.assertEqual(res["fusion"]["status"], "ALL_EMBARGO_BLOCKED")
        remedy = res["remedy"]
        assert remedy is not None
        self.assertIsNone(remedy["earliest_reschedule_utc"])  # 上海 has no stop window
        quota_alt = next(
            alt for alt in remedy["alternative_specs"] if alt["pond_id"] == "XH-DUOTIAN-06"
        )
        self.assertTrue(quota_alt["quota_adjusted"])
        self.assertEqual(quota_alt["proposed_requested_boxes"], 350)
        self.assertLessEqual(quota_alt["proposed_requested_boxes"], quota_alt["daily_quota_boxes"])
        self.assertEqual(quota_alt["gate_verdict"], "ALLOW")
        self.assertIn("REDUCE_BOXES_WITHIN_DAILY_QUOTA",
                      {a["code"] for a in remedy["suggested_actions"]})

    def test_turpan_window_remedy_gives_time_but_no_impossible_live_alternative(self) -> None:
        res = execute_recall_pipeline(
            self.runtime,
            "兴化 公4.0两 母3.0两 10只",
            dest_city="吐鲁番",
            requested_boxes=500,
            eval_time_utc="2026-09-14T09:00:00Z",
            trace_id="REMEDY-QUOTA-TLF",
        )
        self.assertEqual(res["fusion"]["status"], "ALL_EMBARGO_BLOCKED")
        remedy = res["remedy"]
        assert remedy is not None
        self.assertEqual(remedy["earliest_reschedule_utc"], "2026-09-25T00:00:00Z")
        # Every inventory lane to 吐鲁番 exceeds the 36h live-transit cap even
        # after the window releases and quota is adjusted.
        self.assertEqual(remedy["alternative_specs"], [])
        self.assertIn(
            "NO_LIVE_ROUTE_WITHIN_TRANSIT_CAP",
            {a["code"] for a in remedy["suggested_actions"]},
        )

    def test_remedy_advisor_validates_time_strictly(self) -> None:
        from dataclasses import replace

        runtime = self.runtime
        intent = runtime.intent_parser.parse_raw(
            "阳澄湖 公4.0两 母3.0两 8只", "重庆", 1, "2026-09-14T12:00:00Z"
        )
        gate = runtime.embargo_gate.evaluate_ponds(
            runtime.lake_recall.list_indexed_ponds(), intent
        )
        bad_intent = replace(intent, eval_time_utc="bad-time")
        with self.assertRaises(InvalidEvaluationTimeError):
            build_fulfillment_remedy(
                intent=bad_intent,
                ponds=runtime.lake_recall.list_indexed_ponds(),
                gate_outcome=gate,
                policy=runtime.embargo_gate.get_active_policy(),
                config_hash=gate.config_hash,
            )


class TestClaimCircuitHttpApi(unittest.TestCase):
    """Live ThreadingHTTPServer coverage for claims endpoints and 400 contract."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.server = create_crab_http_server(
            host="127.0.0.1", port=0, db_path=self.tmp / "http_claim.db"
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    def _post(self, path: str, payload: dict):
        req = urllib.request.Request(
            url=f"{self.base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_claims_report_evaluate_status_and_scoped_recall(self) -> None:
        status, body = self._post(
            "/api/v1/crab/claims/report",
            {
                "samples": [
                    {"lake_origin": "兴化", "dest_city": "上海",
                     "claim_count": 14, "shipment_count": 200},
                    {"lake_origin": "阳澄湖", "dest_city": "上海",
                     "claim_count": 1, "shipment_count": 200},
                ]
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["ingested_sample_count"], 2)
        self.assertGreaterEqual(body["route_count"], 2)

        status, body = self._post(
            "/api/v1/crab/claim-circuit/evaluate",
            {"auto_trip": True, "note": "http_test_trip"},
        )
        self.assertEqual(status, 200, body)
        self.assertIn("兴化->上海", body["tripped_routes"])
        self.assertNotIn("阳澄湖->上海", body["tripped_routes"])
        self.assertIsNotNone(body["receipt"])
        self.assertTrue(body["receipt"]["all_synchronized"])

        with urllib.request.urlopen(
            f"{self.base}/api/v1/crab/claim-circuit/status", timeout=10
        ) as resp:
            snapshot = json.loads(resp.read().decode("utf-8"))
        self.assertIn("兴化->上海", snapshot["open_routes"])

        status, body = self._post(
            "/api/v1/crab/recall",
            {
                "query": "阳澄湖 公4.0两 母3.0两 8只 中秋礼盒",
                "dest_city": "上海",
                "requested_boxes": 2,
                "eval_time_utc": "2026-09-14T08:00:00Z",
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["fusion"]["status"], "SHIPPABLE")
        self.assertFalse(body["claim_circuit"]["intent_lane_circuit_open"])

    def test_bad_eval_time_returns_stable_400_in_and_out_of_window(self) -> None:
        for city in ("重庆", "上海"):
            status, body = self._post(
                "/api/v1/crab/recall",
                {
                    "query": "阳澄湖 公4.0两 母3.0两 8只",
                    "dest_city": city,
                    "eval_time_utc": "not-a-valid-timestamp",
                },
            )
            self.assertEqual(status, 400)
            self.assertEqual(body["error_code"], "INVALID_EVALUATION_TIME")
            self.assertEqual(body["field"], "eval_time_utc")

        status, body = self._post(
            "/api/v1/crab/claim-circuit/evaluate", {"as_of_utc": "broken"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error_code"], "INVALID_EVALUATION_TIME")

    def test_invalid_claim_sample_returns_400(self) -> None:
        status, body = self._post(
            "/api/v1/crab/claims/report",
            {"samples": [{"lake_origin": "兴化", "dest_city": "上海",
                          "claim_count": 9, "shipment_count": 2}]},
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error_code"], "INVALID_CLAIM_SAMPLE")

    def test_route_reset_closes_policy_entries(self) -> None:
        self._post(
            "/api/v1/crab/claims/report",
            {"samples": [{"lake_origin": "兴化", "dest_city": "上海",
                          "claim_count": 14, "shipment_count": 200}]},
        )
        status, body = self._post("/api/v1/crab/claim-circuit/evaluate", {"auto_trip": True})
        self.assertEqual(status, 200)
        rev = body["receipt"]["revision"]
        status, body = self._post(
            "/api/v1/crab/claim-circuit/reset",
            {"routes": ["兴化->上海"], "expected_revision": rev},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["open_routes"], [])


class TestClaimDrillCli(unittest.TestCase):
    """The packaged claim-drill CLI subcommand exits zero and proves the narrative."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_claim_drill_subcommand(self) -> None:
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(
                ["--db-path", str(self.tmp / "claim_cli.db"), "claim-drill"]
            )
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "claim-drill")
        self.assertTrue(payload["all_decisions_match_expectation"])
        self.assertTrue(payload["broadcast_synchronized"])
        self.assertIn("XH-DUOTIAN-06", payload["affected_lane"]["circuit_block_ponds"])
        self.assertEqual(payload["healthy_lane"]["top1_pond_id"], "YCH-EAST-01")
        self.assertIn("GY-WARM-10", payload["severe_lane"]["circuit_block_ponds"])
        self.assertEqual(payload["remedy"]["earliest_reschedule_utc"], "2026-09-18T16:00:00Z")
        self.assertEqual(payload["remedy"]["top_alternative_pond_id"], "YCH-EAST-01")
        self.assertTrue(payload["invalid_time_consistency"]["consistent"])


if __name__ == "__main__":
    unittest.main()
