# 架构与核心设计 · `customs_bond_feats` — 保税仓备货推荐线上特征版本兼容与兜底系统

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：围绕跨境保税仓周转特征流与清关时效特征契约版本，实现半开区间税则契约演进与乐观锁升级、跨版本连续分位分箱桥接、严格时间点防穿越 Out-of-Fold 编码、Welford 单趟数值稳定归一、PSI 漂移与温度缩放/马氏距离 OOD 拒识、关区×品类层级收缩兜底，以及面向变长填充批次严格批不变的特征帧组装。
- **业务场景**：搜索与推荐特征工程及线上推理服务工程师，在 HS 税则分箱跨代升级、清关异常或冷启动缺口下验证特征版本兼容性、批不变性与 WAL 审计可追溯性。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `契约版本注册中心` | 注册、解析并按乐观锁提交半开区间税则契约版本升级 | `src/customs_bond_feats/bond_schema_registry/schema_wal.py` `src/customs_bond_feats/bond_schema_registry/contracts.py` `src/customs_bond_feats/bond_schema_registry/service.py` | `tests/test_bond_schema_registry.py` |
| 将历史 `v1` 5 桶或税率连续桥接至 `v2` 8 桶并执行 Welford 归一 | `POST /api/v1/customs/tariff/align` | `src/customs_bond_feats/tariff_bin_bridge/bin_mapper.py` `src/customs_bond_feats/tariff_bin_bridge/contracts.py` `src/customs_bond_feats/tariff_bin_bridge/service.py` | `tests/test_tariff_bin_bridge.py` |
| `清关时效防穿越卫士` | 按严格放行时间点与 Out-of-Fold 隔离计算关区品类 SLA 与查验率 | `src/customs_bond_feats/clearance_oof_shield/leakage_guard.py` `src/customs_bond_feats/clearance_oof_shield/contracts.py` `src/customs_bond_feats/clearance_oof_shield/service.py` | `tests/test_clearance_oof_shield.py` |
| `分布漂移与 OOD 拒识器` | 计算零样本/零正例安全 PSI/KS、拟合温度缩放并触发 OOD 拒识 | `src/customs_bond_feats/duty_psi_monitor/psi_detector.py` `src/customs_bond_feats/duty_psi_monitor/contracts.py` `src/customs_bond_feats/duty_psi_monitor/service.py` | `tests/test_duty_psi_monitor.py` |
| `关区品类层级兜底器` | 对冷启动或 OOD 商品按关区×品类、关区全局与网络先验层级收缩插补 | `src/customs_bond_feats/port_baseline_fallback/port_imputer.py` `src/customs_bond_feats/port_baseline_fallback/contracts.py` `src/customs_bond_feats/port_baseline_fallback/service.py` | `tests/test_port_baseline_fallback.py` |
| 组装带显式填充掩码的周转特征帧并保持 `batch=1` 与 `batch=8` 输出一致 | `POST /api/v1/customs/features/pack` | `src/customs_bond_feats/restock_feature_packer/frame_assembler.py` `src/customs_bond_feats/restock_feature_packer/contracts.py` `src/customs_bond_feats/restock_feature_packer/service.py` | `tests/test_restock_feature_packer.py` |
| `特征变更与对账账本` | 记录版本变更传播、运行清单核对与 OOD 异常隔离明细 | `src/customs_bond_feats/bond_feat_journal/feat_ledger.py` `src/customs_bond_feats/bond_feat_journal/contracts.py` `src/customs_bond_feats/bond_feat_journal/service.py` | `tests/test_bond_feat_journal.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 税则契约版本切换点与基线生效窗口冲突：采用半开区间 `[start, end)` 解析生效版本并拦截重叠时间窗 | `src/customs_bond_feats/bond_schema_registry/schema_wal.py:254` | `tests/test_bond_schema_registry.py::TestBondSchemaRegistry::test_overlapping_effective_window_rejected` |
| INV-02 | 并发提交旧版本号覆盖已演进的特征契约：SQLite WAL `BEGIN IMMEDIATE` 事务校验 `expected_state_version` 乐观锁并拒绝陈旧提交 | `src/customs_bond_feats/bond_schema_registry/schema_wal.py:234` | `tests/test_bond_schema_registry.py::TestBondSchemaRegistry::test_optimistic_stale_state_version_rejected` |
| INV-03 | 大偏移销量 `1e5` 与常数零方差特征标准化：单趟 Welford 在线归约并将 `eps` 置于 `sqrt(var + eps)` 根号内部 | `src/customs_bond_feats/tariff_bin_bridge/bin_mapper.py:16` | `tests/test_tariff_bin_bridge.py::TestTariffBinBridge::test_welford_large_offset_anti_catastrophic_cancellation` |
| INV-04 | 清关申报早于他人但放行晚于后续样本导致未来穿越：强制 `release_ts < target.declare_ts`（UTC 统一换算）且训练折内剔除同折与测试集样本 | `src/customs_bond_feats/clearance_oof_shield/leakage_guard.py:29` | `tests/test_clearance_oof_shield.py::TestClearanceOOFShield::test_future_release_blocked_even_when_declared_earlier` |
| INV-05 | 监控切片零样本或全负零正例导致指标 `0/0` 崩溃：空样本返回 `ERR_EMPTY_SAMPLE`，零正例返回 `WARN_ZERO_POSITIVE` 与 `pr_auc=None` | `src/customs_bond_feats/duty_psi_monitor/psi_detector.py:186` | `tests/test_duty_psi_monitor.py::TestDutyPSIMonitor::test_zero_positive_bucket_safe_metrics` |
| INV-06 | 分布外高税率/异常周转样本输出 `0.99` 伪高置信度：黄金分割温度缩放降低 ECE，联合对角马氏距离与能量门限拒识并强制退回关区基线 | `src/customs_bond_feats/duty_psi_monitor/psi_detector.py:356` | `tests/test_duty_psi_monitor.py::TestDutyPSIMonitor::test_ood_high_confidence_noise_rejected` |
| INV-07 | 长短序列混合批打包填充改变短序列统计量：每件商品严格在 `sequence_mask == 1` 有效步上独立执行 Welford 归约并屏蔽填充位 | `src/customs_bond_feats/restock_feature_packer/frame_assembler.py:78` | `tests/test_restock_feature_packer.py::TestRestockFeaturePacker::test_batch_1_vs_batch_8_mixed_padding_invariant` |
| INV-08 | 上游税则分箱契约升级后下游继续复用旧缓存：以 `schema_hash` 为核心键，契约升级时级联失效 `tariff_bin_bridge`、`port_baseline_fallback` 与 `restock_feature_packer` 缓存 | `src/customs_bond_feats/restock_feature_packer/service.py:29` | `tests/test_pipeline_e2e.py::TestPipelineE2E::test_e2e_schema_upgrade_rebinds_port_baseline_and_resets_caches` |
