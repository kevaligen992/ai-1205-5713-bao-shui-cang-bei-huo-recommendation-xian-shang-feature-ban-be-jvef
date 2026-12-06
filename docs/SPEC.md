# 规格契约文档 · 保税仓备货推荐线上特征版本兼容与兜底 (`customs_bond_feats`)

## 1. 数据结构与特征帧契约

### 1.1 契约版本标识 (`SchemaVersionRecord`)

- `schema_version`: 字符串版本标签（如 `v1`, `v2`, `v2.1-2026h2`）
- `schema_hash`: 16 位十六进制 SHA-256 摘要，覆盖 `(schema_version, normalization_eps, feature_columns, buckets)` 的规范化 JSON
- `state_version`: 单调递增整型乐观锁版本号（初始 1、2，每次成功提交加 1）
- `effective_window`: 半开 UTC 时间区间 `[start_ts, end_ts)`，统一将 `Z` 与 `+08:00` 等偏移转换至 UTC 后比较

### 1.2 备货特征帧输出布局 (`PackedFeatureFrame`)

- `padded_sales_seq`: `tuple[float, ...]`，shape = `(T_pad,)`，其中 `T_pad = max(len(seq_i))`
- `sequence_mask`: `tuple[int, ...]`，shape = `(T_pad,)`，取值 `{0, 1}`，`1` 表示有效周转观测，`0` 表示填充位
- `feature_vector`: `tuple[float, ...]`，dtype = Python `float` (IEEE-754 FP64)，shape = `(10 + K,)`（当目标版本为 `v2` 8 桶时固定 18 维）：
  - `[0] turnover_welford_mean`: 有效步日销量的 Welford 均值
  - `[1] turnover_welford_std`: `sqrt(var + eps)`，其中 `eps = 1e-8`
  - `[2] masked_last_velocity`: 最后一个 `mask == 1` 有效步日销量（零有效步退化为 `imputed_turnover_rate * 25.0`）
  - `[3] days_of_supply`: `min(365.0, (on_hand_qty + in_transit_qty) / max(turnover_welford_mean, 0.25))`
  - `[4] oof_clearance_hours`: 严格时间点 Out-of-Fold 清关平均小时数
  - `[5] normalized_duty_z`: 税率经 Welford 参考矩标准化后的 Z-Score
  - `[6] imputed_clearance_hours`: 层级收缩插补后的清关预期小时数
  - `[7] imputed_turnover_rate`: 层级收缩插补后的周转率
  - `[8] blended_confidence`: 观测与关区基线混合置信度
  - `[9] ood_flag`: `1.0` 表示触发 OOD 拒识并启用基线兜底，否则 `0.0`
  - `[10 : 10 + K] tariff_bin_0..tariff_bin_{K-1}`: 对齐后的目标税则分箱概率分布

## 2. 核心数学公式与数值容限

1. **连续区间重叠税则桥接 (`tariff_bin_bridge`)**：
   - 给定源区间 $I_s = [l_s, u_s)$ 与目标区间 $I_t = [l_t, u_t)$，重叠测度为
     $$w_{s \to t} = \frac{\max(0, \min(u_s, u_t) - \max(l_s, l_t))}{u_s - l_s}$$
   - 单点税率 $r$ 通过中心限幅核 $[l_{\text{kern}}, u_{\text{kern}}] = [\max(l_s, r - \delta), \min(u_s, r + \delta)]$ 投影至目标分箱并归一化，满足 $\sum_{t} p_t = 1$（误差容限 $< 10^{-10}$）。

2. **Welford 单趟数值稳定归一 (`tariff_bin_bridge`, `restock_feature_packer`)**：
   - 递推更新：$\delta_1 = x_n - \mu_{n-1}$，$\mu_n = \mu_{n-1} + \delta_1 / n$，$M_{2,n} = M_{2,n-1} + \delta_1 (x_n - \mu_n)$。
   - 安全标准差：$\sigma = \sqrt{\max(0, M_2 / n) + \varepsilon}$，默认 $\varepsilon = 10^{-8}$。相对 `Decimal` 高精度基准误差 $< 10^{-8}$。

3. **点时间 Out-of-Fold 清关编码 (`clearance_oof_shield`)**：
   - 候选历史事件 $c$ 仅当满足 `c.split == "train"`、`c.release_ts < target.declare_ts` 且训练态下 `c.fold_id != target.fold_id` 时参与聚合：
     $$\hat{y}_{\text{OOF}} = \frac{\sum_{c \in \mathcal{H}} y_c + m \cdot \bar{y}_{\text{global,OOF}}}{|\mathcal{H}| + m}$$

4. **PSI 漂移、温度缩放与 OOD 门限 (`duty_psi_monitor`)**：
   - 平滑分箱占比 $\hat{p}_b = \frac{c_b + \varepsilon_{\text{bin}}}{N + B \varepsilon_{\text{bin}}}$，$\text{PSI} = \sum_{b=1}^{B} (\hat{p}^{\text{srv}}_b - \hat{p}^{\text{ref}}_b) \ln(\hat{p}^{\text{srv}}_b / \hat{p}^{\text{ref}}_b)$。
   - 对角马氏距离 $d_{\text{diag}}(x) = \sqrt{\sum_j \left(\frac{x_j - \mu_j}{\sigma_j}\right)^2}$，能量分数 $E(z) = -T \cdot \text{LogSumExp}(z / T, 0)$。默认门限 $d_{\text{diag}} > 4.2$ 或非有限值即触发 OOD 拒识。

5. **关区×品类层级收缩 (`port_baseline_fallback`)**：
   - $\alpha = \frac{n}{n + k}$（默认 $k = 4.0$），融合值 $\hat{v} = \alpha v_{\text{obs}} + (1 - \alpha) v_{\text{base}}$；当触发 OOD 或零有效观测时强制 $\alpha = 0$，依次按 `PORT_CATEGORY_BASELINE -> PORT_GLOBAL_BASELINE -> NETWORK_PRIOR_SAFE` 逐级兜底。

## 3. 退化原因码与错误码表

| 状态/原因码 | 触发模块 | 含义 |
|---|---|---|
| `ERR_EFFECTIVE_WINDOW_OVERLAP` | `bond_schema_registry` | 契约半开生效窗口与已有版本存在交集 |
| `ERR_STALE_SCHEMA_VERSION` | `bond_schema_registry` | 提交的 `expected_state_version` 落后于 WAL 最新提交版本 |
| `ERR_UNKNOWN_SCHEMA_VERSION` | `bond_schema_registry` | 激活/回滚目标版本未登记 |
| `ERR_ROLLBACK_NOOP` | `bond_schema_registry` | 回滚目标已为当前服务头 |
| `CLAMPED_LOW_DUTY` / `CLAMPED_HIGH_DUTY` | `tariff_bin_bridge` | 税率超出边界，已限幅投影至首/尾分箱 |
| `ERR_NON_FINITE_DUTY_RATE` | `tariff_bin_bridge` | 输入税率为 `NaN/Inf`，回退均匀分布并置零 Z-Score |
| `OOF_GLOBAL_PRIOR_FALLBACK` / `OOF_COLD_START_DEFAULT` | `clearance_oof_shield` | 当前关区品类无满足点时间约束的 OOF 历史放行记录 |
| `ERR_EMPTY_SAMPLE` | `duty_psi_monitor` | 参考或服务切片有效样本数为 0 |
| `WARN_ZERO_POSITIVE` | `duty_psi_monitor` | 评估切片无正例标签，跳过不稳定的 PR-AUC 计算 |
| `OOD_DISTANCE_REJECT` / `OOD_NON_FINITE_INPUT` | `duty_psi_monitor` | 样本超出对角马氏距离门限或含非有限输入，强制退回基线 |
| `WARN_ZERO_VALID_TURNOVER_STEPS` | `restock_feature_packer` | 商品序列无有效 `mask == 1` 步，使用兜底周转率构造帧 |
| `DELIVERED_READY` | `restock_delivery_gate` | 目标版本存在同 `schema_hash` 且交付时点生效的关区×品类基线，帧可先交付 |
| `BLOCKED_BASELINE_MISSING` | `restock_delivery_gate` | 目标版本关区×品类基线未备齐（`BASELINE_NOT_REGISTERED_FOR_SCHEMA` / `BASELINE_NOT_EFFECTIVE_AT_EVENT`），帧需等待 |
| `BLOCKED_CALIBER_MISMATCH` | `restock_delivery_gate` | 单帧税则哈希与基线哈希不一致（新旧批次并发混用口径） |
| `BLOCKED_NO_EFFECTIVE_SCHEMA` | `restock_delivery_gate` | 交付时点无任何可服务契约版本 |
| `BLOCKED_FRAME_TERMS_MIXED` | `restock_delivery_gate` | 帧内税则/基线口径项不一致，拒绝交付 |
| `REPRODUCIBLE` / `ERR_FRAME_NOT_REPRODUCIBLE` | `restock_delivery_gate` | 已交付帧按快照重建后 `frame_digest` 是否一致 |
