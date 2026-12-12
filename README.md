# ajp1-backend · AJP1 适老化设备统一后端

[AJP1 生态](https://github.com/ajp1-dev)的统一后端：所有家庭的老人音箱（网关）与适老化设备都接入这里——设备事件经 MQTT 上送、命令下发、家属端 API、提醒与回执、自研语音链路（ASR / TTS / 对话编排）、记忆与人格、多模型网关，单一镜像部署。

## 状态

**按 AJP1 v0.4（冻结版）重写中。** 本仓库 2026-12-13 从 [elder-xiaomi](https://github.com/25283531/elder-xiaomi)（`65248a3`）拆分导入：`server/` 与后端工具、文档迁入此处，固件与家属端迁入 [voice-avatar-box](https://github.com/ajp1-dev/voice-avatar-box)。导入时的原始项目说明（含端口、部署、CI 细节）保留在 `docs/elder-xiaomi-原README.md`，部署说明见 `docs/DEPLOY.md`。

重写路线：

1. MQTT 接入层：网关上报的 AJP1 事件入站、命令下发、在线状态推断。
2. 跨设备类型注册表：网关 / 雷达 / 药箱 / 后续设备统一建模（node_id、key_epoch、能力集）。
3. 事件存储与可靠投递（RECEIVED / STORED / FORWARDED / NOTIFIED），家属端多设备视图 API。
4. 与固件 AJP1 网关层端到端联调。

现有业务面（设备绑定、提醒与回执、形象/提示词、AI 平台配置、双界面管理后台与用户端、语音链路）在重写期间保持可用，生产环境不受影响。

## 目录

| 路径 | 说明 |
| --- | --- |
| `server/` | 服务端：FastAPI 业务后端 + 自研语音链路 + 记忆与人格 + 多模型网关 + Docker 部署文件 |
| `tools/` | 后端冒烟与 QA 脚本（端口唯一真源 `tools/smoke_ports.py`）、门禁判据 |
| `docs/` | 架构设计、部署、决策记录、导入时原始 README |
| `build-out/` | 语音素材处理脚本 |

## 相关仓库

- 协议：[aging-device-open-protocol](https://github.com/25283531/aging-device-open-protocol)（线级规范 v0.4 已冻结）
- 机器人（网关参考实现）：[voice-avatar-box](https://github.com/ajp1-dev/voice-avatar-box)
- 组织主页：[ajp1-dev](https://github.com/ajp1-dev)
