"""AJP1 家属端 API：家庭/设备/事件查询与命令下发。

设计见 docs/设计-AJP1-MQTT事件层.md。权限口径：普通用户只能访问
owner_id 为自己的 home 下的数据，管理员全量；越权一律 404，
不泄露资源存在性。
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models
from ..ajp1 import get_handler
from ..ajp1.registry import COMMAND_NAMES, DEVICE_TYPE_NAMES, ROOM_NAMES, validate_command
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


def _validate_or_422(command: int, data: Dict[str, Any]) -> None:
    try:
        res = validate_command(command, data)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if res is None or res is True:
        return
    if res is False:
        raise HTTPException(status_code=422, detail="命令参数校验失败")
    raise HTTPException(status_code=422, detail=str(res))


# ---------- 请求体 ----------

class DevicePatch(BaseModel):
    name: Optional[str] = None
    room: Optional[int] = Field(default=None, ge=-1, le=4)


class CommandCreate(BaseModel):
    device_id: int
    command: int
    data: Optional[Dict[str, Any]] = None
    expires_in_sec: Optional[int] = 300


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
    _validate_or_422(payload.command, data)
    dev = _device_or_404(db, user, payload.device_id)

    raw_ttl = 300 if payload.expires_in_sec is None else int(payload.expires_in_sec)
    ttl = max(30, min(3600, raw_ttl))
    now = models.utcnow()

    cmd = models.Ajp1Command(
        home_pk=dev.home_pk,
        device_pk=dev.id,
        command_no=payload.command,
        command_name=_name(COMMAND_NAMES, payload.command) or str(payload.command),
        payload=data,
        state="queued",
        attempts=0,
        created_by=user.id,
        created_at=now,
        expires_at=now + timedelta(seconds=ttl),
    )
    db.add(cmd)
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
