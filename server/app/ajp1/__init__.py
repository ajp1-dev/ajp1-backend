"""AJP1 适老化设备统一后端：MQTT 事件层与设备注册表。

设计见 docs/设计-AJP1-MQTT事件层.md。模块分工：
- registry：事件/命令注册表与 payload 校验（单一真源）；
- service：同步 DB 逻辑（绑定、落库去重、注册表对账、命令对账）；
- handler：broker 编排层（主题解析、限速、ACL、PUBACK 时机、命令调度）。

启用开关 ELDER_AJP1_MQTT（默认关）。handler 单例由 start_transports
在 broker 启动时注入；未启用时 get_handler() 返回 None，家属 API 的
命令下发只落库排队、不投递（网关上线订阅后补发）。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .handler import Ajp1Handler

log = logging.getLogger("elder.ajp1")

_handler: Ajp1Handler | None = None


def get_handler() -> Ajp1Handler | None:
    """当前进程的 AJP1 handler；未启用/未启动返回 None。"""
    return _handler


def attach_handler(server: Any) -> Ajp1Handler:
    """把 handler 注入 broker 并绑定事件循环与定向投递函数。

    在事件循环线程调用（start_transports）。重复调用复用同一单例，
    只刷新 loop 与 publish 绑定（冒烟脚本重启服务时靠这个）。
    """
    global _handler
    if _handler is None:
        _handler = Ajp1Handler()
    _handler.attach(asyncio.get_running_loop(), server.publish_to_mac)
    server.ajp1_handler = _handler
    log.info("AJP1 事件层已启用（elder/ 主题）")
    return _handler
