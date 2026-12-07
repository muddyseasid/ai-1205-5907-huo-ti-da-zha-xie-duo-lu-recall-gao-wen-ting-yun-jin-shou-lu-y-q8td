"""CLI entrypoint and integrated pipeline wiring for crab_cold_recall."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from crab_cold_recall.core.crab_wal_db import CrabWalDatabase, OptimisticLockConflictError
from crab_cold_recall.core.time_utils import InvalidEvaluationTimeError, normalize_evaluation_time
from crab_cold_recall.crab_intent_parser.service import CrabIntentParserService
from crab_cold_recall.crab_rank_fusion.contracts import FusionConfig, FusionOutcome
from crab_cold_recall.crab_rank_fusion.service import CrabRankFusionService
from crab_cold_recall.crab_recall_ledger.service import CrabRecallLedgerService
from crab_cold_recall.dead_crab_claim_breaker import (
    DeadCrabClaimBreakerService,
    build_fulfillment_remedy,
)
from crab_cold_recall.embargo_policy_store.contracts import (
    PolicyBroadcastReceipt,
    PolicyRollbackCommand,
    PolicyUpdateCommand,
)
from crab_cold_recall.embargo_policy_store.service import EmbargoPolicyService
from crab_cold_recall.heatwave_embargo_gate.service import HeatwaveEmbargoGateService
from crab_cold_recall.lake_origin_recall.contracts import CrabPondProfile
from crab_cold_recall.lake_origin_recall.service import LakeOriginRecallService
from crab_cold_recall.weight_tier_recall.service import WeightTierRecallService


def resolve_project_root() -> Path:
    """Locate project root containing configs/ and sample_data/."""
    env_root = os.environ.get("CRAB_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root)
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "configs").is_dir():
        return candidate
    return Path.cwd()


def load_json_file(path: Path) -> Any:
    """Read UTF-8 JSON configuration or sample data file."""
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


@dataclass
class CrabRuntime:
    """Assembled 8-module runtime sharing SQLite WAL state and config_hash."""

    project_root: Path
    db: CrabWalDatabase
    defaults: dict[str, Any]
    intent_parser: CrabIntentParserService
    lake_recall: LakeOriginRecallService
    weight_recall: WeightTierRecallService
    embargo_gate: HeatwaveEmbargoGateService
    rank_fusion: CrabRankFusionService
    policy_store: EmbargoPolicyService
    ledger: CrabRecallLedgerService
    claim_breaker: DeadCrabClaimBreakerService
    initial_receipt: PolicyBroadcastReceipt

    @property
    def claim_circuit(self) -> DeadCrabClaimBreakerService:
        """Alias for the M8 lane-scoped dead-crab claim circuit service."""
        return self.claim_breaker

    @property
    def route_circuit_breaker(self) -> DeadCrabClaimBreakerService:
        """Alias for the lane-scoped route circuit breaker service."""
        return self.claim_breaker


def build_crab_runtime(
    db_path: str | Path,
    project_root: Path | None = None,
) -> CrabRuntime:
    """Construct and bootstrap all 7 modules with sample inventory and WAL policy."""
    root = project_root or resolve_project_root()
    defaults = load_json_file(root / "configs" / "crab_recall_defaults.json")
    initial_policy = load_json_file(root / "configs" / "crab_embargo_policies.json")
    raw_ponds = load_json_file(root / "sample_data" / "crab_pond_inventory.json")
    ponds = [CrabPondProfile.from_dict(item) for item in raw_ponds]

    db = CrabWalDatabase(db_path)
    intent_parser = CrabIntentParserService()

    bm25_cfg = defaults.get("bm25", {})
    lake_recall = LakeOriginRecallService(
        k1=float(bm25_cfg.get("k1", 1.4)),
        b=float(bm25_cfg.get("b", 0.65)),
    )
    lake_recall.index_ponds(ponds)

    vec_cfg = defaults.get("weight_vector", {})
    weight_recall = WeightTierRecallService(
        male_weight_dim=float(vec_cfg.get("male_weight_dim", 1.25)),
        female_weight_dim=float(vec_cfg.get("female_weight_dim", 1.25)),
        box_count_dim=float(vec_cfg.get("box_count_dim", 0.90)),
        cold_chain_dim=float(vec_cfg.get("cold_chain_dim", 1.00)),
    )
    weight_recall.load_ponds(ponds)

    embargo_gate = HeatwaveEmbargoGateService(initial_policy=initial_policy)
    rank_fusion = CrabRankFusionService(
        config=FusionConfig.from_dict(defaults.get("fusion", {}))
    )
    ledger = CrabRecallLedgerService(db=db)

    policy_snapshot_path = Path(db_path).parent / defaults.get("storage", {}).get(
        "policy_snapshot_filename",
        "crab_embargo_policy_snapshot.json",
    )
    policy_store = EmbargoPolicyService(
        db=db,
        lake_recall=lake_recall,
        embargo_gate=embargo_gate,
        recall_ledger=ledger,
        snapshot_path=policy_snapshot_path,
    )
    initial_receipt = policy_store.bootstrap(initial_policy)

    claim_breaker = DeadCrabClaimBreakerService(
        db=db,
        policy_service=policy_store,
    )

    return CrabRuntime(
        project_root=root,
        db=db,
        defaults=defaults,
        intent_parser=intent_parser,
        lake_recall=lake_recall,
        weight_recall=weight_recall,
        embargo_gate=embargo_gate,
        rank_fusion=rank_fusion,
        policy_store=policy_store,
        ledger=ledger,
        claim_breaker=claim_breaker,
        initial_receipt=initial_receipt,
    )


def execute_recall_pipeline(
    runtime: CrabRuntime,
    query_text: str,
    dest_city: str,
    requested_boxes: int = 1,
    eval_time_utc: str = "",
    trace_id: str = "",
    top_k: int = 10,
) -> dict[str, Any]:
    """Execute full M1 -> (M2 + M3) -> M4 -> M5 -> M8-remedy -> M7 pipeline.

    A non-empty but malformed ``eval_time_utc`` raises
    :class:`InvalidEvaluationTimeError` before any window/circuit logic, so
    identical bad input fails identically inside and outside embargo windows.
    """
    # Strict boundary validation; empty time keeps the parser's safe "now" default.
    validated_eval_time = normalize_evaluation_time(eval_time_utc, allow_empty=True)

    intent = runtime.intent_parser.parse_raw(
        query_text=query_text,
        dest_city=dest_city,
        requested_boxes=requested_boxes,
        eval_time_utc=validated_eval_time,
        trace_id=trace_id,
    )
    lake_batch = runtime.lake_recall.recall(intent, top_k=top_k)
    weight_batch = runtime.weight_recall.recall(intent, top_k=top_k)
    gate_outcome = runtime.embargo_gate.evaluate_recall_batches(
        intent=intent,
        lake_batch=lake_batch,
        weight_batch=weight_batch,
    )
    fusion_outcome: FusionOutcome = runtime.rank_fusion.fuse(
        intent=intent,
        lake_batch=lake_batch,
        weight_batch=weight_batch,
        gate_outcome=gate_outcome,
    )

    # M8 recovery advice: when every candidate is blocked, derive concrete
    # reschedule times and gate-verified alternative specs.
    remedy_payload: dict[str, Any] | None = None
    if fusion_outcome.status == "ALL_EMBARGO_BLOCKED":
        remedy = build_fulfillment_remedy(
            intent=intent,
            ponds=runtime.lake_recall.list_indexed_ponds(),
            gate_outcome=gate_outcome,
            policy=runtime.embargo_gate.get_active_policy(),
            config_hash=fusion_outcome.config_hash,
        )
        remedy_payload = remedy.to_dict()
        fusion_outcome = replace(fusion_outcome, remedy=remedy_payload)

    ledger_record = runtime.ledger.record_outcome(
        intent=intent,
        outcome=fusion_outcome,
        strict_hash_check=True,
    )
    claim_circuit_view = runtime.claim_breaker.recall_view(intent)
    return {
        "trace_id": fusion_outcome.trace_id,
        "config_hash": fusion_outcome.config_hash,
        "policy_revision": fusion_outcome.policy_revision,
        "intent": intent.to_dict(),
        "lake_recall_count": len(lake_batch.candidates),
        "weight_recall_count": len(weight_batch.candidates),
        "fusion": fusion_outcome.to_dict(),
        "claim_circuit": claim_circuit_view,
        "remedy": remedy_payload,
        "ledger_created_at_utc": ledger_record.created_at_utc,
    }


def _run_demo(runtime: CrabRuntime, snapshot_dir: Path) -> dict[str, Any]:
    queries = load_json_file(runtime.project_root / "sample_data" / "midautumn_queries.json")
    results: list[dict[str, Any]] = []
    for item in queries:
        res = execute_recall_pipeline(
            runtime=runtime,
            query_text=str(item["query"]),
            dest_city=str(item["dest_city"]),
            requested_boxes=int(item.get("requested_boxes", 1)),
            eval_time_utc=str(item.get("eval_time_utc", "")),
            trace_id=str(item.get("case_id", "")),
        )
        results.append(
            {
                "case_id": item["case_id"],
                "dest_city": item["dest_city"],
                "status": res["fusion"]["status"],
                "ood_rejected": res["fusion"]["ood_rejected"],
                "free_energy": res["fusion"]["free_energy"],
                "shippable_top1": (
                    res["fusion"]["ranked_ponds"][0]["pond_id"]
                    if res["fusion"]["ranked_ponds"]
                    else None
                ),
                "blocked_count": len(res["fusion"]["block_orders"]),
                "config_hash": res["config_hash"],
            }
        )

    active = runtime.policy_store.get_active_policy()
    update_receipt = runtime.policy_store.update_embargo_policy(
        PolicyUpdateCommand(
            expected_revision=active.revision,
            city_temp_overrides={"南京": 37.8},
            note="demo_nanjing_heatwave_escalation",
        )
    )
    post_update = execute_recall_pipeline(
        runtime=runtime,
        query_text="固城湖 公4.0两 母3.0两 8只",
        dest_city="南京",
        requested_boxes=1,
        eval_time_utc="2026-09-14T12:00:00Z",
        trace_id="DEMO-POST-UPDATE-NJ",
    )
    export_report = runtime.ledger.export_snapshot(
        snapshot_dir / "crab_recall_ledger_snapshot.json"
    )
    return {
        "mode": "demo",
        "journal_mode": runtime.db.journal_mode(),
        "initial_receipt": runtime.initial_receipt.to_dict(),
        "query_results": results,
        "policy_update_receipt": update_receipt.to_dict(),
        "post_update_nanjing_status": post_update["fusion"]["status"],
        "post_update_config_hash": post_update["config_hash"],
        "ledger_export": export_report.to_dict(),
    }


def _run_degraded(runtime: CrabRuntime, snapshot_dir: Path) -> dict[str, Any]:
    dirty_cases = load_json_file(
        runtime.project_root / "sample_data" / "dirty_crab_embargo_cases.json"
    )
    case_outputs: list[dict[str, Any]] = []
    invalid_time_cases: list[dict[str, str]] = []
    for item in dirty_cases:
        try:
            res = execute_recall_pipeline(
                runtime=runtime,
                query_text=str(item["query"]),
                dest_city=str(item["dest_city"]),
                requested_boxes=int(item.get("requested_boxes", 1)),
                eval_time_utc=str(item.get("eval_time_utc", "")),
                trace_id=str(item.get("case_id", "")),
            )
        except InvalidEvaluationTimeError as exc:
            # The recall interface now rejects malformed evaluation time loudly;
            # record the stable error and keep the dirty-case coverage count.
            invalid_time_cases.append(
                {
                    "case_id": str(item["case_id"]),
                    "error_code": exc.error_code,
                    "error": str(exc),
                }
            )
            case_outputs.append(
                {
                    "case_id": item["case_id"],
                    "description": item.get("description", ""),
                    "error_code": exc.error_code,
                    "error": str(exc),
                    "intent_degraded": True,
                    "anomalies": [{"code": "INVALID_TIMESTAMP", "field_name": "eval_time_utc"}],
                    "fusion_status": "REQUEST_REJECTED",
                    "ood_rejected": False,
                    "blocked_count": 0,
                    "fallback_action": "REJECT_INVALID_EVALUATION_TIME",
                }
            )
            continue
        case_outputs.append(
            {
                "case_id": item["case_id"],
                "intent_degraded": res["intent"]["degraded"],
                "anomalies": [a["code"] for a in res["intent"]["anomalies"]],
                "fusion_status": res["fusion"]["status"],
                "ood_rejected": res["fusion"]["ood_rejected"],
                "blocked_count": len(res["fusion"]["block_orders"]),
                "fallback_action": res["fusion"]["fallback_action"],
            }
        )

    # Demonstrate optimistic lock conflict detection + dead-crab circuit breaker + rollback
    active_rev = runtime.policy_store.get_active_policy().revision
    conflict_caught = False
    try:
        runtime.policy_store.update_embargo_policy(
            PolicyUpdateCommand(
                expected_revision=active_rev + 99,
                note="stale_writer_probe",
            )
        )
    except OptimisticLockConflictError:
        conflict_caught = True

    breaker = runtime.policy_store.evaluate_dead_crab_circuit_breaker(
        observed_claim_rate=0.052,
        expected_revision=active_rev,
    )
    rollback_receipt = runtime.policy_store.rollback_embargo_policy(
        PolicyRollbackCommand(
            expected_revision=breaker.receipt.revision if breaker.receipt else active_rev,
            target_revision=active_rev,
            note="recover_from_degraded_drill",
        )
    )
    export_report = runtime.ledger.export_snapshot(
        snapshot_dir / "crab_degraded_snapshot.json"
    )
    return {
        "mode": "degraded",
        "dirty_cases": case_outputs,
        "invalid_eval_time_cases": invalid_time_cases,
        "optimistic_lock_conflict_caught": conflict_caught,
        "circuit_breaker_tripped": breaker.tripped,
        "breaker_config_hash": breaker.receipt.config_hash if breaker.receipt else "",
        "rollback_receipt": rollback_receipt.to_dict(),
        "ledger_export": export_report.to_dict(),
    }


def _run_claim_drill(runtime: CrabRuntime, snapshot_dir: Path) -> dict[str, Any]:
    """Demonstrate lane-scoped claim breaker, scoped recall blocking, and remedy."""
    claim_cases = load_json_file(
        runtime.project_root / "sample_data" / "dead_crab_claim_cases.json"
    )
    runtime.claim_breaker.add_samples(claim_cases, mode="replace")
    report = runtime.claim_breaker.evaluate_and_trip(note="claim_drill_route_breaker")

    decision_checks: list[dict[str, Any]] = []
    by_route = {a.route_key: a for a in report.assessments}
    for case in claim_cases:
        route_key = f"{case['lake_origin']}->{case['dest_city']}"
        assessment = by_route.get(route_key)
        decision_checks.append(
            {
                "case_id": case["case_id"],
                "route_key": route_key,
                "raw_rate": assessment.raw_claim_rate if assessment else None,
                "shrunk_rate": assessment.shrunk_claim_rate if assessment else None,
                "wilson_lower": assessment.wilson_lower if assessment else None,
                "tripped": assessment.tripped if assessment else False,
                "decision": assessment.decision if assessment else "MISSING",
                "expected_trip": bool(case.get("expect_trip")),
                "matches_expectation": bool(
                    assessment and assessment.tripped == bool(case.get("expect_trip"))
                ),
            }
        )

    # Affected lane recall: 兴化->上海 hot route must carry CIRCUIT_BREAKER_BLOCK
    # on the exact-route pond while the overall pool still ships other lanes.
    affected = execute_recall_pipeline(
        runtime=runtime,
        query_text="兴化 公4.0两 母3.0两 10只 家庭中秋礼盒",
        dest_city="上海",
        requested_boxes=1,
        eval_time_utc="2026-09-14T08:00:00Z",
        trace_id="CLAIM-DRILL-XH-SH",
    )
    affected_route_blocks = [
        bo
        for bo in affected["fusion"]["block_orders"]
        if bo.get("route_key") == "兴化->上海" and bo["block_reason"] == "CIRCUIT_BREAKER_BLOCK"
    ]

    # Healthy short-haul lane recall must remain SHIPPABLE with YCH-EAST-01 top1.
    healthy = execute_recall_pipeline(
        runtime=runtime,
        query_text="阳澄湖 公4.0两 母3.0两 8只 中秋礼盒",
        dest_city="上海",
        requested_boxes=2,
        eval_time_utc="2026-09-14T08:00:00Z",
        trace_id="CLAIM-DRILL-YCH-SH",
    )

    # Severe hard-evidence lane 高邮湖->重庆 evaluated AFTER the heatwave window
    # releases so P5 is the winning rule on GY-WARM-10 (other pond defects aside).
    severe_lane = execute_recall_pipeline(
        runtime=runtime,
        query_text="高邮湖 公3.5两 母2.8两 8只 尝鲜盒",
        dest_city="重庆",
        requested_boxes=1,
        eval_time_utc="2026-09-20T12:00:00Z",
        trace_id="CLAIM-DRILL-GY-CQ",
    )
    severe_route_blocks = [
        bo
        for bo in severe_lane["fusion"]["block_orders"]
        if bo.get("route_key") == "高邮湖->重庆" and bo["block_reason"] == "CIRCUIT_BREAKER_BLOCK"
    ]

    # All-blocked heatwave case -> remedy with exact window release + alternatives.
    remedy_case = execute_recall_pipeline(
        runtime=runtime,
        query_text="阳澄湖 公4.0两 母3.0两 8只",
        dest_city="重庆",
        requested_boxes=1,
        eval_time_utc="2026-09-14T12:00:00Z",
        trace_id="CLAIM-DRILL-REMEDY-CQ",
    )
    remedy = remedy_case.get("remedy") or {}

    # Same malformed evaluation time must raise the identical stable error whether
    # the destination is inside (重庆) or outside (上海) a stop window.
    time_error_consistency: dict[str, Any] = {"consistent": False, "cases": []}
    error_signatures: set[str] = set()
    for city in ("重庆", "上海"):
        try:
            execute_recall_pipeline(
                runtime=runtime,
                query_text="阳澄湖 公4.0两 母3.0两 8只",
                dest_city=city,
                requested_boxes=1,
                eval_time_utc="not-a-valid-timestamp",
                trace_id=f"CLAIM-DRILL-BAD-TS-{city}",
            )
        except InvalidEvaluationTimeError as exc:
            signature = f"{exc.error_code}|{exc}"
            error_signatures.add(signature)
            time_error_consistency["cases"].append(
                {"dest_city": city, "error_code": exc.error_code, "error": str(exc)}
            )
    time_error_consistency["consistent"] = len(error_signatures) == 1 and len(
        time_error_consistency["cases"]
    ) == 2

    export_report = runtime.ledger.export_snapshot(
        snapshot_dir / "crab_claim_drill_snapshot.json"
    )
    return {
        "mode": "claim-drill",
        "circuit_report": report.to_dict(),
        "decision_checks": decision_checks,
        "all_decisions_match_expectation": all(item["matches_expectation"] for item in decision_checks),
        "published_revision": report.receipt.revision if report.receipt else None,
        "published_config_hash": report.receipt.config_hash if report.receipt else "",
        "broadcast_synchronized": bool(report.receipt and report.receipt.all_synchronized()),
        "affected_lane": {
            "route_key": "兴化->上海",
            "fusion_status": affected["fusion"]["status"],
            "circuit_block_ponds": [bo["pond_id"] for bo in affected_route_blocks],
            "open_routes_in_response": affected["claim_circuit"]["open_routes"],
        },
        "healthy_lane": {
            "route_key": "阳澄湖->上海",
            "fusion_status": healthy["fusion"]["status"],
            "top1_pond_id": healthy["fusion"]["ranked_ponds"][0]["pond_id"]
            if healthy["fusion"]["ranked_ponds"]
            else None,
            "intent_lane_circuit_open": healthy["claim_circuit"]["intent_lane_circuit_open"],
        },
        "severe_lane": {
            "route_key": "高邮湖->重庆",
            "fusion_status": severe_lane["fusion"]["status"],
            "circuit_block_ponds": [bo["pond_id"] for bo in severe_route_blocks],
        },
        "remedy": {
            "fusion_status": remedy_case["fusion"]["status"],
            "earliest_reschedule_utc": remedy.get("earliest_reschedule_utc"),
            "alternative_count": len(remedy.get("alternative_specs", [])),
            "top_alternative_pond_id": (
                remedy["alternative_specs"][0]["pond_id"]
                if remedy.get("alternative_specs")
                else None
            ),
            "summary": remedy.get("summary", ""),
        },
        "invalid_time_consistency": time_error_consistency,
        "ledger_export": export_report.to_dict(),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for crab_cold_recall."""
    parser = argparse.ArgumentParser(
        prog="crab-cold-recall",
        description="Live hairy crab multi-path recall & heatwave embargo CLI",
    )
    parser.add_argument(
        "--db-path",
        default="",
        help="Optional SQLite WAL database path (defaults to CRAB_DB_PATH or temp DB for demos)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run realistic Mid-Autumn recall and policy propagation demo")
    sub.add_parser("degraded", help="Run dirty edge-case, OOD, boundary, and lock conflict drill")
    sub.add_parser(
        "claim-drill",
        help="Run lane-scoped dead-crab claim breaker, scoped blocking, and remedy drill",
    )

    recall_cmd = sub.add_parser("recall", help="Execute a single live crab recall query")
    recall_cmd.add_argument("--query", required=True, help="Search query text")
    recall_cmd.add_argument("--city", required=True, help="Destination delivery city")
    recall_cmd.add_argument("--boxes", type=int, default=1, help="Requested box count")
    recall_cmd.add_argument("--at", default="", help="Evaluation timestamp ISO-8601 UTC")

    upd_cmd = sub.add_parser("update-embargo", help="Update embargo policy under optimistic lock")
    upd_cmd.add_argument("--expected-revision", type=int, required=True)
    upd_cmd.add_argument("--city", default="", help="City temperature override target")
    upd_cmd.add_argument("--temp", type=float, default=None, help="Override forecast temperature C")
    upd_cmd.add_argument("--heatwave-temp", type=float, default=None, help="New heatwave threshold C")
    upd_cmd.add_argument("--note", default="cli_policy_update")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    explicit_db = args.db_path or os.environ.get("CRAB_DB_PATH", "").strip()
    if args.command in ("demo", "degraded", "claim-drill") and not explicit_db:
        with tempfile.TemporaryDirectory(prefix="crab_cold_cli_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            runtime = build_crab_runtime(db_path=tmp_path / "crab_recall.db")
            if args.command == "demo":
                payload = _run_demo(runtime, tmp_path)
            elif args.command == "claim-drill":
                payload = _run_claim_drill(runtime, tmp_path)
            else:
                payload = _run_degraded(runtime, tmp_path)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

    db_file = Path(explicit_db or "var/crab_recall.db")
    runtime = build_crab_runtime(db_path=db_file)

    if args.command == "demo":
        payload = _run_demo(runtime, db_file.parent)
    elif args.command == "degraded":
        payload = _run_degraded(runtime, db_file.parent)
    elif args.command == "claim-drill":
        payload = _run_claim_drill(runtime, db_file.parent)
    elif args.command == "recall":
        payload = execute_recall_pipeline(
            runtime=runtime,
            query_text=args.query,
            dest_city=args.city,
            requested_boxes=args.boxes,
            eval_time_utc=args.at,
        )
    elif args.command == "update-embargo":
        overrides = {args.city: args.temp} if (args.city and args.temp is not None) else {}
        receipt = runtime.policy_store.update_embargo_policy(
            PolicyUpdateCommand(
                expected_revision=args.expected_revision,
                city_temp_overrides=overrides,
                heatwave_temp_c=args.heatwave_temp,
                note=args.note,
            )
        )
        payload = receipt.to_dict()
    else:
        parser.print_help()
        return 2

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
