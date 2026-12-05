# 接口契约与数据规范（SPEC）

## 1. 系统边界与状态传播

`local_service_dispatch` 面向同城到家维修、清洁、管道疏通等即时/预约派单场景，采用 SQLite WAL 持久化管理技师班次、临时封禁、资质证书、监管禁派规则与召回折损归因账本。

跨模块状态联动链路如下：
1. 在 `license_expiry_guard` 中写入高优吊销/监管禁派规则，或在 `technician_roster_gate` 中写入临时封禁窗口，均会在同一 SQLite WAL 事务内推进 `gateway_state_versions` 对应命名空间的版本号与 SHA-256 校验和。
2. `radius_sla_filter` 每次评估候选前计算由 SLA 参数、门店营业规则、排班校验和与资质校验和组成的复合策略指纹；当指纹变化时立即清空旧判定缓存并累加 `invalidations` 计数。
3. `dispatch_score_blender` 在同一请求内依次执行地理 OOD 检查 -> 三路异构校准与 RRF 融合 -> 门店/半径/SLA 过滤 -> 班次半开区间门禁 -> 资质重叠与禁派优先级守护 -> 可预约综合打分与安全指标评估。
4. `booking_funnel_ledger` 将本次召回的阶段剔除明细与三模块版本校验和写入 `dispatch_runs`、`funnel_drop_events` 与 `version_audit_trail`，支持按 `run_id` 对比版本变迁前后的可预约单量变动。

## 2. SQLite WAL 核心数据表

| 数据表 | 所属模块 | 主键与核心字段 | 用途说明 |
| --- | --- | --- | --- |
| `gateway_state_versions` | `core` | `namespace (PK)`, `version_seq`, `checksum`, `updated_at` | 记录排班与资质命名空间单调版本号与确定性校验和 |
| `technician_shifts` | `technician_roster_gate` | `shift_id (PK)`, `tech_id`, `start_at`, `end_at`, `max_concurrent_jobs`, `assigned_jobs` | 技师半开区间 `[start_at, end_at)` 值班班次与并发槽位 |
| `technician_blackouts` | `technician_roster_gate` | `blackout_id (PK)`, `tech_id`, `start_at`, `end_at`, `reason` | 技师临时封禁停派区间 `[start_at, end_at)` |
| `technician_certs` | `license_expiry_guard` | `cert_id (PK)`, `tech_id`, `category`, `tier`, `status`, `valid_from`, `valid_until` | 技师分品类专业资质证书及生效窗口 |
| `license_embargoes` | `license_expiry_guard` | `rule_id (PK)`, `tech_id`, `category`, `level`, `reason`, `effective_from`, `effective_until` | 按优先级裁决的监管禁派、安全暂停与人工吊销规则 |
| `dispatch_runs` | `booking_funnel_ledger` | `run_id (PK)`, `request_id`, `city_code`, `bookable_count`, `dropped_count`, `roster_checksum`, `license_checksum`, `policy_fingerprint` | 单次派单召回汇总及三模块版本快照 |
| `funnel_drop_events` | `booking_funnel_ledger` | `event_id (PK)`, `run_id (FK)`, `stage`, `tech_id`, `store_id`, `reason`, `detail` | 候选在各阶段被拦截的具体原因明细 |
| `version_audit_trail` | `booking_funnel_ledger` | `audit_id (PK)`, `run_id`, `roster_checksum`, `license_checksum`, `policy_fingerprint`, `bundle_digest` | 跨模块版本校验和审计轨迹 |

## 3. HTTP API 契约

服务由 Python 3.11 标准库 `http.server.ThreadingHTTPServer` 承载，默认容器端口 `8000`（宿主机映射 `18209`）：

- `GET /healthz`：返回服务状态、`roster_version`、`license_version` 及当前 `policy_fingerprint`。
- `GET /routes`：返回所有已注册的诊断与业务接口清单。
- `POST /api/recall`：入参为 `DispatchRecallRequest` JSON（`city_code`, `service_category`, `customer_lat`, `customer_lon`, `appointment_at`, `duration_min`, `surge_level`, `top_k`, `relevant_tech_ids`），返回可预约召回单、各阶段剔除列表、质量指标与缓存遥测。
- `POST /api/license/revoke`：入参为 `EmbargoRule` JSON（`rule_id`, `tech_id`, `category`, `level`, `reason`, `effective_from`, `effective_until`），返回资质版本回执与更新后的策略指纹。
- `POST /api/roster/update`：入参含 `kind`（`blackout` / `shift` / `lift_blackout`）及对应字段，返回排班版本回执与更新后的策略指纹。
- `GET /api/ledger?limit=20&city=BJ`：返回近期召回账本记录及按阶段/原因聚合的折损统计。

## 4. CLI 子命令契约

入口：`python3 -m local_service_dispatch.cli [--db-path PATH] <subcommand>`

- `demo`：运行标准同城召回、缓存命中验证、资质吊销 + 临时封禁联动失效与账本变迁比对。
- `degraded`：运行 OOD 坐标、班次右端点边界、证书窗口重叠冲突与零可预约降级四类异常场景。
- `recall`：对指定城市、品类、经纬度与预约时刻执行单次派单召回。
- `revoke-license`：写入技师高优禁派/吊销规则。
- `update-roster`：新增临时封禁窗口或更新技师班次。
- `ledger`：输出预约漏斗折损归因账本与统计分布。
