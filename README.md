> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 工业压缩气瓶多路召回与充装禁运履约联动 (`gas_cylinder_recall`)

面向特种气体采购与工业压缩气瓶调度场景的零第三方依赖（Python 3.11 纯标准库）多路召回与危化合规拦截引擎。系统将查询解析、纯度/容积稀疏倒排召回、瓶阀/工作压力稠密向量召回、水压复检与充装禁运半开区间门禁、异构 RRF+IPS 融合校准及 SQLite WAL 台账审计解耦为 7 个严格无环（DAG）独立子包。

## 核心子系统（7 个独立业务子包）

1. `gas_grade_decoder`：5N/6N 高纯氮氩氦氢与混合标气别名等价类合并（Union-Find 代表元归一），打乱别名合入顺序结果完全一致（``）。
2. `purity_sparse_recall`：气体纯度等级（`4N/5N/5N5/6N/MIX`）与钢瓶水容积（`8L/40L/47L/50L`）分域 BM25 稀疏倒排召回。
3. `valve_dense_recall`：`CGA-580/350/540/590`、`DIN-477-6`、`QF-2A` 瓶阀接口与工作压力（MPa）24 维 L2 单位向量稠密召回。
4. `hydrotest_hazmat_gate`：钢瓶水压复检效期 `[last, due)` 与危化充装禁运令 `[from, to)` 半开区间校验；档案日期无效硬否决（`HYDROTEST_ARCHIVE_DATE_INVALID`）、策略周期上限（`HYDROTEST_CYCLE_LIMIT_EXCEEDED`）与充装缓冲（`FILLING_BUFFER_HOLD`）；支持仓库/气种、批次（lot）、瓶阀（valve）三类明确范围禁运，并检测通配×精确等跨域窗口重叠（`RULE_WINDOW_OVERLAP`），全程绑定禁运规则 `config_hash`（`CONFIG_HASH_MISMATCH`）。
5. `cylinder_rrf_merger`：异构两路 RRF 秩融合（常数倍放缩不变）+ IPS 曝光位置纠偏（`INV-07`）、Max-Shift 稳定 Softmax（`INV-04`）、空/全拦截保护（`INV-05`）与自由能 OOD 拒识（`INV-06`），可配送池按 `ips_debiased_score` 降序返回。
6. `hazmat_rule_vault`：SQLite WAL `BEGIN IMMEDIATE` 乐观锁版本发布/回滚/熔断（`INV-03`）；发布前结构性草稿预检，异常禁运时段整版硬拒绝并写拒绝台账（HTTP `422 POLICY_DRAFT_REJECTED`），合法窗口相交随版本原子生效并写冲突台账；并将最新 `config_hash` 同步广播至下游多模块（`INV-08`）。
7. `gas_supply_journal`：可配送气瓶池与超期未检禁运拦截清单 SQLite WAL 台账记录及原子 JSON 快照导出（`tempfile` + `os.replace`）。

## 快速运行（Python 3.11 纯标准库）

```bash
# 运行全部 69 条独立单测与端到端测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行标准采购召回演示（输出 JSON）
PYTHONPATH=src python3 -m gas_cylinder_recall.cli demo

# 运行退化与脏数据边界演示（输出 JSON）
PYTHONPATH=src python3 -m gas_cylinder_recall.cli degraded

# 自定义单条检索与乐观锁发布
PYTHONPATH=src python3 -m gas_cylinder_recall.cli search-cylinders \
  --query "6N 高纯氮气 47L CGA-580 15MPa" --depot SUZ-FAB1

# 启动标准库 HTTP API 服务（默认端口 8000，容器映射 18709）
PYTHONPATH=src python3 -m gas_cylinder_recall.server --host 0.0.0.0 --port 8000
```

## HTTP API 路由

- `GET /healthz`：健康检查、SQLite WAL 模式、当前规则版本与 `config_hash`
- `GET /routes`：列出所有已注册路由
- `POST /api/v1/gas/recall`：执行多路召回、合规拦截、RRF 融合与台账记录
- `POST /api/v1/gas/hazmat/publish`：先做草稿预检，再基于 `expected_version` 乐观锁发布；结构非法返回 `422 POLICY_DRAFT_REJECTED`（活动版本不变且拒绝留痕），版本冲突返回 `409 Conflict`
- `POST /api/v1/gas/hazmat/rollback`：回滚规则版本并向全部订阅模块广播 `config_hash`，冲突台账随目标版本原子恢复
- `GET /api/v1/gas/journal/recent`：查询 SQLite WAL 中的近期台账记录
- `GET /api/v1/gas/hazmat/conflicts`：查询当前活动版本的通配/精确/批次/瓶阀禁运窗口冲突台账
- `GET /api/v1/gas/hazmat/rejections`：查询被硬拒绝的策略草稿及其结构性问题清单

## Docker Compose 部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18709/healthz
```
