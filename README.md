# ajp1-backend · 适老化设备统一后端

[AJP1 生态](https://github.com/ajp1-dev)的后端服务：老人陪伴机器人的语音链路（自研 ASR / TTS / 对话编排，不依赖第三方语音服务器）、设备绑定、提醒与回执、形象与人格、多模型网关、家属端 API 与双界面（管理后台 + 用户端），单一镜像部署。

**当前状态**：这是已上线运行的系统（原 elder-xiaomi 项目）的服务端部分，2026-12-13 拆分导入本仓库。它现在只服务陪伴机器人一种设备，还不是多设备统一后端。

**重写目标**：按 [AJP1 协议](https://github.com/ajp1-dev/aging-device-open-protocol)（线级规范 v0.4 已冻结）扩展为适老化设备统一后端：所有家庭的音箱网关经 MQTT 上送设备事件（雷达跌倒、药箱服药等）、命令下发、跨设备类型注册表与可靠投递，家属端一个入口看全屋设备。路线见下「状态」一节。

## 状态

**按 AJP1 v0.4（冻结版）重写中。** 本仓库 2026-12-13 从 [elder-xiaomi](https://github.com/25283531/elder-xiaomi)（`65248a3`）拆分导入：`server/` 与后端工具、文档迁入此处，固件与家属端迁入 [voice-avatar-box](https://github.com/ajp1-dev/voice-avatar-box)。导入时的原始项目说明（含端口、部署、CI 细节）保留在 `docs/elder-xiaomi-原README.md`，部署说明见 `docs/DEPLOY.md`。

重写路线：

1. ✅ MQTT 接入层（2026-12-13）：网关上报的 AJP1 事件入站、命令下行回执、主题 ACL、去重与落库后 PUBACK。开关 `ELDER_AJP1_MQTT`（默认关），设计见 `docs/设计-AJP1-MQTT事件层.md`，冒烟 `tools/smoke_ajp1_mqtt.py`。
2. ✅ 跨设备类型注册表：家庭绑定、设备注册表快照对账（node_id、key_epoch、能力集）。
3. ✅ 事件存储与家属端多设备 API（`/api/ajp1/*`）；L3 通知通道待参考设备期接通。
4. 与固件 AJP1 网关层端到端联调（下一步，固件侧第③期）。

现有业务面（设备绑定、提醒与回执、形象/提示词、AI 平台配置、双界面管理后台与用户端、语音链路）在重写期间保持可用，生产环境不受影响。

## 目录

| 路径 | 说明 |
| --- | --- |
| `server/` | 服务端：FastAPI 业务后端 + 自研语音链路 + 记忆与人格 + 多模型网关 + Docker 部署文件 |
| `tools/` | 后端冒烟与 QA 脚本（端口唯一真源 `tools/smoke_ports.py`）、门禁判据 |
| `docs/` | 架构设计、部署、决策记录、导入时原始 README |
| `build-out/` | 语音素材处理脚本 |

## 相关仓库

- 协议：[aging-device-open-protocol](https://github.com/ajp1-dev/aging-device-open-protocol)（线级规范 v0.4 已冻结）
- 机器人（网关参考实现）：[voice-avatar-box](https://github.com/ajp1-dev/voice-avatar-box)
- 组织主页：[ajp1-dev](https://github.com/ajp1-dev)
