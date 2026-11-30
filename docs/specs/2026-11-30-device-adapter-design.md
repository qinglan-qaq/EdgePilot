# 设备接入适配层（Capability Adapter）· 设计说明

| 项目 | 内容 |
|---|---|
| 状态 | **待审批** |
| 日期 | 2026-11-30 |
| 范围 | 新增 `backend/app/adapters/`；新增 5 张表；扩展 `/devices` 接口；`web` 设备页改为能力驱动 |
| 关联 | 四层流程图核对结论（接入层最薄）；设备页仅展示种子数据 |
| 标准依据 | W3C WoT TD 1.1、OPC UA（IEC 62541）、MQTT 5.0 + Sparkplug B、Modbus V1.1b3、IEC 62443、NIST SP 800-82、RFC 3339、NAMUR NE 107（见 §5.0） |
| 不改动 | `edge-agent`、`vision-service`、工作流引擎核心、`vision_events` 表结构、现有视觉联动语义 |

## 1 背景

对四层产品流程（设备接入 → Edge Agent → 工作流引擎 → Web 观测）逐层核对后，接入层是缺口最大的一层：

- 摄像头只有 `devices` 记录，`POST /devices/{id}/probe` 只向节点发布一条 MQTT 命令就返回，没有 RTSP 拉流、没有探测结果回传；`edge-agent` 侧连该命令的 handler 都没注册。
- `devices.status` / `last_seen_at` 没有任何上报驱动的更新代码，页面上的在线状态来自种子数据。
- `kind="sensor"` 只有枚举值，没有遥测 topic、没有遥测表、没有查询接口。
- 设备种类与协议被写死为 `camera / sensor / other`，加一类设备就要改模型、改接口、改页面。

本 spec 的结论是：**缺的不是某几个驱动，而是一层统一的接入契约**。因此按「能力」而不是「设备类型」建模：设备画像声明它具备哪些能力，协议驱动实现能力，路由按能力派发。新增协议或设备种类只需要加一个驱动 + 一份画像，不改核心。

## 2 现状（代码事实）

| 事实 | 位置 |
|---|---|
| `devices` 表字段：`node_id, name, kind, config JSONB, status, last_seen_at` | `backend/app/models/device.py:38-49` |
| `kind` 仅允许 `camera/sensor/other` | `backend/app/schemas/device.py:10-11` |
| probe 只发布 `probe_device` 命令，不等待结果 | `backend/app/services/device_service.py:100-118` |
| edge-agent 未注册任何命令 handler | `edge-agent/edge_agent/main.py:65-72` |
| 上行 MQTT 只有 5 种：`register/heartbeat/status/event/task/ack` | `backend/app/messaging/mqtt/topics.py:14-20` |
| 心跳写入 `edge_nodes.metrics`，不更新 `devices` | `backend/app/messaging/mqtt/handlers.py:193-228` |
| 已有可复用的 ffmpeg 抓帧，但失败时用 Pillow 占位图降级 | `backend/app/vision/snapshot.py:36-100` |
| 事件表为 `vision_events`，`unique(tenant_id, dedup_key)` | `backend/app/models/event.py:20-27` |
| 视觉联动按名称查已发布工作流 | `backend/app/services/vision_trigger_service.py:104-136` |
| 事件表已有 `event_type/severity/payload`，能承载传感器事件 | `backend/app/models/event.py:32-51` |

**注意**：`snapshot.py` 的占位图降级策略不能沿用。适配层的抓图失败必须显式报错，不能返回纯色图冒充真实画面。

## 3 决策记录

| 编号 | 决策 | 选择 | 代价 |
|---|---|---|---|
| D2 | 适配层运行位置 | **平台侧**（backend 进程内） | 平台必须能直连设备网络；`edge-agent` 的 outbox 对设备接入不起作用 |
| D4 | 配置存储 | **新表** `device_connections` + `device_points` | 一次迁移与服务层改造 |
| D5 | 探测结果 | **保留最近 50 条** | 需要清理任务 |
| D6 | 设备状态 | **实时回写 + beat 校正** | 两套逻辑并存 |
| D1/D3 | 覆盖面 | 摄像头 + 传感器 + 软件系统 + 工业硬件（Modbus）；能力模型统一 | 配置比 `kind` 啰嗦；前端需动态渲染 |
| D7 | 幂等 | 遥测用 `device_seq`；事件用冷却桶 | 协议需带单调序号 |
| D8 | 下行命令 | `probe / capture / reconnect / write`；**不做云台** | `restart` 在平台侧无真实语义，降级为 `reconnect` |
| — | `video.ptz` | **词表保留，本轮不实现** | 仅占位，避免以后改契约 |
| — | Modbus TCP | **PR3 实现**（保持寄存器/线圈读写） | 新增 `pymodbus` 依赖 |

## 4 目标与非目标

**目标**

1. 引入能力契约：设备由「能力列表 + 点位」描述，协议驱动按能力实现，路由按能力派发。
2. 视频类：真实 RTSP 探测与抓帧，探测结果落库并回写设备状态。
3. 遥测类：MQTT 遥测归一化入库，阈值规则命中生成事件，并进入现有工作流链路。
4. 系统类：HTTP/JSON 与 Modbus TCP 可读可写，写操作留审计。
5. 统一标准可强制：契约测试套件覆盖所有注册驱动，CI 不合规则视为未接入。

**非目标**

- 不改 `edge-agent`，不下发采集任务到边缘（那是另一条线）。
- 不做 ONVIF 设备发现、不做 OPC UA、不做云台/预置位/录像回放。
- 不做通知渠道（邮件/webhook 推送）、不做事件 ack 前端接入、不做报告下载（另开 spec）。
- 不重命名 `vision_events` 表。

## 5 设计

### 5.0 标准依据

分两级：**采纳**的条目是设计约束（测试要覆盖），**参考**的条目只对齐命名与概念，不承诺合规。

**采纳**

| 标准 | 采纳的部分 | 落点 |
|---|---|---|
| W3C WoT Thing Description 1.1（W3C Recommendation） | Thing 的 property / action / event 三分法、安全定义的结构 | 能力分层：property → `telemetry.*`，action → `actuator.write` 与命令，event → `alarm.notify`；画像按「属性—动作—事件」组织，不按设备类型组织。**不实现 TD 文档生成与 Discovery** |
| OPC UA（IEC 62541） | `DataValue` 结构：value / statusCode / sourceTimestamp；Good、Uncertain、Bad 三态质量 | `Reading` 字段与 `quality` 枚举；`observed_at` 即 sourceTimestamp，`created_at` 即 serverTimestamp |
| MQTT 5.0（OASIS）+ Sparkplug B 3.0（Eclipse） | 指标载荷字段 `timestamp / metrics[] / seq`；birth/death 语义 | 遥测 payload 字段命名；设备上线由第一条遥测或 birth 触发，离线由 LWT/校正触发 |
| Modbus Application Protocol V1.1b3（Modbus Organization） | 数据模型地址（1 基）与 PDU 地址（0 基）的换算、功能码、异常码 | `modbus_tcp` 驱动的地址换算、读写函数码与错误映射（见 §5.7） |
| IEC 62443（zones & conduits、最小权限、审计） | 平台与设备网之间必须显式建立 conduit；写操作全量审计 | 接入网段白名单、写审计、拒绝明文凭据（见 §5.13） |
| NIST SP 800-82（OT 安全指南） | 网络分段与「平台不主动穿透生产网」的部署前提 | 写入 README「已知边界」；默认拒绝私网/回环 |
| RFC 3339 / ISO 8601 | 时间戳一律 UTC、带时区、毫秒精度 | 所有时间字段、API 出参与遥测入库 |
| NAMUR NE 107 | 设备诊断状态：Failure / Check function / Out of specification / Maintenance required | `device_probe_results.condition`，与 `ok` 并存（`ok` 表示通信是否成功，`condition` 表示设备自诊断结论） |

**参考（仅对齐命名）**：OGC SensorThings API 的 Observation / Datastream 术语（用于点位历史接口命名）；ETSI NGSI-LD 的实体—属性思路；OpenAPI 3.1（接口文档生成）。

**明确偏离**：错误响应沿用本项目 `{code, message, data}` 信封，不采用 RFC 9457 Problem Details；遥测 `seq` 使用单调递增 BIGINT 而非 Sparkplug 的 uint8 回绕计数（回绕会让幂等键失效），字段名对齐、语义标注差异。

### 5.1 分层

```
api/v1/devices.py
   └─ services/device_link_service.py        编排：校验 → 路由 → 落库 → 状态回写 → span
        └─ adapters/capability_router.py     能力校验、超时、熔断、并发配额
             ├─ adapters/base.py             契约、Reading、错误分类、BaseDriver 模板方法
             ├─ adapters/registry.py         protocol → driver；builtin + entry_points
             ├─ adapters/rtsp.py             video.frame / video.stream / health
             ├─ adapters/file.py             video.frame（文件当设备）
             ├─ adapters/mqtt_sensor.py      telemetry.subscribe
             ├─ adapters/http_json.py        telemetry.read / actuator.write / alarm.notify
             ├─ adapters/modbus_tcp.py       telemetry.read / actuator.write
             └─ adapters/simulated.py        全能力（契约测试与离线演示）
        └─ services/telemetry_service.py     归一入库、阈值评估、事件生成
```

依赖方向固定为 `api → services → adapters`。**适配层不访问数据库**：只接收 `ConnectionConfig`（含点位），返回结构化结果。

### 5.2 能力契约

| capability | 入参 | 出参 | 本轮实现者 |
|---|---|---|---|
| `device.describe` | — | 厂商/型号/固件/能力列表 | 全部 |
| `device.health` | — | ok、延迟、错误码 | 全部 |
| `video.frame` | `at_ms?` | JPEG + 时间戳 | rtsp、file、simulated |
| `video.stream` | — | 会话信息（不返回明文凭据） | rtsp、simulated |
| `video.ptz` | — | — | **仅词表保留** |
| `telemetry.read` | 点位列表 | `Reading[]` | http_json、modbus_tcp、simulated |
| `telemetry.subscribe` | 点位列表 | 采样流 | mqtt_sensor、simulated |
| `actuator.write` | 点位 + 值 | ack | http_json、modbus_tcp、simulated |
| `alarm.notify` | 级别 + 载荷 | ack | http_json |

设备实际能力 = 协议支持能力 ∩ 画像声明能力，写入 `device_connections.capabilities`。未声明的能力一律 `capability_not_supported`，不做猜测与降级。

两类驱动的调用方式不同，但契约一致：拉取类（rtsp/file/http_json/modbus_tcp）由 API 请求触发；订阅类（mqtt_sensor）的 `telemetry.subscribe` 由平台 MQTT 客户端回调触发，对它调用 `telemetry.read` 返回 `capability_not_supported`。

### 5.3 设备画像

画像 = `protocol + endpoint + auth + params + points`，入库前用 JSON Schema 校验（`schema_version` 必填）。示例：

```yaml
# 视频：RTSP
protocol: rtsp
endpoint: rtsp://192.168.10.31:554/main
auth: { username: admin, secret_ref: cam_31 }
capabilities: [device.health, video.frame, video.stream]
params: { probe_timeout_ms: 5000, capture_timeout_ms: 8000 }

# 传感器：幂等遥测
protocol: mqtt
endpoint: edge/gw-01/telemetry
capabilities: [device.health, telemetry.subscribe]
points:
  - { key: temperature, direction: read, address: { json_path: "$.t" }, unit: "°C", deadband: 0.2 }
  - { key: humidity,    direction: read, address: { json_path: "$.h" }, unit: "%RH" }
rules:
  - { point: temperature, op: gt, threshold: 45, severity: high, cooldown_s: 300 }

# 工业硬件：Modbus TCP
protocol: modbus_tcp
endpoint: 192.168.10.21:502
auth: { unit_id: 1 }
capabilities: [device.health, telemetry.read, actuator.write]
points:
  - { key: temperature, direction: read, address: { register: 40001, type: uint16, scale: 0.1 }, unit: "°C" }
  - { key: fan_speed,   direction: write, address: { register: 40010, type: uint16 } }
```

寄存器地址按文档写法（`40001` 起）录入，驱动内部转换为 0 基址；该转换必须被单测覆盖。

### 5.4 统一读数与错误语义

```python
@dataclass
class Reading:
    point: str
    value: float | int | str | bool
    quality: Literal["good", "uncertain", "bad"]   # OPC UA DataValue.statusCode 三态
    unit: str | None
    observed_at: datetime                          # 设备侧时间（sourceTimestamp），UTC
    seq: int | None                                # 设备单调序号，用于幂等
```

`observed_at` 与 `created_at` 的区别照 OPC UA 的 sourceTimestamp / serverTimestamp：前者是设备给的观测时间，后者是平台入库时间，排障时两者都要能看。时间一律 RFC 3339（UTC、带时区），解析失败直接 `protocol_error`，不做「猜时区」。

| 错误码 | HTTP | 触发条件 |
|---|---|---|
| `capability_not_supported` | 409 | 设备未声明该能力 |
| `connection_not_configured` / `connection_disabled` | 409 | 没有连接或已停用 |
| `profile_invalid` | 422 | 画像不符合 Schema |
| `point_not_found` / `value_out_of_range` | 422 | 点位不存在 / 写入值越界 |
| `probe_auth_failed` | 502 | RTSP 401、HTTP 401/403、Modbus 异常码 |
| `probe_unreachable` / `probe_timeout` | 504 | 网络不可达或超预算 |
| `codec_unsupported` | 502 | 容器/编码不支持 |
| `capture_failed` | 502 | 探测通过但抓帧失败 |
| `write_rejected` | 502 | 设备拒绝写入 |
| `protocol_error` | 502 | 协议层异常（帧格式、CRC、JSON 解析） |
| `circuit_open` | 503 | 熔断中 |

全部走现有错误信封；禁止裸异常、禁止重试隐藏失败、禁止占位数据。

### 5.5 能力路由

请求进入 `CapabilityRouter` 后按固定顺序处理：

1. 查 `device_connections`（按 `device_id + protocol`，取 `is_active=true`）；
2. 校验能力声明 → 未声明直接 409；
3. 校验点位（读写类）；
4. 取同设备熔断器（PR4 起生效）：连续 3 次失败打开，30s 半开，打开期间直接 503；
5. 并发配额：每租户信号量（默认 4），超限排队，超时不执行；
6. 调驱动，套超时预算（`probe_timeout_ms` 默认 5000 / `capture_timeout_ms` 默认 8000 / `read_timeout_ms` 默认 3000 / `write_timeout_ms` 默认 5000）；
7. 发 span：`device.probe` / `device.capture` / `device.read` / `device.write`，属性含 `protocol`、`capability`、`error_code`、`latency_ms`。

`BaseDriver` 以模板方法统一上述 4–7，子类只实现 `_probe/_capture/_read/_write`，保证错误分类一致。

### 5.6 视频驱动

- **探测**：`ffprobe -v error -print_format json -show_streams <uri>`，解析首个视频流得到 `width/height/codec/fps/bitrate`，记录 `latency_ms`。超时 kill 子进程。
- **抓帧**：`ffmpeg -ss <at_ms/1000> -i <uri> -frames:v 1 -f image2pipe -vcodec mjpeg -`，直接读 stdout 返回 JPEG，不落盘、不落历史；空输出或非 JPEG 魔数一律 `capture_failed`。
- **不复用** `vision/snapshot.py` 的 Pillow 占位图分支；只复用其子进程调用方式（带超时）。
- **协议白名单**：`rtsp|rtsps|file`。`file` 仅允许落在 `storage_dir` 内（复用现有路径校验）。
- **reconnect**：清空该设备在驱动内的会话缓存并重探；不重启设备。
- **凭据**：`auth.secret_ref` 指向 Fernet 加密的密文列，驱动内存中拼装，日志与响应一律脱敏为 `rtsp://user:***@host/...`。PR1 只存储密文、不注入驱动；非空 secret 在配置时被拒绝，注入在 PR2 实现。

### 5.7 工业硬件驱动（Modbus TCP）

按 Modbus Application Protocol V1.1b3 实现，只做 TCP，不做 RTU/串口。

| 方向 | 点位类型 | 功能码 | 备注 |
|---|---|---|---|
| 读 | 线圈 | `0x01` | 批量读，相邻地址合并 |
| 读 | 离散输入 | `0x02` | 只读 |
| 读 | 保持寄存器 | `0x03` | 批量读，相邻且同类型合并 |
| 读 | 输入寄存器 | `0x04` | 只读 |
| 写 | 单线圈 | `0x05` | |
| 写 | 单寄存器 | `0x06` | |
| 写 | 多寄存器 | `0x10` | 连续地址合并 |

地址换算：画像按文档习惯录入 `00001`（线圈）/`10001`（离散输入）/`30001`（输入寄存器）/`40001`（保持寄存器），驱动内部转换为 PDU 的 0 基址；四种前缀各有单测。

异常码映射：`01 非法功能` → `capability_not_supported`；`02 非法数据地址` → `point_not_found`；`03 非法数据值` → `value_out_of_range`；`04 从站设备故障` → `write_rejected`（写）/ `protocol_error`（读）；`05 确认`、`06 从站忙` → `protocol_error` 并记录原始码。

超时与并发：单次请求 `write_timeout_ms`（默认 5000），同一设备串行化（Modbus 无请求 ID，必须排队），批量读上限 125 个寄存器。

### 5.8 遥测与规则

- 平台只订阅一次 `edge/+/telemetry`（与现有 MQTT 客户端同一连接），不为每台设备单独建订阅；画像里的 `endpoint` 用于匹配该设备期望的主题，不产生额外订阅。
- payload 字段对齐 Sparkplug B：`timestamp`、`seq`、`metrics[]`（每项 `name/value`），并带平台必需的 `node_key`、`device_key`；兼容旧字段名 `points[]`，服务端归一化后只认 canonical 名。
- 归一化：`device_key` 按 `devices.external_key` 映射到 `devices.id`（找不到则丢弃并计数，日志一次）；点位必须在 `device_points` 白名单内，否则整条丢弃并记录 `point_not_found` 计数。
- 幂等：`unique(tenant_id, device_id, point_key, device_seq)`；重复命中 `ON CONFLICT DO NOTHING`，计数器 +1。
- 阈值：`rules` 存于 `device_connections.params`；命中生成事件：

```
event_type = "sensor.threshold"
dedup_key  = f"sensor:{device_id}:{point_key}:{rule_idx}:{bucket}"   # 截断 128
severity   = rule.severity
payload    = {point, value, op, threshold, quality, unit, rule_idx}
occurred_at = reading.observed_at
```

- 冷却：同 `dedup_key` 在 `cooldown_s` 内只产生一条事件（靠唯一约束 + 桶计算，两者一致）。

### 5.9 写操作与审计

- `POST /devices/{id}/write` 只允许 `operator/admin`；写入前校验点位 `direction=write` 与 `value` 类型/范围。
- 每次写（成功或失败）落 `device_command_log`，含 `issued_by`、`trace_id`、`request`、`status`、`error_code`、`acked_at`。
- 同时写审计日志（复用现有 audit 服务），`action="device.write"`。
- `alarm.notify` 同理记录，但本轮仅实现 http_json 的 webhook 调用，不接邮件/短信。

### 5.10 事件触发泛化

把 `VisionTriggerService` 抽出 `EventTriggerService`：

- 输入 `(tenant_id, source, event_ids, input_payload)`；
- 按 `event_type` 前缀查 `EVENT_TRIGGER_WORKFLOW_MAP`（JSON，默认 `{"vision.": "视觉事件研判（演示）"}`）；
- 命中 → 按现有方式创建运行；幂等键分两类：视觉来源**继续沿用 `task_uid`**（`find_run_by_vision_task`，行为不变），其他来源用 `source + sorted(event_ids)` 的稳定哈希；未命中 → `skipped` 并记录原因；
- `VisionTriggerService` 变成薄适配器，**默认行为与当前完全一致**（回归测试保护）。

### 5.11 状态回写与校正

| 事件 | 动作 |
|---|---|
| probe ok | `status=online`、`last_seen_at=now`、`fail_streak=0` |
| probe 失败 | `fail_streak += 1`；达到 3 置 `offline`，`last_seen_at` 不动 |
| 遥测到达 | `status=online`、`last_seen_at=now`、`fail_streak=0` |
| beat 校正（每 5 分钟） | `now - last_seen_at > DEVICE_STALE_AFTER_S`（默认 900）且无进行中探测 → `offline`；否则 `online`；`last_seen_at` 为空视为 `offline` |

校正任务覆盖 `category in (video, sensor, actuator, gateway, software)`，不触碰 `disabled`。

### 5.12 前端能力驱动 UI

- 设备详情抽屉按 `capabilities` 渲染区块：`video.frame` → 抓图；`telemetry.read` → 点位最近值与历史；`actuator.write` → 写入表单（二次确认）；`alarm.notify` → 测试通知按钮。
- 列表新增列：上次探测（时间 + 成功/失败 + 延迟）、分辨率/编码（视频类）、点位命中次数（遥测类）。
- 连接配置表单按 `protocol` 切换字段，敏感字段只写不回显。
- 失败按错误码映射中文文案，保留原始 `error_code` 便于排障。

### 5.13 安全基线（IEC 62443 / NIST SP 800-82）

- **分区与管道**：平台视作一个 zone，生产设备网视作另一个 zone，两者之间只能通过显式白名单建立 conduit。每租户配置 `allowed_cidrs`，**为空即拒绝**（fail closed），不提供「全放通」开关。
- **目标地址校验**：`rtsp/file/http` 解析后的目标 IP 必须落在 `allowed_cidrs` 内；`file` 额外限制在 `storage_dir` 内；拒绝 URL 内嵌明文密码（必须走 `auth_enc`/`secret_ref`）。
- **最小权限**：读接口所有登录角色可用；写与配置变更 `operator/admin`；连接配置变更仅 `admin`。
- **审计不可绕过**：所有写操作与配置变更写审计日志，`device_command_log` 与审计记录都要能按 `trace_id` 关联。
- **凭据**：Fernet 加密存储，响应只回 `has_secret`，日志脱敏为 `***`；解密失败按 `connection_not_configured` 处理，不静默降级为匿名访问。
- **传输**：生产 MQTT 必须 TLS + 认证（沿用现有部署约束）；RTSP 优先 `rtsps`，明文 `rtsp` 需在租户配置里显式允许。
- **部署前提**：平台需要一条到设备网的受控通道；若客户不允许，应把适配层下沉到边缘（本 spec 明确不做，属另一条线）。

`DEVICE_ADAPTER_ALLOW_PRIVATE` 只用于本地演示与 CI（mediamtx 在回环），生产必须为 false。

## 6 数据模型与迁移

新增三个迁移，按 PR 拆分：`0007_device_adapter.py`（connections/points/probe_results + devices 加列，`down_revision = 0006_vision`）、`0008_device_telemetry.py`、`0009_device_command_log.py`。

| 表 | 关键列 | 约束 / 索引 |
|---|---|---|
| `device_connections` | `id, tenant_id, device_id, protocol, endpoint, endpoint_enc, auth_enc, params JSONB, capabilities JSONB, profile_version, is_active, version, created_at, updated_at` | `unique(tenant_id, device_id, protocol)`；`ix(tenant_id, is_active)`；`endpoint` 为脱敏展示串，`endpoint_enc` 存含凭据的完整地址密文；`capabilities` 存字符串数组；凭据来源二选一：`auth_enc` 内联密文，或画像 `secret_ref` 指向租户密钥记录 |
| `device_points` | `id, tenant_id, connection_id, key, direction(read/write), address JSONB, data_type, unit, scale, deadband, enabled` | `unique(connection_id, key)` |
| `device_probe_results` | `id, tenant_id, device_id, connection_id, capability, ok, condition, error_code, error_message, width, height, codec, fps, bitrate, latency_ms, checked_at` | `ix(device_id, checked_at DESC)`；每设备保留 50 条；`condition` 取 NE 107 枚举 `ok/failure/check/out_of_spec/maintenance`，与 `ok`（通信是否成功）分开 |
| `device_telemetry` | `id, tenant_id, device_id, point_key, value_num, value_text, quality, unit, device_seq, observed_at, created_at` | `unique(tenant_id, device_id, point_key, device_seq)`；`ix(device_id, point_key, observed_at DESC)` |
| `device_command_log` | `id, tenant_id, device_id, connection_id, capability, request JSONB, status(pending/acked/failed), error_code, issued_by, issued_at, acked_at, trace_id` | `ix(device_id, issued_at DESC)` |
| `devices`（改） | 加 `category String(16) default 'other'`、`fail_streak SmallInteger default 0`、`external_key String(64)` | `kind` 保留以兼容现有接口与种子数据；`unique(tenant_id, external_key)`（允许 NULL） |

保留策略：探测记录 50 条/设备；遥测 `DEVICE_TELEMETRY_RETENTION_DAYS`（默认 7）天；命令日志 30 天。均由 beat 任务清理。

## 7 接口

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| GET | `/devices/{id}/connections` | 全部 | 返回连接与点位；密文只回 `has_secret` |
| PUT | `/devices/{id}/connections/{protocol}` | admin | 校验画像后 upsert（含点位全量替换） |
| DELETE | `/devices/{id}/connections/{protocol}` | admin | 停用（软删，`is_active=false`） |
| GET | `/devices/{id}/capabilities` | 全部 | 能力列表 + 每项是否可用 |
| POST | `/devices/{id}/probe` | operator/admin | 同步探测，写探测记录 + 状态回写 |
| POST | `/devices/{id}/capture` | operator/admin | 返回 `image/jpeg`（`Cache-Control: no-store`） |
| POST | `/devices/{id}/reconnect` | operator/admin | 清会话缓存并重探 |
| POST | `/devices/{id}/read` | 全部 | 实时读点位（不经缓存） |
| GET | `/devices/{id}/telemetry` | 全部 | 历史点位值，支持 `point/from/to/limit` |
| POST | `/devices/{id}/write` | operator/admin | 写点位，落命令日志 + 审计 |
| GET | `/devices/{id}/probes` | 全部 | 最近探测记录 |
| GET | `/devices/{id}/commands` | 全部 | 命令日志（不含密钥） |

兼容性：现有 `GET/POST/PATCH/DELETE /devices` 与 `POST /devices/{id}/probe` 路径不变；后者行为由「发命令」改为「平台侧真实探测」。**返回结构改为 `ProbeResultOut`，原 MQTT 语义字段（`accepted`/`topic`/`task_id`/`traceparent`）不再返回**——保留它们会误导调用方以为命令已下发，属有意的破坏性变更，需在 PR 描述中标注。

## 8 验收标准

| 编号 | 验收 | 判定方式 |
|---|---|---|
| AC1 | 探测不可达地址返回 `probe_unreachable`/`probe_timeout`；连续 3 次后设备 `offline` | 集成测试 + 手工 |
| AC2 | 对 mediamtx 探测返回真实 `width/height/codec`；抓图是合法 JPEG 且尺寸与探测一致 | 集成测试（gated） |
| AC3 | 同一 `device_seq` 重投 → 该 seq 下每个点位各 1 条遥测；规则事件不重复；`/telemetry` 不出现重复行 | 集成测试 |
| AC4 | 阈值规则命中 → `sensor.threshold` 事件；配好映射后自动建 run 并产出报告 | 集成测试 |
| AC5 | 未声明能力调用返回 409 且不产生副作用（无探测记录、无事件） | 单元 + 集成 |
| AC6 | 写操作成功/失败均落 `device_command_log` 与审计；viewer 403 | 集成测试 |
| AC7 | 停止上报超过 15 分钟后，在下一次校正周期内设备转 `offline`；恢复上报后回到 `online` | 集成测试（可控时钟） |
| AC8 | 所有注册驱动通过契约测试套件 | `pytest tests/contract` |
| AC9 | 响应与日志中凭据均为 `***`；配置接口不回明文 | 单元测试 |
| AC10 | 现有后端 710 项、前端 131 项测试全绿；视觉自动触发行为不变 | 全量测试 |
| AC11 | 标准一致性：`quality` 仅取 good/uncertain/bad；时间字段为 RFC 3339 UTC；Modbus 四种地址前缀换算与 6 类异常码映射正确；`condition` 落在 NE 107 枚举内 | 单元 + 契约测试 |

## 9 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 平台直连设备网 | 生产部署需打通网络策略 | 写入 README「已知边界」；生产默认禁止私网/回环，靠 `DEVICE_ADAPTER_ALLOW_PRIVATE` 显式放开 |
| ffmpeg 不在镜像内 | 探测/抓帧全失败 | 后端镜像显式安装 ffmpeg；启动自检记录 `ffmpeg_version`，缺失时 `device.health` 报 `codec_unsupported` |
| Modbus 地址基准差异 | 读错寄存器 | 统一按文档地址录入，驱动内部换 0 基址，单测覆盖 40001/30001/00001 |
| 同步抓图 8s 超网关 | 前端超时 | axios 超时 ≥ 10s；文档标注；后续可改 202 + 轮询 |
| 熔断状态在进程内存 | 多 worker 状态不一致 | 本轮接受，记债；后续可换 Redis |
| 复用 `vision_events` 存传感器事件 | 表名与语义不符 | 本轮不重命名，记债；事件列表接口与页面按 `event_type` 区分 |
| 能力模型抽象成本 | 配置冗长、UI 复杂 | 提供 profile 模板与校验错误定位到字段；UI 按能力渲染而非类型判断 |

## 10 测试计划

| 层 | 内容 |
|---|---|
| 单元 | 画像 Schema 校验（含错误定位）；`CapabilityRouter` 能力/点位/熔断/配额；`RtspAdapter` 注入假 ffprobe/ffmpeg 覆盖 6 类错误；Modbus 四种地址前缀换算、功能码选择与异常码映射；`Reading` 的 RFC 3339 解析、UTC 归一与 quality 枚举；NE 107 `condition` 映射；阈值规则判定与冷却桶；状态回写与 `fail_streak`；凭据脱敏与 `allowed_cidrs` 校验 |
| 契约 | `backend/tests/contract/test_capability_contract.py`：参数化所有注册驱动，校验 `describe` 能力非空、声明即可调用、未声明必 409、错误必分类、时间与质量码合法、写必留痕 |
| 集成 | probe 成功/失败与状态回写；capture 返回 JPEG；遥测重复只入库一条；规则命中生成事件；`EventTriggerService` 默认映射不回归；beat 校正；权限矩阵 |
| 前端 | vitest：能力驱动的区块渲染、探测按钮 loading/失败文案、探测记录列表、写入二次确认 |
| 演示（gated） | compose profile `demo-cam` 起 mediamtx 循环推演示视频，端到端跑通「探测 → 抓图 → 视频识别 → 事件 → 工作流 → 报告」 |

## 11 实施阶段

| PR | 内容 | 主要文件 |
|---|---|---|
| PR1 框架 + 视频 | 能力契约、registry、BaseDriver、rtsp/file/simulated、`device_connections`/`device_points`/`device_probe_results` 迁移与 `devices` 加列、connections/probe/capture 接口、状态回写、RFC 3339 与质量码校验、`allowed_cidrs`、设备页探测 | `app/adapters/*`、`app/services/device_link_service.py`、`migrations/0007_*`、`web/src/views/Devices.vue` |
| PR2 遥测 | mqtt_sensor、`device_telemetry` 迁移、`telemetry_service`、阈值规则、`EventTriggerService` 泛化 + 回归测试、种子脚本补 `external_key` 与演示遥测发布器 | `app/adapters/mqtt_sensor.py`、`app/services/telemetry_service.py`、`app/services/event_trigger_service.py`、`migrations/0008_*`、`backend/scripts/seed_demo_telemetry.py` |
| PR3 系统类 | http_json、modbus_tcp（四种地址前缀、功能码、异常码映射）、`device_command_log` 迁移、写入接口与审计、前端写入表单 | `app/adapters/http_json.py`、`app/adapters/modbus_tcp.py`、`migrations/0009_*`、`web/src/components/devices/*` |
| PR4 运维面 | 熔断与配额、探测/遥测清理、状态校正 beat、mediamtx demo profile、契约测试扩到全部驱动 | `app/tasks/device_tasks.py`、`docker/compose/*`、`tests/contract/*` |

每个 PR 独立可回滚；PR1 合入后 `/devices/{id}/probe` 语义变化需在 PR 描述中显式标注。

## 12 不在本 spec 范围

- `edge-agent` 的设备采集、命令 handler、`task/ack`、`pipeline/` 实现。
- ONVIF 发现、OPC UA、云台/预置位、录像回放。
- W3C WoT TD 文档生成与 Thing Discovery、Sparkplug B 合规认证、IEC 62443 认证评估（只采纳其约束，不做认证）。
- 通知渠道（邮件/短信/IM）、事件 ack 前端接入、报告下载（见后续 spec）。
- 传感器时序数据长期存储与降采样。
- 多副本下的熔断与配额一致性。
