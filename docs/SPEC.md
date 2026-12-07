# 规格契约 · 工业压缩气瓶多路召回与校准融合 (`SPEC.md`)

## 1. 模块有向无环依赖图（DAG）

```text
core.gas_wal_store
  ├── hazmat_rule_vault (M6)
  │     ├── hydrotest_hazmat_gate (M4)
  │     ├── cylinder_rrf_merger (M5)
  │     └── gas_supply_journal (M7)
  └── gas_supply_journal (M7)

gas_grade_decoder (M1)
  ├── purity_sparse_recall (M2) ──┐
  ├── valve_dense_recall (M3)  ───┼── cylinder_rrf_merger (M5) ── gas_supply_journal (M7)
  └── hydrotest_hazmat_gate (M4) ─┘
```

跨模块仅通过 `__init__.py`、`contracts.py` 与 `service.py` 交互，不访问兄弟模块的内部算法实现文件。

## 2. 核心算法与数学规格

### 2.1 分域 BM25 稀疏召回 (`purity_sparse_recall`)

对每个规范字段 $f \in \{\text{species}, \text{purity}, \text{volume}, \text{valve}, \text{hazard}, \text{tokens}\}$ 赋予权重 $w_f$，文档长度归一化后得分：

$$S_{\text{BM25}}(q, d) = \sum_{t \in q} w_{f(t)} \cdot \text{IDF}(t) \cdot \frac{\text{tf}(t, d)\cdot(k_1 + 1)}{\text{tf}(t, d) + k_1 \cdot \left(1 - b + b \cdot \frac{|d|}{\text{avgdl}}\right)}$$

其中 $\text{IDF}(t) = \ln\left(1 + \frac{N - \text{df}(t) + 0.5}{\text{df}(t) + 0.5}\right)$。当查询显式识别合法气种时，仅在同气种、同目标仓库内召回。

### 2.2 24 维瓶阀与工作压力稠密向量 (`valve_dense_recall`)

特征向量 $v \in \mathbb{R}^{24}$ 按槽位编码并执行安全 L2 单位化（$\|v\|_2 = 1 \pm 10^{-6}$）：

- 槽位 `0..5`：`CGA-580 / CGA-350 / CGA-540 / CGA-590 / DIN-477-6 / QF-2A` 瓶阀接口编码；
- 槽位 `6..10`：危险类别（`inert / flammable / oxidizer / corrosive / toxic`）；
- 槽位 `11`：工作压力比值 $P / P_{\text{scale}}$（超物理极限高压 $P > 2 P_{\text{scale}}$ 施加正交惩罚）；
- 槽位 `12..13`：纯度与水容积连续特征；
- 槽位 `14..21`：基于 SHA-256 的确定性气种正交投影；
- 槽位 `22..23`：极端压力与未知气种异常指示槽位。

### 2.3 RRF 秩融合、IPS 纠偏与稳定校准 (`cylinder_rrf_merger`)

1. **基础 RRF 秩融合**（对正常数放缩严格不变）：
   $$\text{RRF}(d) = \frac{w_s}{k + r_{\text{sparse}}(d)} + \frac{w_d}{k + r_{\text{dense}}(d)}$$
2. **有界 IPS 曝光位置纠偏**：
   $$\text{IPS}(d) = 1 + 0.18 \cdot \text{clip}(c_d, 0, 1) \cdot \left(\min\left(\text{pos}_d^{\eta},\, 4.5\right) - 1\right)$$
   $$\text{Score}_{\text{debiased}}(d) = \text{RRF}(d) \cdot \text{IPS}(d)$$
3. **Max-Shift 稳定 Softmax**（相对 80 位 `Decimal` 参考误差 $< 10^{-6}$）：
   $$P_i = \frac{\exp\left((z_i / T) - \max_j (z_j / T)\right)}{\sum_m \exp\left((z_m / T) - \max_j (z_j / T)\right)}$$
4. **亥姆霍兹自由能 OOD 拒识**：
   $$E(x) = -T \cdot \text{LogSumExp}(z / T)$$
   当 $E(x) > \tau_{\text{OOD}}$ 或未识别气种/超高压（$> 100\,\text{MPa}$）时判定为 `OOD_QUERY_REJECTED`。

## 3. 退化状态码表

| 状态/原因码 | 触发条件 | 处理动作 |
|---|---|---|
| `DELIVERABLE_POOL_READY` | 存在至少 1 支通过水压与禁运门禁的候选气瓶 | 返回按 `ips_debiased_score` 降序排列的可用气瓶池 |
| `EMPTY_CANDIDATE_POOL` | 稀疏与稠密召回均为空且非 OOD 异常查询 | 返回空列表与 `ndcg_at_k=0.0`，不产生除零错误 |
| `ALL_BLOCKED_BY_HAZMAT` | 召回候选非空但 100% 被复检超期或禁运令拦截 | `deliverable_pool` 为空，完整保留 `blocked_intercepts` |
| `OOD_QUERY_REJECTED` | 自由能高于阈值、未知奇异气体或非物理超高压 | 拒绝输出可配送池，记录拒识状态与自由能 |
| `HYDROTEST_EXPIRED` | `query_ts >= next_hydrotest_due_ts`（含精确边界） | 门禁拦截并计入 `blocked_intercepts` |
| `RULE_WINDOW_OVERLAP` | 适用域可相交（含通配 `*`×精确、批次、瓶阀）的多条禁运区间 `[from, to)` 发生交集 | 标记冲突并按 `(-priority, rule_id)` 确定性裁决，冲突随发布事务写入 `embargo_conflict_journal` |
| `STALE_VERSION` | 乐观锁提交的 `expected_version != active_version` | 回滚事务并返回 HTTP `409 Conflict` |
| `CONFIG_HASH_MISMATCH` | 下游门禁或台账收到与当前 `config_hash` 不符的请求 | 拒绝使用陈旧策略缓存并抛出校验异常 |
| `POLICY_DRAFT_REJECTED` | 草稿含反转/不可解析窗口、缺失字段、重复 `rule_id`、非法范围等结构性硬错误 | 不开启版本事务，活动策略保持生效，拒绝事件（含全部问题与草稿哈希）写入 `policy_rejection_journal`，返回 HTTP `422` |
| `HYDROTEST_ARCHIVE_DATE_INVALID` | 档案 `last_hydrotest_ts`/`next_hydrotest_due_ts` 缺失或不可解析 | 硬拦截，该瓶不得入选可配送池 |
| `HYDROTEST_CYCLE_LIMIT_EXCEEDED` | 档案复检跨度 `due - last` 超过 `default_hydrotest_cycle_years[hazard]` 策略周期上限 | 硬拦截并计入 `blocked_intercepts` |
| `FILLING_BUFFER_HOLD` | 查询时刻进入 `due - filling_buffer_days` 充装缓冲半开区间 `[due-buffer, due)` | 缓冲期内禁止入选，边界 `due-buffer` 时刻即拦截 |
| `LOT_EMBARGO_HOLD` / `VALVE_EMBARGO_HOLD` | 批次（`scope_type=lot`）或瓶阀（`scope_type=valve`）禁运按明确 `scope_value` 命中气瓶 | 仅拦截显式范围内气瓶，范围外不受影响 |
