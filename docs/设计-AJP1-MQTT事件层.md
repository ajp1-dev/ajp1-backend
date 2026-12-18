# 设计：AJP1 MQTT 事件层与统一设备后端（第②期）

> 状态：已实施（2026-12-13，作者批准五条推荐）。实现：server/app/ajp1/（registry/service/handler）+ routers/ajp1.py + broker 扩展；冒烟 tools/smoke_ajp1_mqtt.py（15 断言 + 2 变异）。与设计的一处偏差：ACL 违规 publish 做 ack 丢弃 + 计数告警，未断开连接（数据不落库，防线等价；断开留待限速策略一起做）。
> ③c 后端侧定版（2026-12-13，未提交）：AJP1 改**独立连接**——client_id `GID-elder-ajp1@@@{mac}@@@{mac}`（口令 HMAC 绑 client_id，与语音凭据不同），broker 按角色隔离路由（elder/ 只投 AJP1 连接、语音主题只投语音连接、hub 在线只认 AJP1 连接、同角色重连接管、通道未开角色拒连 0x05）；凭据经 OTA 独立段 `ajp1_mqtt` 下发（只看 `ELDER_AJP1_MQTT`、只给已绑定设备，存量固件忽略该段不切语音通道；`mqtt` 段仍只看 `ELDER_MQTT_PORT>0`）。LWT/retained 不实现，离线以连接断开判定；hub/status 显式 `online:false` 置离线。命令下行 payload 以实现为准：`{v, command_id, command, name, data, expires_at}`（§3.3 示例的 correlation 字段未实现，correlation 由网关本地映射、回执事件 27 的 data 带回）。hub/devices 快照字段以实现为准：`device_type`/`room` 为整数枚举、`capabilities` 为对象（§3.4 示例的 type/room 字符串与 cap 未实现，写了会被忽略）。
> 依据：主协议 v0.3.24 第 11 节（网关层 MQTT）、线级规范 v0.4（冻结版）第 8 节事件/命令注册表。
> 范围：只做后端。音箱固件的 AJP1 网关角色是第③期；本期用模拟网关（测试客户端）验证后端。

## 1. 目标

后端从「只服务陪伴机器人」扩展为适老化设备统一后端：

- 音箱网关经 MQTT 上送 AJP1 设备事件（跌倒、服药、烟雾等）与网关事件（30–32），后端可靠落库、去重、按级别通知家属。
- 家属端经 API 查看全屋设备与事件、下发命令（灯、提醒、SOS 确认、取消告警等），命令经 MQTT 到网关、再经 ESP-NOW 到设备，结果以 `command_result`（事件 27）回执。
- 跨设备类型注册表：网关 / 雷达 / 药箱 / 后续设备统一建模。
- 现有业务（语音、提醒、绑定、双界面）不受影响，生产环境不中断。

不在本期范围：固件 AJP1 帧层（第③期）、Home Assistant 本地模式（局域网 Broker，协议第 12 节）、提醒引擎与药箱事件的深度联动（本期只落库与展示）。

## 2. 现状盘点

- 后端已有**进程内 MQTT Broker**（`server/app/voice/mqtt_udp.py`，1046 行）：为小智 MQTT+UDP 语音通道自研，单进程、单镜像，不依赖 mosquitto。特性：精确主题匹配（无通配符）、下行 QoS 0、上行 QoS 1 已回 PUBACK、HMAC 凭据（由 `JWT_SECRET` 派生，client_id 含设备 MAC）、默认关闭（`ELDER_MQTT_PORT=0`）。
- 现有 `Device` 表 = 陪伴机器人（音箱），已绑定 `User`，有在线状态与心跳判定（`device_state.py`）。
- 无 Alembic：新表靠 `create_all`，加列靠 `schema_patch.py` 登记。
- 测试惯例：`tools/smoke_*.py` + 端口登记（`smoke_ports.py`）+ 变异自检。

## 3. 总体设计

### 3.1 Broker：扩展进程内 Broker，不引入 mosquitto

AJP1 事件层复用现有进程内 Broker，理由：保持单镜像部署；网关固件已经会连这个 Broker（语音通道），一条 MQTT 连接可同时承载语音控制面与 AJP1 事件面；后端即 Broker，连接状态直接可见（在线判定不需要 LWT/retained 语义）；鉴权与现有 HMAC 凭据统一。

需要给 Broker 补三件小事：

1. **主题路由**：`elder/#` 主题的 publish 路由到新的 AJP1 处理模块（`server/app/ajp1/`），与语音 `device-server` 主题互不干扰。
2. **单层通配符订阅**：支持 `+`（网关订阅 `elder/{home_id}/device/+/command` 一条即可收全部设备命令）。只加 `+`，不加 `#`，匹配逻辑可控。
3. **PUBACK 时机**：上行 QoS 1 的 PUBACK 必须在事件落库提交之后才发（STORED 语义）；落库失败不回 ACK，网关重试，后端靠去重兜底。

启用方式：新增 `ELDER_AJP1_MQTT=1` 开关；Broker 在语音 MQTT 或 AJP1 任一启用时启动，共用 `ELDER_MQTT_PORT`。

### 3.2 身份与绑定

- 网关身份 = 现有 `Device`（音箱），MQTT 鉴权沿用现有 HMAC 凭据（MAC 在 client_id 中，后端映射到 Device 行）。
- `home_id` 按协议 11.2 由音箱本地随机生成、持久化；后端在网关首次上报时学习并绑定：`ajp1_homes` 记录 `home_id ↔ hub Device ↔ owner User`。绑定后不可更改（换音箱 = 新 home_id + 设备重新配对，协议已定义）；同一 home_id 被另一台音箱声称 → 拒绝并告警（防冒充）。
- **主题 ACL**：网关只能 publish/subscribe 自己 home_id 下的主题；越界 publish 直接断开连接并计数。家属 API 按 owner 作用域隔离。

### 3.3 Topic 与 Payload

Topic 按主协议 11.4，不增删（一条例外见 3.4）：

```
elder/{home_id}/device/{device_id}/event    设备事件（网关发布，QoS 1）
elder/{home_id}/device/{device_id}/command  下发命令（后端发布，网关订阅，QoS 0 + 应用层回执）
elder/{home_id}/hub/status                  网关状态（网关发布）
elder/{home_id}/hub/event                   网关事件 31 等（网关发布，QoS 1）
```

- `home_id`：16 字节小写 hex（32 字符），协议写死。
- `device_id`：**定义为 node_id 小写 hex（12 字符）**。协议 11.4 未写明格式，此处定版；建议回写主协议（勘误/下一版）。
- Payload 为 JSON，与线级 CBOR 逻辑同构（协议 11.4）：网关负责 CBOR↔JSON 确定性映射，后端按 JSON 字段校验，不改变事件语义与身份。

设备事件 JSON（网关 → 后端）：

```json
{
  "v": 1,
  "event_id": {"node_id": "246f28abcdef", "key_epoch": 0, "boot": 3, "seq": 42},
  "event": 3,
  "name": "fall_confirmed",
  "level": 3,
  "ts": 1797095128,
  "data": {"room": "bathroom", "conf": 92},
  "cap": {"battery": 87, "rssi": -62}
}
```

字段口径：`event` 为线级事件号（0–29 设备事件），`name` 为注册表名（后端以事件号为准、name 仅作可读冗余，不一致时拒绝）；`level` 为告警级 0–3，与帧头 level 一致；`data` 为 CBOR data map 的 JSON 映射（字段名与量程按线级规范 8.3）；`ts` 为网关收到事件的 Unix 秒（设备无时钟时以网关时间为准）。网关事件 30–32 按协议 11.4 表格的必带字段，`event_id` 可缺省（网关生成、无空中帧身份），后端以 `(home_id, event, ts, node_id/link_mac)` 生成去重键。

命令 JSON（后端 → 网关）：

```json
{
  "v": 1,
  "correlation": "00070000002a",
  "command": 64,
  "name": "light_set",
  "data": {"state": 1, "bri": 80},
  "expires_at": 1797095428
}
```

`command` 为线级命令号（0x40–0x46 的十进制），`correlation` 为 6 字节小写 hex（hub_boot + hub_seq，网关分配？——见待定问题 4）；网关执行后以 `command_result`（事件 27）回执，data 带 correlation 与结果码。

### 3.4 设备注册表同步（协议外补充，需作者确认）

家属端要在设备产生第一个事件之前就看到它（药箱刚配对、还没吃药）。协议 11.4 没有注册表同步主题。本设计补充一条后端-网关约定：

```
elder/{home_id}/hub/devices   网关发布：配对设备快照（连接时 + 变更时）
{"v":1,"devices":[{"node_id":"...","type":"medbox","name":"药箱","room":"bedroom",
 "pairing_level":1,"key_epoch":0,"schema_version":1,"cap":{...},"battery":87,"online":true}]}
```

后端以快照为准对账 `ajp1_devices`（新增/更新/标记移除）。此约定建议后续回写主协议 11.4。

### 3.5 数据模型（新表）

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `ajp1_homes` | home_id(hex32, unique), hub_device_id FK, owner_id FK, created_at, revoked_at | 家庭与网关绑定 |
| `ajp1_devices` | home_id FK, node_id(hex12), device_type（线级枚举 0=radar/1=light/2=switch/3=sensor/4=medbox/5=sos/6=hub）, name, room, pairing_level, key_epoch, schema_version, capabilities JSON, battery, online, last_seen_at, revoked_at | unique(home, node_id) |
| `ajp1_events` | event_uid(unique), home FK, device FK nullable, event_no, event_name, level, payload JSON, delivery_state, received_at, notified_at | event_uid = home_id hex + event_id 14B hex |
| `ajp1_commands` | home FK, device FK, correlation, command_no, payload JSON, state, created_at, sent_at, acked_at, result JSON, expires_at | state: queued/sent/acked/expired/failed |

投递状态按协议可靠投递语义：`RECEIVED → STORED → FORWARDED → NOTIFIED`。本期后端内完成 RECEIVED→STORED（落库）→NOTIFIED（通知家属）；FORWARDED 预留给 HA/第三方转发。

### 3.6 事件入站管线

```
MQTT publish (QoS 1)
  → 鉴权/ACL（连接身份 → Device → home 绑定 → 主题 home_id 一致）
  → 解析校验（JSON 结构、事件号范围、必填字段、量程、payload ≤ 16KB、限速）
  → 去重落库（event_uid 唯一约束；重复 = 成功但不重复通知）
  → 更新设备 last_seen/online/battery；网关事件 30 → 标记设备吊销
  → PUBACK（落库提交后）
  → 按 level 通知：L3 立即推送家属，L2 推送，L0/L1 只落库展示
```

校验失败：不回 PUBACK 的会让网关无限重试毒丸消息——故区分：**格式错误**（永远不可能成功）回 PUBACK 并丢弃计数；**暂时失败**（DB 忙等）不回 PUBACK 等重试。

### 3.7 命令下行

API 创建命令 → 网关在线则立即 publish 到设备 command 主题（QoS 0），状态 sent，等 `command_result` 回执（correlation 匹配）→ acked；超时未回执重发（上限 3 次、间隔递增），仍无回执 → failed 并通知家属。网关离线则 queued，上线后按优先级补发，过期（expires_at）丢弃。取消告警命令（0x43）带 event_id，权限按协议：普通设备不能取消其他设备的 L3 告警，家属（AUTH_FAMILY）可以。

### 3.8 家属端 API（新增路由 `routers/ajp1.py`）

- `GET /api/ajp1/homes` 我的家庭与网关状态
- `GET /api/ajp1/devices?home_id=` 设备列表（在线、电量、房间）
- `PATCH /api/ajp1/devices/{id}` 改名/改房间（同步回网关为后续期）
- `GET /api/ajp1/events?home_id=&device_id=&level=&since=` 事件流
- `POST /api/ajp1/commands` 下发命令；`GET /api/ajp1/commands/{id}` 查回执状态

鉴权沿用现有用户 JWT + owner 作用域。首页 summary 后续期再并入多设备视图。

命令分级（评估表 #19/#20，2026-12-18）：角色模型只有
`User.is_admin` + `Ajp1Home.owner_id`（无 member 表），不自造
RBAC。普通命令维持 owner 可见性；危险命令
sos_confirm(66)/cancel(67)/rekey(69) 仅 owner 或管理员可下发
（非 owner 非管理员 404），须二次确认 `confirm=true` + `reason`，
cancel 校验目标事件存在于本家庭、只能下发给产生设备、L3 取消
reason 须写明已确认老人安全（§12 AUTH_FAMILY/AUTH_ADMIN）；
全部危险尝试与管理员下发审计落 `ajp1_command_audits`；
创建限速普通 120/分钟、危险 5/分钟+20/小时（429）。
payload 全命令严格白名单（未知字段/越界 422，bri 量程 0-100）。

### 3.9 与现有业务的集成点

- 药箱 `taken`/`missed` 事件本期只落库展示；与现有 Reminder/ReminderEvent 的联动（计划时间、missed 归属网关生成）留到参考设备接入期（第④期）一起做，避免半截语义。
- L3 跌倒通知走现有家属通知通道（邮件/APP 推送现状为准），本期先接通一条。
- 设备在线判定复用 `device_state.py` 口径（last_seen 窗口），阈值按设备心跳周期参数化。

## 4. 测试计划

新增 `tools/smoke_ajp1_mqtt.py`（端口先在 `smoke_ports.py` 登记），模拟网关用原始 MQTT 客户端连进程内 Broker：

1. 网关鉴权连接、注册 home、同步设备快照 → API 能看到设备。
2. publish 跌倒事件（QoS 1）→ 落库、API 可查、重复 publish 同 event_id 不重复落库/通知。
3. 网关事件 31/32 入站 → 落库；事件 30 → 设备标记吊销。
4. API 下发 light_set 命令 → 模拟网关收到 → 回 command_result → 命令状态 acked；网关离线时命令 queued、上线补发。
5. ACL：网关 publish 别的 home_id 主题 → 被拒/断开；格式错误 payload → 丢弃计数不崩。
6. 变异自检（按本项目惯例）：改坏去重键/ACL 判据，冒烟必须变红。

## 5. 分工

- 批量代码（`server/app/ajp1/` 模块、路由、冒烟脚本）调编程 API（deepseek-v4.1-flash）按本设计生成。
- 助手审核关键处：鉴权与 ACL、去重与幂等、PUBACK 时机、事件校验口径、数据模型与迁移（schema_patch 登记）、命令状态机。审核不过不进仓库。
- 每步跑现有 server-ci 冒烟集，确保不回归语音/提醒主线。

## 6. 待定问题（请作者拍板）

1. `device_id` 主题段 = node_id 小写 hex（12 字符），并回写主协议——可否？
2. 新增 `elder/{home_id}/hub/devices` 注册表同步主题（协议外补充）——可否？后续回写主协议 11.4。
3. Broker 路线：扩展进程内 Broker（推荐）vs 引入 mosquitto  sidecar。
4. 命令 correlation 由谁分配：网关（hub_boot+hub_seq 是网关帧头字段）还是后端生成随机值、网关透传？线级规范里 correlation = 承载命令帧头的 hub_boot+hub_seq，天然是网关分配；后端下发时先给临时 correlation、网关回执带真实 correlation 做映射，或后端只用自己的 command id 对账、correlation 仅记录。倾向后者（后端 command id 对账），请确认。
5. L3 跌倒通知本期接哪条现有通道（邮件 / APP 推送 / 只落库 API 展示）？
