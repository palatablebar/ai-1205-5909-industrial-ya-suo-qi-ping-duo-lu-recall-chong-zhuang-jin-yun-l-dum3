# 系统设计文档 · 工业压缩气瓶多路召回与充装禁运履约联动（`gas_cylinder_recall`）

## 1. 系统定位与架构概览

- **领域**：AI/ML - 搜索与推荐
- **核心机制**：结合工业气体别名等价类归一、BM25 稀疏倒排与瓶阀压力 24 维稠密召回，经由半开区间水压复检及充装禁运门禁拦截后，完成 RRF 秩融合、IPS 位置纠偏、温度校准 Softmax 与自由能 OOD 拒识，并以 SQLite WAL 乐观锁和 `config_hash` 广播保证跨模块规则一致性。
- **使用者与场景**：半导体晶圆厂与特气采购调度工程师，按纯度、水容积、瓶阀制式与工作压力检索可用压缩气瓶池，同时自动拦截超期未检或处于区域充装禁运期的高危钢瓶。
- **业务对象与输出**：对象：特气采购工业压缩气瓶检索与水压复检及充装禁运令；结果：RRF 融合可配送气瓶池与超期未检禁运拦截清单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `gas_grade_decoder` | 合并 5N/6N 气体纯度、钢瓶容积与瓶阀别名等价类并解析采购查询 | `GasGradeDecoderService.decode_query` | `src/gas_cylinder_recall/gas_grade_decoder/grade_alias_parser.py` `src/gas_cylinder_recall/gas_grade_decoder/contracts.py` `src/gas_cylinder_recall/gas_grade_decoder/service.py` | `tests/test_gas_grade_decoder.py` |
| `purity_sparse_recall` | 构建分域 BM25 稀疏倒排索引并按仓库召回匹配纯度与容积气瓶 | `PuritySparseRecallService.recall` | `src/gas_cylinder_recall/purity_sparse_recall/purity_inverted.py` `src/gas_cylinder_recall/purity_sparse_recall/contracts.py` `src/gas_cylinder_recall/purity_sparse_recall/service.py` | `tests/test_purity_sparse_recall.py` |
| `valve_dense_recall` | 编码 CGA/DIN/QF 瓶阀与工作压力 24 维 L2 向量并执行余弦召回 | `ValveDenseRecallService.recall` | `src/gas_cylinder_recall/valve_dense_recall/valve_embed_recall.py` `src/gas_cylinder_recall/valve_dense_recall/contracts.py` `src/gas_cylinder_recall/valve_dense_recall/service.py` | `tests/test_valve_dense_recall.py` |
| `hydrotest_hazmat_gate` | 校验水压复检 `[last, due)` 与禁运 `[from, to)` 半开区间及规则版本哈希 | `HydrotestHazmatGateService.evaluate_batch` | `src/gas_cylinder_recall/hydrotest_hazmat_gate/hazmat_compliance.py` `src/gas_cylinder_recall/hydrotest_hazmat_gate/contracts.py` `src/gas_cylinder_recall/hydrotest_hazmat_gate/service.py` | `tests/test_hydrotest_hazmat_gate.py` |
| `cylinder_rrf_merger` | 执行两路 RRF+IPS 融合、稳定 Softmax 校准、空候选保护与自由能 OOD 拒识 | `CylinderRrfMergerService.merge` | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py` `src/gas_cylinder_recall/cylinder_rrf_merger/contracts.py` `src/gas_cylinder_recall/cylinder_rrf_merger/service.py` | `tests/test_cylinder_rrf_merger.py` |
| `hazmat_rule_vault` | 基于 SQLite WAL `BEGIN IMMEDIATE` 乐观锁发布/回滚禁运令并广播 `config_hash` | `POST /api/v1/gas/hazmat/publish` | `src/gas_cylinder_recall/hazmat_rule_vault/rule_wal_vault.py` `src/gas_cylinder_recall/hazmat_rule_vault/contracts.py` `src/gas_cylinder_recall/hazmat_rule_vault/service.py` | `tests/test_hazmat_rule_vault.py` |
| `gas_supply_journal` | 记录可配送气瓶池与禁运拦截清单台账并执行原子 JSON 快照导出 | `GET /api/v1/gas/journal/recent` | `src/gas_cylinder_recall/gas_supply_journal/supply_audit.py` `src/gas_cylinder_recall/gas_supply_journal/contracts.py` `src/gas_cylinder_recall/gas_supply_journal/service.py` | `tests/test_gas_supply_journal.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 实体等价类归并一致性 | 同一气体纯度或瓶阀存在中英文及数值别名（如 `5N`/`99.999%`、`QF2A`/`QF-2`）；直觉处理易导致：按输入顺序或首次出现选取代表元，打乱别名对顺序后归一结果漂移 | 并查集合并等价类后按规范词表、ASCII 与字典序选取确定性代表元 | `src/gas_cylinder_recall/gas_grade_decoder/grade_alias_parser.py:186` | `tests/test_gas_grade_decoder.py::TestGasGradeDecoder::test_alias_equivalence_shuffle_invariance` |
| 版本生效时间窗重叠控制 | 水压复检到期边界与同仓同气种多条禁运生效区间重叠；直觉处理易导致：两端闭区间导致到期时刻误放行，重叠规则按列表后写覆盖 | 强制 `[start, end)` 半开区间校验并扫描重叠区间生成 `RULE_WINDOW_OVERLAP` | `src/gas_cylinder_recall/hydrotest_hazmat_gate/hazmat_compliance.py:27` | `tests/test_hydrotest_hazmat_gate.py::TestHydrotestHazmatGate::test_overlapping_embargo_windows_detected_and_deterministic` |
| 并发更新乐观锁冲突拦截 | 并发或陈旧规则提交覆盖较新的充装禁运版本；直觉处理易导致：无版本校验直接 `UPDATE` 覆盖，丢失最新禁运令 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version`，冲突抛 `StaleRuleVersionError` 返回 `409` | `src/gas_cylinder_recall/hazmat_rule_vault/rule_wal_vault.py:128` | `tests/test_hazmat_rule_vault.py::TestHazmatRuleVault::test_optimistic_lock_rejects_stale_version` |
| 极端得分数值溢出稳定性 | Softmax 与 LogSumExp 在极端 Logits（`±500`）下指数溢出；直觉处理易导致：直接调用 `math.exp(x)` 产生 `OverflowError` 或 `NaN/Inf` | 减去局部最大值 `max(x)` 重缩放，并与 `Decimal` 高精度参考误差 `< 1e-6` | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py:31` | `tests/test_cylinder_rrf_merger.py::TestCylinderRrfMerger::test_extreme_logits_stable_softmax_and_decimal_parity` |
| 空集与零正样本安全评测 | 无召回命中或全部候选均被危化门禁拦截导致空正样本池；直觉处理易导致：指标计算与概率归一发生 `ZeroDivisionError` 或误报成功 | 显式区分 `EMPTY_CANDIDATE_POOL` 与 `ALL_BLOCKED_BY_HAZMAT`，NDCG/ECE 返回安全零值 | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py:133` | `tests/test_cylinder_rrf_merger.py::TestCylinderRrfMerger::test_empty_and_all_blocked_candidate_pools` |
| 置信度校准与分布外拒识 | 分布外奇异气体或异常高压查询被强行高置信召回；直觉处理易导致：未校准原始分直接放行，对未知气体给出高匹配概率 | 温度缩放校准配合亥姆霍兹自由能 `E(x) = -T * LogSumExp(z/T)` 触发 `OOD_QUERY_REJECTED` | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py:59` | `tests/test_cylinder_rrf_merger.py::TestCylinderRrfMerger::test_temperature_calibration_and_ood_energy_rejection` |
| 多路异构分数融合与位置纠偏 | BM25 稀疏分（`0..30`）与余弦稠密分（`-1..1`）直接相加及头部位置偏置；直觉处理易导致：稀疏分数尺度垄断排序，高质尾部钢瓶因历史曝光少被埋没 | 采用纯秩次 RRF 融合保障常数倍放缩不变性，并用有界 IPS 逆倾向加权提升尾部高质候选 | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py:160` | `tests/test_cylinder_rrf_merger.py::TestCylinderRrfMerger::test_rrf_constant_scaling_invariance_and_ips_debiasing` |
| 版本与参数变更缓存自动失效 | 发布/回滚禁运令后下游门禁、融合缓存与台账仍复用旧配置；直觉处理易导致：仅更新规则表未使下游缓存失效，造成规则切换错位 | 发布/回滚/熔断生成新 `config_hash` 并同步广播至 M4/M5/M7，清空旧缓存并校验哈希一致 | `src/gas_cylinder_recall/hazmat_rule_vault/rule_wal_vault.py:189` | `tests/test_end_to_end.py::TestEndToEndGasCylinderRecall::test_cross_module_version_propagation_on_publish_and_rollback` |
| 异常禁运时段发布裁决 | 新策略个别窗口反转或时间戳脏污；整版退回会耽误有效禁运生效，分批发布又难按版本追责；直觉处理易导致：带病发布或有效规则被长期搁置 | 发布前结构性草稿预检：硬错误整版拒绝（422）且活动版本不变、拒绝留痕；合法规则的窗口相交不阻断，随整版不可变快照原子生效并落冲突台账 | `src/gas_cylinder_recall/hazmat_rule_vault/policy_validator.py:1` | `tests/test_embargo_scope_and_validation.py::TestRuleVaultRejectionAndConflictLedger` |
| 通配与精确禁运窗相交 | 通配 `*` 规则与精确规则按 `(depot, species)` 精确分组时永不同组，跨域冲突漏检；直觉处理易导致：只检测同键规则，通配令与局部令重叠无人知晓 | 按适用域笛卡尔相交（仓库/气种通配、批次/瓶阀正交维度）判定并计算重叠半开区间，冲突写入 `embargo_conflict_journal` 并提供查询端点 | `src/gas_cylinder_recall/hazmat_rule_vault/embargo_scope.py:1` | `tests/test_embargo_scope_and_validation.py::TestEmbargoScopeConflicts` |
| 批次与瓶阀范围拦截 | 批次/瓶阀禁运若无明确范围会误伤同仓同气种其它气瓶；直觉处理易导致：用仓库级规则代替精确范围，扩大拦截面 | `EmbargoRuleSpec.scope_type` 区分 `depot_species/lot/valve`，lot/valve 按 `scope_value` 精确匹配且禁止通配仓库/气种，原因码 `LOT_EMBARGO_HOLD/VALVE_EMBARGO_HOLD` | `src/gas_cylinder_recall/hydrotest_hazmat_gate/hazmat_compliance.py:1` | `tests/test_scoped_embargo_gate.py::TestScopedEmbargoInterception` |
| 复检期限、周期上限与档案脏日期 | 复检到期只比较档案字段，脏日期可能抛异常或误放行，档案跨度也可能超过策略周期；直觉处理易导致：脏字符串跳过校验、超长周期气瓶进入可配送池 | 档案日期不可解析即 `HYDROTEST_ARCHIVE_DATE_INVALID` 硬否决；跨度超 `default_hydrotest_cycle_years` 判 `HYDROTEST_CYCLE_LIMIT_EXCEEDED`；`filling_buffer_days` 缓冲半开区间判 `FILLING_BUFFER_HOLD` | `src/gas_cylinder_recall/hydrotest_hazmat_gate/hazmat_compliance.py:1` | `tests/test_scoped_embargo_gate.py::TestHydrotestConstraints` |

## 4. 核心不变式与一致性约束

- 数量守恒不变量：每次召回裁决严格满足 `total_candidates_evaluated == len(deliverable_pool) + len(blocked_intercepts)`。
- 数值对齐与放缩不变性：极端 Logits（`±500`）下 `stable_softmax` 相对 `Decimal` 精确参考最大误差 `< 1e-6`；正数倍放缩稀疏分数不改变 RRF 排序与融合得分。
- 跨模块配置一致性：任意禁运发布、回滚或熔断后，`hydrotest_hazmat_gate`、`cylinder_rrf_merger` 与 `gas_supply_journal` 的 `active_config_hash` 与规则库严格一致。

## 5. 运行边界与非目标范围

- 当前版本基于本地 SQLite WAL 与内存倒排/稠密向量索引执行单机多线程调度，不包含跨机房分布式分片复制与硬件特种传感器实时串口采集。
