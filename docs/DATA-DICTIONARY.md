# 数据字典：`crab_cold_recall`

## 1. 蟹塘库存对象 (`CrabPondProfile`)

| 字段名 | 类型 | 说明 | 示例 |
| --- | --- | --- | --- |
| `pond_id` | `string` | 蟹塘唯一编号 | `"YCH-EAST-01"` |
| `title` | `string` | 商品与塘口展示标题 | `"阳澄湖东湖核心围网 公4.0两母3.0两 8只中秋礼盒"` |
| `lake_origin` | `string` | 产区湖区名称 | `"阳澄湖"` |
| `sub_area` | `string` | 细分养殖圩区 | `"东湖巴城"` |
| `male_liang` | `float` | 公蟹单只规格（两） | `4.0` |
| `female_liang` | `float` | 母蟹单只规格（两） | `3.0` |
| `box_count` | `int` | 单盒装蟹只数 | `8` |
| `gift_tier` | `string` | 礼盒档位 | `"尊享礼盒"` / `"商务礼盒"` / `"家常尝鲜"` |
| `cold_chain_grade` | `float` | 冷链履约等级 `[0, 1]` | `1.0` |
| `dissolved_oxygen_mg_l` | `float` | 塘口溶氧浓度 (mg/L) | `7.4` |
| `water_temp_c` | `float` | 塘口表层水温 (°C) | `24.2` |
| `daily_quota_boxes` | `int` | 当日剩余可发盒数配额 | `260` |
| `transit_hours_by_city` | `map<string, float>` | 至各目的城市直达预计耗时（小时） | `{"上海": 6.0}` |
| `hist_clicks` | `int` | 历史曝光点击次数 | `420` |
| `hist_impressions` | `int` | 历史曝光次数 | `1500` |
| `hist_pos` | `int` | 历史平均展示位次（>=1） | `1` |

## 2. 检索意图对象 (`CrabQueryIntent`)

| 字段名 | 类型 | 说明 |
| --- | --- | --- |
| `trace_id` | `string` | 单次检索追踪号 |
| `raw_query` | `string` | 经 NFKC 规范化后的原始检索文本 |
| `normalized_tokens` | `list<string>` | 产区词、领域词与汉字二元组切分结果 |
| `lake_preference` | `string \| null` | 解析出的偏好湖区 |
| `male_liang` / `female_liang` | `float \| null` | 校验通过的公/母蟹两重，超界 `[1.5, 7.0]` 置空并记异常 |
| `box_count` | `int \| null` | 校验通过的单盒只数，超界 `[2, 24]` 置空并记异常 |
| `eval_time_utc` | `string` | 统一转换后的 ISO-8601 UTC 评估时间 |
| `domain_signal_strength` | `float` | 生鲜蟹类领域信号强度 `[0.0, 1.0]` |
| `degraded` | `bool` | 是否存在退化异常标记 |
| `anomalies` | `list<IntentAnomaly>` | 异常编码、字段名、原值与说明 |

## 3. 禁售拦截单 (`BlockOrder`)

| 字段名 | 类型 | 说明 |
| --- | --- | --- |
| `block_order_id` | `string` | 拦截单编号 (`blk-...`) |
| `trace_id` | `string` | 关联查询追踪号 |
| `pond_id` | `string` | 被拦截蟹塘编号 |
| `dest_city` | `string` | 履约目的城市 |
| `winning_rule_id` | `string` | 优先级仲裁胜出的禁售规则 ID |
| `winning_priority` | `int` | 胜出规则数值优先级 |
| `block_reason` | `string` | 拦截原因编码（如 `OVERHEAT_EMBARGO`、`OXYGEN_STARVATION_BLOCK`、`CIRCUIT_BREAKER_BLOCK`） |
| `matched_rule_ids` | `list<string>` | 全部命中的规则列表（按优先级降序） |
| `config_hash` | `string` | 裁决时绑定的禁售策略哈希 |
| `route_key` | `string` | 履约线路键 `湖区->目的城市`（如 `兴化->上海`），线路级熔断的作用域 |
| `circuit_scope` | `string` | P5 熔断作用域：`GLOBAL`（全局开关）/ `ROUTE`（线路集合）/ `NONE` |

## 3.1 线路理赔熔断对象（M8 `dead_crab_claim_breaker`）

| 对象 | 字段 | 类型 | 说明 |
| --- | --- | --- | --- |
| `RouteClaimSample` | `lake_origin` / `dest_city` | `string` | 线路两端（产区湖区 / 目的城市），派生 `route_key` |
|  | `claim_count` / `shipment_count` | `int` | 死蟹理赔数与发货样本量（`0 <= claims <= shipments`），支持 `claims`/`shipments` 等别名入参 |
|  | `occurred_at_utc` / `case_id` | `string` | 观测时间（可选，用于 `as_of` 过滤）与样本编号 |
| `RouteRiskAssessment` | `raw_claim_rate` | `float` | 线路原始理赔率 `claims/shipments` |
|  | `pooled_claim_rate` | `float` | 全量线路池化理赔率，作为收缩先验均值 |
|  | `shrunk_claim_rate` | `float` | Beta-Binomial 收缩后率 `(claims + p_pool*k)/(shipments + k)` |
|  | `wilson_lower` / `wilson_upper` | `float` | Wilson 95% 置信区间上下界 |
|  | `sufficient_sample` / `hard_evidence` / `severe_signal` | `bool` | 样本量达标（≥`min_route_shipments`）/ 硬证据（claims≥5 且 Wilson 下界>阈值）/ 严重倍数信号 |
|  | `tripped` / `decision` / `reasons` | `bool`/`string`/`list<string>` | 最终裁决：`OPEN_SHRUNK_RATE`、`OPEN_HARD_EVIDENCE`、`CLOSED_SMALL_SAMPLE`、`CLOSED_BELOW_THRESHOLD`、`NO_DATA`、`DISABLED` |
| `RouteCircuitReport` | `tripped_routes` | `list<string>` | 本次评估熔断的线路键集合 |
|  | `receipt` / `auto_published` | `PolicyBroadcastReceipt` / `bool` | 越线发布后的 WAL 广播回执（含新 `revision` 与 `config_hash`） |
| `FulfillmentRemedy` | `earliest_reschedule_utc` | `string \| null` | 命中高温半开窗的最早解除时刻（= 窗口右端点，归一化 `...Z`） |
|  | `reschedule_options` | `list<RescheduleOption>` | 每个命中城市窗口的 `[start, end)` 与 `available_after_utc` |
|  | `alternative_specs` | `list<AlternativeSpec>` | 经 M4 门控在候选时间复算为可发的塘口规格（含 `proposed_requested_boxes`、`quota_adjusted`、`shippable_at_utc`、`match_score`） |
|  | `suggested_actions` / `summary` | `list<RemedyAction>` / `string` | 动作码（`RESCHEDULE_AFTER_WINDOW_END`、`CHOOSE_ALTERNATIVE_SPEC`、`REDUCE_BOXES_WITHIN_DAILY_QUOTA`、`ROUTE_CIRCUIT_HOLD`、`NO_LIVE_ROUTE_WITHIN_TRANSIT_CAP`、`POND_SAFETY_HOLD`）与中文摘要 |

召回响应顶层新增 `claim_circuit`（`open_routes`、`intent_lane`、`intent_lane_circuit_open`、`lane_assessments` 等）与 `remedy`；`FusionOutcome.remedy` 同步进入 `fusion` JSON 与台账 payload。

## 4. 策略版本与台账表 (SQLite WAL)

| 表名 | 主键 | 核心列 |
| --- | --- | --- |
| `crab_policy_revisions` | `revision` | `config_hash`, `payload_json`, `status`, `created_at_utc`, `note` |
| `crab_policy_active_head` | `singleton_id` | `active_revision`, `config_hash`, `updated_at_utc` |
| `crab_recall_ledger_entries` | `trace_id` | `query_text`, `dest_city`, `config_hash`, `policy_revision`, `fusion_status`, `free_energy` |
| `crab_block_orders` | `block_order_id` | `trace_id`, `pond_id`, `winning_rule_id`, `block_reason`, `config_hash`（payload JSON 另含 `route_key`/`circuit_scope`） |
| `crab_policy_sync_events` | `event_id` | `subscriber_name`, `revision`, `config_hash`, `synced_at_utc` |
| `crab_route_claim_samples` (M8) | `route_key` | `lake_origin`, `dest_city`, `claim_count`, `shipment_count`, `last_occurred_at_utc`, `updated_at_utc`（按线路累加聚合，UPSERT） |

策略 payload（`crab_policy_revisions.payload_json`）在既有字段外新增：

| 键 | 类型 | 说明 |
| --- | --- | --- |
| `circuit_open_routes` | `list<string>` | 线路级熔断集合，元素为 `湖区->城市`；M4 仅拦截这些线路的塘口；参与 `config_hash` 规范哈希 |
| `route_circuit.enabled` | `bool` | M8 线路熔断总开关（默认 `true`） |
| `route_circuit.min_route_shipments` | `int` | 主规则最小发货样本量（默认 30） |
| `route_circuit.min_hard_claims` | `int` | 硬证据车道最小理赔数（默认 5） |
| `route_circuit.prior_strength` | `float` | Beta 收缩先验等效样本量 k（默认 40） |
| `route_circuit.wilson_confidence` | `float` | Wilson 区间置信度（默认 0.95） |
| `route_circuit.severe_rate_multiplier` | `float` | 严重信号相对阈值倍数（默认 2.0） |
| `route_circuit.min_global_shipments` | `int` | 池化率越线信号的最小总样本量（默认 200） |

严格时间错误对象 `InvalidEvaluationTimeError`（`core/time_utils.py`，别名 `InvalidTimestampError`/`InvalidEvalTimeError`）携带 `error_code="INVALID_EVALUATION_TIME"`、`field_name="eval_time_utc"` 与 `raw_value`，HTTP 映射为 400。
