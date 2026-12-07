# 架构与核心设计 · 活体大闸蟹多路召回与高温停运禁售履约联动 (`crab_cold_recall`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `crab_intent_parser` | 公母两重/湖区/只数意图解析与退化异常标记 | `src/crab_cold_recall/crab_intent_parser/contracts.py` `src/crab_cold_recall/crab_intent_parser/intent_extractor.py` `src/crab_cold_recall/crab_intent_parser/service.py` | `tests/test_crab_intent_parser.py` |
| `lake_origin_recall` | 阳澄湖/固城湖/兴化产区词法 BM25 召回与策略哈希绑定 | `src/crab_cold_recall/lake_origin_recall/contracts.py` `src/crab_cold_recall/lake_origin_recall/lake_bm25_recall.py` `src/crab_cold_recall/lake_origin_recall/service.py` | `tests/test_lake_origin_recall.py` |
| `weight_tier_recall` | 公母两重与礼盒规格 8 维向量余弦相似度召回 | `src/crab_cold_recall/weight_tier_recall/contracts.py` `src/crab_cold_recall/weight_tier_recall/spec_vec_recall.py` `src/crab_cold_recall/weight_tier_recall/service.py` | `tests/test_weight_tier_recall.py` |
| `heatwave_embargo_gate` | 显式优先级裁决与半开 UTC 高温停运时间窗拦截 | `src/crab_cold_recall/heatwave_embargo_gate/contracts.py` `src/crab_cold_recall/heatwave_embargo_gate/embargo_evaluator.py` `src/crab_cold_recall/heatwave_embargo_gate/service.py` | `tests/test_heatwave_embargo_gate.py` |
| `crab_rank_fusion` | Z-Score/RRF 融合、IPS 纠偏、max-shift Softmax、空集保护与自由能 OOD 拒识 | `src/crab_cold_recall/crab_rank_fusion/contracts.py` `src/crab_cold_recall/crab_rank_fusion/calibrated_fusion.py` `src/crab_cold_recall/crab_rank_fusion/service.py` | `tests/test_crab_rank_fusion.py` |
| `embargo_policy_store` | SQLite WAL `BEGIN IMMEDIATE` 乐观锁策略更新、回滚与跨模块哈希广播 | `src/crab_cold_recall/embargo_policy_store/contracts.py` `src/crab_cold_recall/embargo_policy_store/policy_wal_store.py` `src/crab_cold_recall/embargo_policy_store/service.py` | `tests/test_embargo_policy_store.py` |
| `crab_recall_ledger` | 召回池、禁售拦截单、同步事件持久化及原子 JSON 快照导出 | `src/crab_cold_recall/crab_recall_ledger/contracts.py` `src/crab_cold_recall/crab_recall_ledger/recall_journal.py` `src/crab_cold_recall/crab_recall_ledger/service.py` | `tests/test_crab_recall_ledger.py` |
| `dead_crab_claim_breaker` (M8) | 线路级死蟹理赔聚合、小样本收缩/Wilson 裁决、`circuit_open_routes` 发布、全拦恢复建议与严格时间校验 | `src/crab_cold_recall/dead_crab_claim_breaker/contracts.py` `risk_model.py` `claim_store.py` `remedy_advisor.py` `service.py`；`src/crab_cold_recall/core/time_utils.py` | `tests/test_dead_crab_claim_breaker.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | `heatwave_embargo_gate`：多条禁售/加冰规则同时命中时，按 `(-priority, rule_id)` 显式裁决，杜绝规则列表顺序敏感或低优先级 `ALLOW_WITH_ICE_PACK` 覆盖硬禁运 | `src/crab_cold_recall/heatwave_embargo_gate/embargo_evaluator.py:56` | `tests/test_heatwave_embargo_gate.py::TestHeatwaveEmbargoGate::test_explicit_priority_arbitration_order_independent` |
| INV-02 | `heatwave_embargo_gate`：高温停运城市时间窗强制归一化为 UTC 并采用半开区间 `start <= t < end`，确保左端点生效、右端点准时解除 | `src/crab_cold_recall/heatwave_embargo_gate/embargo_evaluator.py:32` | `tests/test_heatwave_embargo_gate.py::TestHeatwaveEmbargoGate::test_half_open_window_start_inclusive` |
| INV-03 | `embargo_policy_store`：基于 SQLite WAL + `BEGIN IMMEDIATE` 与 `expected_revision` 乐观锁更新高温城市和死蟹赔付阈值，防止并发写丢失更新 | `src/crab_cold_recall/embargo_policy_store/policy_wal_store.py:153` | `tests/test_embargo_policy_store.py::TestEmbargoPolicyStore::test_stale_expected_revision_raises_optimistic_lock_conflict` |
| INV-04 | `crab_rank_fusion`：融合概率归一化使用 max-shift Softmax，避免未校准大分数引发 `exp` 上溢或极小负分导致除零 | `src/crab_cold_recall/crab_rank_fusion/calibrated_fusion.py:46` | `tests/test_crab_rank_fusion.py::TestCrabRankFusion::test_max_shift_softmax_avoids_overflow_and_underflow` |
| INV-05 | `crab_rank_fusion`：空召回集与全量被禁售拦截场景显式返回 `EMPTY_RECALL` / `ALL_EMBARGO_BLOCKED`，规避 `max()` 空序列或 Z-Score 除零崩溃 | `src/crab_cold_recall/crab_rank_fusion/calibrated_fusion.py:131` | `tests/test_crab_rank_fusion.py::TestCrabRankFusion::test_empty_recall_guard_prevents_crash` |
| INV-06 | `crab_rank_fusion`：基于 Helmholtz 自由能 `-T*logsumexp(logits/T)` 与领域信号阈值识别非生鲜 OOD 查询并触发 `OOD_REJECTED` | `src/crab_cold_recall/crab_rank_fusion/calibrated_fusion.py:60` | `tests/test_crab_rank_fusion.py::TestCrabRankFusion::test_free_energy_ood_rejects_non_fresh_queries` |
| INV-07 | `crab_rank_fusion`：通过通道内 Z-Score + RRF 消除 BM25 与余弦相似度量纲失衡，并采用裁剪版 IPS 纠偏历史展示位次偏差 | `src/crab_cold_recall/crab_rank_fusion/calibrated_fusion.py:34` | `tests/test_crab_rank_fusion.py::TestCrabRankFusion::test_zscore_rrf_calibrates_heterogeneous_bm25_and_vec_scales` |
| INV-08 | `embargo_policy_store`：策略发布与回滚生成不可变 `config_hash` 并同步广播至 M2/M4/M7，保证候选召回、门控裁决与台账版本一致 | `src/crab_cold_recall/embargo_policy_store/service.py:92` | `tests/test_embargo_policy_store.py::TestEmbargoPolicyStore::test_broadcasts_config_hash_to_all_three_subscribers` |
| INV-09 | `dead_crab_claim_breaker`：线路理赔裁决对小样本做 Beta 收缩并设置最小暴露量，稀疏高原始率（如 2/5）不得熔断；高置信尖峰经 Wilson 下界硬证据车道独立触发，不被全量池化率稀释 | `src/crab_cold_recall/dead_crab_claim_breaker/risk_model.py:96` | `tests/test_dead_crab_claim_breaker.py::TestRouteRiskModel::test_sparse_noisy_lane_does_not_trip` |
| INV-10 | `heatwave_embargo_gate`：P5 熔断按 `circuit_open_routes` 线路键作用域裁决，并发召回只拦截受影响 `湖区->城市` 线路，健康短途线路保持 `ALLOW`；全局 `circuit_open` 仍拦截全部线路 | `src/crab_cold_recall/heatwave_embargo_gate/embargo_evaluator.py:115` | `tests/test_dead_crab_claim_breaker.py::TestRecallPipelineCircuitAndRemedy::test_route_scoped_blocking_under_concurrent_recalls` |
| INV-11 | `core/time_utils` + 召回接口：非空非法评估时间在任何窗口/熔断分支前抛出 `InvalidEvaluationTimeError`（HTTP 400 `INVALID_EVALUATION_TIME`），相同输入在停运窗内外得到同一错误 | `src/crab_cold_recall/core/time_utils.py:40` | `tests/test_dead_crab_claim_breaker.py::TestClaimCircuitHttpApi::test_bad_eval_time_returns_stable_400_in_and_out_of_window` |
| INV-12 | `dead_crab_claim_breaker/remedy_advisor`：全候选被拦时，改约时间取命中半开窗右端点，替代规格必须在候选时间经 M4 同一裁决复算为可发（配额可下调复算），不得输出未经验证的替代 | `src/crab_cold_recall/dead_crab_claim_breaker/remedy_advisor.py:196` | `tests/test_dead_crab_claim_breaker.py::TestRecallPipelineCircuitAndRemedy::test_chongqing_all_blocked_remedy_gives_window_release_and_alternatives` |
