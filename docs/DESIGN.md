# 系统设计文档 · 保税仓备货推荐线上特征版本兼容与兜底（`customs_bond_feats`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：围绕跨境保税仓周转特征流与清关时效特征契约版本，实现半开区间税则契约演进与乐观锁升级、跨版本连续分位分箱桥接、严格时间点防穿越 Out-of-Fold 编码、Welford 单趟数值稳定归一、PSI 漂移与温度缩放/马氏距离 OOD 拒识、关区×品类层级收缩兜底，以及面向变长填充批次严格批不变的特征帧组装。
- 使用者与场景：搜索与推荐特征工程及线上推理服务工程师，在 HS 税则分箱跨代升级、清关异常或冷启动缺口下验证特征版本兼容性、批不变性与 WAL 审计可追溯性。
- **业务对象与输出**：对象：跨境卖家保税仓周转特征流与清关时效特征契约版本；结果：跨版本分箱对齐且带关区品类基线兜底的备货推荐特征帧
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 契约版本注册中心 | 注册、解析并按乐观锁提交半开区间税则契约版本升级 | `POST /api/v1/customs/schemas/upgrade` | `src/customs_bond_feats/bond_schema_registry/schema_wal.py` `src/customs_bond_feats/bond_schema_registry/contracts.py` `src/customs_bond_feats/bond_schema_registry/service.py` | `tests/test_bond_schema_registry.py` |
| 跨版本税则分箱桥接器 | 将历史 `v1` 5 桶或税率连续桥接至 `v2` 8 桶并执行 Welford 归一 | `POST /api/v1/customs/tariff/align` | `src/customs_bond_feats/tariff_bin_bridge/bin_mapper.py` `src/customs_bond_feats/tariff_bin_bridge/contracts.py` `src/customs_bond_feats/tariff_bin_bridge/service.py` | `tests/test_tariff_bin_bridge.py` |
| 清关时效防穿越卫士 | 按严格放行时间点与 Out-of-Fold 隔离计算关区品类 SLA 与查验率 | `POST /api/v1/customs/clearance/oof-audit` | `src/customs_bond_feats/clearance_oof_shield/leakage_guard.py` `src/customs_bond_feats/clearance_oof_shield/contracts.py` `src/customs_bond_feats/clearance_oof_shield/service.py` | `tests/test_clearance_oof_shield.py` |
| 分布漂移与 OOD 拒识器 | 计算零样本/零正例安全 PSI/KS、拟合温度缩放并触发 OOD 拒识 | `POST /api/v1/customs/drift/evaluate` | `src/customs_bond_feats/duty_psi_monitor/psi_detector.py` `src/customs_bond_feats/duty_psi_monitor/contracts.py` `src/customs_bond_feats/duty_psi_monitor/service.py` | `tests/test_duty_psi_monitor.py` |
| 关区品类层级兜底器 | 对冷启动或 OOD 商品按关区×品类、关区全局与网络先验层级收缩插补 | `POST /api/v1/customs/fallback/impute` | `src/customs_bond_feats/port_baseline_fallback/port_imputer.py` `src/customs_bond_feats/port_baseline_fallback/contracts.py` `src/customs_bond_feats/port_baseline_fallback/service.py` | `tests/test_port_baseline_fallback.py` |
| 批不变特征帧打包器 | 组装带显式填充掩码的周转特征帧并保持 `batch=1` 与 `batch=8` 输出一致 | `POST /api/v1/customs/features/pack` | `src/customs_bond_feats/restock_feature_packer/frame_assembler.py` `src/customs_bond_feats/restock_feature_packer/contracts.py` `src/customs_bond_feats/restock_feature_packer/service.py` | `tests/test_restock_feature_packer.py` |
| 特征变更与对账账本 | 记录版本变更传播、运行清单核对与 OOD 异常隔离明细 | `GET /api/v1/customs/journal/summary` | `src/customs_bond_feats/bond_feat_journal/feat_ledger.py` `src/customs_bond_feats/bond_feat_journal/contracts.py` `src/customs_bond_feats/bond_feat_journal/service.py` | `tests/test_bond_feat_journal.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 | 税则契约版本切换点与基线生效窗口冲突；直觉处理易导致：两端闭区间导致切换时刻双命中或双版时间段静默覆盖 | 采用半开区间 `[start, end)` 解析生效版本并拦截重叠时间窗 | `src/customs_bond_feats/bond_schema_registry/schema_wal.py:254` | `tests/test_bond_schema_registry.py::TestBondSchemaRegistry::test_overlapping_effective_window_rejected` |
| 并发更新乐观锁冲突拦截 | 并发提交旧版本号覆盖已演进的特征契约；直觉处理易导致：后写无条件覆盖导致线上特征回退 | SQLite WAL `BEGIN IMMEDIATE` 事务校验 `expected_state_version` 乐观锁并拒绝陈旧提交 | `src/customs_bond_feats/bond_schema_registry/schema_wal.py:234` | `tests/test_bond_schema_registry.py::TestBondSchemaRegistry::test_optimistic_stale_state_version_rejected` |
| 单趟方差归约与零方差保护 | 大偏移销量 `1e5` 与常数零方差特征标准化；直觉处理易导致：`E[x^2]-E[x]^2` 灾难性抵消出负方差开方得 `NaN`，常数列除零崩 | 单趟 Welford 在线归约并将 `eps` 置于 `sqrt(var + eps)` 根号内部 | `src/customs_bond_feats/tariff_bin_bridge/bin_mapper.py:16` | `tests/test_tariff_bin_bridge.py::TestTariffBinBridge::test_welford_large_offset_anti_catastrophic_cancellation` |
| 时序防穿越与折外隔离 | 清关申报早于他人但放行晚于后续样本导致未来穿越；直觉处理易导致：全量均值或仅按 `declare_ts` 过滤会把尚未放行的未来耗时泄密进特征 | 强制 `release_ts < target.declare_ts`（UTC 统一换算）且训练折内剔除同折与测试集样本 | `src/customs_bond_feats/clearance_oof_shield/leakage_guard.py:29` | `tests/test_clearance_oof_shield.py::TestClearanceOOFShield::test_future_release_blocked_even_when_declared_earlier` |
| 空集与零正样本安全评测 | 监控切片零样本或全负零正例导致指标 `0/0` 崩溃；直觉处理易导致：空切片直接除零抛异常或全负样本输出虚高准确率掩盖故障 | 空样本返回 `ERR_EMPTY_SAMPLE`，零正例返回 `WARN_ZERO_POSITIVE` 与 `pr_auc=None` | `src/customs_bond_feats/duty_psi_monitor/psi_detector.py:186` | `tests/test_duty_psi_monitor.py::TestDutyPSIMonitor::test_zero_positive_bucket_safe_metrics` |
| 置信度校准与分布外拒识 | 分布外高税率/异常周转样本输出 `0.99` 伪高置信度；直觉处理易导致：未校准 Logit 直接放行，异常噪声污染备货推荐排序 | 黄金分割温度缩放降低 ECE，联合对角马氏距离与能量门限拒识并强制退回关区基线 | `src/customs_bond_feats/duty_psi_monitor/psi_detector.py:356` | `tests/test_duty_psi_monitor.py::TestDutyPSIMonitor::test_ood_high_confidence_noise_rejected` |
| 单条与拼批推理结果一致性 | 长短序列混合批打包填充改变短序列统计量；直觉处理易导致：跨批次归一化或读取尾部零填充导致 `batch=1` 与 `batch=8` 输出不等 | 每件商品严格在 `sequence_mask == 1` 有效步上独立执行 Welford 归约并屏蔽填充位 | `src/customs_bond_feats/restock_feature_packer/frame_assembler.py:78` | `tests/test_restock_feature_packer.py::TestRestockFeaturePacker::test_batch_1_vs_batch_8_mixed_padding_invariant` |
| 版本与参数变更缓存自动失效 | 上游税则分箱契约升级后下游继续复用旧缓存；直觉处理易导致：分箱边界或特征列变更后仍命中旧内存缓存，造成线上线下特征错位 | 以 `schema_hash` 为核心键，契约升级时级联失效 `tariff_bin_bridge`、`port_baseline_fallback` 与 `restock_feature_packer` 缓存 | `src/customs_bond_feats/restock_feature_packer/service.py:29` | `tests/test_pipeline_e2e.py::TestPipelineE2E::test_e2e_schema_upgrade_rebinds_port_baseline_and_resets_caches` |

## 4. 核心不变式与一致性约束

- 数值参考误差上界：Welford 单趟均值与安全标准差相对高精度 `Decimal` 参考基线在 `1e5` 大偏移条件下误差 `< 1e-8`，零方差常数序列输出标准差恒为 `sqrt(eps)`、标准化结果恒为 `0.0`。
- 概率质量守恒：`v1`（5 桶）向 `v2`（8 桶）连续区间重叠桥接后，目标分箱概率和严格满足 `|sum(p) - 1.0| < 1e-10`，直方图投影总量守恒误差 `< 1e-12`。
- 批不变性：`batch=1` 单条推理与 `batch=8` 混合序列长度（1 到 9 天）填充打包后的对应 SKU 特征向量最大绝对误差 `< 1e-6`（实测为 `0.0`）。
- 隔离与防穿越不变量：修改任意 `test` 切分或 `release_ts >= target.declare_ts` 的清关事件，不改变任何更早训练样本的 OOF 编码结果；OOD 拒识样本自动记入 WAL 隔离表并强制采用关区品类基线。

## 5. 运行边界与非目标范围

- 当前版本基于 Python 3.11 纯标准库与本地 SQLite WAL 运行，不含外部分布式特征存储（如 Redis/Feast）或 GPU CUDA 算子加速后端。
