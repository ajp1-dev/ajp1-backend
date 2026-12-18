"""ORM 数据模型。

设计要点
--------
1. 设备离线也能响铃（需求 8），所以提醒规则会**下发到设备**，
   提醒事件（ReminderEvent）由设备本地产生、联网后回传对账。
2. 形象（Avatar）只管**外观**：屏幕外观、资源包、片段映射、灯效。
   人格与音色都在 AIProvider（角色）上，一台设备同一时刻只有一个生效形象、
   一个生效角色，便于端侧只维护一份资源。
3. AI 供应商（AIProvider）按能力拆行（asr / llm / llm_main / llm_light /
   embedding / rerank / tts / vad ...），同一用途可配多条并靠 priority 决定主备，
   满足需求 15「多平台接入」。详细的分层口径与「旧 llm 值如何平滑过渡」见
   app/model_catalog.py，调用层见 app/llm_gateway.py。
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import IntEnum
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Index,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from .db import Base


def utcnow() -> datetime:
    """统一返回带 UTC 时区的当前时间。"""
    return datetime.now(timezone.utc)


def as_utc(dt: datetime | None) -> datetime | None:
    """把库列读回来的 **naive UTC** 补上 UTC 时区（None 透传）。

    为什么需要这个函数（2026-10-21 时区统一）
    ----------------------------------------
    SQLite 的 ``DateTime(timezone=True)`` **不保留 tzinfo**（实测：存 aware
    值读回来是 naive）。本项目所有 ``created_at`` / ``ts`` / ``last_seen_at``
    都由 :func:`utcnow` 写入，所以读回来的 naive 值**语义就是 UTC** ——
    但这层语义只存在于"写的人都用 utcnow"这个约定里，``.isoformat()`` 是
    不知道的，它会吐一个**没有偏移**的串（``2026-10-21T14:00:00``），
    而任何前端 ``new Date(s)`` 都会按**浏览器本地时区**解释它 ⇒ 手机不在
    东八区就整体偏 8 小时。

    给需要手工 ``isoformat()`` 的地方（不经 Pydantic schema）用它，
    比让每处自己写 ``.replace(tzinfo=timezone.utc)`` 少一次写错的机会。

    ⚠️ **不要**用它处理 ``reminder_events.due_at`` / ``fired_at`` /
    ``confirmed_at``：那三列存的是**北京墙上时间**，用 :func:`as_local`。
    """
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def as_local(dt: datetime | None, tz: str = "") -> datetime | None:
    """把库列读回来的 **naive 墙上时间** 补上时区标记。

    只用于 ``due_at`` / ``fired_at`` / ``confirmed_at`` —— 它们由
    ``schedule`` 的展开函数产出（aware），写进 SQLite 后 tzinfo 被丢弃，
    剩下的是"**所属规则时区的钟点字面量**"。口径细节见
    ``schemas.LOCAL_WALL_FIELDS`` 的说明。

    :param tz: 该行所属规则的 IANA 时区（``Reminder.tz`` / ``ReminderEvent.tz``）。
               **空串 = 历史数据 = ``config.TZ``** —— 升级前的规则都是按北京
               时间创建的，把它当北京才与当初的实际行为一致；当成 UTC 会让
               所有存量提醒整体偏 8 小时。
    """
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt
    from .config import TZ
    from .geo import valid_timezone
    name = valid_timezone(tz)
    return dt.replace(tzinfo=ZoneInfo(name) if name else TZ)


def iso_utc(dt: datetime | None) -> str | None:
    """naive UTC 库列 → **与 Pydantic 逐字一致**的 ISO 串（None 透传）。

    为什么需要它：手写 ``as_utc(dt).isoformat()`` 得到 ``...+00:00``，
    而 Pydantic v2 序列化同一个时刻得到 ``...Z``。两个字段表达同一个时间点
    却长得不一样，于是"device_time 与 last_seen_at 一致"这类断言**必红**，
    而它红的原因跟数据对不对毫无关系 —— 只是两种格式化写法。

    反过来把断言放宽（去掉 Z 再比）更糟：那会让"一个字段少了个时区标记"
    这种真缺陷漏过去。统一格式才是正解，且必须只有一处。
    """
    if dt is None:
        return None
    value = as_utc(dt)
    text = value.isoformat() if value is not None else ""
    return text[:-6] + "Z" if text.endswith("+00:00") else text


# ================================================================ 记录类型
# ai_providers / avatars 两张表各自承载两类语义，靠 record_type 显式区分。
#
# 为什么要有这一列（而不是继续靠 "kind 是否为空" 猜）：
#   1. "kind 为空串 = 这是个角色" 是一个**只存在于人脑里**的约定。现状
#      schemas.ProviderIn 允许空串、routers 里却按 kind 过滤，任何人新增
#      一条 WHERE kind != '' 的查询都可能忘记这个约定；
#   2. 设备下发用的是 `kind.in_(DEVICE_KINDS)` 这种**黑名单**过滤 ——
#      现在恰好安全（角色 kind 为空不在名单里），但那是"恰好"不是"必然"；
#   3. 人格统一到 AIProvider 之后，必须有一个明确标记把"这行是角色"
#      与"这行是可调用的平台配置"在**数据库层面**分开，越权守卫才能
#      写成一句 `record_type == 'config'`。
#
# 不变量（由应用层守卫 + 契约套件双重保证，见 evals/suites/invariants.json）：
#   (record_type == 'config') <=> (kind != '')
#   record_type in ('config', 'preset') => owner_id IS NULL
#   record_type == 'role'              => owner_id IS NOT NULL
RECORD_TYPE_CONFIG = "config"   # 平台 LLM/TTS/ASR 配置：参与下发与导出
RECORD_TYPE_PRESET = "preset"   # 平台预设角色（小智）：仅管理员可写
RECORD_TYPE_ROLE = "role"       # 用户原创 / 派生角色：owner 本人或管理员可写
RECORD_TYPES = (RECORD_TYPE_CONFIG, RECORD_TYPE_PRESET, RECORD_TYPE_ROLE)


# ================================================================ 用户
class User(Base):
    """子女 / 管理员账号。"""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    nickname: Mapped[str] = mapped_column(String(64), default="")
    phone: Mapped[str] = mapped_column(String(32), default="")
    # 绑定邮箱，APP「我的」页可自行更换（PATCH /api/auth/email）。
    # 这里**不加唯一索引**：老账号的 email 都是空串，唯一索引会让第二个用户直接写不进去；
    # 唯一性由接口层查询校验（重复返回 409）保证。
    email: Mapped[str] = mapped_column(String(128), default="")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    devices: Mapped[list["Device"]] = relationship(back_populates="owner")


# ================================================================ 设备
class Device(Base):
    """一台老人端硬件。"""

    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 设备唯一标识，固件侧取 eFuse MAC，形如 "aabbccddeeff"
    device_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(64), default="我的陪伴助手")
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    avatar_id: Mapped[int | None] = mapped_column(ForeignKey("avatars.id"), nullable=True)
    # 生效的 agent 角色（对应 ai_providers 里的一条记录，APP「创建我的 agent 角色」
    # 走的也是 POST /api/providers）。形象（avatar_id）管屏幕上的外观，
    # 角色（agent_id）管人格、提示词**和音色**，两者互不影响、可各选一个。
    # TODO: 目前只落库，/api/device/sync 还没有把 agent 下发给设备；
    #       等设备侧支持按角色切换人格时，在 DeviceSyncOut 里补一个 agent 字段即可。
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("ai_providers.id"), nullable=True)

    # 运行时状态
    online: Mapped[bool] = mapped_column(Boolean, default=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fw_version: Mapped[str] = mapped_column(String(32), default="")
    # 硬件型号（芯片展示名，如 "ESP32-S3"）：由固件心跳 /api/device/sync?hw_model=
    # 上报（固件侧 esp_chip_info() 探测，见 firmware/components/elder/src/sync.c）。
    # 老固件 / 存量设备 = 空串，UI 兜底显示「未知」，下次心跳自动补全。
    # 带 server_default：老库 ALTER 补列后既有行读出空串而不是 NULL
    # （NULL 会炸 Pydantic 序列化，见 schema_patch.NEW_COLUMNS 的登记说明）。
    hardware_model: Mapped[str] = mapped_column(
        String(64), default="", server_default="")
    # 当前绑定的起始时间（重新绑定会更新）。与 created_at（设备首次登记时间）
    # 语义不同：家属关心的是「这台设备什么时候到我名下的」，解绑再绑定应反映
    # 最新归属。存量 NULL → UI 显示「—」，**不回落 created_at**（两个时间语义
    # 不同，混显会造成「绑定时间」的误读）。
    bound_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # 设备 token 的**代次**（token revocation epoch）。
    #
    # 为什么需要它：device_token 是无状态 JWT，签出去就收不回来。管理员把设备
    # 解绑后，原家属手上那枚 token 仍然有效 —— 若之后有新家庭绑了这台设备，
    # 旧 token 会**直接读到新家庭的数据**（老人的提醒、服药回执）。
    # 「解绑」若不能真正吊销凭证，就不是解绑。
    #
    # 做法：签发时把当前代次写进 JWT 的 `ep`，`deps.get_current_device` 校验
    # `payload.ep == dev.token_epoch`；解绑时 `token_epoch += 1`，旧 token 全部失效。
    # 带 server_default：老库 ALTER 补列后既有行读出 0 而不是 NULL。
    token_epoch: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0")
    ip: Mapped[str] = mapped_column(String(64), default="")

    # ---- 已配网设备「改 WiFi」（契约见 build-out/_wifi-spec.md §一）----
    # 六列一组，全部带 server_default（0 / 空串）：老库 ALTER 补列后既有行读出
    # 默认值而不是 NULL —— NULL 会炸 Pydantic 序列化（见 schema_patch.NEW_COLUMNS）。
    #
    # 请求序号。**0 = 无待下发**，每次家属提交新请求 +1（不是 -1、不是 NULL，
    # 因为「没有请求」必须是可比较的整数：固件回报里 req_id 是 int，服务端要拿
    # 它与库里的值判等）。0 永远不可能是合法请求号，所以它天然是哨兵值。
    wifi_req_id: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0")
    # 目标 SSID / 密码。SSID 在设备回报终态前**不许清**：APP 靠它显示
    # 「正在切换到 xxx」，清了就变成「正在切换到 」。
    wifi_req_ssid: Mapped[str] = mapped_column(
        String(64), default="", server_default="")
    # ⚠️ 目标密码**明文落库**，这是有意的取舍，不是疏忽：
    #   1. 本项目没有任何加密设施（provider 的 API key 也是明文存库），为一个
    #      字段引入第二套密钥管理（KMS / 环境密钥 / 轮换）只会多一个能配错、
    #      能丢密钥、能让全平台设备连不上网的故障面，换不来实际收益 ——
    #      能读这张表的人本来就能读 API key。
    #   2. 但**必须短命**：设备回报终态（applied / rolled_back / failed）后
    #      立刻清空本列（见 routers/device_api.report_wifi_result）。长期留存
    #      一个已经生效/已作废的 WiFi 密码，是纯粹的负资产。
    #   3. 所以「设备一直不回报」时它确实会留到下一次请求覆盖 —— 这是已知的
    #      残余窗口，接受它，因为另一条路（超时自动清）会让设备在弱网下拿到
    #      空密码、连不上目标 AP 又回不到原 AP。
    wifi_req_pwd: Mapped[str] = mapped_column(
        String(128), default="", server_default="")
    # 家属提交时刻（UTC，与 last_seen_at 同口径）。NULL = 从未改过 WiFi。
    wifi_req_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # 状态机取值集合（只有这 6 个，别再加）：
    #   ''            —— 从未改过（存量设备/新设备）；
    #   'pending'     —— 已受理、待下发。**只有这个状态才下发、才提速**；
    #   'delivered'   —— 已随心跳下发。**不再重复下发**（重复下发 = 设备反复
    #                    试连、反复断网重连，老人家里会看到 WiFi 图标闪一整天）；
    #   'applied'     —— 设备试连成功，新配置已生效；
    #   'rolled_back' —— 设备试连失败，已回滚到原配置（设备仍在线，只是没换成）；
    #   'failed'      —— 设备侧异常（连回滚都失败/无法判定），需要人工介入。
    # 带 server_default ''：老库补列后既有行读出空串，语义正是「从未改过」。
    wifi_state: Mapped[str] = mapped_column(
        String(16), default="", server_default="")
    # 设备回报终态的时刻（UTC）。与 wifi_req_at 一起决定 APP 侧「最后更新」。
    wifi_result_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)

    # 端侧个性化配置（音量、亮度、灯效开关、离线提示音开关等）
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    owner: Mapped["User | None"] = relationship(back_populates="devices")
    avatar: Mapped["Avatar | None"] = relationship()
    reminders: Mapped[list["Reminder"]] = relationship(
        back_populates="device", cascade="all, delete-orphan"
    )


# ================================================================ 激活码
class ActivationCode(Base):
    """设备绑定激活码：6 位随机数字 + 1 位 Luhn 校验位 = 7 位全数字。

    ⚠️ 空间只有 10^6，所以这张表的两条不变量是**安全前提**而不是优化：
      1. ``device_id`` 必须非空（激活码与 MAC 强绑定，撞码也不能跨设备用）；
      2. ``attempts`` 达到 ``max_attempts`` 后该码作废 —— 攻击者拿到一枚码
         也只能试有限次，而不是无限撞校验位。
    绑定接口另有 IP/账号级限速（app/ratelimit.py::bind_gate）。
    """

    __tablename__ = "activation_codes"
    __table_args__ = (Index("ix_act_code", "code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 7 位码；留 16 宽是为了兼容历史 13 位行（老库不迁移，只按长度过滤掉）
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    # 非空：激活码总是绑定到一台具体设备（MAC）。空值只可能来自历史数据，
    # 绑定时会被显式拒绝（见 routers/devices.py::bind_device）。
    device_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    used_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 绑定尝试计数：每次校验通过但没绑成功也算一次（撞码者校验位也会过）
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 单码失败上限。5 次足以覆盖老人手抖重输，又让撞码者无法穷举校验位变体
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ================================================================ 形象 / 角色
class Avatar(Base):
    """形象 = **纯形象**（屏幕外观 + 资源包 + 灯效）。

    ⚠️ 决策变更（docs/架构设计-角色模型与人格能力.md §4.2）：人格（system_prompt）
    与角色级音色已**迁移到 AIProvider**，Avatar 退化为"这个角色长什么样"。
    理由是设备侧把"外观"和"人格"绑在一起会让换角色必须换形象，而这两件事
    家属 wanting 的粒度完全不同。

    ``system_prompt`` / ``tts_voice`` **本轮不删列**（本项目没有 Alembic，
    schema_patch 只能 ADD COLUMN，删列做不到），但**两列都已死**：
      * ``system_prompt`` —— 停用。启动迁移会把老库里的值搬到 preset 角色行
        然后置空（main._seed_migration），AvatarIn/Out 也**不再暴露**它。
      * ``tts_voice`` —— 停用。音色**只来自角色**（device_api.sync 只读
        ``role.tts_voice``），形象侧既不读也不写。原先那条"角色优先、形象兜底"
        已按"开发测试阶段不留兼容代码"的要求拆掉。

    ``clips`` **已死**（2026-11-02）：动画片段映射只服务已删除的 emote 引擎，
    固件从来没有消费者。API 已不再收发它（AvatarIn/Out 都摘掉了），
    列保留只是因为本项目没有 Alembic、删不掉列 —— 别再把它捡回来当兜底。
    """

    __tablename__ = "avatars"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(String(255), default="")

    # ---- 归属（新增列，见 schema_patch.NEW_COLUMNS）----
    # 'preset' = 平台形象（仅管理员可写）；'role' = 用户自建形象（owner 可写）。
    # 与 AIProvider.record_type 同一套语义，但取值只有两档 —— 形象没有"派生"。
    record_type: Mapped[str] = mapped_column(
        String(16), default=RECORD_TYPE_PRESET, server_default=RECORD_TYPE_PRESET, index=True)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    # 软删标记。非空即已删除，但行还在 —— 设备上可能仍有 avatar_id 指向它，
    # 真删会让 devices.avatar_id 变成悬空外键。
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)

    # 乐鑫 EAF 序列帧资源包（esp_emote_expression / esp_emote_gfx）
    eaf_pack_name: Mapped[str] = mapped_column(String(128), default="")
    eaf_pack_url: Mapped[str] = mapped_column(String(512), default="")
    eaf_pack_sha256: Mapped[str] = mapped_column(String(64), default="")
    # 屏幕规格，切换平台（320x240 横屏 / 360x360 圆屏）时用于校验资源是否匹配
    screen_width: Mapped[int] = mapped_column(Integer, default=320)
    screen_height: Mapped[int] = mapped_column(Integer, default=240)

    # **已停用**（2026-11-02）：动画片段映射，随 emote 引擎一起废弃。
    # 列还在是因为删不掉，但没有任何读写路径会碰它 —— 保留 ORM 映射只是为了让
    # qa3_migration 的「模型列 vs 老库基线」对账继续成立（老库里本来就有这一列）。
    clips: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)

    # ---- 已降级的人格字段（保留列，不再对外暴露，理由见类注释）----
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    # **已停用**（2026-10-31）：音色只来自角色。列还在是因为删不掉，
    # 但没有任何读路径会看它 —— device_api.sync 只取 role.tts_voice。
    tts_voice: Mapped[str] = mapped_column(String(64), default="")

    # 情绪 -> RGB 灯效，键为情绪名，值为 {"rgb":"#RRGGBB","effect":"breath|blink|solid|rainbow"}
    emotion_lights: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    def is_alive(self) -> bool:
        """未软删。读路径一律先判这个，否则会把已删形象当成可用资源下发。"""
        return self.deleted_at is None

    def can_write(self, user: "User") -> bool:
        """能否被该用户修改/删除：preset 仅管理员，用户形象 owner 或管理员。"""
        if self.record_type == RECORD_TYPE_PRESET or self.owner_id is None:
            return bool(getattr(user, "is_admin", False))
        return bool(getattr(user, "is_admin", False)) or self.owner_id == user.id

    def is_visible_to(self, user: "User") -> bool:
        """能否被该用户看到：管理员看全部；普通用户只看 preset + 自己的。"""
        if getattr(user, "is_admin", False):
            return True
        return self.record_type == RECORD_TYPE_PRESET or self.owner_id == user.id


# ================================================================ AI 供应商 / 角色
class AIProvider(Base):
    """多平台 AI API 接入配置（需求 15）+ **角色**（人格的唯一载体）。

    同一张表承载三类记录，靠 ``record_type`` 区分（``kind`` 只在 config 时非空）：

      * ``config``  一条真实可调用的平台配置（kind ∈ model_catalog.KIND_LIST），
        参与 /api/device/sync 的下发与 /api/providers/export/xiaozhi 的导出；
      * ``preset``  平台预设角色（小智），由代码 seed，**仅管理员可写**；
      * ``role``    用户原创或派生的角色，**owner 本人**（或管理员）可写。

    ⚠️ 决策变更（docs/架构设计-角色模型与人格能力.md §0/§1.2）：人格从 Avatar
    统一搬到这里。``Avatar`` 退化为纯形象后，"角色是谁、怎么说话"只剩这一个
    落点，``/api/roles`` 也才有一个单一数据来源。

    **读路径为什么只认 is_config()，不直接判 kind**：``kind.in_(DEVICE_KINDS)``
    是黑名单式过滤 —— 将来有人往DEVICE_KINDS 里加一个 kind，角色行就会
    （在kind 被误填的情况下）混进下发包，把真实配置顶掉。正向断言没有这个
    漏法：``record_type == 'config'`` 独立于 kind 判定，两者互不影响。
    """
    __tablename__ = "ai_providers"
    __table_args__ = (
        # 角色列表 / is_config() 过滤 / "我的角色" 查询都走这三个索引。
        # 老库不会自动建索引，由 schema_patch.ensure_missing_indexes() 幂等补上
        # （create_all 只对**新**库建索引，见该函数注释）。
        Index("ix_prov_record_type", "record_type"),
        Index("ix_prov_owner", "owner_id"),
        Index("ix_prov_parent", "parent_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    # 能力分类，取值见 app/model_catalog.py 的 KIND_LIST：
    # asr / tts / vad / llm / llm_main / llm_light / embedding / rerank / vision。
    # ⚠️ 只有 record_type == 'config' 的行才允许非空；角色行恒为空串。
    # 这条不变量由 providers.create_provider 拒绝空 kind + deps.require_config 保证。
    kind: Mapped[str] = mapped_column(String(16), default="", index=True)
    # 厂商：aliyun / volcengine / deepseek / zhipu / openai / ollama / dify / xinference ...
    provider: Mapped[str] = mapped_column(String(32), default="")
    endpoint: Mapped[str] = mapped_column(String(512), default="")
    api_key: Mapped[str] = mapped_column(String(512), default="")
    model: Mapped[str] = mapped_column(String(128), default="")

    # ---- 以下是调用层（llm_gateway）需要的元信息 ----
    # 厂商 API 风格（openai_compatible / openai / anthropic / gemini / ollama ...），
    # 取值表见 model_catalog.API_STYLES。空串按默认的 openai_compatible 处理：
    # 老库升级上来的行没有这一列（或为 NULL），必须能当 OpenAI 兼容来调。
    #
    # 以下五个列都刻意带 server_default：本项目没有 Alembic，老库靠 schema_patch
    # 的 ALTER TABLE ADD COLUMN 补列，DDL 里带上 DEFAULT 才能让**已有行**也取到值
    # （否则旧行读出 None，Pydantic 序列化会直接报字段类型错误）。
    # 因此往 model_catalog / 这里加列时，必须同步把同一份默认值登记进
    # schema_patch.NEW_COLUMNS，两边不一致就会炸在升级上来的老库上。
    api_style: Mapped[str] = mapped_column(String(32), default="", server_default="")
    # 是否支持流式返回（SSE）。本地部署的小模型常把 kv-cache 占住慢慢吐，
    # 云厂商一般 5xx 之前都支持；配错会在首次请求就被厂商以 400 拒掉，
    # 所以宁可按「不支持」保守处理。
    supports_stream: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # 单次请求超时（秒）。云端 LLM 通常几秒内回，本地 7B/14B 首 token 可能要十几秒，
    # 写死一个全局值必然有一边被拖垮，所以每条配置自己带一个。
    timeout_sec: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    # 单条配置的失败重试次数（不含首次调用），0 = 不重试，最多 5 次。
    # 注意这是「同一条」的重试；整条不可用会按 priority 换下一条配置。
    max_retries: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # 上下文长度上限（token）。0 = 未知/不限制；>0 时调用层据此裁剪对话历史，
    # 否则长对话会直接被厂商拒绝（context_length_exceeded）。
    context_window: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # ---- 角色字段（人格的统一落点）----
    description: Mapped[str] = mapped_column(String(255), default="")
    # 角色人格 / 系统提示词（用户可编辑的**软性**部分；硬红线由代码常量注入）
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    # 角色音色，如 zh-CN-XiaoxiaoNeural。**这是音色的唯一真源**：
    # 为空即"跟随厂商默认音色"，不再回落到形象（形象侧那列已停用）。
    tts_voice: Mapped[str] = mapped_column(String(64), default="")
    # 是否默认角色（APP 新建角色时可选中）
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    # 厂商特有参数（温度、top_p、采样率、音色等）
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 数字越小优先级越高，主用失败时自动切下一个
    priority: Mapped[int] = mapped_column(Integer, default=10)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # ---- 归属与生命周期（新增列，全部登记进 schema_patch.NEW_COLUMNS）----
    # 这行到底是什么：config / preset / role。老库回填规则见 schema_patch
    # （kind 非空 -> config；kind 为空 -> preset，因为老库没有 owner 字段，
    #   无法证明某行属于谁，判给平台是安全侧选择）。
    record_type: Mapped[str] = mapped_column(
        String(16), default=RECORD_TYPE_CONFIG, server_default=RECORD_TYPE_CONFIG)
    # 归属用户。**只有 record_type == 'role' 才有值**；config / preset 恒为 NULL。
    # 有了它，「这是我的角色吗」才有判据 —— 这正是 P0-1 越权删除的根治点。
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # 派生来源（copy-on-write）。NULL = 原创；preset 也是 NULL。
    # 派生只复制一份数据、不共享，所以母版后续修改不会影响已派生的角色（INV-1）。
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("ai_providers.id"), nullable=True)
    # 角色可选绑定的形象（形象已退化为纯外观/灯效）
    avatar_id: Mapped[int | None] = mapped_column(ForeignKey("avatars.id"), nullable=True)
    # traits **只存 overlay**（与母版不同的项），未覆盖项读母版当前值。
    # 这样「还原为预设」= 清空本列一行搞定，diff = 与母版求差集。
    traits: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # {"hard": [...], "soft": [...]}；hard 段每项带 locked 标记，仅供 UI 展示，
    # 编译时**不信**这份数据，一律用代码常量重新生成（见 persona/guardrails.py）。
    guardrails: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 软删标记。角色软删（保留画像/示例/审计，见架构 §1.4），
    # 平台配置维持硬删（它的价值全在 api_key，留着是负资产）。
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 预设下架标记。仅 preset 用：硬删母版会让所有派生角色的 parent_id 悬空。
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # ---- 安全承诺卡的确认回执（架构 §12 U5：确认是「角色级」事件，
    #      塞进 agent_persona_audits 会污染那张「每轮对话」表的语义）----
    guardrail_ack_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    guardrail_ack_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # 确认时红线的版本号。红线版本一变，这一列就与当前常量对不上 -> 需重新确认。
    guardrail_ack_version: Mapped[str] = mapped_column(String(32), default="", server_default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    # ============================================================ 判定方法
    # 这四个方法是**全部权限判断的唯一入口**。散落在各router 里现写
    # `if row.record_type == "role" and row.owner_id == user.id` 必然漂移：
    # 漏一处就是一个越权洞。所以路由层一律调can_write / is_visible_to，
    # 不自己拼条件。
    def is_config(self) -> bool:
        """是否平台配置（参与设备下发 / 小智导出 / 网关解析）。"""
        return (self.record_type or RECORD_TYPE_CONFIG) == RECORD_TYPE_CONFIG

    def is_role(self) -> bool:
        """是否角色行。

        额外要求 ``kind == ''`` 作为**双保险**：即使 record_type 被误改成
        'config'，一个非空的 kind 也不会让角色混进平台配置的下发路径。
        """
        return (self.record_type in (RECORD_TYPE_PRESET, RECORD_TYPE_ROLE)) and not (self.kind or "")

    def is_preset(self) -> bool:
        """是否平台预设角色（公开只读，仅管理员可写）。"""
        return self.record_type == RECORD_TYPE_PRESET

    def is_alive(self) -> bool:
        """未软删、未下架。"""
        return self.deleted_at is None and self.archived_at is None

    def is_visible_to(self, user: "User") -> bool:
        """读权限：preset 任何人可读；role 仅 owner / 管理员。"""
        if getattr(user, "is_admin", False):
            return True
        if self.is_preset():
            return True
        return self.owner_id is not None and self.owner_id == user.id

    def can_write(self, user: "User") -> bool:
        """写权限：preset -> 仅管理员；role -> owner 或管理员；config -> 仅管理员。"""
        if self.is_config():
            return bool(getattr(user, "is_admin", False))
        if self.is_preset():
            return bool(getattr(user, "is_admin", False))
        return bool(getattr(user, "is_admin", False)) or (
            self.owner_id is not None and self.owner_id == user.id)


# ================================================================ 提醒规则
class ScheduleKind(IntEnum):
    """重复类型。"""

    ONCE = 0           # 指定日期一次性
    DAILY = 1          # 每天
    WEEKLY = 2         # 每周指定几天
    MONTHLY = 3        # 每月指定几号
    INTERVAL_DAYS = 4  # 每隔 N 天


class ReminderType(IntEnum):
    """提醒类别。"""

    MEDICINE = 0   # 服药
    SCHEDULE = 1   # 日程
    WATER = 2      # 喝水
    EXERCISE = 3   # 运动
    CUSTOM = 4     # 自定义


class ConfirmMethod(IntEnum):
    """确认方式。

    2026-10-27 新增 ``VOICE_AND_BUTTON``：用户把确认分成两档置信度 ——
    语音确认 = **半置信**（识别可能出错，只记下），语音 + 按键 = **全置信**。
    设备会分两次上报同一条 ``(reminder_id, due_at)``，先后**两种都有**：旧流程
    先 VOICE 后 BUTTON（语音说完再按键复核），新流程（2026-11-03）先按键发起、
    再在对话里说清吃了哪味药。两种情况都由 ``device_api.report_event`` 合并成 5。
    **必须是追加值**：0~4 已经在存量数据库里，重新编号会让历史数据的含义整体漂移。
    """

    NONE = 0
    VOICE = 1      # 语音关键词（离线命令词）—— 半置信
    BUTTON = 2     # 物理按键长按 3s + 30s 内短按
    APP = 3        # 手机端代确认
    AUTO = 4       # 超时自动确认（不建议用于服药）
    VOICE_AND_BUTTON = 5   # 语音 + 按键复核 —— 全置信


class Reminder(Base):
    """提醒规则。支持一天多次、按周/按月/隔天、生效区间等复杂逻辑。"""

    __tablename__ = "reminders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), index=True)
    creator_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    title: Mapped[str] = mapped_column(String(128))
    # 播报文案，为空时回落到 title。TTS 离线兜底音效按 type 选取
    speak_text: Mapped[str] = mapped_column(String(512), default="")
    rtype: Mapped[int] = mapped_column(Integer, default=int(ReminderType.MEDICINE))
    schedule_kind: Mapped[int] = mapped_column(Integer, default=int(ScheduleKind.DAILY))

    # 一天内的触发时刻列表，如 ["08:00", "12:30", "18:00"]
    times_of_day: Mapped[list[str]] = mapped_column(JSON, default=list)
    # WEEKLY：1=周一 ... 7=周日
    weekdays: Mapped[list[int]] = mapped_column(JSON, default=list)
    # MONTHLY：1~31
    month_days: Mapped[list[int]] = mapped_column(JSON, default=list)
    # INTERVAL_DAYS：每隔 N 天
    interval_days: Mapped[int] = mapped_column(Integer, default=1)
    # ONCE：YYYY-MM-DD
    once_date: Mapped[str | None] = mapped_column(String(16), nullable=True)

    start_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    end_date: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # 服药剂量等补充信息，展示用
    #
    # ⚠️ 这是**老字段**：一条提醒只挂一味药时用它。2026-11-02 起同一条提醒
    # 可以挂多味药（见下面的 ``medicines``），读取时若 ``medicines`` 为空而
    # 本字段非空，由 ``schemas.ReminderOut`` 派生出 ``[{name: title, dose}]``。
    # **不要**删这一列，也不要写回填脚本：存量行靠派生就够，回填只会多一次
    # 改数据的机会（改错了没有任何回滚脚本）。
    dose: Mapped[str] = mapped_column(String(128), default="")

    # 同一条提醒的多味药 + 各自剂量，如
    # ``[{"name": "降压药", "dose": "1片"}, {"name": "二甲双胍", "dose": "0.5g"}]``
    # 约束（由 ``schemas.MedicineItem`` 执行）：name ≤ 32、dose ≤ 64、最多 4 项。
    #
    # 为什么是 JSON 列而不是 ``reminder_medicines`` 子表：
    #   1. ``routers/reminders.create_reminder`` 是 ``Reminder(**payload.model_dump())``
    #      **整包展开**进 ORM。子表需要在 ``ReminderOut`` 上加计算字段，而
    #      ``**data`` 展开遇到非列字段会 500（``TypeError: invalid keyword argument``）。
    #   2. ``routers/device_api`` 每 5 分钟一次的心跳直接
    #      ``ReminderOut.model_validate(r)`` 整包下发。JSON 列天然跟着走；
    #      子表会变成 N+1（一台设备 N 条规则 = N 次 join）。
    #   3. ``times_of_day``（本类上方）本来就是 JSON 列，写法有现成先例。
    medicines: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)

    # ---- 确认与升级策略 ----
    require_confirm: Mapped[bool] = mapped_column(Boolean, default=True)
    # 触发后未确认，间隔多少分钟重复播报一次
    repeat_interval_min: Mapped[int] = mapped_column(Integer, default=10)
    # 最多重复几次
    repeat_times: Mapped[int] = mapped_column(Integer, default=3)
    # 超过该分钟数仍未确认 -> 升级（红灯常亮 + 通知子女）
    escalate_after_min: Mapped[int] = mapped_column(Integer, default=30)
    # 允许哪些确认方式，["voice","button","app"]
    confirm_methods: Mapped[list[str]] = mapped_column(JSON, default=list)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # 这条规则按**哪个时区**的钟点解释（IANA 名，如 ``Asia/Shanghai``）。
    #
    # 为什么必须有这一列（2026-10-21 用户定调"用户在哪个国家就按哪个时区"）：
    # ``times_of_day = ["08:00"]`` 里的 8 点**不是绝对时刻**，它得挂在一个
    # 时区上才有意义。以前全仓隐含 ``config.TZ``（北京时间），于是：
    #   * 一个在美国的家庭，IP 在美国，设"早上 8 点吃药"→ 实际在**北京时间**
    #     8 点响 = 当地下午/晚上，老人该吃药的时候不响、不该吃的时候响；
    #   * 反过来把 ``TZ`` 改成别的，又会把所有存量规则整体平移。
    #
    # 空串 = **历史数据**，语义等同 ``config.TZ``（升级时不做数据迁移：
    # 存量规则当初就是按北京时间创建的，把它标成北京时间才是如实记录）。
    tz: Mapped[str] = mapped_column(String(64), default="", server_default="")

    # 这条规则的钟点相对**北京时间**的偏差（分钟，正 = 比北京早）。
    # 例：``Africa/Lagos`` → ``-420``；``Asia/Shanghai`` → ``0``。
    #
    # 与 ``tz`` 的分工（**读之前先看这段，否则很容易变成两处真源**）：
    #   * ``tz`` 是**权威**解读方式 —— 只要它是合法 IANA 名，排期/还原一律用它，
    #     本列**不参与**任何计算；
    #   * 本列是**快照**，只有两个用途：① 接口/管理端直接显示"比北京晚 7 小时"
    #     （不必为了显示一句中文去查 tzdata）；② ``tz`` 不可用时（历史行被写坏、
    #     或某天 tzdata 不再认识这个旧名）作为 ``schedule.event_instant`` 的
    #     兜底，让它仍能还原成绝对时刻 —— 没有它就只能退回 ``config.TZ``，
    #     那会整整差出一个时区。
    #
    # 为什么是"相对北京"而不是"相对 UTC"：用户定下的存储口径就是
    # 「记录为北京时间加上时区偏差」。相对 UTC 的偏移在 ``tz`` 里已经能算出来，
    # 存成相对北京才对得上那句话，也才让人一眼看出"这台设备比家里晚几小时"。
    #
    # 带 server_default 0：老库补列后既有行读出 0。0 在这里**不是**歧义值 ——
    # 「北京时间」与「没有记录」都解析成 config.TZ，与改造前逐字一致。
    tz_offset_min: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # ---- 软删除（2026-10-30）----
    # 用户要求「即便提醒删除了，也要能看到历史操作记录」，所以删除**不再物理删行**。
    #
    # ⚠️ 代价必须写在这里，因为它是**安全级**的：
    # 每一个读 Reminder 的地方都必须自己加 ``deleted_at IS NULL``，
    # SQLAlchemy 的 ``db.get()`` / ``select()`` **不会**自动加这个条件。
    # 漏一处 = "删了还在响"（服药提醒已删却继续播报 = 让老人重复服药）。
    # 已确认的全部读点见 routers/reminders.py、routers/device_api.py、
    # routers/home.py、voice/tools.py、schedule.materialize_events。
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # 谁删的 / 从哪个端删的（web / app / voice / admin / device）。
    # 冗余在行上是为了「恢复」时能说清上次是谁删的，审计流水另有完整记录。
    deleted_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True)
    deleted_via: Mapped[str] = mapped_column(
        String(16), default="", server_default="")

    device: Mapped["Device"] = relationship(back_populates="reminders")
    events: Mapped[list["ReminderEvent"]] = relationship(
        back_populates="reminder", cascade="all, delete-orphan"
    )

    def is_alive(self) -> bool:
        """未软删。与 ``Avatar.is_alive`` 同风格：读路径先判这个。

        ⚠️ 这只是**兜底**，不是过滤机制 —— 查询必须自己在 WHERE 里加条件，
        否则 ``list_reminders`` 之类仍会把已删行捞出来（拿到之后再 is_alive()
        过滤，等于把「删了还在响」的风险留给每一个调用方）。
        """
        return self.deleted_at is None


class EventState(IntEnum):
    """单次提醒实例的状态流转。"""

    PENDING = 0     # 已排期，未到点
    FIRED = 1       # 已响铃/播报，等待确认
    CONFIRMED = 2   # 已确认（绿灯）
    MISSED = 3      # 超时未确认（红灯常亮）
    SKIPPED = 4     # 主动跳过


class ReminderEvent(Base):
    """一次具体的提醒实例（由服务端预排，或设备离线触发后回传）。"""

    __tablename__ = "reminder_events"
    __table_args__ = (
        UniqueConstraint("reminder_id", "due_at", name="uq_reminder_due"),
        Index("ix_event_device_due", "device_id", "due_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reminder_id: Mapped[int] = mapped_column(ForeignKey("reminders.id"), index=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), index=True)
    # 计划触发时刻。**语义 = 规则 ``tz`` 时区的墙上时间**，不是 UTC。
    # SQLite 的 DateTime(timezone=True) 不保留 tzinfo（写进去是 aware、
    # 读回来是 naive），光看这一列分不出"北京的 8 点"和"纽约的 8 点" ——
    # 所以下面 ``tz`` 列是**这一列的解读方式**，两者必须一起用。
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # 这一实例所属规则当时用的时区（从 Reminder.tz 复制，不 JOIN）。
    # 为什么冗余一份而不是连表：序列化时要给 due_at 补偏移，而 Pydantic 的
    # field_serializer 拿不到关联对象；空串 = 历史数据 = config.TZ。
    tz: Mapped[str] = mapped_column(String(64), default="", server_default="")
    # 这一实例的钟点相对**北京时间**的偏差（分钟，正 = 比北京早）。
    #
    # 与 ``Reminder.tz_offset_min`` 同一套语义，但**不是**复制规则的值：
    # 这里记的是 ``due_at`` **那一个时刻**的偏差（``materialize_events`` 用
    # ``beijing_offset_min(zone, due_at)`` 现算）。差别只在有夏令时的国家：
    # 一条 08:00 的规则跨越换季时，前后两次实例的偏差会差 60 分钟，
    # 而"这次提醒相当于北京几点"必须按**这次**算 —— 复制规则创建时的快照
    # 会在换季后的半年里稳定偏一小时。
    tz_offset_min: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0")
    fired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    state: Mapped[int] = mapped_column(Integer, default=int(EventState.PENDING))
    confirm_method: Mapped[int] = mapped_column(Integer, default=int(ConfirmMethod.NONE))
    # 已重复播报次数
    fired_count: Mapped[int] = mapped_column(Integer, default=0)
    # 是否已升级（红灯 + 通知子女）
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(String(255), default="")

    # 这一实例里**已经确认过的药名**（2026-11-03 加）。
    #
    # 为什么单开一列而不是复用 ``state``：``state`` 是整条实例的**二值**结果
    # （PENDING/FIRED/CONFIRMED/MISSED/SKIPPED），回答不了「四味药吃了两味」
    # 这种中间态。设备改成逐味确认后，同一个 ``(reminder_id, due_at)`` 会被
    # 上报多次，每次点名一味药 —— 进度必须单独记，否则家属看到的仍然是
    # 「已确认」，而老人实际只吃了两味。
    #
    # 存**药名字符串**而不是 ``medicines`` 里的下标：
    #   * 家属事后改药名/调顺序，下标会指到别的药上（"确认过"变成"确认错了药"）；
    #   * 药名是老人和家属共同的语言，历史记录里直接可读，不必再 JOIN 回规则。
    # 代价是药名重名时分不清（例如两味都叫「降压药」）—— 那是 ``MedicinesItem``
    # 本身就没有的区分度，不是这一列引入的问题。
    #
    # 元素是字符串，``schemas.MedicineItem.name`` 同口径（≤32 字，由上报端截断）。
    # 与 ``Reminder.medicines`` 同风格用 JSON 列（理由见那里的三条），默认 ``[]``。
    #
    # ⚠️ JSON 列的可变对象陷阱：**就地 append 不标脏、不会落库**。
    # 写点必须重新赋值（``ev.confirmed_medicines = list(...) + [name]``），
    # 见 ``routers/device_api.report_event``。
    confirmed_medicines: Mapped[list[str]] = mapped_column(JSON, default=list)

    reminder: Mapped["Reminder"] = relationship(back_populates="events")


class ReminderAudit(Base):
    """提醒操作审计流水。

    为什么单独一张表，而不是靠 reminders 行上的时间戳
    ----------------------------------------------
    用户要的是"历史上做过哪些操作"，不是"最后一次什么时候改的"。
    一条提醒会被反复暂停/恢复/改名，行上的 updated_at 只能留下最后一次；
    而"谁在什么时候删了哪条"恰恰是最需要追溯的（家属之间互相覆盖、
    老人误删）。所以按**事件**记录，一条操作一行，只追加不修改。

    ⚠️ ``reminder_id`` 允许指向**已软删除**的提醒（reminders 行还在），
    所以这里的外键是安全的。但**不要**依赖 JOIN 取标题 —— 提醒可能被改名，
    历史流水必须显示**当时**的标题，故冗余 ``title`` 快照列。

    ``before_json`` / ``after_json`` 用 Text 存 JSON 字符串（不是 JSON 列）：
    SQLite 与 MySQL 对 JSON 列的默认值/比较行为不一致，而这两列只用来
    "给人看改了什么"，不需要在库里查询，用文本最省事也最可移植。
    """

    __tablename__ = "reminder_audits"
    __table_args__ = (
        Index("ix_audit_device_created", "device_id", "created_at"),
        Index("ix_audit_reminder", "reminder_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), index=True)
    reminder_id: Mapped[int] = mapped_column(ForeignKey("reminders.id"), index=True)

    # create / update / delete / restore / toggle_on / toggle_off / confirm
    action: Mapped[str] = mapped_column(String(16))
    # user（家属在网页或 APP 点的）/ voice（老人对设备说话）/ device（设备回执）/ system
    actor_type: Mapped[str] = mapped_column(String(16), default="user")
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # 冗余显示名：用户可能改名或被删，流水要能还原"当时是谁"
    actor_name: Mapped[str] = mapped_column(String(64), default="")
    # web / app / voice / admin / device
    via: Mapped[str] = mapped_column(String(16), default="web")

    title: Mapped[str] = mapped_column(String(128), default="")
    # 一句人类可读的话，前端直接显示，不让前端再拼一遍（第二份真源）
    summary: Mapped[str] = mapped_column(String(255), default="")

    before_json: Mapped[str] = mapped_column(Text, default="")
    after_json: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True)


# ================================================================ 交互日志
class InteractionKind(IntEnum):
    WAKE = 0             # 语音唤醒
    DIALOG = 1           # 一轮对话
    REMINDER_CONFIRM = 2 # 提醒确认
    REMINDER_MISS = 3    # 提醒超时未确认
    SOS = 4              # 求助键
    TOUCH = 5            # 屏幕触摸


class Interaction(Base):
    """客户端交互日志，用于「查看客户端交互次数」（需求：子女端统计）。"""

    __tablename__ = "interactions"
    __table_args__ = (Index("ix_ia_device_ts", "device_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), index=True)
    kind: Mapped[int] = mapped_column(Integer, default=int(InteractionKind.DIALOG))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    # 扩展信息：如 ASR 文本、情绪标签、提醒事件 id
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


# ================================================================ 陪聊计量
# ⚠️ 这里曾有一整段会员模型（Membership / MembershipPlan / MembershipOrder /
# MembershipAmountRange / PaymentConfig）。产品决策**取消会员制**后它们整体删除：
# 任何一台我们授权的设备都能无限量对话，不再有订单、核销、会员期限与收款信息。
#
# **当前的收尾口径（2026-10，与下面的 ChatQuotaConfig 说明一致）**
# --------------------------------------------------------------
# ORM 映射已移除（本文件不再有这五个类），``create_all`` 因此不会给新库建它们；
# 而**老库里那五张物理表由 `schema_patch.drop_membership_tables()` 在每次启动时
# 真正 DROP 掉**（登记在 `schema_patch.DROPPED_TABLES`）。用户已确认项目仍在
# 开发阶段、数据可以动，所以不留孤儿表。
#
# ⚠️ 下方 `ChatQuotaConfig` 注释里「老库表原样留盘 / 不写 DROP」是 e264200
# 当时的口径，**已作废**：那一轮决定先只删映射、表留盘，875b38c 才把表删掉。
# 现在唯一有效的口径是上面这段。

class ChatQuotaConfig(Base):
    """陪聊配置（单行）：未授权设备的每日秒数上限、空闲切断秒数。

    ⚠️ 取消会员制时移除了 ``vip_unlimited`` 列 —— 它的唯一作用是
    「会员是否不限量」，而现在**授权设备恒为无限量**，这个开关没有语义了。
    老库里该列仍留在盘上（本项目没有 Alembic，schema_patch 只补列、不删列，
    见那个模块的说明），只是不再有 ORM 映射读它。
    """

    __tablename__ = "chat_quota_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 仅对**未绑定设备**生效的兜底上限；已授权设备一律无限量
    free_daily_seconds: Mapped[int] = mapped_column(Integer, default=3600)
    idle_timeout_seconds: Mapped[int] = mapped_column(Integer, default=90)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ChatUsage(Base):
    """设备每日陪聊时长（服务端按日对账，端侧本地也有一份兜底统计）。"""

    __tablename__ = "chat_usage"
    __table_args__ = (UniqueConstraint("device_id", "date", name="uq_chat_usage_device_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), index=True)
    # 设备本地日期 YYYY-MM-DD
    date: Mapped[str] = mapped_column(String(10), index=True)
    used_seconds: Mapped[int] = mapped_column(Integer, default=0)
    session_count: Mapped[int] = mapped_column(Integer, default=0)
    # 服药/提醒类会话不计入 used_seconds，这里单独累计便于排查
    reminder_seconds: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ModelUsage(Base):
    """模型调用用量计量（token 级）：每一次 LLM/ASR/TTS 调用落一行。

    为什么单独建表而不并进 chat_usage
    ---------------------------------
    chat_usage 是「陪聊秒数」的**设备日汇总**，服务配额判定；这里是
    「token 数」的**调用级流水**，服务成本对账与「设备 token 用量」展示。
    粒度（秒 vs 次）、用途（配额 vs 对账）、保留策略都不同，硬合进一张表
    会让两件事都做不好。

    为什么不给 provider_id 建外键
    -----------------------------
    平台配置行（ai_providers）允许被删除 / 重建，而计量数据必须留存对账 ——
    外键级联会把账本删出洞来。provider_name / model 冗余存字符串，正是为了
    配置行消失之后这一行仍然自解释。

    新表由 init_db 的 create_all 自动创建（老库升级同样生效），
    不需要 schema_patch 补列。
    """

    __tablename__ = "model_usage"
    __table_args__ = (
        Index("ix_usage_device_created", "device_id", "created_at"),
        Index("ix_usage_user_created", "user_id", "created_at"),
        Index("ix_usage_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 调用来源：voice = 语音链路 WS 会话；http = 服务内其它调用（记忆抽取等）
    source: Mapped[str] = mapped_column(String(16), default="", index=True)
    # 用途，取值见 model_catalog.USAGE_*（chat / light / asr / tts / embed / rerank）
    usage: Mapped[str] = mapped_column(String(16), default="", index=True)
    # 设备 / 用户 / 角色上下文：可空（启动期或后台调用没有这些）
    device_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider_name: Mapped[str] = mapped_column(String(64), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # 一次 LLM 调用的追踪 id（同一语音会话内多轮可串起来）；ASR/TTS 可为空
    request_id: Mapped[str] = mapped_column(String(40), default="", index=True)
    session_id: Mapped[str] = mapped_column(String(40), default="")
    # 失败调用也落一行（ok=False + error）：排查「为什么用量是 0」时，
    # 「调用过但失败了」与「从来没调用过」必须可区分。
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str] = mapped_column(String(255), default="")
    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def kind_label(self) -> str:
        """用户端展示用的「模型类别」（如「正式对话模型」）。

        为什么是 property 而不是一个真列
        ------------------------------
        类别是 ``usage`` 的**纯函数**（映射表在 ``model_catalog``）。存成列
        等于把同一件事写两遍：改了映射表，老行还是旧文案；更糟的是新老行
        混在一张表里，谁也说不清哪一行才是对的。property 保证**任何一行
        取出来的类别都跟着当前映射表走**，零迁移。

        为什么可以只写 property：``schemas.ORMBase`` 是
        ``from_attributes=True``，pydantic 取值走 ``getattr`` —— 属性（property）
        与真列一视同仁，所以 ``UsageRowOut.kind_label`` 直接就能拿到值，
        不需要在 router / usage 层再 setattr 一遍（两套做法并存必然会漂移）。
        """
        from . import model_catalog  # 局部导入：models 几乎被每个模块 import，
        # 而映射表只在**序列化一行时**才需要。放函数里既不给启动路径增加
        # 依赖，也彻底避开将来 model_catalog 反过来 import models 时的循环。
        return model_catalog.usage_kind_label(self.usage)


class ReminderKeyword(Base):
    """服药/提醒关键词表，下发给设备做本地意图判定（命中则不占用陪聊配额）。"""

    __tablename__ = "reminder_keywords"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    word: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ================================================================ 邮箱服务
# 需求：平台需要一个邮箱配置，用来 (1) 用户通过邮箱找回密码、(2) 用户通过邮箱提交问题。
# 用户的所有操作都在手机 APP 完成、不访问任何网页后台，所以下面三张表只服务于 API，
# 没有任何服务端渲染页面依赖它们。
class SmtpConfig(Base):
    """平台 SMTP 配置（单行表，约定只使用 id=1 那一行）。

    字段与邮件发送层一一对应（见 app/mailer.py）：
      * use_ssl  直连 SSL，典型端口 465；
      * use_tls  先明文握手再 STARTTLS 升级，典型端口 587。
        两者互斥，实际以管理员填的端口为准，这里不做强制校验（各家邮箱服务商
        的端口/加密组合并不统一，硬校验只会把正确配置也拦下来）。

    ⚠️ password 在库里是**明文**存的，与 ai_providers.api_key 的处理方式一致：
    本项目是私有化部署的家庭场景，不做 KMS / 密钥托管，引入加密只会带来
    「密钥放哪儿」这个同级别的问题。真正的防护落在接口层：
    GET 永不返回明文（只给掩码），PATCH 接受写入，日志不打印该字段。

    TODO（已知、本轮有意不做）：要加固就应给这类机密字段统一加一层基于
    ELDER_JWT_SECRET 的对称加密，且必须与 ai_providers.api_key **一起做**，
    不单独立项 —— 只加密 SMTP 密码而留下 api_key 明文，等于什么都没解决。
    """

    __tablename__ = "smtp_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    host: Mapped[str] = mapped_column(String(128), default="")
    port: Mapped[int] = mapped_column(Integer, default=465)
    username: Mapped[str] = mapped_column(String(128), default="")
    password: Mapped[str] = mapped_column(String(255), default="")
    use_tls: Mapped[bool] = mapped_column(Boolean, default=False)
    use_ssl: Mapped[bool] = mapped_column(Boolean, default=True)
    from_addr: Mapped[str] = mapped_column(String(128), default="")
    from_name: Mapped[str] = mapped_column(String(64), default="")
    # 工单通知的收件邮箱：留空时回落到 from_addr（发件箱即管理员邮箱，
    # 私有化部署下通常就是同一个）。单独给一个字段是考虑到「用 noreply@ 发件、
    # 但通知要进 support@ 收件箱」这种常见拆法。
    notify_to: Mapped[str] = mapped_column(String(128), default="")
    # 默认关闭：没配过的平台不该假装能发信（会让用户以为验证码已发出）
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class PasswordResetCode(Base):
    """邮箱找回密码的一次性验证码。

    为什么是「6 位数字验证码」而不是「带签名的 token」：
      * 用户的所有操作都在 APP 里完成，没有网页后台，token 方案唯一的优势
        （点开一条深链直接进重置页）在这里无处安放，用户拿到也只能在 APP 里
        手输 —— 那还不如直接给 6 位数字，输入法体验最好、老人也抄得下来；
      * token 一旦被截获（邮件明文传输、手机通知栏预览）就是完整凭证，
        而验证码即便泄露，也只有 15 分钟窗口 + 5 次尝试机会。

    code_hash 用 security.hash_password()（PBKDF2-SHA256 + 随机盐）存，
    不存明文：这样数据库被整份拷走也拿不到验证码，不能直接重置任意账号。

    ⚠️ user_id 可空，且**未注册的邮箱也会建一条 user_id=None 的行**，
    这是账号枚举防护的一部分，理由见 routers/mail.py 的 request_reset()。
    """

    __tablename__ = "password_reset_codes"
    __table_args__ = (Index("ix_reset_email_created", "email", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # 统一小写存：邮箱的域名部分大小写不敏感，本地部分按 RFC 虽敏感但实际无人依赖，
    # 统一小写才能保证「找回时填的写法和注册时不同」也能命中。
    email: Mapped[str] = mapped_column(String(128), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    code_hash: Mapped[str] = mapped_column(String(255))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 已错误尝试次数，达到 max_attempts 即作废
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    # 非空表示已消费（成功重置 / 超次作废 / 被新验证码顶掉），一次性
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TicketCategory:
    """工单分类。落库存英文短码，展示时转中文（APP 只展示，不解析）。

    ⚠️ ``PAYMENT`` 的展示文案原为「会员支付」，取消会员制后改为「付款/费用」：
    **短码 ``payment`` 一律不动** —— 老库里已存的工单按短码分类，
    改码会让历史工单集体变成「未知分类」。这里只改给人看的那半边，
    且「费用」仍覆盖设备购置款这类真实咨询。
    """

    PAYMENT = "payment"      # 付款 / 费用
    DEVICE = "device"        # 设备故障
    REMINDER = "reminder"    # 提醒异常
    ACCOUNT = "account"      # 账号问题
    OTHER = "other"          # 其它

    TEXTS = {
        PAYMENT: "付款/费用",
        DEVICE: "设备故障",
        REMINDER: "提醒异常",
        ACCOUNT: "账号问题",
        OTHER: "其它",
    }


class TicketStatus:
    """工单状态机：open -> processing -> resolved / closed（管理员可回退重开）。"""

    OPEN = "open"              # 待处理
    PROCESSING = "processing"  # 处理中
    RESOLVED = "resolved"      # 已解决
    CLOSED = "closed"          # 已关闭

    TEXTS = {
        OPEN: "待处理",
        PROCESSING: "处理中",
        RESOLVED: "已解决",
        CLOSED: "已关闭",
    }


class SupportTicket(Base):
    """用户通过邮箱提交的问题（工单）。

    允许匿名提交（user_id 可空）但**必须留邮箱**：忘记密码的用户根本登不进 APP，
    如果强制登录才能提工单，「找回密码」这条路断了就没有兜底入口了。
    登录时提交会自动带上 user_id，管理端列表据此显示用户名。
    """

    __tablename__ = "support_tickets"
    __table_args__ = (
        Index("ix_ticket_status_created", "status", "created_at"),
        Index("ix_ticket_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    email: Mapped[str] = mapped_column(String(128), index=True)
    title: Mapped[str] = mapped_column(String(128), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    # TicketCategory 里的短码，未知值一律按 other 处理，不让老数据炸掉
    category: Mapped[str] = mapped_column(String(16), default=TicketCategory.OTHER)
    # 出问题的设备（device_id 字符串，不是 devices 表主键），便于管理员定位
    device_id: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default=TicketStatus.OPEN)
    admin_reply: Mapped[str] = mapped_column(Text, default="")
    admin_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


# ================================================================ 长期记忆
# 设计依据见 docs/架构设计.md 第 6 节：借鉴 Mem0 2026 的 ADD-only 算法自行实现，
# 存储落在内置 SQLite，不引任何向量数据库（理由见 app/memory/store.py 的注释）。
#
# ⚠️ 三条铁律，改这几张表时不要破坏：
#   1. 记忆**只追加，不覆盖**（没有 UPDATE 语义的字段）；
#   2. 删除一律**软失效**（superseded_at），家属删掉的东西要能审计；
#   3. 一切按 (user_id, agent_id) 隔离 —— 换角色 = 另一份人格与记忆。
class MemoryCategory:
    """记忆分类。落库存英文短码，展示转中文（APP 只展示，不解析）。"""

    PROFILE = "profile"            # 个人画像：年龄、住址、职业、习惯
    PREFERENCE = "preference"      # 偏好：爱听京剧、不吃香菜
    EVENT = "event"                # 已发生的事件：上周摔了一跤
    RELATIONSHIP = "relationship"  # 人物关系：张阿姨是邻居
    MEDICINE = "medicine"          # 用药：药名、剂量、过敏
    SCHEDULE = "schedule"          # 日程：周三去透析
    OTHER = "other"

    TEXTS = {
        PROFILE: "个人情况",
        PREFERENCE: "喜好习惯",
        EVENT: "发生的事",
        RELATIONSHIP: "人际关系",
        MEDICINE: "用药健康",
        SCHEDULE: "日程安排",
        OTHER: "其它",
    }

    LIST = (PROFILE, PREFERENCE, EVENT, RELATIONSHIP, MEDICINE, SCHEDULE, OTHER)

    # medicine 与 schedule 是本产品的**高频刚需**（用药与就诊），
    # 抽取提示词里会单独强调，检索时也给更高的重要度基线。
    IMPORTANT = (MEDICINE, SCHEDULE)


class AgentMemory(Base):
    """一条长期记忆（事实）。

    ⚠️ 本表**只有 INSERT 语义**：除了 access_count / last_accessed_at 这两个
    统计字段和 superseded_at 这个软失效标记，业务上不存在「改内容」的路径。
    用户改口（"我以前养猫，现在养狗"）时是**再插一条**，靠检索时的时序打分
    决定用哪条（见 app/memory/retrieve.py）。这就是 ADD-only 的核心。
    """

    __tablename__ = "agent_memories"
    __table_args__ = (
        # 检索的主查询就是 (user_id, agent_id) 的全量扫描，复合索引是唯一必要的那个
        Index("ix_mem_user_agent", "user_id", "agent_id"),
        Index("ix_mem_user_agent_cat", "user_id", "agent_id", "category"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    # 绑定的 agent 角色（ai_providers 里 kind 为空的角色记录）。
    # 可空表示「未指定角色的通用记忆」；**空值与具体 agent_id 互相隔离**，
    # 不会串台（检索条件就是这一列相等）。
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("ai_providers.id"), nullable=True)
    # 事实文本，一句话一条，独立可理解（不依赖上下文指代）
    content: Mapped[str] = mapped_column(Text, default="")
    # MemoryCategory 短码，未知值按 other 处理
    category: Mapped[str] = mapped_column(String(16), default=MemoryCategory.OTHER)

    # ---- 检索信号 ----
    # 语义向量：float32 紧凑数组，见 app/memory/vectors.py
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    # 产出该向量的模型名。用于判断向量是否过期：换了 embedding 模型（维度/语义空间
    # 都变了）必须重算，否则新旧向量混在一起算余弦等于拿两把尺子量长度。
    embedding_model: Mapped[str] = mapped_column(String(128), default="")
    embedding_dim: Mapped[int] = mapped_column(Integer, default=0)
    # 关键词路用的预分词（空格分隔的中文二元组 + 英文词），写入时算好，
    # 检索时就不必对全库重新分词了
    tokens: Mapped[str] = mapped_column(Text, default="")
    # 实体名列表（JSON 数组），冗余存一份是为了避免检索时再去 join 实体表
    entities: Mapped[list[str]] = mapped_column(JSON, default=list)

    # ---- 重要度与溯源 ----
    # 重要度 0~1，影响融合打分；用药 / 过敏 / 日程类默认更高
    salience: Mapped[float] = mapped_column(Float, default=1.0)
    # 溯源：来自哪一次对话会话（语音链路的 session_id），家属查"这条哪来的"时有用
    source_session: Mapped[str] = mapped_column(String(64), default="")
    # 原始对话里最能支撑这条事实的那句话（可空），审计用
    source_quote: Mapped[str] = mapped_column(Text, default="")

    # ---- 时序与生命周期 ----
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 软失效：非空表示已被家属删掉 / 判定为错误。**不真删行**，
    # 这样"机器人曾经学过什么、什么时候被删"始终可追溯。
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    supersede_reason: Mapped[str] = mapped_column(String(255), default="")

    # 命中次数与最近命中时间：既用于「常被用到的记忆更可信」的加权，
    # 也用于冷记忆的观察（长期 0 命中说明这条事实没用）
    access_count: Mapped[int] = mapped_column(Integer, default=0)
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentMemoryEntity(Base):
    """实体索引表：实体 -> 一组记忆 id（Mem0 图里 entity 节点的扁平版）。

    为什么Entity 要单独一张表，而不只存在 agent_memories.entities 里：
    实体检索要回答的是「提到张阿姨的记忆有哪些」，这是一次**按实体名查**的查询，
    走实体表一次 join 就出来了；全表扫 memories 再解析 JSON 在 SQLite 上是 O(n)。
    现在量小看不出差别，但实体表是「以后要做关系图」时唯一的扩展点
    （加一列 related_entity 就成图了），先留好位置。

    同一个 (user_id, agent_id, entity, memory_id) 组合是唯一的：
    一条记忆里同一个实体只记一次，避免重复计入实体信号。
    """

    __tablename__ = "agent_memory_entities"
    __table_args__ = (
        UniqueConstraint("user_id", "agent_id", "entity", "memory_id",
                         name="uq_mem_entity"),
        Index("ix_mem_entity_lookup", "user_id", "agent_id", "entity"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("ai_providers.id"), nullable=True)
    entity: Mapped[str] = mapped_column(String(64), index=True)
    # 实体类型：person / medicine / time / place / other（见 memory/textutil.py）
    entity_type: Mapped[str] = mapped_column(String(16), default="other")
    memory_id: Mapped[int] = mapped_column(ForeignKey("agent_memories.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatMessage(Base):
    """原始对话历史（Mem0 里叫 Recall Memory，是「最近说过什么」那一层）。

    与 agent_memories 的区别：这里存**逐字原文**，不做任何提炼，只用于
    (1) 组装短期上下文（最近 N 轮原样塞进 prompt）、(2) 记忆提取的输入、
    (3) 家属回放「今天聊了什么」。
    它不参与检索打分，检索只走提炼后的事实表。
    """

    __tablename__ = "chat_messages"
    __table_args__ = (Index("ix_chat_user_agent_session", "user_id", "agent_id", "session_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("ai_providers.id"), nullable=True)
    # 一次会话 = 设备从唤醒到结束的一轮或多轮对话
    session_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    # user / assistant / system
    role: Mapped[str] = mapped_column(String(16), default="user")
    content: Mapped[str] = mapped_column(Text, default="")
    # 设备上这一句说出来的时间（老人视角的"刚才"），排期/回溯用
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ================================================================ 人格与语气演化
# 见 docs/架构设计.md 第 7 节：**不做模型微调**（成本极高且不可逆），
# 用「偏好示例池 + 语气画像 + 人工可改」三条低成本路径让机器人越用越贴合。
class PersonaSignal:
    """人格反馈信号的来源类型。"""

    CORRECTION = "correction"  # 明确纠正："不是，我的意思是 X" / "别这么说话"
    RETRY = "retry"            # 重试成功：机器人换说法后用户接受了
    POSITIVE = "positive"      # 积极反馈：笑了、接梗、继续聊
    NEGATIVE = "negative"      # 消极反馈：打断、重复提问、"算了"
    MANUAL = "manual"          # 家属手动添加（人工纠偏，与自动演化并列）
    # 家属**显式重置**画像（换了一位老人 / 这个角色重来）。
    # 它不是学习信号，而是"清空动作"的留痕：重置会删掉统计、manual 与示例池，
    # 但审计一律保留 —— 所以必须有一条记录说明"这些学习是被谁、在什么时候、
    # 以什么范围清掉的"，否则历史审计会凭空断档。
    RESET = "reset"

    TEXTS = {
        CORRECTION: "明确纠正",
        RETRY: "换说法后被接受",
        POSITIVE: "积极反馈",
        NEGATIVE: "消极反馈",
        MANUAL: "家属手动添加",
        RESET: "显式重置",
    }

    # 学习信号的枚举（不含 RESET：重置不是"机器人学到了什么"，
    # 它只写审计、不产出示例，所以不参与"学习信号"这一组）。
    LIST = (CORRECTION, RETRY, POSITIVE, NEGATIVE, MANUAL)


class PreferenceKind:
    """偏好示例的正/反例。"""

    POSITIVE = "positive"  # 正例：应该这么说话
    NEGATIVE = "negative"  # 反例：不该这么说话

    TEXTS = {POSITIVE: "正例（应该这样说）", NEGATIVE: "反例（不该这样说）"}
    LIST = (POSITIVE, NEGATIVE)


class ExampleStatus:
    ACTIVE = "active"        # 生效中，会注入 prompt
    DISCARDED = "discarded"  # 已被家属/系统判定为错误学习，不再注入

    TEXTS = {ACTIVE: "生效中", DISCARDED: "已作废"}
    LIST = (ACTIVE, DISCARDED)


class AgentPreferenceExample(Base):
    """偏好示例池：把「用户反馈」沉淀成可注入 prompt 的 few-shot 正/反例。

    bot_text / user_text 的含义按 source 而变：
      * correction：bot_text = 被否掉的机器人原话（反例），user_text = 用户的表述（正例）；
      * retry：bot_text = 第一次没被接受的说法，user_text = 第二次被接受的说法；
      * positive：bot_text = 被认可的那句；
      * negative：bot_text = 引起反感的那句。
    检索后按 weight 取前几条注入 system prompt。
    """

    __tablename__ = "agent_preference_examples"
    __table_args__ = (Index("ix_pref_user_agent", "user_id", "agent_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("ai_providers.id"), nullable=True)
    # PreferenceKind
    kind: Mapped[str] = mapped_column(String(16), default=PreferenceKind.POSITIVE)
    # PersonaSignal
    source: Mapped[str] = mapped_column(String(16), default=PersonaSignal.MANUAL)
    bot_text: Mapped[str] = mapped_column(Text, default="")
    user_text: Mapped[str] = mapped_column(Text, default="")
    # 权重 0~1：明确纠正的可信度高于"好像笑了"，重复提问这类弱信号给 0.5
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    status: Mapped[str] = mapped_column(String(16), default=ExampleStatus.ACTIVE)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AgentPersonaProfile(Base):
    """语气画像：把「这个人喜欢机器人怎么说话」数值化。

    **数值化 + 可解释**是刻意的设计：黑盒演化一旦跑偏，家属无从下手；
    数值 + 自然语言描述（describe_tone()）既能注入 prompt，也能直接展示在
    APP「我的角色」页给家属看，还支持手动改（manual 字段优先级最高）。

    一个 (user_id, agent_id) 只有一行；统计用增量更新（EMA），
    不做全量重算 —— 老人一天聊几十轮，全量扫历史不划算。

    ⚠️ **统计与 manual 不是同一层的语义**（2026-10-31 明确）
    -------------------------------------------------------
    ``replies_count`` / ``positive_count`` / ``negative_count`` /
    ``avg_reply_len`` / ``avg_user_len`` / ``humor_score`` / ``speed`` /
    ``address`` / ``address_counts`` / ``catchphrases`` 这些**统计出来的**
    字段，语义是「这位老人本人怎么说话」，与"挂在哪个角色上"无关 ——
    家属换一个角色，机器人不该从零开始重新认识老人。
    所以它们**只读写 ``agent_id IS NULL`` 那一行**（L0，见
    ``memory.persona._stats_profile``），角色行不再累积统计。

    ``manual``（家属手填的交代）仍然是分层的：L2（角色级）> L1（全局），
    因为"对这个角色说话轻一点"本来就是角色特有的意图。

    这与 ``memory.persona.copy_l2_manual``（派生角色只复制 manual、不复制统计）
    是同一个设计意图：统计跟着人走，manual 跟着角色走。

    ⚠️ ``agent_key`` 是为修一个**已存在的唯一性漏洞**加的：
    ``UniqueConstraint("user_id", "agent_id")`` 在 SQLite 与 MySQL 下都**不约束
    ``agent_id IS NULL`` 的行**（SQL 里 ``NULL != NULL``），而 L1 全局画像恰恰是
    ``agent_id IS NULL`` 的那一行。于是理论上能插入多行 L1 画像，而
    ``_get_profile`` 用 ``db.scalar(select(...))`` 取值 —— 读哪一行是不确定的，
    且不报错，只是静默给出错误的语气画像。
    修法是加一个**哨兵普通列** ``agent_key``（0 = 全局，否则等于 agent_id）
    并对它建唯一索引：``(user, 0)`` 这一行从此真正受约束保护。
    不用 SQL 生成列，因为 SQLite 3.31+ 才支持、与 MySQL 语法也不同；
    也不用部分索引（``WHERE agent_id IS NULL``），两种库行为不一致。
    """

    __tablename__ = "agent_persona_profiles"
    __table_args__ = (
        # 老约束保留不动（schema_patch 不删约束），新约束才是真正生效的那个。
        UniqueConstraint("user_id", "agent_id", name="uq_persona_user_agent"),
        UniqueConstraint("user_id", "agent_key", name="uq_persona_user_agentkey"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("ai_providers.id"), nullable=True)
    # 0 = L1 全局画像；= agent_id = L2 角色画像。由应用层写入时计算
    # （memory/persona._get_profile），不依赖任何数据库方言特性。
    agent_key: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    # ---- 统计侧（机器自动算，EMA 增量）----
    replies_count: Mapped[int] = mapped_column(Integer, default=0)
    positive_count: Mapped[int] = mapped_column(Integer, default=0)
    negative_count: Mapped[int] = mapped_column(Integer, default=0)
    # 被认可的回复的平均字数（老人普遍偏好短句）
    avg_reply_len: Mapped[float] = mapped_column(Float, default=0.0)
    # 用户自己说话的平均字数，作为"该怎么接话"的参考
    avg_user_len: Mapped[float] = mapped_column(Float, default=0.0)
    # 爱开玩笑的程度 0~1
    humor_score: Mapped[float] = mapped_column(Float, default=0.0)
    # 称呼习惯：您 / 你 / 爷爷 / 奶奶 / 阿姨 ...（取被认可的回复里出现最多的那个）
    address: Mapped[str] = mapped_column(String(32), default="")
    # 称呼的计数明细 {"您": 12, "爷爷": 3}：只存结果列就没法在"换称呼"时正确改判，
    # 老人对称呼很敏感，宁可多存一个字典
    address_counts: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 语速偏好：slow / normal / fast（由句长与标点密度推，最后由家属可改）
    speed: Mapped[str] = mapped_column(String(16), default="normal")
    # 口头禅：{"短语": 出现次数}
    catchphrases: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    # ---- 人工侧（家属手动覆盖，优先级高于上面的统计值）----
    # 形如 {"avg_reply_len": 25, "humor": false, "address": "爷爷",
    #       "speed": "slow", "note": "别跟他说网络梗"}
    manual: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AgentPersonaAudit(Base):
    """人格演化的**审计记录**：每一次"机器人以为自己学到了什么"都留一行。

    ⚠️ 这一层比自动学习本身更重要。原因写在 docs/架构设计.md 第 7.1 节：
    老人的表达可能含糊，也可能被旁人逗弄——"哈哈哈"可能是觉得好笑，
    也可能是觉得机器人蠢得可笑。所以：

      * 每条推断**先判有效性**再入库，判定结果（valid / reason）原样留档；
      * 即便判定为无效，也照记一条（valid=False），家属能看到
        "机器人刚才差点被逗，还好没学"；
      * 生效的推断指向 example_id，家属一键作废即可，作废也留痕
        （discarded_at / discard_reason）。

    没有这层，"越用越懂用户"就变成了"越用越不知道它在想什么"。
    """

    __tablename__ = "agent_persona_audits"
    __table_args__ = (Index("ix_audit_user_agent", "user_id", "agent_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("ai_providers.id"), nullable=True)
    # PersonaSignal 短码
    signal: Mapped[str] = mapped_column(String(16), default="")
    # 触发这次推断的原始语料（用户说的 / 机器人说的 / 机器人上一句）
    user_text: Mapped[str] = mapped_column(Text, default="")
    bot_text: Mapped[str] = mapped_column(Text, default="")
    prev_bot_text: Mapped[str] = mapped_column(Text, default="")
    # 人话描述："机器人学到了什么"，直接给 APP 展示用
    inferred: Mapped[str] = mapped_column(Text, default="")
    # 是否判定为**有效**反馈。False 表示"看到了但没学"
    valid: Mapped[bool] = mapped_column(Boolean, default=False)
    # 判定理由（为什么有效 / 为什么当成噪声丢弃），同样给家属看
    reason: Mapped[str] = mapped_column(Text, default="")
    # 关联的偏好示例（valid=True 时通常有）
    example_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 家属作废该学习的留痕。**不删行**，删行就谈不上审计了
    discarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    discard_reason: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ================================================================ 管理操作审计
class AdminPresetAudit(Base):
    """**管理员改平台人格预设**的审计（逐字段 from→to）。

    ⚠️ 这张表里**绝对不出现**的东西（设计 §3.2，将来有人要加字段时必读）
    ------------------------------------------------------------------
    * **硬红线正文**：红线不在可改字段集合里，diff 里天然不会有；但必须守住
      —— 否则红线文案会从代码常量流进一张可变的、可被管理端读走的表。
    * **红线 tokens**：``catalog.HARD_GUARDRAILS[*].tokens`` 是
      ``guardrails.assert_present()`` 做 fail-closed 自检的**唯一判定基准**。
      把它写进审计表 = 把"门禁怎么判"写进一张运营可读的表。断言 T10 守。
    * **任何用户派生角色的内容**：派生角色带 ``owner_id``，抄进来这张表就
      成了跨用户数据表，而它只受 ``get_current_admin`` 保护，比 ``ai_providers``
      的行级可见性保护更弱。
    * **编译产物全文**（画像摘要、偏好示例、家属写的话）：那是运行时数据，
      含用户与家属的私密内容。审计表绝不能成为用户内容的副本。

    ``admin_username`` 是**快照**而不是 join 查：用户改名后审计必须仍然
    回答"当时是谁改的"。``preset_id`` 不设 ON DELETE —— preset 只能 archive，
    不能硬删（``/api/roles/{id}`` 的 DELETE 对 preset 永远 403）。
    """

    __tablename__ = "admin_preset_audits"
    __table_args__ = (
        # 「这个预设历史上被改过什么」与「最近的操作流水」是两条最常见的查询
        Index("ix_admin_preset_audits_preset_created",
              "preset_id", "created_at"),
        Index("ix_admin_preset_audits_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    preset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ai_providers.id"), nullable=False)
    admin_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False)
    # 快照，不 join（理由见类注释）
    admin_username: Mapped[str] = mapped_column(String(64), default="")
    # update / reset / archive
    action: Mapped[str] = mapped_column(String(16), default="update")
    # ["system_prompt", "traits.humor", "soft_guardrails"]
    changed_fields: Mapped[list[str]] = mapped_column(JSON, default=list)
    # {"system_prompt": {"from": ..., "to": ...}, "traits.humor": {...}}
    diff: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # 操作当时的红线版本：改红线语义后要能回答"这条改动是在哪版红线下做的"
    guardrail_version: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ================================================================ 迁移登记（不是业务表）
class PatchMeta(Base):
    """记录「哪些**会改业务数据**的迁移**已经执行过**」。

    ⚠️ **这不是业务表，是迁移状态表**，所以放在 models.py 的最后、
    与所有业务模型明确分开。理由：本项目**没有 Alembic**（见 schema_patch
    模块注释），于是"代码版本"与"迁移执行记录"必须自己找地方落 ——
    这张表就是那个地方。

    为什么只登记「改业务数据」的迁移
    --------------------------------
    登记是有成本的：每登记一个 id，就多一份"将来要不要重跑"的解释负担。
    而两种迁移的性质完全不同：

    * **补列 / 补索引** —— 幂等且**无副作用**（重复执行不改变任何已有行的
      业务含义）。重复跑一百次与跑一次完全等价，登记它纯属负担。
    * **回填 / 合并 / 删除** —— **会改业务数据**，且往往不可逆
      （把用户的 role 刷成 preset、把重复画像行 DELETE 掉）。
      这类必须"只执行一次"，否则每次启动都在改数据。

    → 所以 :data:`app.schema_patch.PATCH_REGISTRY` 里**只登记改业务数据的**。
    补列与补索引**刻意不登记**。这个区分很重要：一旦"什么都登记"，
    标记位就退化成"启动时跳过一切"的开关，那才是真正的危险。

    为什么必须有这层（不能只靠"判据正确"）
    ------------------------------------
    **判据正确**与**只执行一次**是两个**独立**的性质，不能互相替代：

    * 只修判据（``owner_id IS NULL``）→ 现在对了，但将来有人把 WHERE
      条件改错一处（这在 review 里**极难发现**，因为改完看起来完全合理），
      就会**重演同一个 P0**；
    * 只加标记位 → 第一次执行时的判据若本来就是错的，那错误会被**永久固化**
      （跑一次错的东西，之后再也不跑，看起来还"幂等"了）。

    两层都要：**判据对**保证第一次改对，**标记位**保证第一次之后不再改。
    后者才是真正兜底的那层 —— 它让"判据被改坏"从**数据事故**降级为
    "迁移没生效"（可发现、可修）。
    """

    __tablename__ = "patch_meta"

    # 迁移 id。用字符串主键而不是自增整数：迁移 id 应当是**可读、可写死、
    # 可在代码里 grep 到**的语义标识（见 schema_patch.PATCH_REGISTRY），
    # 自增 id 做不到这一点。
    patch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)


# ================================================================ 天气缓存
class WeatherCache(Base):
    """和风天气的**按需**缓存（不拉全国，只存真被问过的城市）。

    为什么不放进程内字典
    ------------------
    uvicorn 可能多 worker、发版会重启。进程内缓存一重启就清空，于是每次发版
    后老人问「今天天气」都要现场等一次上游往返（1~2 秒，语音链路里很刺耳）。
    落库之后「哪些城市被问过」是**跨重启、跨 worker** 的事实。

    为什么 ``payload`` 存**上游原始 JSON**，不存加工后的口语
    ------------------------------------------------------
    两个理由，都是真实会发生的场景：
      1. 口语化文案几乎一定会改（老人听不懂「体感 33.6 度」这种说法）。
         改文案时**不该**顺带把缓存全清掉、逼所有城市重新计费；
      2. 和风返回的字段远多于我们当前用到的（紫外线、能见度、露点…）。
         将来想用新字段，直接读老缓存就行，不必为一次代码改动再打一遍 API。

    计费口径：``hits`` 只统计**真实命中**（不含预热写入），用来在预热任务里
    排序 —— 问得多的城市优先保新鲜，冷门城市自然沉底甚至过期淘汰。
    """

    __tablename__ = "weather_cache"
    __table_args__ = (
        # 主查询是「按 key 找未过期的那一条」，两列联合索引让过期判断也走索引
        Index("ix_weather_cache_key_exp", "cache_key", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    #: 形如 ``now:101180101`` / ``daily:101180101:3`` / ``geo:平顶山``
    cache_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    #: 城市名（已归一化），预热任务按它聚合；也方便运维直接 SELECT 看表
    city_name: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: 上游原始 JSON 文本
    payload: Mapped[str] = mapped_column(Text, default="")
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)
    #: 过期时刻。到点后**不删行**，只是不再被命中（见 weather/cache.py 的说明）
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True)
    #: 最近一次被真实请求命中的时刻 —— 预热任务的筛选依据
    last_hit_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True)
    hits: Mapped[int] = mapped_column(Integer, default=0)


# ================================================================ 声纹说话人（F3）
class VoiceSpeaker(Base):
    """声纹登记的一位说话人（F3 · 3D Speaker）。

    ``speaker_key`` 是**外部声纹服务那边**的 ID：向量是在那个服务上注册的
    （"enrolled out-of-band by the service itself"，上游原话），我们只存
    "这个 key 对应谁、该怎么向模型介绍他"。换个服务 = 重新在那边注册 +
    把这边的 key 改过去，音频与向量都不经过本服务。

    ⚠️ **刻意没有 record_type / preset 档**（与 Avatar 不同）：
    "平台预设说话人"是个没有意义的概念 —— 平台不可能预先录好某位家属的
    声纹。全部行都归属某个用户（这台设备的主人），管理员只是看得见全部。

    ⚠️ **软删而不是真删**：与 Avatar 同一条理由的弱化版 —— 本表没有任何
    外键指向它，真删也不会留下悬空引用；保留软删是为审计（谁删的、何时删的）
    与"删了又想加回来"（同 key 重建，见 routers/voice_speakers.py 的 409
    判定只数未删行）。
    """

    __tablename__ = "voice_speakers"
    __table_args__ = (
        Index("ix_voice_speaker_owner_key", "owner_id", "speaker_key"),
        Index("ix_voice_speaker_owner_alive", "owner_id", "deleted_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False, index=True)
    #: 外部声纹服务侧的说话人 ID。同 owner 内未删行不允许重复（应用层 409）。
    speaker_key: Mapped[str] = mapped_column(String(64), default="")
    #: 显示名，也是喂给 LLM 的名字（"当前说话人：{name}"）。
    name: Mapped[str] = mapped_column(String(64), default="")
    #: 给 LLM 的一句话介绍（"您的儿子，在北京工作，周末常打电话"）。
    #: 空 = 只报名字。它随 system prompt 发出去，别写长篇。
    description: Mapped[str] = mapped_column(String(255), default="")
    #: 停用不等于删除：保留登记、暂停参与识别（比如老人住院期间）。
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    def is_alive(self) -> bool:
        return self.deleted_at is None

    def can_write(self, user: "User") -> bool:
        """本人或管理员可写。没有 preset 档，所以不存在"平台行只读"的分支。"""
        return bool(getattr(user, "is_admin", False)) or self.owner_id == user.id

    def is_visible_to(self, user: "User") -> bool:
        """本人或管理员可见（与 can_write 同判据：没有只读的他人行）。"""
        return self.can_write(user)


# ================================================================ AJP1 统一设备后端
# 设计见 docs/设计-AJP1-MQTT事件层.md。音箱网关经 MQTT 上送设备事件，
# 后端落库/去重/通知；家属命令经 MQTT 下行、command_result 回执对账。
# 身份口径：home_id 由音箱本地随机生成（主协议 11.2），后端首次上报时
# 学习并绑定 hub Device + owner；device_id 主题段 = node_id 小写 hex。


class Ajp1Home(Base):
    """一个家庭：home_id ↔ 网关（音箱 Device）↔ 家属账号的绑定。

    绑定后不可更改：同一 home_id 被另一台音箱声称 = 冒充嫌疑，拒绝；
    换音箱按协议走新 home_id + 设备重新配对，旧行 revoked_at 标记。
    """

    __tablename__ = "ajp1_homes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    #: 16 字节 home_id 的小写 hex（32 字符），MQTT 主题段同形。
    home_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    hub_device_id: Mapped[int] = mapped_column(
        ForeignKey("devices.id"), nullable=False, index=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False, index=True)
    hub_online: Mapped[bool] = mapped_column(Boolean, default=False)
    hub_last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    #: 网关能力声明（max_devices 等，主协议 11.3），hub/status 上报。
    hub_caps: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Ajp1Device(Base):
    """网关下挂的适老化设备（雷达/药箱/灯/…），注册表快照对账维护。"""

    __tablename__ = "ajp1_devices"
    __table_args__ = (
        UniqueConstraint("home_pk", "node_id", name="uq_ajp1_device_home_node"),
        Index("ix_ajp1_device_home_online", "home_pk", "online"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    home_pk: Mapped[int] = mapped_column(
        ForeignKey("ajp1_homes.id"), nullable=False, index=True)
    #: 6 字节 node_id 的小写 hex（12 字符），MQTT 主题 device_id 段同形。
    node_id: Mapped[str] = mapped_column(String(12), index=True)
    #: 线级设备类型枚举：0=radar 1=light 2=switch 3=sensor 4=medbox
    #: 5=sos 6=hub（预留）。存整数，展示名由 API 层映射。
    device_type: Mapped[int] = mapped_column(Integer, default=3)
    name: Mapped[str] = mapped_column(String(64), default="")
    #: 房间枚举 0=卧室 1=客厅 2=卫生间 3=厨房 4=其他；-1=未设置。
    room: Mapped[int] = mapped_column(Integer, default=-1)
    pairing_level: Mapped[int] = mapped_column(Integer, default=0)
    key_epoch: Mapped[int] = mapped_column(Integer, default=0)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    capabilities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    battery: Mapped[int | None] = mapped_column(Integer, nullable=True)
    online: Mapped[bool] = mapped_column(Boolean, default=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    #: 事件 30 device_revoked 或注册表快照移除时标记；不删行（事件要引用）。
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Ajp1Event(Base):
    """AJP1 事件落库（设备事件 0–29 + 网关事件 30–32）。

    去重键 event_uid = home_id hex + event_id 14B hex（node_id+key_epoch+
    boot+seq）；网关生成事件无空中身份，用 home+事件号+ts+主体拼键。
    唯一约束是幂等的最后防线：网关重试/补发同一事件只落一行。
    """

    __tablename__ = "ajp1_events"
    __table_args__ = (
        Index("ix_ajp1_event_home_time", "home_pk", "received_at"),
        Index("ix_ajp1_event_device_time", "device_pk", "received_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_uid: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    home_pk: Mapped[int] = mapped_column(
        ForeignKey("ajp1_homes.id"), nullable=False, index=True)
    #: 网关事件 31 无设备主体，为空。
    device_pk: Mapped[int | None] = mapped_column(
        ForeignKey("ajp1_devices.id"), nullable=True, index=True)
    event_no: Mapped[int] = mapped_column(Integer, index=True)
    event_name: Mapped[str] = mapped_column(String(48), default="")
    #: 告警级 0–3，与空中帧头 level 一致。
    level: Mapped[int] = mapped_column(Integer, default=0)
    #: 原始 JSON payload 全量保留（data/cap/ts 等），展示层再投影。
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: 可靠投递状态：received/stored/forwarded/notified（协议第 9 节语义）。
    delivery_state: Mapped[str] = mapped_column(String(16), default="stored")
    #: 网关上报时间（Unix 秒，payload.ts）；无则为后端收到时间。
    event_ts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True)
    notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)


class Ajp1Command(Base):
    """家属下发命令的对账行：queued → sent → acked / expired / failed。

    对账主键是本表 id（后端分配）；correlation 是网关帧头
    hub_boot+hub_seq 的 hex 记录，只存档不作对账键（设计待定问题 4 的
    拍板结果）。command_result 事件带回的 correlation 与本表 sent 时
    记录的下发序号映射由 handler 维护（payload 里带 command_pk 回声）。
    """

    __tablename__ = "ajp1_commands"
    __table_args__ = (
        Index("ix_ajp1_command_home_state", "home_pk", "state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    home_pk: Mapped[int] = mapped_column(
        ForeignKey("ajp1_homes.id"), nullable=False, index=True)
    device_pk: Mapped[int] = mapped_column(
        ForeignKey("ajp1_devices.id"), nullable=False, index=True)
    #: 线级命令号（0x40–0x46 的十进制）。
    command_no: Mapped[int] = mapped_column(Integer)
    command_name: Mapped[str] = mapped_column(String(48), default="")
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    correlation: Mapped[str] = mapped_column(String(16), default="")
    state: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    acked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)


class Ajp1CommandAudit(Base):
    """AJP1 命令下发审计（评估表 #19/#20 危险命令分级）。

    既有审计表均不可复用：reminder_audits 绑 reminder/device、
    admin_preset_audits 绑人格预设且明文禁止塞入其它内容、
    agent_persona_audits 是对话推断流水。故新表（create_all
    对老库同样建新表，无需 schema_patch 补列）。

    记录范围：危险命令（sos_confirm/cancel/rekey）的全部尝试
    （accepted 与 rejected，含越权 404、二次确认缺失、白名单
    拒绝、限速拒绝），以及管理员下发的普通命令（accepted）。
    普通 owner 命令不记——ajp1_commands.created_by 已可追溯，
    审计表只承载需要事后回答「谁在何时对哪家哪台设备下过
    危险命令、结果如何」的流水。actor_username/actor_role 为
    当时快照（owner/admin/other），用户改名/改权限后仍可还原。
    detail 存结构化上下文（auth_level、cancel 目标事件级别、
    拒绝码），不存 payload 全文（命令本体在 ajp1_commands）。
    """

    __tablename__ = "ajp1_command_audits"
    __table_args__ = (
        Index("ix_ajp1_cmd_audit_home_created", "home_pk", "created_at"),
        Index("ix_ajp1_cmd_audit_actor_created", "actor_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    home_pk: Mapped[int] = mapped_column(
        ForeignKey("ajp1_homes.id"), nullable=False, index=True)
    device_pk: Mapped[int | None] = mapped_column(
        ForeignKey("ajp1_devices.id"), nullable=True, index=True)
    #: accepted 时指向落库的命令；rejected 时为空（命令未创建）。
    command_pk: Mapped[int | None] = mapped_column(
        ForeignKey("ajp1_commands.id"), nullable=True)
    actor_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False, index=True)
    actor_username: Mapped[str] = mapped_column(String(64), default="")
    #: owner（home.owner_id 本人）/ admin（is_admin 非 owner）/ other
    actor_role: Mapped[str] = mapped_column(String(16), default="other")
    command_no: Mapped[int] = mapped_column(Integer)
    command_name: Mapped[str] = mapped_column(String(48), default="")
    #: accepted / rejected
    result: Mapped[str] = mapped_column(String(16), default="rejected")
    #: 危险命令二次确认时填写的人话原因（§12 取消须记原因）。
    reason: Mapped[str] = mapped_column(String(255), default="")
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True)
