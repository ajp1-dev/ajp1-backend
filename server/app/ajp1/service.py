"""AJP1 事件层 DB 逻辑（同步函数，调用方经 threadpool 执行）。

设计见 docs/设计-AJP1-MQTT事件层.md。判据要点：
- home 绑定不可更改，ACL 违规数据不落库；
- 事件以 event_uid 唯一约束去重，网关重试/补发只落一行；
- 命令对账以 Ajp1Command.id 为准，correlation 只存档。
"""
from __future__ import annotations

import logging
import re
import time

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import models
from .registry import EVENT_NAMES, GATEWAY_EVENTS, event_uid, gateway_event_uid

log = logging.getLogger("elder.ajp1")

_EV_DEVICE_REVOKED = 30  # 设备吊销
_EV_COMMAND_RESULT = 27  # 命令回执对账
_EV_HUB_LINK = 31  # 网关链路事件
_NODE_HEX = re.compile(r"^[0-9a-f]{12}$")


def _as_int(v, lo=None, hi=None):
    """严格取整数（排除 bool），越界返回 None。"""
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    if lo is not None and v < lo:
        return None
    if hi is not None and v > hi:
        return None
    return v


def _ts(v) -> int:
    """时间戳统一为 Unix 秒。"""
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    return int(time.time())


def _expired(expires_at, now) -> bool:
    """兼容 naive/aware 的过期判断。"""
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=now.tzinfo)
    return expires_at < now


def _to_unix(dt, now):
    """datetime → Unix 秒，None 透传。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=now.tzinfo)
    return int(dt.timestamp())


def resolve_home(db, dev_id: int, home_id: str):
    """解析/绑定 home；ACL 违规或已吊销返回 None。"""
    now = models.utcnow()
    home = db.scalar(select(models.Ajp1Home).where(models.Ajp1Home.home_id == home_id))
    if home is not None:
        if home.hub_device_id != dev_id:
            log.warning(
                "AJP1 ACL 违规: home=%s 绑定hub=%s 上报hub=%s", home_id, home.hub_device_id, dev_id
            )
            return None
        if home.revoked_at is not None:
            return None
        # 每条 publish 都写一行是写放大（心跳事件尤其）；在线状态没变且
        # last_seen 不旧就跳过写。60 秒粒度足够家属端展示与离线判定。
        last = home.hub_last_seen_at
        stale = last is None or (now - (last if last.tzinfo else
                                        last.replace(tzinfo=now.tzinfo))
                                 ).total_seconds() > 60
        if not home.hub_online or stale:
            home.hub_online = True
            home.hub_last_seen_at = now
            db.commit()
        return home

    dev = db.get(models.Device, dev_id)
    if dev is None or dev.owner_id is None:
        return None

    # 同一 hub 换 home_id（恢复出厂）→ 旧 home 吊销
    olds = db.scalars(
        select(models.Ajp1Home).where(
            models.Ajp1Home.hub_device_id == dev_id,
            models.Ajp1Home.revoked_at.is_(None),
        )
    ).all()
    for old in olds:
        old.revoked_at = now
        log.warning("AJP1 home 吊销: 旧home=%s hub=%s 新home=%s", old.home_id, dev_id, home_id)

    home = models.Ajp1Home(
        home_id=home_id,
        hub_device_id=dev_id,
        owner_id=dev.owner_id,
        hub_online=True,
        hub_last_seen_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(home)
    db.commit()
    return home


def upsert_device(db, home, node_id: str, obj: dict):
    """按 (home, node_id) 建/更新设备（不 commit）。"""
    now = models.utcnow()
    dev = db.scalar(
        select(models.Ajp1Device).where(
            models.Ajp1Device.home_pk == home.id,
            models.Ajp1Device.node_id == node_id,
        )
    )
    if dev is None:
        dtype = _as_int(obj.get("type"), 0, 6)
        dev = models.Ajp1Device(
            home_pk=home.id,
            node_id=node_id,
            device_type=dtype if dtype is not None else 3,
            created_at=now,
            updated_at=now,
        )
        db.add(dev)

    dev.last_seen_at = now
    dev.online = True

    bat = None
    cap = obj.get("cap")
    if isinstance(cap, dict):
        bat = cap.get("battery")
    if bat is None:
        data = obj.get("data")
        if isinstance(data, dict):
            bat = data.get("bat")
    b = _as_int(bat, 0, 100)
    if b is not None:
        dev.battery = b
    return dev


def _reconcile_command(db, home, dev, obj: dict, now) -> None:
    """事件27：家属命令回执对账。"""
    data = obj.get("data")
    if not isinstance(data, dict):
        data = {}
    cmd = None
    cid = _as_int(data.get("command_id"))
    if cid is not None:
        cmd = db.scalar(
            select(models.Ajp1Command).where(
                models.Ajp1Command.id == cid,
                models.Ajp1Command.home_pk == home.id,
            )
        )
    else:
        cmd = db.scalar(
            select(models.Ajp1Command)
            .where(
                models.Ajp1Command.home_pk == home.id,
                models.Ajp1Command.device_pk == dev.id,
                models.Ajp1Command.state == "sent",
            )
            .order_by(models.Ajp1Command.id)
            .limit(1)
        )
    if cmd is None or cmd.state not in ("queued", "sent"):
        return
    cmd.state = "acked"
    cmd.acked_at = now
    cmd.result = data
    cmd.correlation = str(data.get("correlation") or "")[:16]


def ingest_event(db, home, node_id: str, obj: dict) -> bool:
    """设备事件落库去重；返回是否新落库。"""
    now = models.utcnow()
    dev = upsert_device(db, home, node_id, obj)
    db.flush()

    event_no = obj.get("event")
    ts = _ts(obj.get("ts"))
    if event_no in GATEWAY_EVENTS:
        uid = gateway_event_uid(home.home_id, event_no, ts, node_id)
    else:
        uid = event_uid(home.home_id, obj.get("event_id"))

    if db.scalar(select(models.Ajp1Event.id).where(models.Ajp1Event.event_uid == uid)) is not None:
        db.commit()
        return False

    ev = models.Ajp1Event(
        event_uid=uid,
        home_pk=home.id,
        device_pk=dev.id,
        event_no=_as_int(event_no),
        event_name=EVENT_NAMES.get(event_no) or "",
        level=obj.get("level"),
        payload=obj,
        delivery_state="stored",
        event_ts=obj.get("ts"),
        received_at=now,
    )
    db.add(ev)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return False

    if event_no == _EV_DEVICE_REVOKED:
        dev.revoked_at = now
        dev.online = False
    elif event_no == _EV_COMMAND_RESULT:
        _reconcile_command(db, home, dev, obj, now)

    db.commit()
    return True


def ingest_gateway_event(db, home, obj: dict) -> bool:
    """网关事件（仅事件31）落库去重。"""
    now = models.utcnow()
    data = obj.get("data")
    if not isinstance(data, dict):
        data = {}
    uid = gateway_event_uid(home.home_id, _EV_HUB_LINK, _ts(obj.get("ts")), data.get("link_mac"))

    if db.scalar(select(models.Ajp1Event.id).where(models.Ajp1Event.event_uid == uid)) is not None:
        db.commit()
        return False

    ev = models.Ajp1Event(
        event_uid=uid,
        home_pk=home.id,
        device_pk=None,
        event_no=_EV_HUB_LINK,
        event_name=EVENT_NAMES.get(_EV_HUB_LINK) or "",
        level=obj.get("level"),
        payload=obj,
        delivery_state="stored",
        event_ts=obj.get("ts"),
        received_at=now,
    )
    db.add(ev)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    return True


def sync_devices(db, home, devices: list) -> tuple[int, int]:
    """注册表快照对账，返回 (upsert数, 移除数)。"""
    now = models.utcnow()
    known = {
        d.node_id: d
        for d in db.scalars(
            select(models.Ajp1Device).where(models.Ajp1Device.home_pk == home.id)
        ).all()
    }
    seen = set()
    upserted = 0

    for item in devices or []:
        if not isinstance(item, dict):
            continue
        node_id = item.get("node_id")
        if not isinstance(node_id, str) or not _NODE_HEX.match(node_id):
            continue
        seen.add(node_id)
        dev = known.get(node_id)
        if dev is None:
            dev = models.Ajp1Device(
                home_pk=home.id, node_id=node_id, device_type=3, created_at=now, updated_at=now
            )
            db.add(dev)
            known[node_id] = dev

        dtype = _as_int(item.get("device_type"), 0, 6)
        if dtype is not None:
            dev.device_type = dtype
        name = item.get("name")
        if isinstance(name, str):
            dev.name = name[:64]
        room = _as_int(item.get("room"), -1, 4)
        if room is not None:
            dev.room = room
        pairing = _as_int(item.get("pairing_level"), 0, None)
        if pairing is not None:
            dev.pairing_level = pairing
        epoch = _as_int(item.get("key_epoch"), 0, None)
        if epoch is not None:
            dev.key_epoch = epoch
        sv = _as_int(item.get("schema_version"), 0, None)
        if sv is not None:
            dev.schema_version = sv
        caps = item.get("capabilities")
        if isinstance(caps, dict):
            dev.capabilities = caps
        bat = _as_int(item.get("battery"), 0, 100)
        if bat is not None:
            dev.battery = bat
        if isinstance(item.get("online"), bool):
            dev.online = item["online"]
        if dev.revoked_at is not None:  # 快照重新出现 → 恢复
            dev.revoked_at = None
        dev.updated_at = now
        upserted += 1

    removed = 0
    for node_id, dev in known.items():
        if node_id in seen or dev.revoked_at is not None:
            continue
        dev.revoked_at = now
        dev.online = False
        removed += 1

    db.commit()
    return upserted, removed


def update_hub_status(db, home, obj: dict) -> None:
    """网关状态上报：caps + 在线心跳。

    在线口径：payload 显式 ``"online": false`` 才置离线（优雅关机
    前的最后一报）；缺省或 true 置在线。注意 resolve_home 在本函数
    之前已把 hub_online 置 True，本函数的 False 是最终值。连接断开
    的离线判定走 set_hub_online，不依赖本主题（broker 无 LWT）。
    """
    caps = obj.get("caps")
    if isinstance(caps, dict):
        home.hub_caps = caps
    home.hub_online = obj.get("online") is not False
    home.hub_last_seen_at = models.utcnow()
    db.commit()


def set_hub_online(db, dev_id: int, online: bool) -> None:
    """按 hub 设备置在线状态（LWT/上下线）。"""
    now = models.utcnow()
    homes = db.scalars(
        select(models.Ajp1Home).where(
            models.Ajp1Home.hub_device_id == dev_id,
            models.Ajp1Home.revoked_at.is_(None),
        )
    ).all()
    for home in homes:
        home.hub_online = bool(online)
        home.hub_last_seen_at = now
    db.commit()


def queued_commands(db, home_pk: int) -> list[int]:
    """取待下发命令 id（顺带清理过期）。"""
    now = models.utcnow()
    rows = db.scalars(
        select(models.Ajp1Command)
        .where(
            models.Ajp1Command.home_pk == home_pk,
            models.Ajp1Command.state == "queued",
        )
        .order_by(models.Ajp1Command.id)
    ).all()
    ids: list[int] = []
    for cmd in rows:
        if _expired(cmd.expires_at, now):
            cmd.state = "expired"
            continue
        ids.append(cmd.id)
    db.commit()
    return ids


def prepare_dispatch(db, command_id: int) -> dict | None:
    """构造下行 MQTT 报文；不可下发返回 None。"""
    cmd = db.get(models.Ajp1Command, command_id)
    if cmd is None:
        return None
    if cmd.state not in ("queued", "sent"):
        return None
    home = db.get(models.Ajp1Home, cmd.home_pk)
    dev = db.get(models.Ajp1Device, cmd.device_pk) if cmd.device_pk is not None else None
    if home is None or dev is None:
        return None

    now = models.utcnow()
    if _expired(cmd.expires_at, now):
        cmd.state = "expired"
        db.commit()
        return None

    return {
        "mac_home_id": home.home_id,
        "hub_device_id": home.hub_device_id,
        "node_id": dev.node_id,
        "topic": f"elder/{home.home_id}/device/{dev.node_id}/command",
        "payload": {
            "v": 1,
            "command_id": cmd.id,
            "command": cmd.command_no,
            "name": cmd.command_name,
            "data": cmd.payload,
            "expires_at": _to_unix(cmd.expires_at, now),
        },
    }


def mark_sent(db, command_id: int) -> None:
    """标记命令已下发。"""
    cmd = db.get(models.Ajp1Command, command_id)
    if cmd is None:
        return
    cmd.state = "sent"
    cmd.attempts = (cmd.attempts or 0) + 1
    cmd.sent_at = models.utcnow()
    db.commit()

def lookup_home_hub(db, home_id: str) -> int | None:
    """纯查询 home 绑定的 hub_device_id（未绑定/已吊销返回 None）。

    订阅 ACL 专用：绝不能用 resolve_home 做鉴权——它会创建绑定，
    等于让订阅者把别人家的 home_id 抢注到自己名下。
    """
    home = db.scalar(
        select(models.Ajp1Home).where(models.Ajp1Home.home_id == home_id))
    if home is None or home.revoked_at is not None:
        return None
    return home.hub_device_id


def home_for_hub(db, dev_id: int):
    """查该 hub 当前绑定的未吊销 home（无则 None）。"""
    return db.scalar(
        select(models.Ajp1Home).where(
            models.Ajp1Home.hub_device_id == dev_id,
            models.Ajp1Home.revoked_at.is_(None),
        ))
