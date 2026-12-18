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
10. AJP1 强制 TLS（第二批）：主进程以
    ELDER_AJP1_MQTT_ALLOW_PLAINTEXT=1 跑（放行路径，上面 1-9 组
    的明文 AJP1 连接即此路径）；关掉放行后明文 AJP1 拒连
    （0x05）、语音明文不受影响、OTA 不下发 ajp1_mqtt 段。
    TLS 全流程在子进程里跑（--tls-child，自签证书、未放行
    明文）：明文 AJP1 拒连、TLS AJP1 连接/订阅/快照/事件/
    命令下行全通、语音明文与语音 TLS 都不受影响、OTA 段
    tls=true + TLS 主机/端口且无关闭校验字段。子进程断言由
    父进程逐条核对 [OK] 行（防子进程假绿）。

反向变异（防假绿，本脚本自己跑）
--------------------------------
M1 去重判据失效（ingest_event 的 uid 查重改 False）→ 第 3 组去重断言变红。
M2 ACL 判据失效（resolve_home 的 hub 不匹配改 False）→ 第 6 组 ACL 断言变红。
M3 AJP1 明文拒连门控失效 → 第 10 组明文拒连断言变红。
M4 危险命令二次确认门控失效 → 第 11 组二次确认断言变红。
11. 危险命令分级（评估表 #19/#20）：非 owner 发 cancel 404、
    缺二次确认/reason 422、cancel 目标设备不符/事件不存在
    422、白名单外字段与越界 bri 422、owner/admin 带确认
    201、审计落库（accepted/rejected/角色/目标级别）、
    危险命令限速 429、普通命令不受影响。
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
import ipaddress
import json
import os
import socket
import ssl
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
TLS_PORT = int(os.environ.get("SMOKE_AJP1_TLS_PORT", str(MQTT_PORT + 2000)))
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
    "M4": (
        "app/routers/ajp1.py",
        "        if payload.confirm is not True or not reason or len(reason) > 200:",
        "        if False:  # 变异：危险命令二次确认失效",
        ["第 11 条 ★ 危险命令缺二次确认被拒(422)"],
    ),
    "M3": (
        "app/voice/mqtt_udp.py",
        "                    and not config.AJP1_MQTT_ALLOW_PLAINTEXT):",
        "                    and False):  # 变异：AJP1 明文拒连失效",
        ["第 10 条 ★ 未放行时明文 AJP1 拒连(0x05)"],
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
def start_server(tls: bool = False) -> object:
    """后台线程跑 app。环境变量必须在 import app.* 之前设好。

    tls=False（主进程）：明文放行开、无 TLS 配置——1-9 组与
    第 10 组的 monkeypatch 拒连检查在此形态跑。
    tls=True（--tls-child 子进程）：TLS 完整配置（证书路径由
    父进程经 SMOKE_TLS_CERT_FILE/SMOKE_TLS_KEY_FILE 传入）、
    明文**不**放行——生产形态。
    """
    db = Path(tempfile.gettempdir()) / f"elder_smoke_ajp1_{os.getpid()}.db"
    if db.exists():
        db.unlink()
    os.environ["ELDER_DB"] = f"sqlite:///{db.as_posix()}"
    os.environ["ELDER_JWT_SECRET"] = JWT_SECRET
    os.environ["ELDER_SCHEDULER_INTERVAL"] = "3600"
    os.environ["ELDER_AJP1_MQTT"] = "1"
    os.environ["ELDER_MQTT_PORT"] = str(MQTT_PORT)
    os.environ["ELDER_MQTT_UDP_PORT"] = str(MQTT_PORT + 1000)
    if tls:
        os.environ.pop("ELDER_AJP1_MQTT_ALLOW_PLAINTEXT", None)
        os.environ["ELDER_MQTT_TLS_PORT"] = str(TLS_PORT)
        os.environ["ELDER_MQTT_TLS_CERT_FILE"] = os.environ["SMOKE_TLS_CERT_FILE"]
        os.environ["ELDER_MQTT_TLS_KEY_FILE"] = os.environ["SMOKE_TLS_KEY_FILE"]
        os.environ["ELDER_MQTT_TLS_HOST"] = "127.0.0.1"
    else:
        os.environ["ELDER_AJP1_MQTT_ALLOW_PLAINTEXT"] = "1"
        for k in ("ELDER_MQTT_TLS_PORT", "ELDER_MQTT_TLS_CERT_FILE",
                  "ELDER_MQTT_TLS_KEY_FILE", "ELDER_MQTT_TLS_HOST"):
            os.environ.pop(k, None)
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
        u3 = models.User(username="ajp1_admin", password_hash=hash_password("x"),
                         is_admin=True)
        db.add_all([u1, u2, u3])
        db.flush()
        d1 = models.Device(device_id=MAC_HUB1, name="客厅音箱", owner_id=u1.id)
        d2 = models.Device(device_id=MAC_HUB2, name="别人家音箱", owner_id=u2.id)
        db.add_all([d1, d2])
        db.commit()
        return {
            "token1": issue_user_token(u1.id, u1.username),
            "token2": issue_user_token(u2.id, u2.username),
            "token_admin": issue_user_token(u3.id, u3.username),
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

    def __init__(self, mac: str, role: str = "ajp1",
                 use_tls: bool = False) -> None:
        self.mac = mac
        self.role = role
        raw = socket.create_connection(
            ("127.0.0.1", TLS_PORT if use_tls else MQTT_PORT), timeout=10)
        if use_tls:
            # 测试客户端用自签证书且不校验：这里测的是 broker 的
            # TLS 监听与角色门控；证书链+主机名校验是固件侧
            # esp_crt_bundle 的职责（主机决策测试 + 真机验收），
            # 冒烟不假装覆盖它。
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            raw = ctx.wrap_socket(raw, server_hostname="127.0.0.1")
        self.sock = raw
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
    tok_admin = seeded["token_admin"]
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
                       "data": {"state": 1, "bri": 80}})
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
    check("第 10 条 明文放行形态 OTA 段显式 tls=false + host/port，"
          "无关闭校验字段",
          sec.get("tls") is False
          and sec.get("port") == MQTT_PORT
          and bool(sec.get("host"))
          and not ({"verify", "insecure", "skip_verify", "tls_verify",
                    "allow_insecure"} & set(sec)),
          f"sec_keys={sorted(sec)} tls={sec.get('tls')!r}")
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
          and (ajp1_only.get("ajp1_mqtt") or {}).get("tls") is False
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

    # ---- AJP1 强制 TLS：关掉明文放行（生产默认形态，无 TLS 配置）----
    # broker 与 OTA 段都动态读 config 属性，monkeypatch 即切换形态。
    saved_allow = app_config.AJP1_MQTT_ALLOW_PLAINTEXT
    try:
        app_config.AJP1_MQTT_ALLOW_PLAINTEXT = False
        plain_ajp1 = FakeHub(MAC_HUB1, role="ajp1")
        pcode = plain_ajp1.connect()
        plain_ajp1.close()
        plain_voice = FakeHub(MAC_HUB1, role="voice")
        pvcode = plain_voice.connect()
        plain_voice.close()
        no_tls_ota = ota(MAC_HUB1)
    finally:
        app_config.AJP1_MQTT_ALLOW_PLAINTEXT = saved_allow
    check("第 10 条 ★ 未放行时明文 AJP1 拒连(0x05)",
          pcode == 0x05, f"ajp1={pcode:#x}")
    check("第 10 条 未放行时语音明文不受影响(CONNACK=0)",
          pvcode == 0, f"voice={pvcode:#x}")
    check("第 10 条 ★ TLS 未配置且未放行时 OTA 不下发 ajp1_mqtt 段",
          "ajp1_mqtt" not in no_tls_ota, f"keys={sorted(no_tls_ota)}")
    # 放行路径显式再验一次（1-9 组全程即此路径，这里点名断言）
    allow_hub = FakeHub(MAC_HUB1, role="ajp1")
    allow_code = allow_hub.connect()
    allow_hub.close()
    check("第 10 条 ALLOW_PLAINTEXT=1 放行明文 AJP1(CONNACK=0)",
          allow_code == 0, f"ajp1={allow_code:#x}")
    # ---- 危险命令分级授权（#19/#20）----
    # 此刻 hub 已断开：命令只排队不下发，正好验 AUTH_FAMILY
    # 离线只排队口径；fall 事件（seq=42, level=3）已落库。
    _, body = api("GET", "/api/ajp1/devices", tok1)
    devs = {d["node_id"]: d for d in body.get("devices", [])}
    radar_pk = devs.get(NODE_RADAR, {}).get("id")
    medbox_pk = devs.get(NODE_MEDBOX, {}).get("id")
    fall_eid = {"node_id": NODE_RADAR, "key_epoch": 0, "boot": 3,
                "seq": 42}
    cancel_data = {"event_id": fall_eid, "cancel_reason": 1}
    confirm = {"confirm": True, "reason": "已电话确认老人安全"}

    status, _ = api("POST", "/api/ajp1/commands", tok2,
                    {"device_id": radar_pk, "command": 67,
                     "data": cancel_data, **confirm})
    check("第 11 条 ★ 非 owner 发危险命令被拒(404)", status == 404,
          f"status={status}")
    # 只缺 confirm（reason 给足）：变异 M4 关掉确认门控时
    # 这条会一路放行到 201，断言必须变红（防假绿）。
    status, _ = api("POST", "/api/ajp1/commands", tok1,
                    {"device_id": radar_pk, "command": 67,
                     "data": cancel_data,
                     "reason": "已电话确认老人安全"})
    check("第 11 条 ★ 危险命令缺二次确认被拒(422)", status == 422,
          f"status={status}")
    status, _ = api("POST", "/api/ajp1/commands", tok1,
                    {"device_id": radar_pk, "command": 66,
                     "data": {}, "confirm": True})
    check("第 11 条 危险命令缺 reason 被拒(422)", status == 422,
          f"status={status}")
    status, _ = api("POST", "/api/ajp1/commands", tok1,
                    {"device_id": medbox_pk, "command": 67,
                     "data": cancel_data, **confirm})
    check("第 11 条 cancel 目标设备不符被拒(422)", status == 422,
          f"status={status}")
    status, _ = api("POST", "/api/ajp1/commands", tok1,
                    {"device_id": radar_pk, "command": 67,
                     "data": {"event_id": {**fall_eid, "seq": 424242},
                              "cancel_reason": 1}, **confirm})
    check("第 11 条 cancel 目标事件不存在被拒(422)", status == 422,
          f"status={status}")
    status, cmd = api("POST", "/api/ajp1/commands", tok1,
                      {"device_id": radar_pk, "command": 67,
                       "data": cancel_data, **confirm})
    check("第 11 条 owner 带确认 cancel L3 事件 201",
          status == 201 and cmd.get("state") == "queued",
          f"status={status} cmd={cmd}")
    status, _ = api("POST", "/api/ajp1/commands", tok1,
                    {"device_id": radar_pk, "command": 66,
                     "data": {}, **confirm})
    check("第 11 条 owner 带确认 sos_confirm 201", status == 201,
          f"status={status}")
    status, _ = api("POST", "/api/ajp1/commands", tok1,
                    {"device_id": radar_pk, "command": 69,
                     "data": {"epoch_new": 2}, **confirm})
    check("第 11 条 ★ rekey 夹带白名单外字段被拒(422)",
          status == 422, f"status={status}")
    status, _ = api("POST", "/api/ajp1/commands", tok1,
                    {"device_id": radar_pk, "command": 69,
                     "data": {}, **confirm})
    check("第 11 条 owner 带确认 rekey 201", status == 201,
          f"status={status}")
    status, _ = api("POST", "/api/ajp1/commands", tok_admin,
                    {"device_id": radar_pk, "command": 66,
                     "data": {}, **confirm})
    check("第 11 条 管理员带确认危险命令 201（须审计）",
          status == 201, f"status={status}")
    # 白名单：未知字段/越界一律 422，普通命令不受分级影响
    s_bri, _ = api("POST", "/api/ajp1/commands", tok1,
                   {"device_id": radar_pk, "command": 64,
                    "data": {"state": 1, "bri": 200}})
    s_unk, _ = api("POST", "/api/ajp1/commands", tok1,
                   {"device_id": radar_pk, "command": 70,
                    "data": {"state": 1, "force": 1}})
    s_slot, _ = api("POST", "/api/ajp1/commands", tok1,
                    {"device_id": medbox_pk, "command": 65,
                     "data": {"slot": 0, "mode": 1}})
    check("第 11 条 ★ 白名单外字段/越界 payload 被拒(422)",
          s_bri == 422 and s_unk == 422 and s_slot == 422,
          f"bri={s_bri} unk={s_unk} slot={s_slot}")
    s_sw, _ = api("POST", "/api/ajp1/commands", tok1,
                  {"device_id": radar_pk, "command": 70,
                   "data": {"state": 1}})
    s_q, _ = api("POST", "/api/ajp1/commands", tok1,
                 {"device_id": radar_pk, "command": 68, "data": {}})
    check("第 11 条 普通命令不受分级影响(201)",
          s_sw == 201 and s_q == 201, f"switch={s_sw} query={s_q}")
    # 审计落库：accepted/rejected/角色/目标级别/reason
    from app import models as app_models
    from app.db import SessionLocal
    with SessionLocal() as db:
        audits = db.query(app_models.Ajp1CommandAudit).all()
    accepted = [a for a in audits if a.result == "accepted"]
    rejected = [a for a in audits if a.result == "rejected"]
    cancel_ok = [a for a in accepted if a.command_no == 67]
    check("第 11 条 ★ 审计落库（危险命令 accepted/rejected 全记）",
          len(accepted) >= 4 and len(rejected) >= 5
          and any(a.actor_role == "admin" for a in accepted)
          and any(a.actor_role == "other" for a in rejected)
          and bool(cancel_ok)
          and cancel_ok[0].detail.get("target_level") == 3
          and cancel_ok[0].detail.get("auth_level") == "AUTH_FAMILY"
          and cancel_ok[0].reason == "已电话确认老人安全"
          and cancel_ok[0].command_pk is not None,
          f"accepted={len(accepted)} rejected={len(rejected)}")
    # 危险命令限速：把每分钟上限压到 1（本分钟已接受 3 条）
    from app.routers import ajp1 as ajp1_router
    saved_limit = ajp1_router.DANGEROUS_COMMANDS_PER_MINUTE
    try:
        ajp1_router.DANGEROUS_COMMANDS_PER_MINUTE = 1
        status, _ = api("POST", "/api/ajp1/commands", tok1,
                        {"device_id": radar_pk, "command": 66,
                         "data": {}, **confirm})
    finally:
        ajp1_router.DANGEROUS_COMMANDS_PER_MINUTE = saved_limit
    check("第 11 条 ★ 危险命令超限速被拒(429)", status == 429,
          f"status={status}")



# ================================================================ TLS 子进程
def run_tls_checks() -> None:
    """生产形态全流程：TLS 已配置、明文未放行（--tls-child）。"""
    seeded = seed()
    tok1 = seeded["token1"]
    home_topic = f"elder/{HOME_ID}"

    plain = FakeHub(MAC_HUB1, role="ajp1")
    pcode = plain.connect()
    plain.close()
    check("第 10 条 TLS 形态明文 AJP1 拒连(0x05)", pcode == 0x05,
          f"ajp1={pcode:#x}")

    hub = FakeHub(MAC_HUB1, role="ajp1", use_tls=True)
    code = hub.connect()
    check("第 10 条 TLS AJP1 鉴权连接 CONNACK=0", code == 0,
          f"code={code}")
    granted = hub.subscribe(f"{home_topic}/device/+/command")
    check("第 10 条 TLS 订阅命令通配主题 granted=0", granted == 0,
          f"granted={granted:#x}")
    snapshot = {"v": 1, "devices": [
        {"node_id": NODE_RADAR, "device_type": 0, "name": "卫生间雷达",
         "room": 2, "pairing_level": 1, "battery": 90, "online": True},
    ]}
    ok = hub.publish_qos1(f"{home_topic}/hub/devices",
                          json.dumps(snapshot).encode())
    status, body = api("GET", "/api/ajp1/devices", tok1)
    devs = {d["node_id"]: d for d in body.get("devices", [])}
    check("第 10 条 TLS 注册表快照落库（API 可见）",
          ok and status == 200 and NODE_RADAR in devs,
          f"ack={ok} status={status} devs={list(devs)}")
    fall = {"v": 1,
            "event_id": {"node_id": NODE_RADAR, "key_epoch": 0,
                         "boot": 1, "seq": 1},
            "event": 3, "name": "fall_confirmed", "level": 3,
            "ts": int(time.time()), "data": {"room": "bathroom",
                                             "conf": 92},
            "cap": {"battery": 88}}
    ok = hub.publish_qos1(f"{home_topic}/device/{NODE_RADAR}/event",
                          json.dumps(fall).encode())
    status, body = api("GET", "/api/ajp1/events?level=3", tok1)
    falls = [e for e in body.get("events", []) if e["event_no"] == 3]
    check("第 10 条 TLS 跌倒事件落库（PUBACK 后 API 可查）",
          ok and len(falls) == 1, f"ack={ok} falls={len(falls)}")
    radar_pk = devs.get(NODE_RADAR, {}).get("id")
    status, cmd = api("POST", "/api/ajp1/commands", tok1,
                      {"device_id": radar_pk, "command": 64,
                       "data": {"state": 1}})
    down = hub.wait_downlink()
    check("第 10 条 TLS 命令下行到达网关",
          status == 201 and bool(down)
          and json.loads(down[1]).get("command_id") == cmd.get("id"),
          f"status={status} down={bool(down)}")
    hub.close()

    voice = FakeHub(MAC_HUB1, role="voice")
    vcode = voice.connect()
    hello = voice.wait_topic("devices/p2p/", timeout=10)
    check("第 10 条 TLS 形态语音明文不受影响(CONNACK=0 且收到 hello)",
          vcode == 0 and hello is not None,
          f"voice={vcode:#x} hello={bool(hello)}")
    voice.close()
    voice_tls = FakeHub(MAC_HUB1, role="voice", use_tls=True)
    vtcode = voice_tls.connect()
    voice_tls.close()
    check("第 10 条 语音走 TLS 同样接受(CONNACK=0)", vtcode == 0,
          f"voice_tls={vtcode:#x}")

    req = urllib.request.Request(
        f"http://127.0.0.1:{HTTP_PORT}/api/voice/ota", data=b"{}",
        method="POST",
        headers={"Content-Type": "application/json",
                 "Device-Id": MAC_HUB1, "Client-Id": "smoke-ajp1-tls",
                 "Activation-Version": "1"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        bound = json.loads(resp.read().decode("utf-8"))
    sec = bound.get("ajp1_mqtt") or {}
    check("第 10 条 ★ TLS 形态 OTA 段 tls=true + TLS 主机/端口，"
          "无关闭校验字段",
          sec.get("tls") is True
          and sec.get("host") == "127.0.0.1"
          and sec.get("port") == TLS_PORT
          and sec.get("endpoint") == f"127.0.0.1:{TLS_PORT}"
          and not ({"verify", "insecure", "skip_verify", "tls_verify",
                    "allow_insecure"} & set(sec)),
          f"sec={ {k: sec.get(k) for k in ('endpoint', 'host', 'port', 'tls')} }")


def _make_self_signed() -> tuple[Path, Path]:
    """生成自签证书（SAN: IP 127.0.0.1 + DNS localhost）供 TLS 子进程。

    只证明 broker 能起 TLS 监听并完成握手；固件侧证书链校验
    需要受信 CA 证书，自签在真机上会被 cert bundle 拒绝——
    这正是生产必须配域名+受信 CA 的原因，冒烟不掩盖这一点。
    """
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(hours=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                x509.DNSName("localhost"),
            ]), critical=False)
            .sign(key, hashes.SHA256()))
    tmp = Path(tempfile.mkdtemp(prefix="elder_smoke_tls_"))
    cert_path = tmp / "cert.pem"
    key_path = tmp / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return cert_path, key_path


TLS_REQUIRED = [
    "第 10 条 TLS 形态明文 AJP1 拒连(0x05)",
    "第 10 条 TLS AJP1 鉴权连接 CONNACK=0",
    "第 10 条 TLS 跌倒事件落库（PUBACK 后 API 可查）",
    "第 10 条 TLS 命令下行到达网关",
    "第 10 条 TLS 形态语音明文不受影响(CONNACK=0 且收到 hello)",
    "第 10 条 ★ TLS 形态 OTA 段 tls=true + TLS 主机/端口，无关闭校验字段",
]


def run_tls_child() -> bool:
    """起 TLS 子进程并逐条核对它的 [OK] 行（防子进程假绿）。"""
    cert_path, key_path = _make_self_signed()
    env = dict(os.environ)
    env["SMOKE_AJP1_MQTT_PORT"] = str(MQTT_PORT + 200)
    env["SMOKE_AJP1_TLS_PORT"] = str(MQTT_PORT + 2200)
    env["SMOKE_TLS_CERT_FILE"] = str(cert_path)
    env["SMOKE_TLS_KEY_FILE"] = str(key_path)
    try:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()),
             str(HTTP_PORT + 200), "--no-mutation", "--tls-child"],
            capture_output=True, text=True, timeout=300, env=env)
        out = proc.stdout + proc.stderr
    except subprocess.TimeoutExpired:
        out, proc = "", None
    missing = [n for n in TLS_REQUIRED if f"[OK] {n}" not in out]
    ok = proc is not None and proc.returncode == 0 and not missing
    check("第 10 条 ★ TLS 子进程全流程（自签证书、未放行明文）", ok,
          f"exit={getattr(proc, 'returncode', 'timeout')} missing={missing}")
    if not ok:
        print(out[-4000:])
    return ok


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
    ap.add_argument("--tls-child", action="store_true",
                    help="内部用：以 TLS 生产形态起服务跑第 10 组 TLS 全流程")
    args = ap.parse_args()
    if args.mutation:
        _install_mutation_hook(args.mutation)

    hold, hint = guard_port(HTTP_PORT)
    if hold is None:
        print(f"端口 {HTTP_PORT} 被占用：{hint}")
        return 2
    release_port(hold, HTTP_PORT)

    start_server(tls=args.tls_child)
    if not wait_ready():
        print("服务未就绪")
        return 2
    if args.tls_child:
        run_tls_checks()
    else:
        run_checks()

    failed = [n for n, ok, _d in results if not ok]
    print(f"\n通过 {len(results) - len(failed)}/{len(results)}")
    if failed:
        print("失败断言：", failed)
        return 1
    # TLS 子进程不依赖变异开关：--no-mutation 也跑（它守的是
    # 生产形态）；变异子进程不跑（端口与时长都翻倍且无增益）。
    if not args.tls_child and not args.mutation:
        if not run_tls_child():
            return 1
    if not args.no_mutation and not args.mutation and not args.tls_child:
        if not run_mutations():
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
