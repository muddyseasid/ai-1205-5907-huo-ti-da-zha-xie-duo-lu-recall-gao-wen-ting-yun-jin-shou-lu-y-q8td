# 技术规约：`crab_cold_recall`

## 1. 设计目标与约束

本项目面向中秋礼盒活体大闸蟹检索与冷链履约场景，在仅使用 Python 3.11 标准库的约束下，完成从检索意图解析、多路异构召回、高温/断氧禁售门控、分数校准融合与 OOD 拒识，到 SQLite WAL 乐观锁策略更新及审计台账落盘的完整工程实现。

## 2. 系统架构与有向无环图（DAG）

```mermaid
flowchart LR
    M1["M1: crab_intent_parser"] --> M2["M2: lake_origin_recall"]
    M1 --> M3["M3: weight_tier_recall"]
    M1 --> M4["M4: heatwave_embargo_gate"]
    M2 --> M4
    M3 --> M4
    M1 --> M5["M5: crab_rank_fusion"]
    M2 --> M5
    M3 --> M5
    M4 --> M5
    M5 --> M8["M8: dead_crab_claim_breaker"]
    M4 --> M8
    M8 --> M7["M7: crab_recall_ledger"]
    M1 --> M7
    M4 --> M7
    M5 --> M7
    M6["M6: embargo_policy_store"] --> M2
    M6 --> M4
    M6 --> M7
    M8 -. publish circuit_open_routes .-> M6
    M8 -. reuse gate evaluator .-> M4
    CORE["core/crab_wal_db.py + core/time_utils.py"] --> M6
    CORE --> M7
    CORE --> M8
```

所有跨模块依赖仅通过对方包的 `__init__.py`、`contracts.py` 或 `service.py` 暴露的数据契约与服务接口进行，禁止跨包引用私有算法模块。

## 3. 核心状态机与履约规则

### 3.1 融合状态输出分类

1. **`OOD_REJECTED`**：`domain_signal_strength < ood_min_domain_signal` 或 Helmholtz 自由能 $E(x) > \text{ood\_energy\_threshold}$ 时触发，直接拒绝非生鲜异域查询。
2. **`EMPTY_RECALL`**：生鲜领域查询在索引为空或无任何候选召回时返回空保护结果，不产生除零或空序列异常。
3. **`ALL_EMBARGO_BLOCKED`**：候选塘口全部被高温停运或断氧规则拦截时，返回降级建议并保留完整 `BlockOrder` 列表；M8 同时输出 `FulfillmentRemedy`——结合高温半开窗右端点给出最早改约时间，并对全量塘口目录在候选时间重跑同一门控（含配额下调），仅把复算通过的规格列为 `alternative_specs`。
4. **`SHIPPABLE`**：存在至少一个可活发塘口，输出经 Z-Score + RRF + IPS 纠偏排序及 max-shift Softmax 概率分布的推荐列表。

### 3.2 高温停运禁售裁决优先级

当单个塘口同时命中多条禁售规则时，门控器按 `(priority DESC, rule_id ASC)` 裁决胜出规则：

- `P1_EXTREME_HEATWAVE` (priority=100) -> `BLOCK` (`OVERHEAT_EMBARGO`)
- `P5_CIRCUIT_BREAKER_HOLD` (priority=95) -> `BLOCK` (`CIRCUIT_BREAKER_BLOCK`)
- `P2_OXYGEN_DEFICIT` (priority=90) -> `BLOCK` (`OXYGEN_STARVATION_BLOCK`)
- `P3_WATER_TEMP_SPIKE` (priority=85) -> `BLOCK` (`WATER_TEMP_OVERHEAT_BLOCK`)
- `P4_TRANSIT_DURATION_CAP` (priority=80) -> `BLOCK` (`TRANSIT_TIMEOUT_BLOCK`)
- `P6_HEAT_ADVISORY_ICEPACK` (priority=60) -> `ALLOW_WITH_ICE_PACK`
- `P7_QUOTA_SHORTFALL` (priority=50) -> `BLOCK` (`QUOTA_EXCEEDED_BLOCK`)

`P5` 有两个作用域：策略 `circuit_open=true` 为全局熔断，对所有线路生效；`circuit_open_routes` 中的 `<湖区>-><目的城市>` 线路键（`build_route_key`）为线路级熔断，仅命中该线路塘口。`BlockOrder` 携带 `route_key` 与 `circuit_scope`（`GLOBAL`/`ROUTE`/`NONE`）。优先级仲裁不变：线路熔断与高温窗同时命中时仍由 P1 胜出。

### 3.3 死蟹理赔线路级熔断（M8）

- 线路键 `route_key = f"{lake_origin}->{dest_city}"`，理赔样本为 `RouteClaimSample(claim_count, shipment_count)`，按线路在 SQLite 表 `crab_route_claim_samples` 中累加聚合。
- 小样本防误停：线路后验收缩率 `shrunk = (claims + p_pool * k) / (shipments + k)`，其中 `p_pool` 为全量线路池化理赔率、`k=prior_strength`（默认 40）；主熔断规则要求 `shipments >= min_route_shipments`（默认 30）且 `shrunk >= dead_crab_claim_threshold`（默认 0.035）。
- 险情不被池化冲淡：每条线路独立裁决；另设硬证据车道——`claims >= min_hard_claims`（默认 5）且 Wilson 95% 置信下界 `wilson_lower > threshold` 时，即使样本量不足 30 也立即 `OPEN_HARD_EVIDENCE`。
- 熔断发布：越线线路集合与策略中既有 `circuit_open_routes` 取并集，经 M6 `PolicyUpdateCommand(circuit_open_routes=...)` 在 `BEGIN IMMEDIATE` + `expected_revision` 乐观锁事务内发布为新 revision 并广播 `config_hash`；并发发布遇到 `OptimisticLockConflictError` 时重读 head、合并后重试一次。
- 并发召回隔离：HTTP 服务为 `ThreadingHTTPServer`，召回只读已发布策略；线路熔断只影响对应线路塘口，健康短途（如 `阳澄湖->上海` 6h）评估结果仍为 `ALLOW`。

### 3.4 评估时间严格校验与恢复建议

- 召回接口在 M1 解析之前调用 `core.time_utils.normalize_evaluation_time`：空时间沿用“当前 UTC”安全默认；**任何非空但无法按 ISO-8601 解析的 `eval_time_utc` 立即抛出 `InvalidEvaluationTimeError`（错误码 `INVALID_EVALUATION_TIME`，HTTP 400）**。校验先于时间窗与熔断逻辑，因此相同坏输入在目的城市处于/不处于高温停运窗时返回完全一致的错误类型、错误码与文案。
- `FulfillmentRemedy` 由 `build_fulfillment_remedy` 生成：对包含评估时刻的城市半开窗输出 `RescheduleOption(available_after_utc=window_end)`（右端点解除）；候选时间序列为 `[评估时刻, 各窗右端点]`，对全量塘口重跑 `evaluate_pond_against_policy`，配额不足时再以 `min(requested_boxes, daily_quota_boxes)` 复算；仅收集裁决为 `ALLOW`/`ALLOW_WITH_ICE_PACK` 的规格，按规格匹配度与短途时效排序返回。若时效硬约束在窗解除后仍不可满足，则明确返回 `NO_LIVE_ROUTE_WITHIN_TRANSIT_CAP` 且不虚构替代规格。

### 3.5 SQLite WAL 持久化与原子快照

- 数据库连接初始化开启 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA busy_timeout=5000`。
- 策略发布、回滚与熔断切换均在 `BEGIN IMMEDIATE` 事务中校验 `expected_revision == actual_revision`；若版本不匹配立即回滚并抛出 `OptimisticLockConflictError`（HTTP 409）。
- 策略快照与台账导出均采用 `tempfile.mkstemp` + `fsync` + `os.replace` 原子写入。
