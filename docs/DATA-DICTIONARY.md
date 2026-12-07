# 数据字典与持久化契约 (`DATA-DICTIONARY.md`)

## 1. 气瓶库存与采购查询字段约定

| 字段名 | 类型 | 单位/格式 | 约束与边界说明 |
|---|---|---|---|
| `cylinder_id` | `str` | 唯一钢瓶编号 | 例如 `CYL-SUZ-001`，保留前导零与连字符 |
| `depot_code` | `str` | 仓库编码 | 例如 `SUZ-FAB1`、`WUX-SPEC`、`SHA-CHEM`、`NB-PORT` |
| `species_code` | `str` | 规范气种代号 | `N2 / AR / HE / H2 / O2 / CO2 / NH3 / CF4 / SIH4_MIX / H2_AR_MIX` |
| `purity_code` | `str` | 纯度规范代码 | `4N (99.99%) / 5N (99.999%) / 5N5 (99.9995%) / 6N (99.9999%) / MIX` |
| `volume_code` | `str` | 水容积 | `8L / 40L / 47L / 50L` |
| `valve_code` | `str` | 瓶阀接口标准 | `CGA-580 / CGA-350 / CGA-540 / CGA-590 / DIN-477-6 / QF-2A` |
| `working_pressure_mpa` | `float` | MPa | 正常工业气瓶范围 `1.0 .. 30.0 MPa` |
| `hazard_class` | `str` | 危化分类 | `inert / flammable / oxidizer / corrosive / toxic` |
| `last_hydrotest_ts` | `str` | UTC ISO-8601 | 水压复检有效区间起点（闭端 `[`） |
| `next_hydrotest_due_ts` | `str` | UTC ISO-8601 | 水压复检到期边界（开端 `)`，`query_ts == due_ts` 即判超期） |
| `historical_exposure_pos` | `int` | 1-based 位次 | 历史展示位次，用于 IPS 逆倾向纠偏 |
| `historical_click_rate` | `float` | `[0.0, 1.0]` | 历史采购确认率 |

## 2. 禁运规则与区间定义

- **半开区间规则**：
  - 钢瓶复检有效期：`[last_hydrotest_ts, next_hydrotest_due_ts)`。
  - 充装禁运生效期：`[effective_from_ts, effective_to_ts)`。
  - 统一先解析为 UTC 时区 `datetime` 后比较，不随本地时区偏移漂移。
- **重叠区间检测**：
  - 若同 `(depot_code, species_code)` 下两条规则满足 `max(from_a, from_b) < min(to_a, to_b)`，触发 `RULE_WINDOW_OVERLAP`，按 `(-priority, rule_id)` 升序选取主胜出规则。

## 3. SQLite WAL 表结构（`GasWalStore`）

1. `hazmat_rule_revisions`：存储不可变规则版本快照与 `config_hash`（SHA-256），由 `BEGIN IMMEDIATE` 事务保证单活版本与乐观锁。
2. `config_hash_broadcasts`：记录每次 `PUBLISH / ROLLBACK / CIRCUIT_BREAK` 向 `hydrotest_hazmat_gate`、`cylinder_rrf_merger`、`gas_supply_journal` 广播的版本哈希事件。
3. `supply_audit_journal`：记录每次检索裁决的 `deliverable_count`、`blocked_count`、`ood_rejected`、`config_hash` 与守恒校验结果，支持原子 JSON 导出（先写同目录临时文件再 `os.replace`）。
