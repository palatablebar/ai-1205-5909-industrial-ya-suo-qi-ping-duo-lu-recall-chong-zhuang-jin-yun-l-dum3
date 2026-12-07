# 架构与核心设计 · 工业压缩气瓶多路召回与充装禁运履约联动 (`gas_cylinder_recall`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：结合工业气体别名等价类归一、BM25 稀疏倒排与瓶阀压力 24 维稠密召回，经由半开区间水压复检及充装禁运门禁拦截后，完成 RRF 秩融合、IPS 位置纠偏、温度校准 Softmax 与自由能 OOD 拒识，并以 SQLite WAL 乐观锁和 `config_hash` 广播保证跨模块规则一致性。
- **业务场景**：半导体晶圆厂与特气采购调度工程师，按纯度、水容积、瓶阀制式与工作压力检索可用压缩气瓶池，同时自动拦截超期未检或处于区域充装禁运期的高危钢瓶。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `gas_grade_decoder` | 合并 5N/6N 气体纯度、钢瓶容积与瓶阀别名等价类并解析采购查询；`GasGradeDecoderService.decode_query` | `src/gas_cylinder_recall/gas_grade_decoder/grade_alias_parser.py` `src/gas_cylinder_recall/gas_grade_decoder/contracts.py` `src/gas_cylinder_recall/gas_grade_decoder/service.py` | `tests/test_gas_grade_decoder.py` |
| `purity_sparse_recall` | 构建分域 BM25 稀疏倒排索引并按仓库召回匹配纯度与容积气瓶；`PuritySparseRecallService.recall` | `src/gas_cylinder_recall/purity_sparse_recall/purity_inverted.py` `src/gas_cylinder_recall/purity_sparse_recall/contracts.py` `src/gas_cylinder_recall/purity_sparse_recall/service.py` | `tests/test_purity_sparse_recall.py` |
| `valve_dense_recall` | 编码 CGA/DIN/QF 瓶阀与工作压力 24 维 L2 向量并执行余弦召回；`ValveDenseRecallService.recall` | `src/gas_cylinder_recall/valve_dense_recall/valve_embed_recall.py` `src/gas_cylinder_recall/valve_dense_recall/contracts.py` `src/gas_cylinder_recall/valve_dense_recall/service.py` | `tests/test_valve_dense_recall.py` |
| 校验水压复检 `[last, due)` 与禁运 `[from, to)` 半开区间及规则版本哈希 | `HydrotestHazmatGateService.evaluate_batch` | `src/gas_cylinder_recall/hydrotest_hazmat_gate/hazmat_compliance.py` `src/gas_cylinder_recall/hydrotest_hazmat_gate/contracts.py` `src/gas_cylinder_recall/hydrotest_hazmat_gate/service.py` | `tests/test_hydrotest_hazmat_gate.py` |
| `cylinder_rrf_merger` | 执行两路 RRF+IPS 融合、稳定 Softmax 校准、空候选保护与自由能 OOD 拒识；`CylinderRrfMergerService.merge` | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py` `src/gas_cylinder_recall/cylinder_rrf_merger/contracts.py` `src/gas_cylinder_recall/cylinder_rrf_merger/service.py` | `tests/test_cylinder_rrf_merger.py` |
| 基于 SQLite WAL `BEGIN IMMEDIATE` 乐观锁发布/回滚禁运令并广播 `config_hash` | `POST /api/v1/gas/hazmat/publish` | `src/gas_cylinder_recall/hazmat_rule_vault/rule_wal_vault.py` `src/gas_cylinder_recall/hazmat_rule_vault/contracts.py` `src/gas_cylinder_recall/hazmat_rule_vault/service.py` | `tests/test_hazmat_rule_vault.py` |
| `gas_supply_journal` | 记录可配送气瓶池与禁运拦截清单台账并执行原子 JSON 快照导出 | `src/gas_cylinder_recall/gas_supply_journal/supply_audit.py` `src/gas_cylinder_recall/gas_supply_journal/contracts.py` `src/gas_cylinder_recall/gas_supply_journal/service.py` | `tests/test_gas_supply_journal.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 同一气体纯度或瓶阀存在中英文及数值别名（如 `5N`/`99.999%`、`QF2A`/`QF-2`）：并查集合并等价类后按规范词表、ASCII 与字典序选取确定性代表元 | `src/gas_cylinder_recall/gas_grade_decoder/grade_alias_parser.py:186` | `tests/test_gas_grade_decoder.py::TestGasGradeDecoder::test_alias_equivalence_shuffle_invariance` |
| INV-02 | 水压复检到期边界与同仓同气种多条禁运生效区间重叠：强制 `[start, end)` 半开区间校验并扫描重叠区间生成 `RULE_WINDOW_OVERLAP` | `src/gas_cylinder_recall/hydrotest_hazmat_gate/hazmat_compliance.py:27` | `tests/test_hydrotest_hazmat_gate.py::TestHydrotestHazmatGate::test_overlapping_embargo_windows_detected_and_deterministic` |
| INV-03 | 并发或陈旧规则提交覆盖较新的充装禁运版本：SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version`，冲突抛 `StaleRuleVersionError` 返回 `409` | `src/gas_cylinder_recall/hazmat_rule_vault/rule_wal_vault.py:128` | `tests/test_hazmat_rule_vault.py::TestHazmatRuleVault::test_optimistic_lock_rejects_stale_version` |
| INV-04 | Softmax 与 LogSumExp 在极端 Logits（`±500`）下指数溢出：减去局部最大值 `max(x)` 重缩放，并与 `Decimal` 高精度参考误差 `< 1e-6` | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py:31` | `tests/test_cylinder_rrf_merger.py::TestCylinderRrfMerger::test_extreme_logits_stable_softmax_and_decimal_parity` |
| INV-05 | 无召回命中或全部候选均被危化门禁拦截导致空正样本池：显式区分 `EMPTY_CANDIDATE_POOL` 与 `ALL_BLOCKED_BY_HAZMAT`，NDCG/ECE 返回安全零值 | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py:133` | `tests/test_cylinder_rrf_merger.py::TestCylinderRrfMerger::test_empty_and_all_blocked_candidate_pools` |
| INV-06 | 分布外奇异气体或异常高压查询被强行高置信召回：温度缩放校准配合亥姆霍兹自由能 `E(x) = -T * LogSumExp(z/T)` 触发 `OOD_QUERY_REJECTED` | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py:59` | `tests/test_cylinder_rrf_merger.py::TestCylinderRrfMerger::test_temperature_calibration_and_ood_energy_rejection` |
| INV-07 | BM25 稀疏分（`0..30`）与余弦稠密分（`-1..1`）直接相加及头部位置偏置：采用纯秩次 RRF 融合保障常数倍放缩不变性，并用有界 IPS 逆倾向加权提升尾部高质候选 | `src/gas_cylinder_recall/cylinder_rrf_merger/rrf_calibrated_merger.py:160` | `tests/test_cylinder_rrf_merger.py::TestCylinderRrfMerger::test_rrf_constant_scaling_invariance_and_ips_debiasing` |
| INV-08 | 发布/回滚禁运令后下游门禁、融合缓存与台账仍复用旧配置：发布/回滚/熔断生成新 `config_hash` 并同步广播至 M4/M5/M7，清空旧缓存并校验哈希一致 | `src/gas_cylinder_recall/hazmat_rule_vault/rule_wal_vault.py:189` | `tests/test_end_to_end.py::TestEndToEndGasCylinderRecall::test_cross_module_version_propagation_on_publish_and_rollback` |
| INV-09 | 新策略含反转/不可解析禁运时段等结构错误：发布前草稿预检整版硬拒绝（HTTP 422），活动版本不动，拒绝草稿与全部问题写入 `policy_rejection_journal` 可追责；合法窗口相交不阻断发布，随版本原子生效 | `src/gas_cylinder_recall/hazmat_rule_vault/policy_validator.py:1` | `tests/test_embargo_scope_and_validation.py::TestRuleVaultRejectionAndConflictLedger::test_invalid_publish_leaves_active_version_and_records_rejection` |
| INV-10 | 通配 `*`×精确、批次×瓶阀等跨域窗口相交漏检：基于适用域笛卡尔相交（而非精确分组）检测冲突并在发布事务内写入 `embargo_conflict_journal` | `src/gas_cylinder_recall/hazmat_rule_vault/embargo_scope.py:1` | `tests/test_embargo_scope_and_validation.py::TestEmbargoScopeConflicts::test_wildcard_depot_intersects_exact_rule` |
| INV-11 | 批次/瓶阀禁运扩大化拦截：`scope_type` 显式区分 `depot_species/lot/valve`，lot/valve 仅按 `scope_value` 精确匹配且禁止通配仓库/气种 | `src/gas_cylinder_recall/hydrotest_hazmat_gate/hazmat_compliance.py:1` | `tests/test_scoped_embargo_gate.py::TestScopedEmbargoInterception` |
| INV-12 | 复检期限被忽略或档案脏日期误放行：档案日期不可解析硬否决、档案跨度受 `default_hydrotest_cycle_years` 上限约束、`filling_buffer_days` 缓冲半开区间内禁止入选 | `src/gas_cylinder_recall/hydrotest_hazmat_gate/hazmat_compliance.py:1` | `tests/test_scoped_embargo_gate.py::TestHydrotestConstraints` |
