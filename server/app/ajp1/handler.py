"""AJP1 MQTT 事件编排层：broker <-> DB service。

设计见 docs/设计-AJP1-MQTT事件层.md。判据要点：
- PUBACK 时机：落库提交后才 ack；毒丸（校验/ACL 失败）ack 丢弃，
  暂时失败不 ack 等网关重试（去重兜底）；
- 订阅 ACL 只做纯查询，绝不在鉴权路径创建 home 绑定；
- 命令定向投递到目标网关连接，不广播匹配。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

from starlette.concurrency import run_in_threadpool

from ..db import SessionLocal
from . import service
from .registry import validate_event_payload

log = logging.getLogger("elder.ajp1")

# 主题白名单（home=32位小写hex，node=12位小写hex）
_RE_DEV_EVENT = re.compile(r"elder/([0-9a-f]{32})/device/([0-9a-f]{12})/event\Z")
_RE_HUB_TOPIC = re.compile(r"elder/([0-9a-f]{32})/hub/(status|event|devices)\Z")
_RE_SUB_WILDCARD = re.compile(r"elder/([0-9a-f]{32})/device/\+/command\Z")
_RE_SUB_TOPIC = re.compile(r"elder/([0-9a-f]{32})/device/[0-9a-f]{12}/command\Z")

_HUB_KIND = {"status": "hub_status", "event": "hub_event", "devices": "hub_devices"}

_MAX_PAYLOAD = 16384
_BUCKET_CAP = 600.0   # 令牌桶容量
_BUCKET_RATE = 10.0   # 每秒补充（600/分钟）


class Ajp1Handler:
    """AJP1 MQTT 事件编排层：broker <-> DB service。"""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._publish = None
        self._online: dict[str, int] = {}          # mac -> dev_id（仅在线 hub）
        self._buckets: dict[str, list[float]] = {}  # mac -> [tokens, last_monotonic]
        self._throttle_log: dict[str, float] = {}   # mac -> 上次限速日志时间

    # ---------- 基础设施 ----------

    def attach(self, loop, publish_to_mac) -> None:
        self._loop = loop
        self._publish = publish_to_mac

    def _allow(self, mac: str) -> bool:
        """令牌桶限速；超限返回 False。"""
        now = time.monotonic()
        b = self._buckets.get(mac)
        if b is None:
            self._buckets[mac] = [300.0, now]  # 初始半桶，避免突发
            return True
        b[0] = min(_BUCKET_CAP, b[0] + (now - b[1]) * _BUCKET_RATE)
        b[1] = now
        if b[0] < 1.0:
            last = self._throttle_log.get(mac, 0.0)
            if now - last >= 60.0:  # 每 mac 每分钟最多一条限速日志
                self._throttle_log[mac] = now
                log.warning("限速丢弃 mac=%s", mac)
            return False
        b[0] -= 1.0
        return True

    def _schedule(self, coro) -> None:
        """把协程投递到事件循环；未 attach 则丢弃并关闭协程。"""
        loop = self._loop
        if loop is None:
            coro.close()
            log.warning("事件循环未 attach，异步任务丢弃")
            return
        try:
            loop.call_soon_threadsafe(lambda: loop.create_task(coro))
        except RuntimeError:
            coro.close()
            log.warning("事件循环已关闭，异步任务丢弃")

    @staticmethod
    def _parse_topic(topic: str):
        m = _RE_DEV_EVENT.match(topic)
        if m:
            return "device_event", m.group(1), m.group(2)
        m = _RE_HUB_TOPIC.match(topic)
        if m:
            return _HUB_KIND[m.group(2)], m.group(1), None
        return None

    # ---------- 上行：publish ----------

    async def handle_publish(self, mac, dev, topic: str, payload: bytes) -> bool:
        parsed = self._parse_topic(topic)
        if parsed is None:
            log.warning("非法主题毒丸丢弃 mac=%s topic=%s", mac, topic)
            return True
        kind, home_id, node = parsed
        if len(payload) > _MAX_PAYLOAD:
            log.warning("payload 超限毒丸丢弃 mac=%s topic=%s", mac, topic)
            return True
        try:
            obj = json.loads(payload)
        except Exception:
            log.warning("payload 非 JSON 毒丸丢弃 mac=%s topic=%s", mac, topic)
            return True
        if not isinstance(obj, dict):
            log.warning("payload 非 dict 毒丸丢弃 mac=%s topic=%s", mac, topic)
            return True
        if not self._allow(mac):
            return True  # 超限直接 ack 丢弃
        try:
            return await run_in_threadpool(
                self._handle_sync, mac, dev.pk, home_id, kind, node, obj
            )
        except Exception:
            log.exception("事件处理异常 mac=%s topic=%s", mac, topic)
            return False  # 兜底不 ack

    def _handle_sync(self, mac, dev_id, home_id, kind, node, obj) -> bool:
        """同步 DB 部分：True=毒丸/已落库；False=暂时失败需重投。"""
        try:
            with SessionLocal() as db:
                home = service.resolve_home(db, dev_id, home_id)
                if home is None:
                    log.warning("ACL 拒绝毒丸丢弃 mac=%s home=%s", mac, home_id)
                    return True

                if kind == "device_event":
                    if validate_event_payload(obj) is not None:
                        return True
                    if obj.get("event") == 31:
                        return True
                    if not self._node_match(obj, node):
                        log.warning("node 不匹配毒丸丢弃 mac=%s node=%s", mac, node)
                        return True
                    service.ingest_event(db, home, node, obj)
                    return True

                if kind == "hub_event":
                    if obj.get("event") != 31:
                        return True
                    if validate_event_payload(obj) is not None:
                        return True
                    service.ingest_gateway_event(db, home, obj)
                    return True

                if kind == "hub_status":
                    service.update_hub_status(db, home, obj)
                    return True

                if kind == "hub_devices":
                    devices = obj.get("devices")
                    if not isinstance(devices, list):
                        return True
                    service.sync_devices(db, home, devices)
                    return True

                return True
        except Exception:
            # DB/commit 异常等：暂时失败，不 ack 等重试
            log.exception("DB 处理失败 mac=%s kind=%s", mac, kind)
            return False

    @staticmethod
    def _node_match(obj, node: str | None) -> bool:
        """设备事件：event_id.node_id；事件 30/32 用 data.node_id。"""
        if node is None:
            return False
        if obj.get("event") in (30, 32):
            data = obj.get("data")
            return isinstance(data, dict) and data.get("node_id") == node
        eid = obj.get("event_id")
        if isinstance(eid, dict):
            return eid.get("node_id") == node
        return eid == node

    # ---------- 订阅鉴权 ----------

    async def authorize_subscribe(self, mac, dev, topic: str) -> bool:
        if _RE_SUB_WILDCARD.match(topic):
            home_id = _RE_SUB_WILDCARD.match(topic).group(1)
        else:
            m = _RE_SUB_TOPIC.match(topic)
            if m is None:
                return False
            home_id = m.group(1)
        try:
            return await run_in_threadpool(self._authorize_sync, dev.pk, home_id)
        except Exception:
            log.exception("订阅鉴权异常 mac=%s topic=%s", mac, topic)
            return False  # DB 异常 fail-closed

    @staticmethod
    def _authorize_sync(dev_id, home_id: str) -> bool:
        # 纯查询，绝不 resolve_home：鉴权路径创建绑定 = 让订阅者抢注
        # 别人家的 home_id。home 未绑定放行（先订阅后上报；命令定向
        # 投递保证收不到别人家的命令），已绑定只允许 hub 自己。
        with SessionLocal() as db:
            hub_id = service.lookup_home_hub(db, home_id)
            return hub_id is None or hub_id == dev_id

    # ---------- hub 生命周期 ----------

    def hub_online(self, mac, dev) -> None:
        self._online[mac] = dev.pk
        self._schedule(self._set_online(dev.pk, True))

    def hub_offline(self, mac) -> None:
        dev_id = self._online.pop(mac, None)
        if dev_id is not None:
            self._schedule(self._set_online(dev_id, False))

    async def _set_online(self, dev_id, online: bool) -> None:
        try:
            await run_in_threadpool(self._set_online_sync, dev_id, online)
        except Exception:
            log.exception("更新 hub 在线状态失败 dev=%s online=%s", dev_id, online)

    @staticmethod
    def _set_online_sync(dev_id, online: bool) -> None:
        with SessionLocal() as db:
            service.set_hub_online(db, dev_id, online)

    # ---------- 下发调度 ----------

    def hub_subscribed(self, mac, dev) -> None:
        self._schedule(self._resync_queue(mac, dev.pk))

    async def _resync_queue(self, mac, dev_id) -> None:
        try:
            cids = await run_in_threadpool(self._queued_sync, dev_id)
        except Exception:
            log.exception("查询待发队列失败 mac=%s", mac)
            return
        for cid in cids or []:
            await self._dispatch(cid)

    @staticmethod
    def _queued_sync(dev_id) -> list[int]:
        with SessionLocal() as db:
            home = service.home_for_hub(db, dev_id)
            if home is None:
                return []
            return service.queued_commands(db, home.id)

    def dispatch_command(self, command_id: int) -> None:
        loop = self._loop
        if loop is None:
            log.warning("事件循环未 attach，命令保持排队 command_id=%s", command_id)
            return
        try:
            loop.call_soon_threadsafe(
                lambda: loop.create_task(self._dispatch(command_id))
            )
        except RuntimeError:
            log.warning("事件循环已关闭，命令保持排队 command_id=%s", command_id)

    async def _dispatch(self, command_id: int) -> None:
        try:
            info = await run_in_threadpool(self._prepare_sync, command_id)
        except Exception:
            log.exception("准备下发失败 command_id=%s", command_id)
            return
        if not info:
            return
        hub_id = info.get("hub_device_id")
        mac = self._mac_for(hub_id)
        if mac is None:
            return  # hub 离线，保持 queued
        publish = self._publish
        if publish is None:
            log.warning("publish_to_mac 未注入 command_id=%s", command_id)
            return
        try:
            payload = json.dumps(info.get("payload"), ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            log.exception("payload 序列化失败 command_id=%s", command_id)
            return
        try:
            ok = publish(mac, info.get("topic"), payload)
        except Exception:
            log.exception("定向投递失败 command_id=%s mac=%s", command_id, mac)
            return
        if not ok:
            return  # 投递失败，保持 queued 等重试
        try:
            await run_in_threadpool(self._mark_sent_sync, command_id)
        except Exception:
            log.exception("标记已发送失败 command_id=%s", command_id)

    def _mac_for(self, dev_id) -> str | None:
        for mac, did in self._online.items():
            if did == dev_id:
                return mac
        return None

    @staticmethod
    def _prepare_sync(command_id: int):
        with SessionLocal() as db:
            return service.prepare_dispatch(db, command_id)

    @staticmethod
    def _mark_sent_sync(command_id: int) -> None:
        with SessionLocal() as db:
            service.mark_sent(db, command_id)