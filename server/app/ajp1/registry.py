"""AJP1 事件/命令注册表与 payload 校验。

本模块是 AJP1 适老化设备开放协议中事件、命令、设备类型、房间枚举以及
payload 校验规则的单一真源，数据来自《AJP1 线级规范 v0.4（冻结版）》第 8 节。

职责：
- 提供事件、命令、设备类型、房间的稳定编号映射；
- 校验网关经 MQTT 上送的设备事件 JSON；
- 校验下行命令 payload；
- 生成事件级去重键，供落库幂等使用。

关键判据见各函数内注释：例如 name 与 event 必须一致，避免网关映射 bug
导致事件静默落错；bool 是 int 子类，所有整数校验均显式排除 bool。
"""

from __future__ import annotations

import re

# 事件全局枚举，编号来自线级规范 8.1。
EVENT_NAMES: dict[int, str] = {
    0: "presence",
    1: "absence",
    2: "fall_suspected",
    3: "fall_confirmed",
    4: "still",
    5: "on",
    6: "off",
    7: "door",
    8: "temp",
    9: "humidity",
    10: "smoke",
    11: "gas",
    12: "water",
    13: "motion",
    14: "taken",
    15: "missed",
    16: "low",
    17: "opened",
    18: "sos",
    19: "cancel",
    20: "confirm",
    21: "reminder_ack",
    22: "battery_low",
    23: "tamper",
    24: "online",
    25: "offline",
    26: "heartbeat",
    27: "command_result",
    28: "remind",
    29: "brightness",
    30: "device_revoked",
    31: "pair_attempt_blocked",
    32: "device_needs_repair",
}

# 网关生成的事件，不上空口，因此 event_id 允许缺省。
GATEWAY_EVENTS: set[int] = {30, 31, 32}

# 命令枚举，编号来自线级规范 8.2（0x40-0x46）。
COMMAND_NAMES: dict[int, str] = {
    64: "light_set",
    65: "remind",
    66: "sos_confirm",
    67: "cancel",
    68: "device_query",
    69: "rekey",
    70: "switch_set",
}

# 危险命令（评估表 #19/#20）：取消告警、确认 SOS、换钥。家属端 API
# 对这三类加分级授权（owner/admin + 二次确认 + 审计 + 更严限速），
# 见 routers/ajp1.py。其余命令维持既有 owner 可见性口径。
DANGEROUS_COMMANDS: frozenset[int] = frozenset({66, 67, 69})

# 设备类型枚举。
DEVICE_TYPE_NAMES: dict[int, str] = {
    0: "radar",
    1: "light",
    2: "switch",
    3: "sensor",
    4: "medbox",
    5: "sos",
    6: "hub",
}

# 房间枚举。
ROOM_NAMES: dict[int, str] = {
    0: "bedroom",
    1: "living_room",
    2: "bathroom",
    3: "kitchen",
    4: "other",
}

_ROOM_NAME_VALUES = frozenset(ROOM_NAMES.values())

# 每事件 data 必填字段，键为事件号。无必填字段的事件不列入，校验时按空元组处理。
EVENT_REQUIRED_FIELDS: dict[int, tuple[str, ...]] = {
    0: ("room",),
    1: ("room",),
    2: ("room", "conf"),
    3: ("room", "conf"),
    4: ("room",),
    5: ("state",),
    6: ("state",),
    7: ("state",),
    8: ("room", "temperature"),
    9: ("room", "humidity"),
    10: ("room", "value", "alarm"),
    11: ("room", "value", "alarm"),
    12: ("room",),
    13: ("room",),
    14: ("slot",),
    15: ("slot", "planned_time", "tz_offset"),
    16: ("slot",),
    17: ("slot",),
    19: ("event_id", "cancel_reason"),
    20: ("slot",),
    21: ("slot",),
    22: ("bat",),
    23: ("room",),
    27: ("correlation", "status"),
    28: ("slot", "mode"),
    29: ("bri",),
}

# node_id 必须是 12 位小写十六进制，定宽是小写便于跨网关、跨落库稳定去重。
_NODE_ID_RE = re.compile(r"[0-9a-f]{12}")


def _is_int(value: object) -> bool:
    """判断是否为真正的 int。

    bool 是 int 子类，协议字段中 True/False 不应被当作 1/0，因此必须排除。
    """
    return isinstance(value, int) and not isinstance(value, bool)


def _is_int_in_range(value: object, lower: int, upper: int) -> bool:
    """判断是否为闭区间内的真正 int。"""
    return _is_int(value) and lower <= value <= upper


def _is_lower_hex12(value: object) -> bool:
    """判断是否为 12 位小写十六进制 node_id。"""
    return isinstance(value, str) and _NODE_ID_RE.fullmatch(value) is not None


def _is_room_value(value: object) -> bool:
    """房间字段允许 int 0-4 或 ROOM_NAMES 的字符串值两种形态。"""
    if _is_int(value) and 0 <= value <= 4:
        return True
    return isinstance(value, str) and value in _ROOM_NAME_VALUES


def _validate_event_id(event_id: object) -> str | None:
    """校验设备事件身份字段。

    设备事件的身份字段是幂等落库与去重的基础，因此要求 node_id 定宽小写 hex，
    key_epoch/boot/seq 均限定为协议规定的整数范围，避免长度、大小写或越界值
    在不同网关间产生不一致的去重键。
    """
    if not isinstance(event_id, dict):
        return "event_id 必须是对象"

    if not _is_lower_hex12(event_id.get("node_id")):
        return "event_id.node_id 必须是 12 位小写十六进制字符串"

    if not _is_int_in_range(event_id.get("key_epoch"), 0, 65535):
        return "event_id.key_epoch 必须是 0-65535 的整数"

    if not _is_int_in_range(event_id.get("boot"), 0, 65535):
        return "event_id.boot 必须是 0-65535 的整数"

    if not _is_int_in_range(event_id.get("seq"), 0, 4294967295):
        return "event_id.seq 必须是 0-4294967295 的整数"

    return None


def validate_event_payload(obj: object) -> str | None:
    """校验网关 publish 的设备事件 JSON。

    合法返回 None，非法返回中文原因。严格拒绝而不是尽量兼容，原因是这些字段
    直接进入落库、去重与告警链路，静默接受脏数据会造成难以追溯的错事件。
    """
    if not isinstance(obj, dict):
        return "事件 payload 必须是 JSON 对象"

    # 版本号必须是真正的整数 1；bool 或浮点 1.0 都不接受。
    if not _is_int(obj.get("v")) or obj.get("v") != 1:
        return "v 必须为整数 1"

    event = obj.get("event")
    if not _is_int(event):
        return "event 必须是整数"

    if event not in EVENT_NAMES:
        return f"未知事件号: {event!r}"

    expected_name = EVENT_NAMES[event]

    # name 若存在必须与 event 映射一致。这是防止网关映射 bug 的关键判据：
    # 一旦二者不一致，继续落库会把事件静默写到错误语义下，造成告警错配。
    if "name" in obj and obj["name"] != expected_name:
        return f"name 与事件号不匹配: event={event} 应为 {expected_name}"

    if not _is_int_in_range(obj.get("level"), 0, 3):
        return "level 必须是 0-3 的整数"

    data = obj.get("data")

    # data 若存在必须是对象；必填字段会在后面按事件检查是否真的存在。
    if "data" in obj and not isinstance(data, dict):
        return "data 必须是对象"

    # 只要出现 room 字段，就按两种允许形态校验，避免非必填事件夹带脏房间值。
    if isinstance(data, dict) and "room" in data and not _is_room_value(data["room"]):
        return "data.room 必须是 0-4 的整数或 ROOM_NAMES 中的字符串"

    if event in GATEWAY_EVENTS:
        # 网关事件虽然不上空口，但 data 承载网关生成事件的业务上下文，必须存在。
        if not isinstance(data, dict):
            return "网关事件 data 必须是对象且必填"

        if event in (30, 32):
            if not _is_lower_hex12(data.get("node_id")):
                return f"{event} 事件 data.node_id 必须是 12 位小写十六进制字符串"

        if event == 30:
            if "serial" not in data:
                return "30 事件 data 缺少必填字段 serial"
            if "reason" not in data:
                return "30 事件 data 缺少必填字段 reason"

        if event == 32:
            if not _is_int_in_range(data.get("observed_boot"), 0, 65535):
                return "32 事件 data.observed_boot 必须是 0-65535 的整数"

        if event == 31:
            if "link_mac" not in data:
                return "31 事件 data 缺少必填字段 link_mac"
            if not _is_int_in_range(data.get("level"), 1, 3):
                return "31 事件 data.level 必须是 1-3 的配对级别整数"
            if not _is_int(data.get("until")):
                return "31 事件 data.until 必须是整数 Unix 秒"
    else:
        # 非网关事件即空口设备事件 0-29，必须携带 event_id 身份字段。
        if "event_id" not in obj:
            return "设备事件缺少 event_id"

        event_id_error = _validate_event_id(obj.get("event_id"))
        if event_id_error is not None:
            return event_id_error

        required = EVENT_REQUIRED_FIELDS.get(event, ())
        if required:
            if not isinstance(data, dict):
                return f"事件 {event} 缺少 data 对象"
            for field in required:
                # 除 room 外仅查存在性，类型由各业务事件自行解释；room 已在上面校验形态。
                if field not in data:
                    return f"事件 {event} data 缺少必填字段 {field}"

    # ts 若存在必须为正整数，排除 bool；时间戳是排序、过期判断和幂等的基础。
    if "ts" in obj:
        ts = obj["ts"]
        if not _is_int(ts) or ts <= 0:
            return "ts 必须是大于 0 的整数"

    # cap 若存在必须是对象，避免能力字典被数组或标量污染。
    if "cap" in obj and not isinstance(obj["cap"], dict):
        return "cap 必须是对象"

    return None


# 每命令 data 字段白名单（线级 §8.6）：字段 -> (必填, 整数闭区间或 None)。
# None 表示非整数字段（仅 cancel.event_id，单独校验形态）。
# 白名单外字段一律拒绝：命令 payload 直接翻译成空口 CBOR 下发，
# 静默透传未知字段等于给网关/设备留未定义输入面。
COMMAND_DATA_FIELDS: dict[int, dict[str, tuple[bool, tuple[int, int] | None]]] = {
    64: {"state": (True, (0, 2)), "bri": (False, (0, 100))},
    65: {"slot": (True, (1, 16)), "mode": (True, (0, 2))},
    66: {},
    67: {"event_id": (True, None), "cancel_reason": (True, (0, 5))},
    68: {},
    69: {},
    70: {"state": (True, (0, 1))},
}

_EVENT_ID_HEX28_RE = re.compile(r"[0-9a-f]{28}")


def _validate_cancel_event_id(value: object) -> str | None:
    """cancel 的 event_id 两种形态（与固件 ajp1_mqtt_cmd.c 同口径）：
    28 位小写 hex 串（14B event_id），或
    {node_id, key_epoch, boot, seq} 对象（键集严格相等）。"""
    if isinstance(value, str):
        if _EVENT_ID_HEX28_RE.fullmatch(value) is None:
            return "cancel 的 data.event_id 字符串形态必须是 28 位小写十六进制"
        return None
    if isinstance(value, dict):
        if set(value) != {"node_id", "key_epoch", "boot", "seq"}:
            return "cancel 的 data.event_id 对象键集必须是 node_id/key_epoch/boot/seq"
        return _validate_event_id(value)
    return "cancel 的 data.event_id 必须是 28 位 hex 串或身份对象"


def validate_command(command_no: object, data: object) -> str | None:
    """校验下行命令 payload（全命令严格白名单）。合法返回 None，
    非法返回中文原因（API 层转 422）。

    字段集与量程真源：线级规范 §8.6 + 固件 ajp1_mqtt_cmd.c 翻译层
    （light_set.state 0-2 含切换、bri 线级量程 0-100 不再钳位放行、
    remind.slot 1-16、cancel_reason 0-5）。无 data 命令
    （sos_confirm/device_query/rekey）只接受 null 或空对象——
    rekey 的 epoch/nonce/HMAC 由网关状态机生成，API 侧不许夹带。
    """
    if not _is_int(command_no) or command_no not in COMMAND_NAMES:
        return f"未知命令号: {command_no!r}"

    if data is not None and not isinstance(data, dict):
        return "命令 data 必须是对象或 null"
    data = data or {}

    fields = COMMAND_DATA_FIELDS[command_no]
    unknown = sorted(set(data) - set(fields))
    if unknown:
        return (f"{COMMAND_NAMES[command_no]} 的 data 含白名单外字段: "
                f"{', '.join(unknown)}")
    for field, (required, int_range) in fields.items():
        if field not in data:
            if required:
                return f"{COMMAND_NAMES[command_no]} 的 data 缺少必填字段 {field}"
            continue
        if field == "event_id":
            err = _validate_cancel_event_id(data[field])
            if err is not None:
                return err
        elif int_range is not None and not _is_int_in_range(
                data[field], int_range[0], int_range[1]):
            return (f"{COMMAND_NAMES[command_no]} 的 data.{field} 必须是 "
                    f"{int_range[0]}-{int_range[1]} 的整数")
    return None

def event_uid(home_id: str, event_id: dict) -> str:
    """生成设备事件去重键。

    假定 event_id 已通过 validate_event_payload 校验。key_epoch/boot 为 4 位小写
    hex、seq 为 8 位小写 hex，定宽拼接后不会因数值位数变化产生键漂移；冒号用于
    分隔 home_id 与 node_id，避免可变长度 home_id 与后续字段边界歧义。
    """
    node_id = str(event_id["node_id"]).lower()
    key_epoch = int(event_id["key_epoch"])
    boot = int(event_id["boot"])
    seq = int(event_id["seq"])
    return f"{home_id}:{node_id}:{key_epoch:04x}{boot:04x}{seq:08x}"


def gateway_event_uid(home_id: str, event_no: int, ts: int, subject: str) -> str:
    """生成网关事件去重键。

    网关事件不经空口，没有设备 event_id，因此用 home_id、事件号、时间戳和
    node_id/link_mac 作为 subject 的确定性拼接。字段间用冒号分隔，保证同一事件
    重复上报时得到相同键。
    """
    return f"{home_id}:{event_no}:{ts}:{subject}"