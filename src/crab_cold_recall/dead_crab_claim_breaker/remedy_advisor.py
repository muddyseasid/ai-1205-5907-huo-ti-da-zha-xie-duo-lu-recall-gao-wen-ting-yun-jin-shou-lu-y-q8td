"""Recovery advisor for ``ALL_EMBARGO_BLOCKED`` recall results.

When every candidate is blocked the advisor does not invent alternatives:

1. It locates the destination city's half-open high-temperature windows that
   contain the evaluation instant and derives the earliest *release* time
   (the window's exclusive right endpoint, normalized to UTC).
2. It re-runs the **same priority-arbitrated gate** over the full pond catalog
   at those candidate times, additionally trying quota-feasible box counts
   when ``P7_QUOTA_SHORTFALL`` is the binding constraint.
3. Only ponds whose re-evaluation returns ``ALLOW`` / ``ALLOW_WITH_ICE_PACK``
   are emitted as :class:`AlternativeSpec` -- i.e. genuinely shippable specs,
   ranked by spec match and short-haul transit time.

The evaluation timestamp is validated strictly up front, so a malformed time
raises :class:`InvalidEvaluationTimeError` before any window branching.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Iterable

from crab_cold_recall.core.time_utils import normalize_evaluation_time, parse_evaluation_time
from crab_cold_recall.crab_intent_parser.contracts import CrabQueryIntent
from crab_cold_recall.dead_crab_claim_breaker.contracts import (
    AlternativeSpec,
    FulfillmentRemedy,
    RemedyAction,
    RescheduleOption,
)
from crab_cold_recall.heatwave_embargo_gate.contracts import (
    CityHeatwaveWindow,
    GateBatchOutcome,
    build_route_key,
)
from crab_cold_recall.heatwave_embargo_gate.embargo_evaluator import (
    evaluate_pond_against_policy,
    is_in_half_open_utc_window,
)
from crab_cold_recall.lake_origin_recall.contracts import CrabPondProfile


def _spec_match_score(intent: CrabQueryIntent, pond: CrabPondProfile, transit_hours: float) -> float:
    """Rank alternatives by intent spec fidelity, then prefer short-haul lanes."""
    score = 0.0
    if intent.lake_preference and pond.lake_origin == intent.lake_preference:
        score += 10.0
    if intent.male_liang is not None:
        if pond.male_liang > 0:
            score -= abs(pond.male_liang - intent.male_liang)
        else:
            score -= 2.0  # all-female pond cannot match a male-weight request
    if intent.female_liang is not None and pond.female_liang > 0:
        score -= abs(pond.female_liang - intent.female_liang)
    if intent.box_count is not None:
        score -= 0.25 * abs(pond.box_count - intent.box_count)
    score -= 0.02 * max(0.0, transit_hours)  # healthy short-haul preferred
    return score


def _build_reschedule_options(
    intent: CrabQueryIntent,
    policy: dict[str, Any],
    eval_dt: Any,
) -> tuple[list[RescheduleOption], list[str]]:
    options: list[RescheduleOption] = []
    candidate_times: list[str] = []
    for raw_win in policy.get("embargo_cities", []):
        win = CityHeatwaveWindow.from_dict(raw_win)
        if win.city != intent.dest_city:
            continue
        if not is_in_half_open_utc_window(
            eval_dt, win.window_start_utc, win.window_end_utc
        ):
            continue
        start_norm = normalize_evaluation_time(win.window_start_utc)
        end_norm = normalize_evaluation_time(win.window_end_utc)
        options.append(
            RescheduleOption(
                dest_city=win.city,
                window_start_utc=start_norm,
                window_end_utc=end_norm,
                available_after_utc=end_norm,
            )
        )
        if end_norm not in candidate_times:
            candidate_times.append(end_norm)
    options.sort(key=lambda opt: opt.available_after_utc)
    return options, candidate_times


def _find_shippable_variant(
    pond: CrabPondProfile,
    intent: CrabQueryIntent,
    candidate_time: str,
    policy: dict[str, Any],
    config_hash: str,
) -> tuple[Any, int, bool] | None:
    """Re-evaluate one pond at ``candidate_time``; try quota-reduced boxes.

    Returns ``(evaluation, proposed_boxes, quota_adjusted)`` for the first
    shippable variant, or ``None`` when no variant passes the gate.
    """
    time_intent = replace(intent, eval_time_utc=candidate_time)
    evaluation, _block = evaluate_pond_against_policy(
        pond=pond,
        intent=time_intent,
        policy=policy,
        config_hash=config_hash,
    )
    if evaluation.shippable:
        return evaluation, int(intent.requested_boxes), False

    quota_short = "P7_QUOTA_SHORTFALL" in evaluation.matched_rule_ids or (
        pond.daily_quota_boxes < int(intent.requested_boxes)
    )
    if quota_short and pond.daily_quota_boxes >= 1:
        alt_boxes = max(1, min(int(intent.requested_boxes), int(pond.daily_quota_boxes)))
        if alt_boxes < int(intent.requested_boxes):
            box_intent = replace(time_intent, requested_boxes=alt_boxes)
            alt_eval, _alt_block = evaluate_pond_against_policy(
                pond=pond,
                intent=box_intent,
                policy=policy,
                config_hash=config_hash,
            )
            if alt_eval.shippable:
                return alt_eval, alt_boxes, True
    return None


def build_fulfillment_remedy(
    *,
    intent: CrabQueryIntent,
    ponds: Iterable[CrabPondProfile],
    gate_outcome: GateBatchOutcome,
    policy: dict[str, Any],
    config_hash: str,
    max_alternatives: int = 5,
) -> FulfillmentRemedy:
    """Build a deterministic reschedule/alternative remedy for a blocked recall."""
    # Strict validation first: malformed eval time must error identically in and
    # out of any embargo window (this call is shared by pipeline and direct use).
    eval_dt = parse_evaluation_time(intent.eval_time_utc)
    eval_stamp = eval_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    blocking_reasons = tuple(
        dict.fromkeys(bo.block_reason for bo in gate_outcome.block_orders)
    )
    # Every rule that fired on any blocked candidate (including rules that lost
    # priority arbitration). Structural constraints such as the transit cap
    # remain true even when P1 heatwave is the winning block reason.
    matched_rule_ids = {
        rule_id
        for bo in gate_outcome.block_orders
        for rule_id in bo.matched_rule_ids
    }

    reschedule_options, release_times = _build_reschedule_options(intent, policy, eval_dt)
    earliest = reschedule_options[0].available_after_utc if reschedule_options else None

    # Candidate evaluation times: now first (catches quota/spec-only blocks),
    # then each window release instant chronologically.
    candidate_times: list[str] = [eval_stamp]
    for stamp in release_times:
        if stamp not in candidate_times:
            candidate_times.append(stamp)
    candidate_times.sort()
    # Ensure the original evaluation instant is always tried even if sorting
    # moves it relative to release stamps (release is always after eval anyway).
    if eval_stamp not in candidate_times:
        candidate_times.insert(0, eval_stamp)

    unique_ponds: dict[str, CrabPondProfile] = {}
    for pond in ponds:
        if pond.pond_id not in unique_ponds:
            unique_ponds[pond.pond_id] = pond

    found: dict[str, AlternativeSpec] = {}
    for candidate_time in candidate_times:
        for pond in unique_ponds.values():
            if pond.pond_id in found:
                continue
            variant = _find_shippable_variant(
                pond=pond,
                intent=intent,
                candidate_time=candidate_time,
                policy=policy,
                config_hash=config_hash,
            )
            if variant is None:
                continue
            evaluation, proposed_boxes, quota_adjusted = variant
            transit_hours = float(
                pond.transit_hours_by_city.get(intent.dest_city, 30.0)
            )
            match_score = _spec_match_score(intent, pond, transit_hours)
            reasons: list[str] = [f"GATE_{evaluation.verdict}"]
            if quota_adjusted:
                reasons.append(
                    f"BOXES_ADJUSTED_TO_QUOTA:{proposed_boxes}<={pond.daily_quota_boxes}"
                )
            if evaluation.ice_pack_required:
                reasons.append("ICE_PACK_REQUIRED")
            if candidate_time != eval_stamp:
                reasons.append(f"SHIPPABLE_AFTER_WINDOW_RELEASE:{candidate_time}")
            found[pond.pond_id] = AlternativeSpec(
                pond_id=pond.pond_id,
                title=pond.title,
                lake_origin=pond.lake_origin,
                route_key=build_route_key(pond.lake_origin, intent.dest_city),
                male_liang=pond.male_liang,
                female_liang=pond.female_liang,
                box_count=pond.box_count,
                gift_tier=pond.gift_tier,
                proposed_requested_boxes=proposed_boxes,
                daily_quota_boxes=pond.daily_quota_boxes,
                quota_adjusted=quota_adjusted,
                transit_hours=transit_hours,
                ambient_temp_c=evaluation.ambient_temp_c,
                ice_pack_required=evaluation.ice_pack_required,
                gate_verdict=evaluation.verdict,
                winning_rule_id=evaluation.winning_rule_id,
                shippable_at_utc=candidate_time,
                match_score=match_score,
                reasons=tuple(reasons),
            )

    alternatives = tuple(
        sorted(
            found.values(),
            key=lambda alt: (-alt.match_score, alt.transit_hours, alt.pond_id),
        )[: max(1, max_alternatives)]
    )

    actions: list[RemedyAction] = []
    if reschedule_options:
        first = reschedule_options[0]
        actions.append(
            RemedyAction(
                code="RESCHEDULE_AFTER_WINDOW_END",
                message=(
                    f"{intent.dest_city}高温停运半开窗为 "
                    f"[{first.window_start_utc}, {first.window_end_utc})，"
                    f"最早可改约至 {first.available_after_utc}（右端点准时解除）之后发货。"
                ),
            )
        )
    if any(alt.quota_adjusted for alt in alternatives):
        adjusted = [alt for alt in alternatives if alt.quota_adjusted]
        actions.append(
            RemedyAction(
                code="REDUCE_BOXES_WITHIN_DAILY_QUOTA",
                message=(
                    "原采购箱数超过塘口当日配额；已按实际配额给出可发箱数，"
                    + "、".join(f"{alt.pond_id}->{alt.proposed_requested_boxes}盒" for alt in adjusted[:3])
                    + "。"
                ),
            )
        )
    if alternatives:
        top = alternatives[0]
        actions.append(
            RemedyAction(
                code="CHOOSE_ALTERNATIVE_SPEC",
                message=(
                    f"经同一禁售门控复算，{top.shippable_at_utc} 起 "
                    f"{len(alternatives)} 个替代规格实际可发，首选 "
                    f"{top.pond_id}（{top.lake_origin}，{top.male_liang:g}公/"
                    f"{top.female_liang:g}母，{top.box_count}只，"
                    f"短途 {top.transit_hours:g}h）。"
                ),
            )
        )
    if "CIRCUIT_BREAKER_BLOCK" in blocking_reasons or "P5_CIRCUIT_BREAKER_HOLD" in matched_rule_ids:
        actions.append(
            RemedyAction(
                code="ROUTE_CIRCUIT_HOLD",
                message=(
                    "受影响线路的死蟹理赔熔断已触发，仅该湖区->城市线路停发；"
                    "其他未熔断的健康短途线路仍可照常下单，或等待熔断策略恢复后改约。"
                ),
            )
        )
    max_transit = float(policy.get("max_live_transit_hours", 36.0))
    if (
        "TRANSIT_TIMEOUT_BLOCK" in blocking_reasons
        or "P4_TRANSIT_DURATION_CAP" in matched_rule_ids
    ) and not alternatives:
        actions.append(
            RemedyAction(
                code="NO_LIVE_ROUTE_WITHIN_TRANSIT_CAP",
                message=(
                    f"库存中没有至 {intent.dest_city} 且直达时效 <= {max_transit:g}h 的活发线路，"
                    "改约时间无法消除时效硬约束，建议更换近邻城市仓或选择冷冻蟹替代规格。"
                ),
            )
        )
    elif not alternatives and (
        "OXYGEN_STARVATION_BLOCK" in blocking_reasons
        or "WATER_TEMP_OVERHEAT_BLOCK" in blocking_reasons
        or "P2_OXYGEN_DEFICIT" in matched_rule_ids
        or "P3_WATER_TEMP_SPIKE" in matched_rule_ids
    ):
        actions.append(
            RemedyAction(
                code="POND_SAFETY_HOLD",
                message="候选塘口存在溶氧/水温安全隐患且无通过门控的替代塘口，建议人工复核塘口状态后改约。",
            )
        )
    if not actions:
        actions.append(
            RemedyAction(
                code="MANUAL_FULFILLMENT_REVIEW",
                message="暂无自动改约时间或可发替代规格，建议履约值班结合最新天气与配额人工处理。",
            )
        )

    actionable = bool(reschedule_options or alternatives)
    if actionable:
        if earliest and alternatives:
            summary = (
                f"{intent.dest_city}候选全被拦：最早改约时间 {earliest}；"
                f"在该时间（及当前）经门控复算有 {len(alternatives)} 个实际可发替代规格，"
                f"首选 {alternatives[0].pond_id}。"
            )
        elif earliest:
            summary = (
                f"{intent.dest_city}候选全被拦：可改约至 {earliest} 高温窗解除后；"
                "但受时效/配额/塘口安全约束，当前目录无确认可发的替代规格。"
            )
        else:
            summary = (
                f"{intent.dest_city}候选全被拦：无需等待高温窗，"
                f"已有 {len(alternatives)} 个配额内或不同规格的实际可发替代，"
                f"首选 {alternatives[0].pond_id}。"
            )
    else:
        summary = (
            f"{intent.dest_city}候选全被拦且无自动恢复路径"
            f"（原因：{', '.join(blocking_reasons) or 'UNKNOWN'}），建议人工履约评审。"
        )

    return FulfillmentRemedy(
        status="ACTIONABLE" if actionable else "NO_AUTOMATED_REMEDY",
        dest_city=intent.dest_city,
        eval_time_utc=eval_stamp,
        blocking_reasons=blocking_reasons,
        reschedule_options=tuple(reschedule_options),
        earliest_reschedule_utc=earliest,
        alternative_specs=alternatives,
        suggested_actions=tuple(actions),
        summary=summary,
    )
