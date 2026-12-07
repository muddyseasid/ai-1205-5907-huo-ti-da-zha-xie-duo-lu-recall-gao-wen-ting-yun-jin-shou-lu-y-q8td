> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 活体大闸蟹多路召回与高温停运禁售履约联动 (`crab_cold_recall`)

基于 Python 3.11 标准库实现的活体大闸蟹多路召回、冷链履约禁售网关、校准融合排序与 SQLite WAL 策略同步服务（零第三方依赖）。

## 系统组成与模块结构

`src/crab_cold_recall/` 采用严格无环有向图（DAG）组织 8 个独立子包与核心 WAL 持久化层：

1. **`crab_intent_parser`**（M1）：解析公/母两重（如 `公4.0两 母3.0两`）、产区湖区（阳澄湖/固城湖/兴化/太湖/洪泽湖/高邮湖）、礼盒只数与 ISO-8601 UTC 时间戳，记录退化异常标记与领域信号强度。
2. **`lake_origin_recall`**（M2）：产区词法 Okapi BM25 召回路，绑定禁售策略 `config_hash` 并按需过滤/标记停运湖区。
3. **`weight_tier_recall`**（M3）：基于公母两重、礼盒只数、礼盒档位与冷链等级的 8 维规格向量余弦相似度召回路。
4. **`heatwave_embargo_gate`**（M4）：显式优先级裁决多条高温/溶氧/水温/时效/配额规则与半开 UTC 高温停运时间窗 `start <= t < end`，生成超温/断氧禁售拦截单（`BlockOrder`，携带 `route_key` 与 `circuit_scope`）；P5 熔断同时支持全局 `circuit_open` 与按 `湖区->城市` 线路的 `circuit_open_routes` 裁决。
5. **`crab_rank_fusion`**（M5）：对 BM25 与向量两路异构分数执行 Z-Score + RRF 校准融合与 IPS 位置纠偏、数值稳定 max-shift Softmax、空召回集与全拦截保护，以及 Helmholtz 自由能 OOD 拒识非生鲜查询。
6. **`embargo_policy_store`**（M6）：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观锁更新高温停运城市与死蟹理赔熔断阈值、全局 `circuit_open` 及线路级 `circuit_open_routes`，并同步广播 `config_hash` 至 `lake_origin_recall`、`heatwave_embargo_gate` 与 `crab_recall_ledger`。
7. **`crab_recall_ledger`**（M7）：将召回池结果、禁售拦截单与策略同步审计事件写入 SQLite WAL，并支持 `tempfile + os.replace` 原子 JSON 快照导出。
8. **`dead_crab_claim_breaker`**（M8；兼容别名包 `claim_circuit`、`claim_circuit_breaker`、`route_circuit_breaker`）：按 `湖区->目的城市` 线路聚合死蟹理赔样本，以 Beta-Binomial 收缩（向全量池化率借强度）+ Wilson 置信下界解决“单线路样本少易误停、全量合并又冲淡险情”；越线线路经 M6 乐观锁发布 `circuit_open_routes` 并广播，召回时只停受影响线路，健康短途照常可发。召回接口对填错的 `eval_time_utc` 直接报 `INVALID_EVALUATION_TIME`（相同坏输入在停运窗内外错误一致）；候选全被拦时，结合高温半开窗右端点与当日配额，经同一门控复算给出可改约时间或实际可发的替代规格（`FulfillmentRemedy`）。

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 子命令

```bash
# 中秋活蟹召回与策略版本同步演示
PYTHONPATH=src python3 -m crab_cold_recall.cli demo

# 脏数据、半开时间窗边界、OOD 拒识、乐观锁冲突与熔断回滚演练
PYTHONPATH=src python3 -m crab_cold_recall.cli degraded

# 死蟹理赔线路级熔断 + 仅停受影响线路 + 全拦改约/替代规格演练
PYTHONPATH=src python3 -m crab_cold_recall.cli claim-drill

# 单条召回查询
PYTHONPATH=src python3 -m crab_cold_recall.cli recall \
  --query "阳澄湖 公4.0两 母3.0两 8只 中秋礼盒" \
  --city "上海" \
  --boxes 2 \
  --at "2026-09-14T08:00:00Z"
```

### 启动 HTTP 服务与 Docker Compose

```bash
# 本地启动标准库 ThreadingHTTPServer
PYTHONPATH=src CRAB_PORT=18707 python3 -m crab_cold_recall.server

# Docker Compose 一键部署（宿主机默认映射 18707 -> 容器 8000）
docker compose up --build -d
```

## HTTP API 路由

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 活性检查、SQLite WAL 模式与当前 `config_hash` |
| `GET` | `/routes` | 已注册接口清单 |
| `POST` | `/api/v1/crab/recall` | 执行 M1→M2/M3→M4→M5→M8 恢复建议→M7 全链路召回与禁售拦截；坏 `eval_time_utc` 返回 400 `INVALID_EVALUATION_TIME` |
| `POST` | `/api/v1/crab/embargo/update` | 乐观锁更新高温城市/阈值/全局或线路熔断并广播 `config_hash`（冲突返回 409） |
| `POST` | `/api/v1/crab/embargo/rollback` | 乐观锁回滚至历史策略版本 |
| `GET` | `/api/v1/crab/ledger/recent` | 查询近期召回台账与禁售拦截单 |
| `POST` | `/api/v1/crab/claims/report` | 上报单条或批量 `(湖区, 城市)` 线路死蟹理赔/发货样本（计数聚合，支持 `samples` 数组或单对象） |
| `POST` | `/api/v1/crab/claim-circuit/evaluate` | 收缩+Wilson 评估各线路风险；`auto_trip=true` 时经乐观锁发布 `circuit_open_routes`（可内联 `samples` 与 `as_of_utc`） |
| `GET` | `/api/v1/crab/claim-circuit/status` | 当前线路熔断集合、各线路评估与策略版本（可选 `?dest_city=`） |
| `POST` | `/api/v1/crab/claim-circuit/reset` | 关闭指定线路熔断（或全部）并清理对应理赔聚合 |

召回响应新增 `claim_circuit`（当前熔断线路、本查询意图线路是否被停、各线路风险评估）与 `remedy`（仅 `ALL_EMBARGO_BLOCKED` 时非空：`earliest_reschedule_utc`、`reschedule_options`、经门控复算的 `alternative_specs` 与 `suggested_actions`）两个段落；`fusion.remedy` 同步写入融合结果与台账快照。
