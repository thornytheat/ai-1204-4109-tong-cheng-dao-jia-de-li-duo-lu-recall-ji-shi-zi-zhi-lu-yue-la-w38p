# 深度设计与工程校验登记（DEPTH）

- 项目名称：`local_service_dispatch`（同城到家服务多路地理召回、技师班次履约封禁与资质过期拦截网关）
- 领域：AI/ML - 搜索与推荐
- 运行形态：纯后端（CLI + Python 3.11 标准库 HTTP API，无 Web 前端页面）
- 依赖策略：Python 3.11 零第三方依赖（纯标准库）
- 核心业务对象：同城到家地理多路服务候选与技师履约状态
- 核心业务结果：剔除停业超距与无证技师的可预约服务召回单

## 功能模块

| 模块编号 | 子包与职责 | 核心状态 / 算法边界 | 核心源码 | 专属单元测试 |
| --- | --- | --- | --- | --- |
| M1 | `geo_grid_locator`：球面测距、Base32 地理九宫格与服务区 OOD 拒绝 | 城市校准包围盒与径向 z-score 离群拒绝 | `src/local_service_dispatch/geo_grid_locator/contracts.py` `src/local_service_dispatch/geo_grid_locator/haversine_grid.py` `src/local_service_dispatch/geo_grid_locator/service.py` | `tests/test_geo_grid_locator.py` |
| M2 | `service_branch_recall`：距离/评分/复购三路异构分数校准与 RRF 融合 | 贝叶斯评分收缩、Wilson 复购下界、z-Sigmoid + 排名百分位校准 | `src/local_service_dispatch/service_branch_recall/contracts.py` `src/local_service_dispatch/service_branch_recall/channel_calibrator.py` `src/local_service_dispatch/service_branch_recall/service.py` | `tests/test_service_branch_recall.py` |
| M3 | `technician_roster_gate`：SQLite WAL 技师班次与临时封禁门禁 | 左闭右开半开区间 `[start, end)` 判定与排班版本校验和 | `src/local_service_dispatch/technician_roster_gate/contracts.py` `src/local_service_dispatch/technician_roster_gate/shift_interval_engine.py` `src/local_service_dispatch/technician_roster_gate/service.py` | `tests/test_technician_roster_gate.py` |
| M4 | `license_expiry_guard`：SQLite WAL 资质证书注册表与禁派优先级引擎 | 同品类证书生效窗口重叠检测与监管禁派优先级裁决 | `src/local_service_dispatch/license_expiry_guard/contracts.py` `src/local_service_dispatch/license_expiry_guard/cert_window_verifier.py` `src/local_service_dispatch/license_expiry_guard/service.py` | `tests/test_license_expiry_guard.py` |
| M5 | `radius_sla_filter`：门店停业、高峰缩圈与通勤 ETA SLA 过滤器 | SLA + 门店 + 排班 + 资质复合策略指纹缓存自动失效 | `src/local_service_dispatch/radius_sla_filter/contracts.py` `src/local_service_dispatch/radius_sla_filter/policy_cache_filter.py` `src/local_service_dispatch/radius_sla_filter/service.py` | `tests/test_radius_sla_filter.py` |
| M6 | `dispatch_score_blender`：可预约技师综合评分融合与全链路编排 | 零可预约/空相关集指标分母保护与 Top-K 可预约召回单输出 | `src/local_service_dispatch/dispatch_score_blender/contracts.py` `src/local_service_dispatch/dispatch_score_blender/bookable_ranker.py` `src/local_service_dispatch/dispatch_score_blender/service.py` | `tests/test_dispatch_score_blender.py` |
| M7 | `booking_funnel_ledger`：SQLite WAL 预约漏斗折损归因账本 | 分阶段剔除明细持久化与三模块版本校验和迁移比对 | `src/local_service_dispatch/booking_funnel_ledger/contracts.py` `src/local_service_dispatch/booking_funnel_ledger/funnel_attribution_store.py` `src/local_service_dispatch/booking_funnel_ledger/service.py` | `tests/test_booking_funnel_ledger.py` |

## 深度陷阱登记（TRAP）

| TRAP 编号 | 风险场景与防线机制 | 源码处理位置 | 验证测试锚点 |
| --- | --- | --- | --- |
| TRAP-44 | 客户定位漂移出已校准城市服务网格、或传入 NaN/(0,0) 脏坐标时直接拒绝，禁止强行外推匹配最近网点 | `src/local_service_dispatch/geo_grid_locator/haversine_grid.py:144` | `tests/test_geo_grid_locator.py::TestGeoGridLocator::test_trap44_rejects_ood_coordinates_outside_calibrated_zone` `tests/test_geo_grid_locator.py::TestGeoGridLocator::test_trap44_rejects_nan_and_null_island_coordinates` |
| TRAP-50 | 距离、评分、复购三路异构通道量纲不同，统一经 z-score Sigmoid + 排名百分位无量纲校准后再执行加权 RRF 融合，防止单路量纲放大主导排序 | `src/local_service_dispatch/service_branch_recall/channel_calibrator.py:58` `src/local_service_dispatch/service_branch_recall/channel_calibrator.py:110` | `tests/test_service_branch_recall.py::TestServiceBranchRecall::test_trap50_channel_calibration_is_invariant_to_linear_scale_inflation` `tests/test_service_branch_recall.py::TestServiceBranchRecall::test_trap50_heterogeneous_rrf_fusion_outputs_bounded_scores_and_ranks` |
| TRAP-23 | 技师值班班次与临时封禁均采用左闭右开半开区间 `[start, end)`，踩在班次结束点 `end` 的预约必被拦截，封禁结束点 `end` 当刻恢复接单 | `src/local_service_dispatch/technician_roster_gate/shift_interval_engine.py:32` `src/local_service_dispatch/technician_roster_gate/shift_interval_engine.py:51` | `tests/test_technician_roster_gate.py::TestTechnicianRosterGate::test_trap23_appointment_starting_at_shift_end_is_rejected` `tests/test_technician_roster_gate.py::TestTechnicianRosterGate::test_trap23_appointment_starting_at_blackout_end_is_allowed` |
| TRAP-25 | 同一技师同品类 active 资质证书生效窗口 `[valid_from, valid_until)` 重叠时，严格入库拒绝并抛出冲突异常，历史重叠脏数据在派单校验阶段阻断 | `src/local_service_dispatch/license_expiry_guard/cert_window_verifier.py:41` `src/local_service_dispatch/license_expiry_guard/cert_window_verifier.py:184` | `tests/test_license_expiry_guard.py::TestLicenseExpiryGuard::test_trap25_strict_registration_rejects_overlapping_certificate_window` `tests/test_license_expiry_guard.py::TestLicenseExpiryGuard::test_trap25_legacy_overlapping_certs_in_db_block_dispatch` |
| TRAP-19 | 资质禁派规则按 `regulatory_ban > safety_suspension > manual_revoke > probation_cap > allow` 严格优先级裁决，防止低优放行覆盖高优监管禁派 | `src/local_service_dispatch/license_expiry_guard/cert_window_verifier.py:77` | `tests/test_license_expiry_guard.py::TestLicenseExpiryGuard::test_trap19_regulatory_ban_overrides_allow_and_probation_rules` |
| TRAP-54 | 门店/半径/SLA 判定缓存绑定由 SLA 参数、门店状态、排班校验和与资质校验和构成的复合策略指纹，任一上游变更立即清空失效旧缓存 | `src/local_service_dispatch/radius_sla_filter/policy_cache_filter.py:51` `src/local_service_dispatch/radius_sla_filter/policy_cache_filter.py:105` | `tests/test_radius_sla_filter.py::TestRadiusSlaFilter::test_trap54_cache_hits_on_unchanged_fingerprint_and_invalidates_on_policy_update` `tests/test_radius_sla_filter.py::TestRadiusSlaFilter::test_trap54_license_revocation_and_roster_blackout_invalidate_radius_cache` |
| TRAP-43 | 全员停班或空相关标注导致零可预约/空相关集时，显式返回 `zero_bookable` / `empty_relevant` / `empty_both`，禁止除零、NaN 或伪造 1.0 指标 | `src/local_service_dispatch/dispatch_score_blender/bookable_ranker.py:104` | `tests/test_dispatch_score_blender.py::TestDispatchScoreBlender::test_trap43_zero_bookable_metrics_avoid_zero_division_and_fake_precision` `tests/test_dispatch_score_blender.py::TestDispatchScoreBlender::test_trap43_empty_relevant_set_returns_explicit_empty_relevant_status` |

## 跨模块依赖拓扑（DAG）

- `geo_grid_locator` (M1) -> `core`
- `service_branch_recall` (M2) -> `geo_grid_locator.contracts`
- `technician_roster_gate` (M3) -> `core`
- `license_expiry_guard` (M4) -> `core`
- `radius_sla_filter` (M5) -> `core`、`technician_roster_gate.service`、`license_expiry_guard.service`
- `booking_funnel_ledger` (M7) -> `core`
- `dispatch_score_blender` (M6) -> M1/M2/M3/M4/M5/M7 公开契约与门面服务（单向无环）
