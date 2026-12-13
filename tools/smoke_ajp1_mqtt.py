"""AJP1 MQTT 事件层冒烟：模拟网关上送/下行/ACL/去重 + 反向变异。

覆盖（与 docs/设计-AJP1-MQTT事件层.md 一一对应）
------------------------------------------------
1. 网关鉴权连接（HMAC 凭据，与固件同形态）+ 订阅命令主题（通配符 +）。
2. 注册表快照 hub/devices → 家属 API 能看到设备（事件产生之前）。
3. 跌倒事件 QoS 1 上送 → PUBACK 在落库后 → API 可查；同 event_id 重发
   不重复落库（去重）。
4. 网关事件 31（hub/event）落库。
5. 家属 API 下发 light_set → 网关收到定向下行 → command_result 回执
   → 命令状态 acked。
6. ACL：另一家的网关往本家 home 主题发事件（ack 丢弃、不落库）、
   订本家命令主题被拒（0x80）；跨用户 API 访问 404。
7. 毒丸：坏 JSON / node 不匹配 → ack 丢弃且连接存活，后续合法事件照常。
8. 双连接（③c）：同 mac 语音连接（GID-elder@@@）与 AJP1 连接
   （GID-elder-ajp1@@@）并存不互踢；命令只到 AJP1 连接、语音连接
   只收 devices/p2p hello 且 ping 正常；AJP1 断开 hub 离线而语音
   连接仍在；语音连接订 elder/ 主题被拒（0x80）。
9. OTA 凭据下发：已绑定设备拿到 ajp1_mqtt 段（client_id/口令与
   broker 同源）；只开 AJP1（ELDER_MQTT_PORT=0）时 OTA 有
   ajp1_mqtt 段（endpoint :1883）但**没有** mqtt 段——存量设备
   不会被切语音通道。hub/status online:false 置离线、true 置在线。

反向变异（防假绿，本脚本自己跑）
--------------------------------
M1 去重判据失效（ingest_event 的 uid 查重改 False）→ 第 3 组去重断言变红。
M2 ACL 判据失效（resolve_home 的 hub 不匹配改 False）→ 第 6 组 ACL 断言变红。
变异子进程用 import hook 在内存里改写 app/ajp1/service.py，不落盘；
各自用 +100 的 HTTP/MQTT 口，不与父进程抢端口。跳过变异：--no-mutation。

用法::

    python tools/smoke_ajp1_mqtt.py [--port 8140] [--no-mutation]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "server"
sys.path.insert(0, str(ROOT / "tools"))
from smoke_ports import guard_port, release_port, resolve_port  # noqa: E402

HTTP_PORT = resolve_port("smoke_ajp1_mqtt")
MQTT_PORT = int(os.environ.get("SMOKE_AJP1_MQTT_PORT", "18184"))
JWT_SECRET = "smoke-ajp1-secret-0123456789abcdef"

HOME_ID = "a1" * 16                 # 32 位小写 hex
NODE_RADAR = "246f28abcdef"
NODE_MEDBOX = "246f28abcde0"
MAC_HUB1 = "aabbccddee01"           # 本家网关
MAC_HUB2 = "aabbccddee02"           # 另一家的网关（ACL 攻击者）

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail and not ok else ""))


# ================================================================ 变异
MUTATIONS: dict[str, tuple[str, str, str, list[str]]] = {
    # mid: (源文件相对 server/, 锚点, 替换, 要求变红的断言名)
    "M1": (
        # 去重有两层（uid 查重 + 唯一约束），只关查重仍被唯一约束兜住；
        # 变异必须打坏事件身份本身：uid 每次不同 → 重发落第二行。
        "app/ajp1/registry.py",
        '    return f"{home_id}:{node_id}:{key_epoch:04x}{boot:04x}{seq:08x}"',
        '    return f"{home_id}:{node_id}:{key_epoch:04x}{boot:04x}{seq:08x}:'
        '{__import__(chr(116)+chr(105)+chr(109)+chr(101)).time_ns()}"  # 变异：uid 不稳定',
        ["第 3 条 ★ 同 event_id 重发不重复落库（去重）"],
    ),
    "M2": (
        "app/ajp1/service.py",
        "        if home.hub_device_id != dev_id:",
        "        if False:  # 变异：ACL 失效",
        ["第 6 条 ★ 别人家网关往本家主题发事件不落库（ACL）"],
    ),
}


def _install_mutation_hook(mid: str) -> None:
    import importlib.abc
    import importlib.util

    rel, old, new, _required = MUTATIONS[mid]
    src = SERVER / rel
    original = src.read_text(encoding="utf-8")
    if original.count(old) != 1:
        raise SystemExit(
            f"变异 {mid} 锚点没找到或不唯一（{original.count(old)} 处）：{old!r}\n"
            "护栏可能已被改名/重构，变异自检无从谈起 —— 请更新 MUTATIONS。")
    mutated = original.replace(old, new, 1)
    fullname = "app." + rel[len("app/"):-len(".py")].replace("/", ".")

    class _Loader(importlib.abc.Loader):
        def create_module(self, spec):  # noqa: D102
            return None

        def exec_module(self, module) -> None:  # noqa: D102
            exec(compile(mutated, str(src), "exec"), module.__dict__)

    class _Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):  # noqa: D102
            if name != fullname:
                return None
            return importlib.util.spec_from_loader(name, _Loader())

    sys.meta_path.insert(0, _Finder())
    print(f"[mutate] {mid} 已注入（仅本进程内存）：{old.strip()[:60]!r}")


# ================================================================ 起服务
def start_server() -> object:
    """后台线程跑 app。环境变量必须在 import app.* 之前设好。"""
    db = Path(tempfile.gettempdir()) / f"elder_smoke_ajp1_{os.getpid()}.db"
    if db.exists():
        db.unlink()
    os.environ["ELDER_DB"] = f"sqlite:///{db.as_posix()}"
    os.environ["ELDER_JWT_SECRET"] = JWT_SECRET
    os.environ["ELDER_SCHEDULER_INTERVAL"] = "3600"
    os.environ["ELDER_AJP1_MQTT"] = "1"
    os.environ["ELDER_MQTT_PORT"] = str(MQTT_PORT)
    os.environ["ELDER_MQTT_UDP_PORT"] = str(MQTT_PORT + 1000)
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        os.environ.pop(k, None)

    sys.path.insert(0, str(SERVER))
    import threading

    import uvicorn
    from app.main import app

    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=HTTP_PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    return server


def wait_ready(timeout: float = 60.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{HTTP_PORT}/api/health", timeout=2):
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    return False


def seed() -> dict:
    """直连 DB 播种：两个家庭各一台已绑定网关。返回 user token 等。"""
    from app import models
    from app.db import SessionLocal
    from app.security import hash_password, issue_user_token

    with SessionLocal() as db:
        u1 = models.User(username="ajp1_mom", password_hash=hash_password("x"))
        u2 = models.User(username="ajp1_other", password_hash=hash_password("x"))
        db.add_all([u1, u2])
        db.flush()
        d1 = models.Device(device_id=MAC_HUB1, name="客厅音箱", owner_id=u1.id)
        d2 = models.Device(device_id=MAC_HUB2, name="别人家音箱", owner_id=u2.id)
        db.add_all([d1, d2])
        db.commit()
        return {
            "token1": issue_user_token(u1.id, u1.username),
            "token2": issue_user_token(u2.id, u2.username),
            "user1": u1.id,
        }


def api(method: str, path: str, token: str, body: dict | None = None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{HTTP_PORT}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


# ================================================================ 假网关
def _enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _packet(head: int, body: bytes = b"") -> bytes:
    return bytes([head]) + _enc_len(len(body)) + body


def _lp(text: str) -> bytes:
    raw = text.encode()
    return struct.pack(">H", len(raw)) + raw


class FakeHub:
    """最小 MQTT 3.1.1 客户端，只实现网关固件用的那部分。

    role="ajp1" 用 AJP1 独立连接 client_id（GID-elder-ajp1@@@），
    role="voice" 用语音连接 client_id（GID-elder@@@）——双连接靠
    前缀分角色，口令 HMAC 绑 client_id 全串，两者不可互用。
    """

    def __init__(self, mac: str, role: str = "ajp1") -> None:
        self.mac = mac
        self.role = role
        self.sock = socket.create_connection(("127.0.0.1", MQTT_PORT), timeout=10)
        self.buf = b""
        self.inbox: list[tuple[str, bytes]] = []   # 收到的下行 publish
        self._pid = 0

    def _next_pid(self) -> int:
        self._pid += 1
        return self._pid

    def connect(self) -> int:
        tag = "elder-ajp1" if self.role == "ajp1" else "elder"
        client_id = f"GID-{tag}@@@{self.mac}@@@{self.mac}"
        username = base64.b64encode(b'{"ip":"unknown"}').decode()
        key = hashlib.sha256(
            b"elder-mqtt-signature-v1|" + JWT_SECRET.encode()).digest()
        password = base64.b64encode(hmac.new(
            key, (client_id + "|" + username).encode(),
            hashlib.sha256).digest()).decode()
        var = _lp("MQTT") + bytes([4, 0xC2]) + struct.pack(">H", 240)
        payload = _lp(client_id) + _lp(username) + _lp(password)
        self.sock.sendall(_packet(0x10, var + payload))
        head, body = self._read_packet()
        assert head & 0xF0 == 0x20, f"期望 CONNACK，得到 {head:#x}"
        return body[1]

    def subscribe(self, topic: str) -> int:
        pid = self._next_pid()
        self.sock.sendall(_packet(0x82, struct.pack(">H", pid) + _lp(topic) + b"\x00"))
        while True:
            head, body = self._read_packet()
            if head & 0xF0 == 0x90:      # SUBACK
                return body[2]
            self._stash(head, body)

    def publish_qos1(self, topic: str, payload: bytes) -> bool:
        """发 QoS1 并等 PUBACK；期间的下行 publish 先入 inbox。"""
        pid = self._next_pid()
        self.sock.sendall(_packet(
            0x32, _lp(topic) + struct.pack(">H", pid) + payload))
        deadline = time.time() + 10
        while time.time() < deadline:
            head, body = self._read_packet(timeout=max(0.1, deadline - time.time()))
            if head & 0xF0 == 0x40:      # PUBACK
                return struct.unpack_from(">H", body, 0)[0] == pid
            self._stash(head, body)
        return False

    def wait_downlink(self, timeout: float = 10.0) -> tuple[str, bytes] | None:
        """等一条 elder/ 下行；语音 hello（devices/p2p）不是 AJP1 下行，跳过。"""
        return self.wait_topic("elder/", timeout)

    def wait_topic(self, prefix: str,
                   timeout: float = 10.0) -> tuple[str, bytes] | None:
        """等一条指定前缀的下行 publish；其余下行留在 inbox。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for i, (topic, payload) in enumerate(self.inbox):
                if topic.startswith(prefix):
                    return self.inbox.pop(i)
            try:
                head, body = self._read_packet(
                    timeout=max(0.1, deadline - time.time()))
            except (TimeoutError, socket.timeout):
                return None
            self._stash(head, body)
        return None

    def drain(self, timeout: float = 1.0) -> list[tuple[str, bytes]]:
        """收一段时间内到达的全部下行（断言「不该收到」用）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                head, body = self._read_packet(
                    timeout=max(0.1, deadline - time.time()))
            except (TimeoutError, socket.timeout):
                break
            self._stash(head, body)
        out, self.inbox = self.inbox, []
        return out

    def ping(self, timeout: float = 5.0) -> bool:
        """PINGREQ → 期望 PINGRESP；期间下行入 inbox。连接存活判据。"""
        self.sock.sendall(_packet(0xC0))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                head, body = self._read_packet(
                    timeout=max(0.1, deadline - time.time()))
            except (TimeoutError, socket.timeout, ConnectionError):
                return False
            if head & 0xF0 == 0xD0:
                return True
            self._stash(head, body)
        return False

    def _stash(self, head: int, body: bytes) -> None:
        if head & 0xF0 != 0x30:
            return
        tlen = struct.unpack_from(">H", body, 0)[0]
        topic = body[2:2 + tlen].decode()
        off = 2 + tlen
        if (head >> 1) & 0x03:
            off += 2
        self.inbox.append((topic, body[off:]))

    def _read_packet(self, timeout: float = 10.0) -> tuple[int, bytes]:
        self.sock.settimeout(timeout)
        while len(self.buf) < 2:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("broker 关闭连接")
            self.buf += chunk
        head = self.buf[0]
        # 变长剩余长度
        mult, length, idx = 1, 0, 1
        while True:
            while len(self.buf) <= idx:
                self.buf += self.sock.recv(4096)
            b = self.buf[idx]
            idx += 1
            length += (b & 0x7F) * mult
            mult *= 128
            if not b & 0x80:
                break
        while len(self.buf) < idx + length:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("broker 关闭连接")
            self.buf += chunk
        body = self.buf[idx:idx + length]
        self.buf = self.buf[idx + length:]
        return head, body

    def close(self) -> None:
        try:
            self.sock.sendall(_packet(0xE0))
            self.sock.close()
        except OSError:
            pass


# ================================================================ 断言主体
def run_checks() -> None:
    seeded = seed()
    tok1, tok2 = seeded["token1"], seeded["token2"]
    home_topic = f"elder/{HOME_ID}"

    hub = FakeHub(MAC_HUB1)
    code = hub.connect()
    check("第 1 条 网关鉴权连接 CONNACK=0", code == 0, f"code={code}")
    granted = hub.subscribe(f"{home_topic}/device/+/command")
    check("第 1 条 订阅命令通配主题 granted=0", granted == 0, f"granted={granted:#x}")

    # ---- 注册表快照 ----
    snapshot = {"v": 1, "devices": [
        {"node_id": NODE_RADAR, "device_type": 0, "name": "卫生间雷达",
         "room": 2, "pairing_level": 1, "battery": 90, "online": True},
        {"node_id": NODE_MEDBOX, "device_type": 4, "name": "药箱",
         "room": 0, "pairing_level": 1, "battery": 75, "online": True},
    ]}
    ok = hub.publish_qos1(f"{home_topic}/hub/devices",
                          json.dumps(snapshot).encode())
    check("第 2 条 注册表快照 publish 收到 PUBACK", ok)
    status, body = api("GET", "/api/ajp1/devices", tok1)
    devs = {d["node_id"]: d for d in body.get("devices", [])}
    check("第 2 条 API 能看到快照里的两台设备",
          status == 200 and set(devs) == {NODE_RADAR, NODE_MEDBOX},
          f"status={status} devs={list(devs)}")
    radar_pk = devs.get(NODE_RADAR, {}).get("id")

    # ---- 跌倒事件 + 去重 ----
    fall = {"v": 1,
            "event_id": {"node_id": NODE_RADAR, "key_epoch": 0, "boot": 3, "seq": 42},
            "event": 3, "name": "fall_confirmed", "level": 3,
            "ts": int(time.time()), "data": {"room": "bathroom", "conf": 92},
            "cap": {"battery": 88}}
    ok = hub.publish_qos1(f"{home_topic}/device/{NODE_RADAR}/event",
                          json.dumps(fall).encode())
    check("第 3 条 跌倒事件 publish 收到 PUBACK（落库后 ack）", ok)
    status, body = api("GET", "/api/ajp1/events?level=3", tok1)
    falls = [e for e in body.get("events", []) if e["event_no"] == 3]
    check("第 3 条 API 可查跌倒事件且 level=3",
          status == 200 and len(falls) == 1, f"falls={len(falls)}")
    hub.publish_qos1(f"{home_topic}/device/{NODE_RADAR}/event",
                     json.dumps(fall).encode())
    status, body = api("GET", "/api/ajp1/events?level=3", tok1)
    falls = [e for e in body.get("events", []) if e["event_no"] == 3]
    check("第 3 条 ★ 同 event_id 重发不重复落库（去重）",
          len(falls) == 1, f"falls={len(falls)}")

    # ---- 网关事件 31 ----
    gw31 = {"v": 1, "event": 31, "name": "pair_attempt_blocked", "level": 1,
            "ts": int(time.time()),
            "data": {"link_mac": "aabbccddeeff", "level": 2,
                     "until": int(time.time()) + 600}}
    ok = hub.publish_qos1(f"{home_topic}/hub/event", json.dumps(gw31).encode())
    status, body = api("GET", "/api/ajp1/events", tok1)
    has31 = any(e["event_no"] == 31 for e in body.get("events", []))
    check("第 4 条 网关事件 31 落库", ok and has31)

    # ---- 命令下行 + 回执 ----
    status, cmd = api("POST", "/api/ajp1/commands", tok1,
                      {"device_id": radar_pk, "command": 64,
                       "data": {"state": 1, "bri": 200}})
    check("第 5 条 API 创建命令 201 queued",
          status == 201 and cmd.get("state") == "queued",
          f"status={status} cmd={cmd}")
    down = hub.wait_downlink()
    down_obj = json.loads(down[1]) if down else {}
    check("第 5 条 网关收到定向下行命令",
          bool(down) and down[0] == f"{home_topic}/device/{NODE_RADAR}/command"
          and down_obj.get("command_id") == cmd.get("id")
          and down_obj.get("command") == 64,
          f"down={down}")
    result_ev = {"v": 1,
                 "event_id": {"node_id": NODE_RADAR, "key_epoch": 0,
                              "boot": 3, "seq": 43},
                 "event": 27, "name": "command_result", "level": 0,
                 "ts": int(time.time()),
                 "data": {"correlation": "00070000002a", "status": 0,
                          "command_id": cmd.get("id")}}
    hub.publish_qos1(f"{home_topic}/device/{NODE_RADAR}/event",
                     json.dumps(result_ev).encode())
    # 回执对账在事件落库事务内同步完成，稍等 API 可见
    state = ""
    for _ in range(20):
        status, body = api("GET", f"/api/ajp1/commands/{cmd.get('id')}", tok1)
        state = body.get("state", "")
        if state == "acked":
            break
        time.sleep(0.25)
    check("第 5 条 command_result 回执后命令 acked", state == "acked",
          f"state={state}")

    # ---- ACL：另一家的网关 ----
    _, before = api("GET", "/api/ajp1/events?limit=200", tok1)
    n_before = len(before.get("events", []))
    evil = FakeHub(MAC_HUB2)
    evil.connect()
    granted = evil.subscribe(f"{home_topic}/device/+/command")
    check("第 6 条 别人家网关订本家命令主题被拒（0x80）",
          granted == 0x80, f"granted={granted:#x}")
    forged = dict(fall)
    forged["event_id"] = {"node_id": NODE_RADAR, "key_epoch": 0,
                          "boot": 3, "seq": 999}
    evil.publish_qos1(f"{home_topic}/device/{NODE_RADAR}/event",
                      json.dumps(forged).encode())
    _, after = api("GET", "/api/ajp1/events?limit=200", tok1)
    check("第 6 条 ★ 别人家网关往本家主题发事件不落库（ACL）",
          len(after.get("events", [])) == n_before,
          f"before={n_before} after={len(after.get('events', []))}")
    evil.close()

    # 跨用户 API
    status, homes = api("GET", "/api/ajp1/homes", tok1)
    home_pk = homes["homes"][0]["id"] if homes.get("homes") else -1
    s1, _ = api("GET", f"/api/ajp1/devices?home_id={home_pk}", tok2)
    s2, _ = api("GET", f"/api/ajp1/events?home_id={home_pk}", tok2)
    check("第 6 条 跨用户 API 访问 404", s1 == 404 and s2 == 404,
          f"s1={s1} s2={s2}")

    # ---- 毒丸 ----
    hub.publish_qos1(f"{home_topic}/device/{NODE_RADAR}/event", b"not json")
    mismatch = dict(fall)
    mismatch["event_id"] = {"node_id": NODE_MEDBOX, "key_epoch": 0,
                            "boot": 3, "seq": 1000}
    hub.publish_qos1(f"{home_topic}/device/{NODE_RADAR}/event",
                     json.dumps(mismatch).encode())
    taken = {"v": 1,
             "event_id": {"node_id": NODE_MEDBOX, "key_epoch": 0,
                          "boot": 1, "seq": 7},
             "event": 14, "name": "taken", "level": 0,
             "ts": int(time.time()), "data": {"slot": 1}}
    ok = hub.publish_qos1(f"{home_topic}/device/{NODE_MEDBOX}/event",
                          json.dumps(taken).encode())
    _, body = api("GET", "/api/ajp1/events?limit=200", tok1)
    evs = body.get("events", [])
    check("第 7 条 毒丸丢弃且连接存活（后续合法事件照常落库）",
          ok and any(e["event_no"] == 14 for e in evs)
          and not any(e["event_no"] == 3 and
                      e["payload"].get("event_id", {}).get("seq") == 1000
                      for e in evs))

    def hub_online() -> bool:
        _, body = api("GET", "/api/ajp1/homes", tok1)
        homes = body.get("homes", [])
        return bool(homes and homes[0].get("hub_online"))

    # ---- hub/status 在线语义 ----
    hub.publish_qos1(f"{home_topic}/hub/status",
                     json.dumps({"v": 1, "online": False}).encode())
    check("第 9 条 hub/status online:false 置 hub 离线", not hub_online())
    hub.publish_qos1(f"{home_topic}/hub/status",
                     json.dumps({"v": 1, "online": True,
                                 "caps": {"max_devices": 32}}).encode())
    check("第 9 条 hub/status online:true 置 hub 在线", hub_online())

    # ---- 双连接：同 mac 语音 + AJP1 并存 ----
    voice = FakeHub(MAC_HUB1, role="voice")
    vcode = voice.connect()
    hello = voice.wait_topic("devices/p2p/", timeout=10)
    check("第 8 条 ★ 同 mac 双连接并存（语音 CONNACK=0 且收到 hello，"
          "AJP1 连接未被顶掉）",
          vcode == 0 and hello is not None and hub.ping(),
          f"vcode={vcode} hello={bool(hello)}")
    granted = voice.subscribe(f"{home_topic}/device/+/command")
    check("第 8 条 语音连接订 elder/ 命令主题被拒（0x80）",
          granted == 0x80, f"granted={granted:#x}")
    status, cmd2 = api("POST", "/api/ajp1/commands", tok1,
                       {"device_id": radar_pk, "command": 64,
                        "data": {"state": 0}})
    down2 = hub.wait_downlink()
    voice_got = voice.drain(timeout=1.0)
    check("第 8 条 ★ 命令只到 AJP1 连接（语音连接无 elder/ 下行）",
          status == 201 and bool(down2)
          and json.loads(down2[1]).get("command_id") == cmd2.get("id")
          and not any(t.startswith("elder/") for t, _ in voice_got),
          f"down2={bool(down2)} voice_got={[t for t, _ in voice_got]}")
    check("第 8 条 语音连接不受 AJP1 流量影响（ping 正常）", voice.ping())
    hub.close()                      # 只断 AJP1 连接
    offline = False
    for _ in range(20):
        if not hub_online():
            offline = True
            break
        time.sleep(0.25)
    check("第 8 条 ★ AJP1 断开 hub 离线而语音连接仍在",
          offline and voice.ping(), f"offline={offline}")
    voice.close()

    # ---- OTA ajp1_mqtt 段下发 ----
    def ota(mac: str) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{HTTP_PORT}/api/voice/ota", data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json", "Device-Id": mac,
                     "Client-Id": "smoke-ajp1", "Activation-Version": "1"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    bound = ota(MAC_HUB1)
    sec = bound.get("ajp1_mqtt") or {}
    expect_cid = f"GID-elder-ajp1@@@{MAC_HUB1}@@@{MAC_HUB1}"
    key = hashlib.sha256(
        b"elder-mqtt-signature-v1|" + JWT_SECRET.encode()).digest()
    expect_pw = base64.b64encode(hmac.new(
        key, (expect_cid + "|" + sec.get("username", "")).encode(),
        hashlib.sha256).digest()).decode()
    check("第 9 条 ★ OTA 下发 ajp1_mqtt 段（client_id/口令与 broker 同源）",
          sec.get("client_id") == expect_cid
          and sec.get("password") == expect_pw
          and sec.get("endpoint", "").endswith(f":{MQTT_PORT}"),
          f"sec={ {k: sec.get(k) for k in ('endpoint', 'client_id')} }")
    # 只开 AJP1：monkeypatch 进程内 config（服务与本脚本同进程），
    # OTA 必须有 ajp1_mqtt（:1883）而没有 mqtt——存量不切语音通道。
    from app import config as app_config
    saved_port = app_config.MQTT_PORT
    try:
        app_config.MQTT_PORT = 0
        ajp1_only = ota(MAC_HUB1)
    finally:
        app_config.MQTT_PORT = saved_port
    check("第 9 条 ★ 只开 AJP1 时 OTA 有 ajp1_mqtt(:1883) 无 mqtt 段",
          "mqtt" not in ajp1_only
          and (ajp1_only.get("ajp1_mqtt") or {}).get(
              "endpoint", "").endswith(":1883"),
          f"keys={sorted(ajp1_only)} "
          f"endpoint={(ajp1_only.get('ajp1_mqtt') or {}).get('endpoint')}")
    unbound = ota("aabbccddee99")    # 未绑定 MAC（不存在的设备）
    check("第 9 条 未绑定设备 OTA 不带 ajp1_mqtt 段",
          "ajp1_mqtt" not in unbound, f"keys={sorted(unbound)}")

    # ---- 角色门控：通道没开不许连（存量 NVS 旧凭据带不进没开的通道）----
    try:
        app_config.MQTT_PORT = 0     # 模拟只开 AJP1 的 broker
        v2 = FakeHub(MAC_HUB1, role="voice")
        vcode2 = v2.connect()
        v2.close()
        a2 = FakeHub(MAC_HUB1, role="ajp1")
        acode2 = a2.connect()
        a2.close()
    finally:
        app_config.MQTT_PORT = saved_port
    check("第 8 条 只开 AJP1 时语音角色拒连(0x05)、AJP1 角色正常",
          vcode2 == 0x05 and acode2 == 0, f"voice={vcode2:#x} ajp1={acode2:#x}")
    from app import voice as voice_mod
    transports = voice_mod._transports
    saved_handler = transports.ajp1_handler
    try:
        transports.ajp1_handler = None   # 模拟 AJP1 未启用
        a3 = FakeHub(MAC_HUB1, role="ajp1")
        acode3 = a3.connect()
        a3.close()
    finally:
        transports.ajp1_handler = saved_handler
    check("第 8 条 AJP1 未启用时 AJP1 角色拒连(0x05)",
          acode3 == 0x05, f"ajp1={acode3:#x}")


def run_mutations() -> bool:
    """每条变异起一个子进程，要求指定断言变红。"""
    all_ok = True
    for i, (mid, (_rel, _old, _new, required)) in enumerate(MUTATIONS.items()):
        env = dict(os.environ)
        env["SMOKE_AJP1_MQTT_PORT"] = str(MQTT_PORT + 100 + i)
        try:
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()),
                 str(HTTP_PORT + 100 + i), "--no-mutation",
                 "--mutation", mid],
                capture_output=True, text=True, timeout=300, env=env)
            out = proc.stdout + proc.stderr
        except subprocess.TimeoutExpired:
            out = ""
            proc = None
        red = [name for name in required
               if f"[FAIL] {name}" in out]
        ok = proc is not None and proc.returncode != 0 and len(red) == len(required)
        check(f"变异 {mid} 必须变红（{required[0]}）", ok,
              f"exit={getattr(proc, 'returncode', 'timeout')} red={red}")
        all_ok = all_ok and ok
    return all_ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("port", nargs="?", type=int, default=None)
    ap.add_argument("--no-mutation", action="store_true")
    ap.add_argument("--mutation", default=None)
    args = ap.parse_args()
    if args.mutation:
        _install_mutation_hook(args.mutation)

    hold, hint = guard_port(HTTP_PORT)
    if hold is None:
        print(f"端口 {HTTP_PORT} 被占用：{hint}")
        return 2
    release_port(hold, HTTP_PORT)

    start_server()
    if not wait_ready():
        print("服务未就绪")
        return 2
    run_checks()

    failed = [n for n, ok, _d in results if not ok]
    print(f"\n通过 {len(results) - len(failed)}/{len(results)}")
    if failed:
        print("失败断言：", failed)
        return 1
    if not args.no_mutation and not args.mutation:
        if not run_mutations():
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
