> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# local_service_dispatch

同城到家服务多路地理召回、技师班次履约封禁与资质过期拦截网关（Python 3.11 纯标准库后端服务）。

## 核心能力

本网关面向同城到家维修、清洁、管道疏通等服务场景，以**同城到家地理多路服务候选与技师履约状态**为核心对象，在多路召回后串联门店营业与通勤时效、技师排班封禁与专业资质校验，最终输出**剔除停业超距与无证技师的可预约服务召回单**并记录分阶段折损账本：

1. **`geo_grid_locator`**：Haversine 球面测距、Base32 地理九宫格编码，以及基于城市校准包围盒与径向 z-score 的 OOD 坐标拒绝。
2. **`service_branch_recall`**：距离衰减、贝叶斯平滑评分与 Wilson 复购下界三路异构通道无量纲校准与加权 RRF 融合。
3. **`technician_roster_gate`**：基于 SQLite WAL 的技师值班班次与临时封禁管理，严格按左闭右开半开区间 `[start, end)` 判定边界与并发余量。
4. **`license_expiry_guard`**：基于 SQLite WAL 的分品类专业资质证书注册表，支持生效窗口重叠冲突检测与五级优先级禁派裁决。
5. **`radius_sla_filter`**：门店停业/营业时段校验、高峰供需动态缩圈与通勤 ETA 估算，缓存绑定由 SLA 参数、门店状态、排班校验和与资质校验和组成的复合策略指纹。
6. **`dispatch_score_blender`**：融合召回分、时效裕度、资质可信度与班次稳健度生成可预约召回单，并对零可预约与空相关集提供分母安全保护。
7. **`booking_funnel_ledger`**：基于 SQLite WAL 的预约漏斗折损归因账本，记录各阶段拦截原因及排班/资质/策略三模块版本校验和迁移轨迹。

## 目录结构

```text
.
├── configs/dispatch_sla.json             # 城市服务网格校准参数、通道权重与通勤 SLA 配置
├── docs/DEPTH.md                         # 7 模块职责清单与 7 项深度防线锚点登记
├── docs/SPEC.md                          # SQLite WAL 数据表、HTTP API 与 CLI 规范
├── sample_data/                          # 标准车队/请求、资质吊销联动与脏输入降级样例
├── src/local_service_dispatch/
│   ├── core/dispatch_db.py               # SQLite WAL 连接管理、版本校验和与原子快照
│   ├── geo_grid_locator/                 # M1 地理网格定位与 OOD 拒绝
│   ├── service_branch_recall/            # M2 三路异构通道校准与 RRF 融合
│   ├── technician_roster_gate/           # M3 技师半开区间班次与封禁门禁
│   ├── license_expiry_guard/             # M4 资质重叠冲突与高优禁派守护
│   ├── radius_sla_filter/                # M5 门店停业、动态缩圈与策略指纹缓存
│   ├── dispatch_score_blender/           # M6 可预约打分融合与全链路编排
│   ├── booking_funnel_ledger/            # M7 漏斗折损归因账本
│   ├── cli.py                            # 命令行工具入口
│   └── api.py                            # 标准库 ThreadingHTTPServer API 网关
└── tests/                                # 7 模块专属单元测试 + 端到端全链路测试
```

## 快速开始

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 场景

```bash
# 标准派单召回 + 资质吊销/临时封禁联动失效缓存与账本比对
PYTHONPATH=src python3 -m local_service_dispatch.cli demo

# 脏输入与降级场景（OOD 坐标、班次右端点边界、证书窗口重叠、零可预约安全降级）
PYTHONPATH=src python3 -m local_service_dispatch.cli degraded
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m local_service_dispatch.api --host 127.0.0.1 --port 18209
```

或使用 Docker Compose（默认映射宿主机 `18209` -> 容器 `8000`，零联网装包，原生兼容 arm64 / amd64）：

```bash
docker compose up --build
```

常用诊断与调用示例：

```bash
curl -s http://127.0.0.1:18209/healthz
curl -s http://127.0.0.1:18209/routes
curl -s -X POST http://127.0.0.1:18209/api/recall \
  -H "Content-Type: application/json" \
  -d '{"request_id":"REQ-01","city_code":"BJ","service_category":"ac_repair","customer_lat":39.9135,"customer_lon":116.4622,"appointment_at":"2026-12-04T04:30:00Z","duration_min":60,"surge_level":0.3}'
curl -s http://127.0.0.1:18209/api/ledger?limit=5
```
