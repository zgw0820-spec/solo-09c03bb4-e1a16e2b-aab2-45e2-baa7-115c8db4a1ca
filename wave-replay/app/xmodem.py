"""XMODEM-CRC 串口发送留档的流式还原核心。

业务背景
--------
老录波仪原始文件取不到时，值班员上传「当次串口发送端的二进制留档」，
并填入仪器登记的录波字节数 N，服务端把 XMODEM-CRC 发送记录还原成原文件。

记录语法（本模块只接受这两种帧）
--------------------------------
* SOH 数据帧固定 133 字节::

      SOH(0x01) | 块号 b(1B) | 块号反码 ~b(1B) | 128B 数据 | CRC16/XMODEM(2B, 大端)

* EOT(0x04) 单字节，表示发送结束；以**第一个** EOT 为准。

判定规则（与需求逐条对应）
--------------------------
1. 块号反码不符或 CRC 不符的 SOH 帧不计入录波，仅登记为坏帧；
   后续同线号的有效帧（重送）可以补上该逻辑块。
2. 同一逻辑块的有效重送：内容相同只计一次；内容不同立即拒绝。
3. 线号按 8 位回绕：255 -> 0 之后的帧是**新逻辑块**（用滚动逻辑序号区分，
   不能只用线号做字典键）。
4. 读到第一个 EOT 时，已确认逻辑块必须从首块起连续，且块数
   ``ceil(N/128)`` 与登记长度相符，才产出下载文件。
5. 最后一块只保留 ``N`` 字节内的部分（输出文件截断到 N）。
6. 非法帧头 / 断帧 / 缺块 / 缺 EOT / 重送内容冲突，抛出
   :class:`XmodemError`，带记录内字节偏移与原因；本次不产出下载。

内存约束
--------
解析按固定帧长顺序前进，输入侧只做 1~132 字节的小块读取；每个新逻辑块
按序号顺序写入磁盘输出文件（每块 128B）。内存中只有当前帧、128B 载荷、
若干计数器和**定长事件环**（deque maxlen），额外内存不随录波长度增长。
"""

from __future__ import annotations

import hashlib
import os
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

SOH = 0x01
EOT = 0x04
DATA_SIZE = 128
BLOCK_NO_SIZE = 1
COMPLEMENT_SIZE = 1
CRC_SIZE = 2
FRAME_HEADER_SIZE = 3  # SOH + block + complement
FRAME_LEN = FRAME_HEADER_SIZE + DATA_SIZE + CRC_SIZE  # 133

# 诊断事件环容量：只保留最近若干条，保证长录波下内存有界。
MAX_EVENTS = 200
MAX_BAD_FRAME_EVENTS = 100
MAX_WRAP_EVENTS = 50
MAX_MISSING_LIST = 200
HASH_CHUNK = 1 << 16


class XmodemError(Exception):
    """还原失败；``code`` 为机器可读错误码，``offset`` 为记录内字节偏移。"""

    def __init__(
        self,
        code: str,
        message: str,
        offset: int | None = None,
        diagnostics: dict[str, Any] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.offset = offset
        self.diagnostics = diagnostics or {}
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.offset is not None:
            data["offset"] = self.offset
        data.update(self.extra)
        return data


# --------------------------------------------------------------------- CRC16

def _build_crc_table() -> list[int]:
    table: list[int] = []
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
        table.append(crc)
    return table


CRC_TABLE = _build_crc_table()


def crc16_xmodem(data: bytes, crc: int = 0) -> int:
    """CRC-16/XMODEM：多项式 0x1021，初值 0x0000，不反射、不异或输出。

    标准校验向量 ``crc16_xmodem(b"123456789") == 0x31C3``。
    """
    for byte in data:
        crc = ((crc << 8) ^ CRC_TABLE[((crc >> 8) ^ byte) & 0xFF]) & 0xFFFF
    return crc


def build_frame(block: int, payload: bytes, *, bad_complement: bool = False,
                bad_crc: bool = False) -> bytes:
    """构造一帧 SOH 数据帧（供样例生成与测试使用，保证与解析器同一套规则）。"""
    if len(payload) != DATA_SIZE:
        raise ValueError(f"XMODEM 数据帧载荷必须恰好 {DATA_SIZE} 字节，实得 {len(payload)}")
    blk = block & 0xFF
    inv = (blk ^ 0xFF) & 0xFF
    if bad_complement:
        inv ^= 0xFF  # 故意写成错误反码（此处等于块号本身）
    crc = crc16_xmodem(payload)
    if bad_crc:
        crc ^= 0xFFFF
    return bytes([
        SOH, blk, inv,
        *payload,
        (crc >> 8) & 0xFF, crc & 0xFF,
    ])


# ------------------------------------------------------------------- 结果模型

@dataclass
class ReconstructResult:
    ok: bool
    declared_length: int
    expected_blocks: int
    recovered_blocks: int
    new_blocks: int
    duplicate_blocks: int
    bad_frames: int
    wrap_count: int
    eot_offset: int
    record_bytes: int          # 从记录起点到第一个 EOT（含）的字节数
    trailing_bytes: int       # 第一个 EOT 之后剩余的字节（如重复 EOT）
    output_bytes: int
    sha256: str
    preview_hex: str
    events: list[dict[str, Any]] = field(default_factory=list)
    bad_frame_events: list[dict[str, Any]] = field(default_factory=list)
    wrap_events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ------------------------------------------------------------------- 流式解析

class _Reader:
    """带绝对消费计数的定长读取器；``read_exact`` 遇 EOF 返回不足长度。"""

    def __init__(self, stream: BinaryIO, max_bytes: int | None = None) -> None:
        self.stream = stream
        self.pos = 0
        self.max_bytes = max_bytes

    def read_exact(self, n: int) -> bytes:
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            chunk = self.stream.read(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        self.pos += len(data)
        if self.max_bytes is not None and self.pos > self.max_bytes:
            raise XmodemError(
                "record_too_large",
                f"留档大小超过上限 {self.max_bytes} 字节，已在偏移 {self.pos} 处停止",
                offset=self.pos, max_bytes=self.max_bytes,
            )
        return data

    def drain(self, chunk_size: int = HASH_CHUNK) -> int:
        total = 0
        while True:
            chunk = self.stream.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
        self.pos += total
        return total


def reconstruct_stream(
    stream: BinaryIO,
    declared_length: int,
    output_path: str | Path,
    *,
    max_bytes: int | None = None,
) -> ReconstructResult:
    """从 ``stream`` 流式解析 XMODEM 留档，把还原字节写入 ``output_path``。

    成功时输出文件已截断为 ``declared_length`` 字节并落盘；失败时抛出
    :class:`XmodemError`（调用方负责删除半成品文件）。
    """
    if isinstance(declared_length, bool) or not isinstance(declared_length, int):
        raise XmodemError(
            "bad_declared_length",
            "仪器登记的录波字节数必须是整数（字节）",
        )
    if declared_length <= 0:
        raise XmodemError(
            "bad_declared_length",
            f"仪器登记的录波字节数必须为正整数（实得 {declared_length}）",
        )

    expected_blocks = (declared_length + DATA_SIZE - 1) // DATA_SIZE

    events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)
    bad_events: deque[dict[str, Any]] = deque(maxlen=MAX_BAD_FRAME_EVENTS)
    wrap_events: deque[dict[str, Any]] = deque(maxlen=MAX_WRAP_EVENTS)
    counters = {"frames": 0, "bad": 0, "new": 0, "duplicate": 0, "wraps": 0}

    def diagnostics() -> dict[str, Any]:
        return {
            "counters": dict(counters),
            "events": list(events),
            "bad_frames": list(bad_events),
            "wrap_events": list(wrap_events),
        }

    def fail(code: str, message: str, offset: int | None = None,
             **extra: Any) -> XmodemError:
        return XmodemError(code, message, offset, diagnostics=diagnostics(), **extra)

    reader = _Reader(stream, max_bytes=max_bytes)
    out = open(output_path, "wb+")
    anchor_wire: int | None = None   # 首个有效帧的线号 = 逻辑第 0 块的线号
    next_idx = 0                      # 下一个待收的新逻辑块序号（0 基）
    eot_offset: int | None = None

    try:
        while True:
            head = reader.read_exact(1)
            if len(head) == 0:
                # 干净到达 EOF，但始终没有 EOT（且最后一帧边界已对齐）。
                raise fail(
                    "missing_eot",
                    f"记录在偏移 {reader.pos} 处结束，全程未读到 EOT(0x04)，缺少发送结束标志",
                    offset=reader.pos,
                    frames_seen=counters["frames"],
                )

            head_off = reader.pos - 1
            lead = head[0]

            if lead == EOT:
                eot_offset = head_off
                break

            if lead != SOH:
                raise fail(
                    "illegal_frame_header",
                    f"偏移 {head_off} 处是非法帧头字节 0x{lead:02X}；"
                    f"本记录只允许 SOH(0x01) 数据帧与 EOT(0x04) 结束符",
                    offset=head_off, byte=lead,
                )

            # SOH 之后还应有 132 字节（块号、反码、128 数据、2 CRC）。
            rest = reader.read_exact(FRAME_LEN - 1)
            if len(rest) < FRAME_LEN - 1:
                available = 1 + len(rest)
                raise fail(
                    "truncated_frame",
                    f"偏移 {head_off} 处的 SOH 数据帧断帧：完整帧应为 {FRAME_LEN} 字节，"
                    f"该帧位置只剩 {available} 字节，帧尾 CRC 不完整",
                    offset=head_off, frame_start=head_off,
                    expected_frame_len=FRAME_LEN, available_bytes=available,
                )

            frame = head + rest
            block_no = frame[1]
            complement = frame[2]
            payload = frame[FRAME_HEADER_SIZE:FRAME_HEADER_SIZE + DATA_SIZE]
            crc_received = (frame[FRAME_HEADER_SIZE + DATA_SIZE] << 8) | \
                frame[FRAME_HEADER_SIZE + DATA_SIZE + 1]
            frame_no = counters["frames"] + 1
            counters["frames"] += 1

            complement_ok = complement == (block_no ^ 0xFF) & 0xFF
            crc_ok = crc16_xmodem(payload) == crc_received

            if not complement_ok or not crc_ok:
                counters["bad"] += 1
                reasons: list[str] = []
                if not complement_ok:
                    reasons.append(
                        f"块号反码不符：块号 {block_no}，反码应为 0x{block_no ^ 0xFF:02X}，"
                        f"实得 0x{complement:02X}"
                    )
                if not crc_ok:
                    reasons.append(
                        f"CRC16/XMODEM 不符：计算值 0x{crc16_xmodem(payload):04X}，"
                        f"帧内 0x{crc_received:04X}"
                    )
                ev = {
                    "type": "bad_frame", "offset": head_off, "frame": frame_no,
                    "wire_block": block_no, "reasons": reasons,
                }
                events.append(ev)
                bad_events.append(ev)
                continue

            # ---- 有效帧：确定它对应的逻辑块 ----
            if anchor_wire is None:
                anchor_wire = block_no
                idx = 0
                out.seek(idx * DATA_SIZE)
                out.write(payload)
                next_idx = 1
                counters["new"] += 1
                events.append({
                    "type": "new_block", "offset": head_off, "frame": frame_no,
                    "logical_index": 0, "wire_block": block_no, "role": "first",
                })
                continue

            expected_wire = (anchor_wire + next_idx) & 0xFF
            if block_no == expected_wire:
                # 下一个新逻辑块（也可能是对缺失块的有效重送，线号正好等于待收号）。
                idx = next_idx
                prev_wire = (anchor_wire + idx - 1) & 0xFF
                out.seek(idx * DATA_SIZE)
                out.write(payload)
                next_idx += 1
                counters["new"] += 1
                ev: dict[str, Any] = {
                    "type": "new_block", "offset": head_off, "frame": frame_no,
                    "logical_index": idx, "wire_block": block_no,
                }
                if prev_wire == 0xFF and block_no == 0x00:
                    counters["wraps"] += 1
                    ev["wrap"] = True
                    wrap_ev = {
                        "type": "wrap", "offset": head_off, "frame": frame_no,
                        "logical_index": idx, "from_wire": 255, "to_wire": 0,
                    }
                    events.append(wrap_ev)
                    wrap_events.append(wrap_ev)
                events.append(ev)
                continue

            # 线号不是下一新块：按「同一逻辑块的有效重送」处理。
            # 线号每 256 个逻辑块循环一次；在已填槽位中取与该线号同余的
            # 最大逻辑序号（顺序发送/停等重送语境下即最近的同号块）。
            residue = (block_no - anchor_wire) & 0xFF
            if residue < next_idx:
                cycle = (next_idx - 1 - residue) // 256
                idx = residue + 256 * cycle
                out.seek(idx * DATA_SIZE)
                stored = out.read(DATA_SIZE)
                if stored == payload:
                    counters["duplicate"] += 1
                    events.append({
                        "type": "duplicate", "offset": head_off, "frame": frame_no,
                        "logical_index": idx, "wire_block": block_no,
                        "result": "same_content_counted_once",
                    })
                    continue
                raise fail(
                    "content_conflict",
                    f"偏移 {head_off} 的有效重送（帧 #{frame_no}，线号 {block_no}，"
                    f"逻辑第 {idx + 1} 块）与该块已收内容不一致；按规则同块内容不同必须拒绝",
                    offset=head_off, frame=frame_no, logical_index=idx,
                    wire_block=block_no,
                )

            raise fail(
                "unexpected_block",
                f"偏移 {head_off} 的有效帧块号 {block_no} 不符合发送顺序："
                f"下一新块线号应为 {expected_wire}（逻辑第 {next_idx + 1} 块），"
                f"且该线号也不对应任何已收块",
                offset=head_off, frame=frame_no, wire_block=block_no,
                expected_wire=expected_wire, next_logical_index=next_idx,
            )

        # ---- 第一个 EOT：丢弃其后的残余字节（如发送端重发的 EOT） ----
        trailing = reader.drain()
        record_bytes = eot_offset + 1  # type: ignore[operator]

        # ---- 连续性 / 块数与登记长度核对 ----
        if next_idx != expected_blocks:
            if next_idx < expected_blocks:
                missing = [
                    {
                        "logical_index": j,
                        "wire_block": (
                            (anchor_wire + j) & 0xFF if anchor_wire is not None else None
                        ),
                    }
                    for j in range(next_idx, expected_blocks)
                ]
                raise fail(
                    "missing_blocks",
                    f"读到第一个 EOT（偏移 {eot_offset}）时有效块不连续/数量不符："
                    f"从首块起连续有效 {next_idx} 块；登记录波长度 {declared_length} 字节"
                    f"应有 {expected_blocks} 块，尚缺 {expected_blocks - next_idx} 块"
                    f"（逻辑第 {next_idx + 1}～{expected_blocks} 块），本次不提供下载",
                    offset=eot_offset, eot_offset=eot_offset,
                    recovered_blocks=next_idx, expected_blocks=expected_blocks,
                    declared_length=declared_length,
                    missing_count=len(missing),
                    missing=missing[:MAX_MISSING_LIST],
                    missing_truncated=len(missing) > MAX_MISSING_LIST,
                    trailing_bytes=trailing,
                )
            raise fail(
                "block_count_mismatch",
                f"读到第一个 EOT（偏移 {eot_offset}）时有效块数 {next_idx} 多于登记长度 "
                f"{declared_length} 字节应有的 {expected_blocks} 块，块数与原档长度不符",
                offset=eot_offset, eot_offset=eot_offset,
                recovered_blocks=next_idx, expected_blocks=expected_blocks,
                declared_length=declared_length, trailing_bytes=trailing,
            )

        # ---- 全部通过：最后一块截断到登记长度，计算结果摘要 ----
        out.flush()
        os.truncate(out.fileno(), declared_length)
        out.seek(0)
        digest = hashlib.sha256()
        while True:
            chunk = out.read(HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
        out.seek(0)
        preview = out.read(min(DATA_SIZE, declared_length))
        result = ReconstructResult(
            ok=True,
            declared_length=declared_length,
            expected_blocks=expected_blocks,
            recovered_blocks=next_idx,
            new_blocks=counters["new"],
            duplicate_blocks=counters["duplicate"],
            bad_frames=counters["bad"],
            wrap_count=counters["wraps"],
            eot_offset=eot_offset,  # type: ignore[arg-type]
            record_bytes=record_bytes,
            trailing_bytes=trailing,
            output_bytes=declared_length,
            sha256=digest.hexdigest(),
            preview_hex=preview.hex(),
            events=list(events),
            bad_frame_events=list(bad_events),
            wrap_events=list(wrap_events),
        )
        return result
    finally:
        out.close()


def reconstruct_file(
    record_path: str | Path,
    declared_length: int,
    output_path: str | Path,
    *,
    max_bytes: int | None = None,
) -> ReconstructResult:
    """文件路径便捷入口（测试、脚本使用）。"""
    with open(record_path, "rb") as stream:
        return reconstruct_stream(
            stream, declared_length, output_path, max_bytes=max_bytes
        )
