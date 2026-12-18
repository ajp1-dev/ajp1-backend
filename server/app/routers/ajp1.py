"""AJP1 家属端 API：家庭/设备/事件查询与命令下发。

设计见 docs/设计-AJP1-MQTT事件层.md。权限口径：普通用户只能访问
owner_id 为自己的 home 下的数据，管理员全量；越权一律 404，
不泄露资源存在性。

命令分级（评估表 #19/#20）：角色模型现状只有 User.is_admin 布尔
+ Ajp1Home.owner_id 单 owner，无 member/家庭成员表，故最小实现
不自造 RBAC——普通命令（light_set/remind/device_query/switch_set）
维持既有可见性口径；危险命令（sos_confirm/cancel/rekey）仅
home owner 或管理员可下发（非 owner 非管理员仍 404），且必须
二次确认（confirm=true + reason）、cancel 校验目标事件身份/
级别/产生设备（线级 §12）、全部尝试审计落库、创建限速更严。
payload 全命令严格白名单见 ajp1/registry.validate_command。
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models
from ..ajp1 import get_handler
from ..ajp1.registry import (
    COMMAND_NAMES,
    DANGEROUS_COMMANDS,
    DEVICE_TYPE_NAMES,
    ROOM_NAMES,
    event_uid,
    validate_command,
)
from ..db import get_db
from ..deps import get_current_user
from ..models import as_utc

router = APIRouter(prefix="/api/ajp1", tags=["ajp1"])


# ---------- 通用辅助 ----------

def _404() -> HTTPException:
    # 越权与不存在统一 404，避免泄露资源存在性
    return HTTPException(status_code=404, detail="资源不存在")


def _iso(dt) -> Optional[str]:
    # 时间统一 ISO，naive 视为 UTC
    if dt is None:
        return None
    try:
        return as_utc(dt).isoformat()
    except Exception:
        return dt.isoformat()


def _name(names, key):
    # 兼容 dict/list 两种名称表
    if isinstance(names, dict):
        return names.get(key)
    try:
        return names[key]
    except Exception:
        return None


def _home_visible(db: Session, user: models.User, home_pk: int) -> models.Ajp1Home:
    home = db.get(models.Ajp1Home, home_pk)
    if home is None or (not user.is_admin and home.owner_id != user.id):
        raise _404()
    return home


def _device_or_404(db: Session, user: models.User, device_id: int) -> models.Ajp1Device:
    dev = db.get(models.Ajp1Device, device_id)
    if dev is None:
        raise _404()
    _home_visible(db, user, dev.home_pk)
    if dev.revoked_at is not None:
        raise _404()
    return dev


def _device_dict(d: models.Ajp1Device) -> Dict[str, Any]:
    return {
        "id": d.id,
        "home_pk": d.home_pk,
        "node_id": d.node_id,
        "device_type": d.device_type,
        "device_type_name": _name(DEVICE_TYPE_NAMES, d.device_type),
        "name": d.name,
        "room": d.room,
        "room_name": _name(ROOM_NAMES, d.room),
        "battery": d.battery,
        "online": bool(d.online),
        "last_seen_at": _iso(d.last_seen_at),
        "revoked": d.revoked_at is not None,
    }


def _command_dict(c: models.Ajp1Command) -> Dict[str, Any]:
    return {
        "id": c.id,
        "home_pk": c.home_pk,
        "device_pk": c.device_pk,
        "command_no": c.command_no,
        "command_name": c.command_name or _name(COMMAND_NAMES, c.command_no),
        "payload": c.payload,
        "correlation": c.correlation,
        "state": c.state,
        "attempts": c.attempts,
        "result": c.result,
        "created_at": _iso(c.created_at),
        "sent_at": _iso(c.sent_at),
        "acked_at": _iso(c.acked_at),
        "expires_at": _iso(c.expires_at),
    }



# 命令创建限速（按 created_by 计数 ajp1_commands，落库计数
# 跨重启/多 worker 一致；只数已接受创建，被拒尝试不占额，
# 与 ratelimit.py「被拦不记账」同口径）。危险命令更严：
# 正常家属操作一分钟内不会连发 5 次取消/确认/换钥。
NORMAL_COMMANDS_PER_MINUTE = 120
DANGEROUS_COMMANDS_PER_MINUTE = 5
DANGEROUS_COMMANDS_PER_HOUR = 20


def _actor_role(user: models.User, home: models.Ajp1Home) -> str:
    if home.owner_id == user.id:
        return "owner"
    return "admin" if user.is_admin else "other"


def _auth_level(role: str) -> str:
    # 线级 §12 取消授权级别：owner 家属 = AUTH_FAMILY，
    # 管理员 = AUTH_ADMIN；other 无授权。
    return {"owner": "AUTH_FAMILY", "admin": "AUTH_ADMIN"}.get(role, "none")


def _audit(db: Session, user: models.User, home: models.Ajp1Home,
           dev: models.Ajp1Device, command: int, result: str,
           reason: str = "", detail: Optional[Dict[str, Any]] = None,
           command_pk: Optional[int] = None) -> None:
    """审计落库（调用方 commit）。只记危险命令尝试与管理员下发，
    范围口径见 models.Ajp1CommandAudit。"""
    role = _actor_role(user, home)
    merged = {"auth_level": _auth_level(role)}
    if detail:
        merged.update(detail)
    db.add(models.Ajp1CommandAudit(
        home_pk=home.id, device_pk=dev.id, command_pk=command_pk,
        actor_id=user.id, actor_username=user.username or "",
        actor_role=role, command_no=command,
        command_name=_name(COMMAND_NAMES, command) or str(command),
        result=result, reason=(reason or "")[:255], detail=merged,
        created_at=models.utcnow()))


def _reject(db: Session, user: models.User, home: models.Ajp1Home,
            dev: models.Ajp1Device, command: int, status: int,
            detail_msg: str, reason: str = "",
            detail: Optional[Dict[str, Any]] = None) -> HTTPException:
    """危险命令/管理员命令被拒时先审计落库再抛错。"""
    if command in DANGEROUS_COMMANDS or user.is_admin:
        merged = {"reject_status": status}
        if detail:
            merged.update(detail)
        _audit(db, user, home, dev, command, "rejected",
               reason=reason, detail=merged)
        db.commit()
    return HTTPException(status_code=status, detail=detail_msg)


def _cancel_target_uid(home: models.Ajp1Home, raw_event_id: Any) -> str:
    """cancel 的 event_id（两种形态，已过白名单校验）-> 事件去重键。"""
    if isinstance(raw_event_id, dict):
        return event_uid(home.home_id, raw_event_id)
    # 28 位 hex = node_id(12) + key_epoch/boot/seq(16)
    return f"{home.home_id}:{raw_event_id[:12]}:{raw_event_id[12:]}"


def _rate_limited(db: Session, user: models.User, dangerous: bool,
                  now) -> bool:
    q = db.query(func.count(models.Ajp1Command.id)).filter(
        models.Ajp1Command.created_by == user.id)
    if dangerous:
        q = q.filter(models.Ajp1Command.command_no.in_(
            sorted(DANGEROUS_COMMANDS)))
        minute = q.filter(models.Ajp1Command.created_at
                          >= now - timedelta(seconds=60)).scalar() or 0
        hour = q.filter(models.Ajp1Command.created_at
                        >= now - timedelta(seconds=3600)).scalar() or 0
        return (minute >= DANGEROUS_COMMANDS_PER_MINUTE
                or hour >= DANGEROUS_COMMANDS_PER_HOUR)
    minute = q.filter(models.Ajp1Command.created_at
                      >= now - timedelta(seconds=60)).scalar() or 0
    return minute >= NORMAL_COMMANDS_PER_MINUTE


# ---------- 请求体 ----------

class DevicePatch(BaseModel):
    name: Optional[str] = None
    room: Optional[int] = Field(default=None, ge=-1, le=4)


class CommandCreate(BaseModel):
    # 顶层未知字段同样拒绝（data 白名单在 registry 层）。
    model_config = ConfigDict(extra="forbid")

    device_id: int
    command: int
    data: Optional[Dict[str, Any]] = None
    expires_in_sec: Optional[int] = 300
    # 危险命令二次确认（不进 data、不下发设备）：confirm 必须
    # 为 true 且 reason 非空，缺失 422。普通命令忽略这两字段。
    confirm: Optional[bool] = None
    reason: Optional[str] = None


# ---------- 端点 ----------

@router.get("/homes")
def list_homes(db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    q = db.query(models.Ajp1Home).filter(models.Ajp1Home.revoked_at.is_(None))
    if not user.is_admin:
        q = q.filter(models.Ajp1Home.owner_id == user.id)
    homes = q.order_by(models.Ajp1Home.id).all()

    ids = [h.id for h in homes]
    counts: Dict[int, int] = {}
    if ids:
        rows = (
            db.query(models.Ajp1Device.home_pk, func.count(models.Ajp1Device.id))
            .filter(models.Ajp1Device.home_pk.in_(ids), models.Ajp1Device.revoked_at.is_(None))
            .group_by(models.Ajp1Device.home_pk)
            .all()
        )
        counts = {r[0]: r[1] for r in rows}

    return {
        "homes": [
            {
                "id": h.id,
                "home_id": h.home_id,
                "hub_device_id": h.hub_device_id,
                "hub_online": bool(h.hub_online),
                "hub_last_seen_at": _iso(h.hub_last_seen_at),
                "device_count": counts.get(h.id, 0),
                "created_at": _iso(h.created_at),
            }
            for h in homes
        ]
    }


@router.get("/devices")
def list_devices(
    home_id: Optional[int] = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    q = db.query(models.Ajp1Device)
    if home_id is not None:
        _home_visible(db, user, home_id)
        q = q.filter(models.Ajp1Device.home_pk == home_id)
    else:
        sub = db.query(models.Ajp1Home.id)
        if not user.is_admin:
            sub = sub.filter(models.Ajp1Home.owner_id == user.id)
        q = q.filter(models.Ajp1Device.home_pk.in_([r[0] for r in sub.all()]))

    return {"devices": [_device_dict(d) for d in q.order_by(models.Ajp1Device.id).all()]}


@router.patch("/devices/{device_id}")
def patch_device(
    device_id: int,
    payload: DevicePatch,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    dev = _device_or_404(db, user, device_id)
    if payload.name is not None:
        dev.name = payload.name.strip()[:64]
    if payload.room is not None:
        dev.room = payload.room
    db.commit()
    db.refresh(dev)
    return _device_dict(dev)


@router.get("/events")
def list_events(
    home_id: Optional[int] = None,
    device_id: Optional[int] = None,
    level: Optional[int] = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    limit = max(1, min(200, limit))

    q = db.query(models.Ajp1Event).join(
        models.Ajp1Home, models.Ajp1Home.id == models.Ajp1Event.home_pk
    )
    if not user.is_admin:
        q = q.filter(models.Ajp1Home.owner_id == user.id)

    if home_id is not None:
        _home_visible(db, user, home_id)
        q = q.filter(models.Ajp1Event.home_pk == home_id)
    if device_id is not None:
        dev = db.get(models.Ajp1Device, device_id)
        if dev is None:
            raise _404()
        _home_visible(db, user, dev.home_pk)
        q = q.filter(models.Ajp1Event.device_pk == device_id)
    if level is not None:
        q = q.filter(models.Ajp1Event.level == level)

    events = (
        q.order_by(models.Ajp1Event.received_at.desc(), models.Ajp1Event.id.desc())
        .limit(limit)
        .all()
    )
    return {
        "events": [
            {
                "id": e.id,
                "home_pk": e.home_pk,
                "device_pk": e.device_pk,
                "event_no": e.event_no,
                "event_name": e.event_name,
                "level": e.level,
                "payload": e.payload,
                "delivery_state": e.delivery_state,
                "event_ts": e.event_ts,  # Unix 秒整数，原样输出
                "received_at": _iso(e.received_at),
            }
            for e in events
        ]
    }


@router.post("/commands", status_code=201)
def create_command(
    payload: CommandCreate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    data = payload.data or {}
    command = payload.command
    dangerous = command in DANGEROUS_COMMANDS
    reason = (payload.reason or "").strip()

    dev = db.get(models.Ajp1Device, payload.device_id)
    if dev is None or dev.revoked_at is not None:
        raise _404()
    home = db.get(models.Ajp1Home, dev.home_pk)
    if home is None:
        raise _404()
    # 可见性：非 owner 非管理员一律 404（危险命令尝试留审计，
    # 响应不泄露存在性）。
    if not user.is_admin and home.owner_id != user.id:
        raise _reject(db, user, home, dev, command, 404, "资源不存在",
                      reason=reason)

    # payload 全命令严格白名单（未知字段/类型/范围 -> 422）。
    try:
        err = validate_command(command, data)
    except ValueError as exc:
        err = str(exc)
    if err:
        raise _reject(db, user, home, dev, command, 422, err,
                      reason=reason)

    detail: Dict[str, Any] = {}
    if dangerous:
        # 二次确认：防误操作与账号被盗后单请求触发。
        if payload.confirm is not True or not reason or len(reason) > 200:
            raise _reject(
                db, user, home, dev, command, 422,
                "危险命令须二次确认：confirm=true 且填写 reason",
                reason=reason)
        detail["hub_online"] = bool(home.hub_online)

    if command == 67:  # cancel：§12 目标事件身份/级别/产生设备
        uid = _cancel_target_uid(home, data["event_id"])
        target = (db.query(models.Ajp1Event)
                  .filter(models.Ajp1Event.event_uid == uid,
                          models.Ajp1Event.home_pk == home.id)
                  .first())
        if target is None:
            raise _reject(db, user, home, dev, command, 422,
                          "cancel 目标事件不存在或不属于本家庭",
                          reason=reason)
        detail["target_event_no"] = target.event_no
        detail["target_level"] = target.level
        # 铁律：普通设备不能取消其他设备产生的（紧急）告警——
        # cancel 只能下发给产生该事件的设备本身。
        if target.device_pk is not None and target.device_pk != dev.id:
            raise _reject(db, user, home, dev, command, 422,
                          "cancel 只能下发给产生该事件的设备",
                          reason=reason, detail=detail)
        # 紧急告警（severity 3）取消更严：reason 须写明已确认
        # 老人安全（AUTH_FAMILY 条件），不接受空泛一字理由。
        # 音箱离线时命令只排队不生效、本地告警继续（§12），
        # 固件侧云端 cancel 不停本地鸣响，见 ajp1_local_alarm。
        if target.level >= 3 and len(reason) < 4:
            raise _reject(db, user, home, dev, command, 422,
                          "取消紧急告警须在 reason 写明已确认老人安全",
                          reason=reason, detail=detail)

    now = models.utcnow()
    if _rate_limited(db, user, dangerous, now):
        raise _reject(db, user, home, dev, command, 429,
                      "命令创建过于频繁，请稍后再试",
                      reason=reason, detail=detail)

    raw_ttl = 300 if payload.expires_in_sec is None else int(payload.expires_in_sec)
    ttl = max(30, min(3600, raw_ttl))
    cmd = models.Ajp1Command(
        home_pk=dev.home_pk,
        device_pk=dev.id,
        command_no=command,
        command_name=_name(COMMAND_NAMES, command) or str(command),
        payload=data,
        state="queued",
        attempts=0,
        created_by=user.id,
        created_at=now,
        expires_at=now + timedelta(seconds=ttl),
    )
    db.add(cmd)
    db.flush()
    if dangerous or user.is_admin:
        _audit(db, user, home, dev, command, "accepted",
               reason=reason, detail=detail, command_pk=cmd.id)
    db.commit()
    db.refresh(cmd)

    # 落库后再派发，派发异常不影响命令记录
    handler = get_handler()
    if handler is not None:
        try:
            handler.dispatch_command(cmd.id)
        except Exception:
            pass

    return _command_dict(cmd)

@router.get("/commands/{command_id}")
def get_command(
    command_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    cmd = db.get(models.Ajp1Command, command_id)
    if cmd is None:
        raise _404()
    _home_visible(db, user, cmd.home_pk)
    return _command_dict(cmd)
