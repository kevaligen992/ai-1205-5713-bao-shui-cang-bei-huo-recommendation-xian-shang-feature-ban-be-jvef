> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# `customs_bond_feats` — 保税仓备货推荐线上特征版本兼容与兜底系统

面向跨境电商保税仓备货推荐场景的纯后端特征工程与线上特征兼容服务（Python 3.11 纯标准库，零第三方依赖），解决税则分箱契约跨版本演化（`v1` 5 桶 → `v2` 8 桶）、清关放行时效特征未来穿越、大偏移/零方差数值崩坏、OOD 高置信异常样本及混合长短序列批处理不一致等工程问题。

## 核心子包架构

项目位于 `src/customs_bond_feats/`，包含 7 个物理隔离的独立领域子包与统一编排层：

1. `bond_schema_registry`：SQLite WAL 特征契约版本注册中心，执行半开时间区间 `[start, end)` 冲突检测（``）与 `state_version` 乐观锁并发升级（``），并发布 `schema_hash` 变更通知。
2. `tariff_bin_bridge`：基于连续区间重叠质量守恒将历史 `v1` 5 桶税则分布与税率桥接至 `v2` 8 桶，内置单趟 Welford 在线标准化（``）与 `schema_hash` 缓存隔离（``）。
3. `clearance_oof_shield`：严格按 UTC `release_ts < target.declare_ts` 与折外隔离规则计算关区×品类清关时长与卖家查验率（``）。
4. `duty_psi_monitor`：提供空样本/零正例安全 PSI 与 KS 漂移检测（``）、温度缩放概率校准（降低 ECE）与对角马氏距离/能量 OOD 拒识（``）。
5. `port_baseline_fallback`：按 `OBSERVED_DIRECT → PORT_CATEGORY_BASELINE → PORT_GLOBAL_BASELINE → NETWORK_PRIOR_SAFE` 四层收缩策略对冷启动或 OOD 商品兜底，并绑定半开时间窗与 `schema_hash` 缓存。
6. `restock_feature_packer`：面向变长填充批次组装特征帧，仅在 `sequence_mask == 1` 有效位置计算统计量，保证 `batch=1` 与 `batch=8` 混合序列输出一致（``）。
7. `bond_feat_journal`：记录契约演进事件、级联缓存失效、幂等运行对账清单（`latest_manifest.json`）与 OOD 隔离项，支持只读挂载目录自动回退临时可写路径。

## 快速运行（CLI 与 HTTP API）

```bash
# 运行标准库全量单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 运行端到端特征链路并触发 v2 -> v2.1-2026h2 契约升级与缓存级联失效
PYTHONPATH=src python3 -m customs_bond_feats.cli demo --upgrade

# 运行全部 8 类退化陷阱验证
PYTHONPATH=src python3 -m customs_bond_feats.cli degraded

# 启动纯标准库 HTTP API 服务（默认容器端口 8000，Compose 宿主机映射 18613）
PYTHONPATH=src python3 -m customs_bond_feats.server --host 0.0.0.0 --port 8000
```

## HTTP 接口路由

- `GET /healthz`：服务健康检查与当前激活 `schema_version` / `schema_hash`
- `GET /routes`：可用 API 路由索引
- `GET /api/v1/customs/schemas`：查询已注册的税则契约版本
- `POST /api/v1/customs/schemas/upgrade`：乐观锁升级契约版本（冲突或重叠返回 `409 Conflict`）
- `POST /api/v1/customs/tariff/align`：跨版本 HS 税则分箱对齐
- `POST /api/v1/customs/clearance/oof-audit`：点时间 Out-of-Fold 清关特征审计编码
- `POST /api/v1/customs/drift/evaluate`：计算 PSI/KS 分布漂移指标
- `POST /api/v1/customs/fallback/impute`：关区×品类层级基线兜底插补
- `POST /api/v1/customs/features/pack`：批不变特征帧打包
- `GET /api/v1/customs/journal/summary`：查看 WAL 审计事件、隔离记录与对账清单
- `POST /api/v1/customs/pipeline/demo` / `POST /api/v1/customs/pipeline/degraded`：一键触发全链路或退化验证

## Docker Compose 部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18613/healthz
curl -s http://127.0.0.1:18613/routes
```
