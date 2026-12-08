#!/usr/bin/env python3
"""生成网页试跑用的 XMODEM-CRC 串口留档（确定性，可重复生成）。

产物目录 data/xmodem/：
  wrap-255to0.bin        回绕样例：线号 1..255 后 255→0 照常计新块（成功）
  retransmit.bin        重送样例：坏 CRC / 坏反码帧 + 有效补送 + 相同内容重复（成功）
  broken-tail-frame.bin 断尾样例：末帧 SOH 后只写了半截（断帧，失败）
  missing-eot.bin        完整帧后直接 EOF，无 EOT（失败）
  content-conflict.bin   同块有效重送内容不同（拒绝，失败）
  missing-block.bin      提前 EOT，尾部缺块（缺块，失败）
  bad-header.bin         首块后出现非法帧头字节（非法帧头，失败）
  manifest.json          页面 / API 使用的清单（含登记长度与预期结果）

波形内容复用 app.sample 的确定性 fmix32 字节规则，还原结果可逐字节核对。

用法：
    python scripts/make_xmodem_samples.py [输出目录]
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.sample import expected_bytes  # noqa: E402
from app.xmodem import DATA_SIZE, EOT, SOH, build_frame  # noqa: E402

PAD = 0x00


def block_payload(logical_index: int, total_length: int) -> bytes:
    """第 logical_index 个 128B 帧的载荷：落在原档长度内取波形字节，余位填 PAD。"""
    start = logical_index * DATA_SIZE
    payload = bytearray(expected_bytes(start, DATA_SIZE))
    for j in range(DATA_SIZE):
        if start + j >= total_length:
            payload[j] = PAD
    return bytes(payload)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def write_record(out_dir: Path, name: str, parts: list[bytes],
                 *, with_eot: bool = True) -> Path:
    path = out_dir / name
    with path.open("wb") as f:
        for part in parts:
            f.write(part)
        if with_eot:
            f.write(bytes([EOT]))
    return path


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "xmodem"
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict] = []

    def add(entry: dict, path: Path, declared: int, expect: str,
            code: str | None = None) -> None:
        reconstructed = expected_bytes(0, declared)
        entry.update({
            "file": path.name,
            "declared_length": declared,
            "expected_blocks": (declared + DATA_SIZE - 1) // DATA_SIZE,
            "expect": expect,
            "expected_code": code,
            "record_sha256": sha256_file(path),
            "reconstructed_sha256": hashlib.sha256(reconstructed).hexdigest(),
            "size_bytes": path.stat().st_size,
        })
        manifest.append(entry)
        print(f"  {path.name:28s} {path.stat().st_size:7d} B  N={declared:<6d} "
              f"expect={expect}{('/' + code) if code else ''}")

    # 1) 回绕：N=33000 -> 258 块；标准 XMODEM 首块线号 1。
    #    逻辑 254 -> 线号 255；逻辑 255 -> 线号 0（255→0 回绕，新块）。
    n_wrap = 33000
    k_wrap = (n_wrap + DATA_SIZE - 1) // DATA_SIZE
    parts = [
        build_frame((i + 1) & 0xFF, block_payload(i, n_wrap))
        for i in range(k_wrap)
    ]
    p = write_record(out_dir, "wrap-255to0.bin", parts)
    add({
        "id": "wrap",
        "label": "回绕样例（255→0）",
        "description": "258 个连续有效块，线号经历 255→0 回绕后照常计入新块；末块为 104 有效字节 + 填充，还原截断到 33000 B。",
    }, p, n_wrap, "ok")

    # 2) 重送：N=4096 -> 32 块（整 32 块）。
    n_re = 4096
    k_re = n_re // DATA_SIZE
    parts = []
    for i in range(k_re):
        wire = (i + 1) & 0xFF
        payload = block_payload(i, n_re)
        if i == 4:
            parts.append(build_frame(wire, payload, bad_crc=True))        # 坏 CRC 首传
            parts.append(build_frame(wire, payload))                     # 有效重送补上
        elif i == 6:
            parts.append(build_frame(wire, payload))
            parts.append(build_frame(wire, payload))                      # 相同内容重送，只算一次
        elif i == 8:
            parts.append(build_frame(wire, payload, bad_complement=True))  # 反码不符
            parts.append(build_frame(wire, payload))                      # 有效重送补上
        elif i == 12:
            parts.append(build_frame(wire, payload, bad_crc=True))
            parts.append(build_frame(wire, payload))
        else:
            parts.append(build_frame(wire, payload))
    p = write_record(out_dir, "retransmit.bin", parts)
    add({
        "id": "retransmit",
        "label": "重送样例（坏帧补送 + 相同去重）",
        "description": "第 5/9/13 块（逻辑序号 4/8/12）各有一个坏 CRC 或坏反码帧，随后有效重送补齐；第 7 块（逻辑 6）有效帧原样重发一次，内容相同只计一次。",
    }, p, n_re, "ok")

    # 3) 断尾：N=2048 -> 16 块；前 15 块完整，第 16 块只写了 60 字节即中断（无 EOT）。
    n_tail = 2048
    k_tail = n_tail // DATA_SIZE
    parts = [
        build_frame((i + 1) & 0xFF, block_payload(i, n_tail))
        for i in range(k_tail - 1)
    ]
    last_wire = k_tail  # 第 16 块线号 16
    last_payload = block_payload(k_tail - 1, n_tail)
    broken = bytes([SOH, last_wire & 0xFF, (last_wire ^ 0xFF) & 0xFF,
                    *last_payload[:57]])  # 仅 57 字节数据，CRC 与余下部缺失
    p = write_record(out_dir, "broken-tail-frame.bin", parts + [broken], with_eot=False)
    add({
        "id": "broken-tail",
        "label": "断尾样例（末帧截断）",
        "description": "前 15 帧完整，最后一个 SOH 帧只写入帧头加 57 字节数据便中断，属于断帧；页面应定位到最后一帧偏移并说明缺多少字节，不提供下载。",
    }, p, n_tail, "error", "truncated_frame")

    # 4) 缺 EOT：8 个完整帧后文件结束。
    n_eot = 1024
    k_eot = n_eot // DATA_SIZE
    parts = [build_frame((i + 1) & 0xFF, block_payload(i, n_eot)) for i in range(k_eot)]
    p = write_record(out_dir, "missing-eot.bin", parts, with_eot=False)
    add({
        "id": "missing-eot",
        "label": "缺 EOT 样例",
        "description": "8 个数据帧全部完整，但记录结尾没有 EOT(0x04)；应在 EOF 偏移报告缺少结束标志。",
    }, p, n_eot, "error", "missing_eot")

    # 5) 重送内容冲突：第 8 块先收正确内容，再收一个 CRC/反码都合法但内容不同的重送。
    n_conf = 1024
    k_conf = n_conf // DATA_SIZE
    parts = [build_frame((i + 1) & 0xFF, block_payload(i, n_conf)) for i in range(k_conf - 1)]
    good_last = block_payload(k_conf - 1, n_conf)
    other_last = bytes((0x5A + j) & 0xFF for j in range(DATA_SIZE))
    parts.append(build_frame(k_conf, good_last))
    parts.append(build_frame(k_conf, other_last))
    p = write_record(out_dir, "content-conflict.bin", parts)
    add({
        "id": "content-conflict",
        "label": "冲突重送样例（同块内容不同）",
        "description": "第 8 块先收到正确波形，随后同一线号的有效重送携带完全不同的 128 字节；按规则拒绝还原并指出冲突帧偏移。",
    }, p, n_conf, "error", "content_conflict")

    # 6) 缺块：只发前 11 块就 EOT，登记 N=2048（应有 16 块）。
    n_miss = 2048
    sent = 11
    parts = [build_frame((i + 1) & 0xFF, block_payload(i, n_miss)) for i in range(sent)]
    p = write_record(out_dir, "missing-block.bin", parts)
    add({
        "id": "missing-block",
        "label": "缺块样例（提前 EOT）",
        "description": "仅连续发送前 11 块后即出现 EOT，登记长度 2048 B 要求 16 块；应报告缺失逻辑第 12～16 块及各自线号。",
    }, p, n_miss, "error", "missing_blocks")

    # 7) 非法帧头：第 1 块完整后出现 0x02（STX）杂字节。
    n_hdr = 512
    parts = [build_frame(1, block_payload(0, n_hdr)), bytes([0x02, 0x00, 0x01, 0xFF])]
    p = write_record(out_dir, "bad-header.bin", parts, with_eot=False)
    add({
        "id": "bad-header",
        "label": "非法帧头样例",
        "description": "首块之后出现不属于 SOH/EOT 的帧头字节 0x02；应在该字节偏移报告非法帧头。",
    }, p, n_hdr, "error", "illegal_frame_header")

    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"\nmanifest -> {manifest_path}（{len(manifest)} 个样例）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
