"""OTA ``firmware`` 段裁决 —— 纯函数，唯一真源（评估表 #23）。

为什么单独一个模块：与 ``app/dbpath.py`` / ``app/macs.py`` 同一形态，
纯函数才能在冒烟里进程内直调；下发逻辑长在 voice 路由里只能靠起
服务观测，是最容易假绿的形态。

裁决规则（固件侧 elder_ota_guard 是最终防线，本模块是下发侧纵深）：

1. **永不下发 ``force``**：段里只有 ``version`` / ``url`` 两键。
   固件已收窄 force 为「只许同版本重装」，后端连这个字段都不给，
   避免任何路径把绕过口重新打开。
2. **版本单调下发**：配置版本低于历史已下发最高版本（水位）时
   拒绝下发（返回 None + 原因），防运维误配/后端被改配置把全队
   设备往旧版推。等于水位照常下发（新设备/未升级设备需要它），
   高于水位下发并抬升水位。水位持久化由调用方负责（见
   ``voice._firmware_section``），本模块只裁决。
3. **只下发 https URL**：http 明文可被中间人替换镜像，固件侧也会
   拒；后端先拒并告警，运维在日志里就能看到配置问题，而不是
   设备端静默不升级。
4. 版本串畸形（非点分十进制）拒绝下发，fail-closed。
"""
from __future__ import annotations

__all__ = ["parse_version", "compare_versions", "decide_firmware_section"]

_MAX_SEGMENTS = 4
_MAX_SEGMENT_VALUE = 99999


def parse_version(text: str) -> tuple[int, ...] | None:
    """点分十进制版本 → 4 元组（缺段补 0）；畸形返回 None。

    与固件 ``elder_ota_version_cmp`` 同口径：段数 ≤4、单段 ≤99999、
    不许空白/符号/后缀（如 ``-rc1``）。
    """
    s = (text or "").strip()
    if not s or len(s) >= 32:
        return None
    parts = s.split(".")
    if len(parts) > _MAX_SEGMENTS:
        return None
    segs: list[int] = []
    for part in parts:
        if not part or not part.isdigit():
            return None
        value = int(part)
        if value > _MAX_SEGMENT_VALUE:
            return None
        segs.append(value)
    segs.extend([0] * (_MAX_SEGMENTS - len(segs)))
    return tuple(segs)


def compare_versions(a: str, b: str) -> int | None:
    """a<b → -1，a==b → 0，a>b → 1；任一畸形 → None。"""
    pa, pb = parse_version(a), parse_version(b)
    if pa is None or pb is None:
        return None
    return (pa > pb) - (pa < pb)


def decide_firmware_section(
    version: str, url: str, hwm: str
) -> tuple[dict[str, str] | None, str, str]:
    """裁决一次下发。返回 ``(段或 None, 新水位, 原因)``。

    ``hwm`` 为历史已下发最高版本（空串 = 无记录）。新水位只升不降；
    拒绝时新水位 == 旧水位。原因供调用方打日志，空串 = 正常下发。
    """
    version = (version or "").strip()
    url = (url or "").strip()
    hwm = (hwm or "").strip()
    if not version or not url:
        return None, hwm, "unconfigured"
    if parse_version(version) is None:
        return None, hwm, f"malformed-version:{version}"
    if not url.lower().startswith("https://"):
        return None, hwm, f"non-https-url:{url}"
    if hwm:
        cmp = compare_versions(version, hwm)
        if cmp is not None and cmp < 0:
            return None, hwm, f"below-hwm:{version}<{hwm}"
        if cmp is not None and cmp > 0:
            return {"version": version, "url": url}, version, ""
        return {"version": version, "url": url}, hwm, ""
    return {"version": version, "url": url}, version, ""
