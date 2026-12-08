#!/usr/bin/env python3
"""XMODEM-CRC 留档还原的单元 + 接口测试（无外部服务依赖）。

直接运行：.venv/bin/python tests/test_xmodem.py
也可：.venv/bin/python -m unittest tests.test_xmodem -v
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.sample import expected_bytes  # noqa: E402
from app.xmodem import (  # noqa: E402
    DATA_SIZE,
    EOT,
    SOH,
    XmodemError,
    build_frame,
    crc16_xmodem,
    reconstruct_stream,
)

SAMPLES_DIR = ROOT / "data" / "xmodem"


def wave_payload(i: int, n: int) -> bytes:
    start = i * DATA_SIZE
    p = bytearray(expected_bytes(start, DATA_SIZE))
    for j in range(DATA_SIZE):
        if start + j >= n:
            p[j] = 0
    return bytes(p)


def record(frames: list[bytes], *, eot: bool = True) -> bytes:
    return b"".join(frames) + (bytes([EOT]) if eot else b"")


class RecordingStream(io.BytesIO):
    """记录每次 read 的长度，用于验证输入侧小块读取（内存有界）。"""

    def __init__(self, data: bytes):
        super().__init__(data)
        self.read_sizes: list[int] = []

    def read(self, n: int = -1) -> bytes:  # type: ignore[override]
        if n is not None and n >= 0:
            self.read_sizes.append(n)
        return super().read(n)


class CrcAndFramingTests(unittest.TestCase):
    def test_crc_standard_vector(self) -> None:
        self.assertEqual(crc16_xmodem(b"123456789"), 0x31C3)

    def test_frame_layout_and_roundtrip(self) -> None:
        payload = bytes(range(128))
        f = build_frame(7, payload)
        self.assertEqual(len(f), 133)
        self.assertEqual(f[0], SOH)
        self.assertEqual(f[1], 7)
        self.assertEqual(f[2], 7 ^ 0xFF)
        self.assertEqual(f[3:131], payload)
        self.assertEqual((f[131] << 8) | f[132], crc16_xmodem(payload))

    def test_bad_flags_produce_invalid_frames(self) -> None:
        p = bytes(128)
        bad_comp = build_frame(1, p, bad_complement=True)
        self.assertNotEqual(bad_comp[2], (1 ^ 0xFF) & 0xFF)
        bad_crc = build_frame(1, p, bad_crc=True)
        self.assertNotEqual((bad_crc[131] << 8) | bad_crc[132], crc16_xmodem(p))


class ReconstructCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name) / "recovered.bin"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_parse(self, data: bytes, n: int, **kw):
        stream = RecordingStream(data)
        result = reconstruct_stream(stream, n, self.out, **kw)
        return result, stream

    def test_single_block_full_length(self) -> None:
        n = 128
        data = record([build_frame(1, wave_payload(0, n))])
        r, stream = self.run_parse(data, n)
        self.assertTrue(r.ok)
        self.assertEqual(r.output_bytes, 128)
        self.assertEqual(self.out.read_bytes(), expected_bytes(0, n))
        self.assertEqual(r.sha256, hashlib.sha256(expected_bytes(0, n)).hexdigest())
        # 帧解析阶段只做 1 字节帧头与 132 字节剩余的小块读；
        # EOT 后的 drain 才使用 64KiB 计数读（仅计数/丢弃残余）。
        frame_reads = [n for n in stream.read_sizes if n != 1 << 16]
        self.assertLessEqual(max(frame_reads), 132)

    def test_partial_last_block_trims_to_declared_length(self) -> None:
        n = 100  # 只有 1 块，帧内 128 字节，输出必须截断为 100
        data = record([build_frame(1, wave_payload(0, n))])
        r, _ = self.run_parse(data, n)
        self.assertEqual(r.expected_blocks, 1)
        self.assertEqual(self.out.stat().st_size, n)
        self.assertEqual(self.out.read_bytes(), expected_bytes(0, n))
        self.assertEqual(r.preview_hex, expected_bytes(0, n)[:128].hex())

    def test_standard_start_block_one_and_wrap_255_to_0(self) -> None:
        n = 33000  # 258 块；线号序列 1..255,0,1,2
        k = (n + 127) // 128
        frames = [build_frame((i + 1) & 0xFF, wave_payload(i, n)) for i in range(k)]
        data = record(frames)
        r, _ = self.run_parse(data, n)
        self.assertEqual(r.recovered_blocks, 258)
        self.assertEqual(r.wrap_count, 1)
        self.assertTrue(any(e.get("wrap") for e in r.events))
        self.assertEqual(r.wrap_events[0]["logical_index"], 255)
        self.assertEqual(r.wrap_events[0]["from_wire"], 255)
        self.assertEqual(r.wrap_events[0]["to_wire"], 0)
        self.assertEqual(self.out.read_bytes(), expected_bytes(0, n))

    def test_start_block_zero_variant_wraps_as_new_block(self) -> None:
        # 某些留档首块线号为 0：0..255 后在逻辑 256 处 255→0。
        n = 256 * 128 + 50  # 257 块
        k = (n + 127) // 128
        frames = [build_frame(i & 0xFF, wave_payload(i, n)) for i in range(k)]
        r, _ = self.run_parse(record(frames), n)
        self.assertEqual(r.recovered_blocks, k)
        self.assertEqual(r.wrap_count, 1)
        self.assertEqual(r.wrap_events[0]["logical_index"], 256)
        self.assertEqual(self.out.read_bytes(), expected_bytes(0, n))

    def test_bad_crc_frame_then_valid_retransmit_fills(self) -> None:
        n = 2 * DATA_SIZE  # 2 块
        p0, p1 = wave_payload(0, n), wave_payload(1, n)
        frames = [
            build_frame(1, p0),
            build_frame(2, p1, bad_crc=True),       # 第 2 块首传 CRC 坏
            build_frame(2, p1),                      # 有效重送补上
        ]
        r, _ = self.run_parse(record(frames), n)
        self.assertEqual(r.bad_frames, 1)
        self.assertEqual(r.new_blocks, 2)
        self.assertEqual(r.recovered_blocks, 2)
        self.assertEqual(self.out.read_bytes(), expected_bytes(0, n))
        self.assertEqual(r.bad_frame_events[0]["wire_block"], 2)
        self.assertIn("CRC16", r.bad_frame_events[0]["reasons"][0])

    def test_bad_complement_frame_then_valid_retransmit(self) -> None:
        n = 128
        p = wave_payload(0, n)
        frames = [build_frame(1, p, bad_complement=True), build_frame(1, p)]
        r, _ = self.run_parse(record(frames), n)
        self.assertEqual(r.bad_frames, 1)
        self.assertEqual(r.new_blocks, 1)
        self.assertEqual(r.duplicate_blocks, 0)
        self.assertEqual(self.out.read_bytes(), expected_bytes(0, n))
        self.assertIn("反码", r.bad_frame_events[0]["reasons"][0])

    def test_identical_retransmit_counts_once(self) -> None:
        n = 2 * 128
        p0, p1 = wave_payload(0, n), wave_payload(1, n)
        frames = [build_frame(1, p0), build_frame(2, p1), build_frame(2, p1)]
        r, _ = self.run_parse(record(frames), n)
        self.assertEqual(r.recovered_blocks, 2)
        self.assertEqual(r.new_blocks, 2)
        self.assertEqual(r.duplicate_blocks, 1)
        self.assertEqual(self.out.read_bytes(), expected_bytes(0, n))
        dup = [e for e in r.events if e["type"] == "duplicate"]
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0]["logical_index"], 1)

    def test_conflicting_retransmit_rejected_with_offset(self) -> None:
        n = 1024
        frames = [build_frame((i + 1) & 0xFF, wave_payload(i, n)) for i in range(7)]
        good = wave_payload(7, n)
        bad = bytes((0x11 + j) & 0xFF for j in range(128))
        frames += [build_frame(8, good), build_frame(8, bad)]
        data = record(frames)
        with self.assertRaises(XmodemError) as cm:
            self.run_parse(data, n)
        err = cm.exception
        self.assertEqual(err.code, "content_conflict")
        self.assertEqual(err.offset, 7 * 133 + 133)  # 冲突帧起点 = 第二个线号8帧
        self.assertEqual(err.extra["logical_index"], 7)
        self.assertTrue(err.diagnostics["bad_frames"] is not None)

    def test_illegal_header_reports_offset_and_byte(self) -> None:
        data = record([build_frame(1, wave_payload(0, 512)), bytes([0x02, 0x00])], eot=False)
        with self.assertRaises(XmodemError) as cm:
            self.run_parse(data, 512)
        err = cm.exception
        self.assertEqual(err.code, "illegal_frame_header")
        self.assertEqual(err.offset, 133)
        self.assertEqual(err.extra["byte"], 0x02)

    def test_truncated_frame_reports_position(self) -> None:
        data = record(
            [build_frame(1, wave_payload(0, 2048)), build_frame(2, wave_payload(1, 2048))[:60]],
            eot=False,
        )
        with self.assertRaises(XmodemError) as cm:
            self.run_parse(data, 2048)
        err = cm.exception
        self.assertEqual(err.code, "truncated_frame")
        self.assertEqual(err.offset, 133)
        self.assertEqual(err.extra["available_bytes"], 60)
        self.assertEqual(err.extra["expected_frame_len"], 133)

    def test_missing_eot_at_clean_eof(self) -> None:
        data = record([build_frame(1, wave_payload(0, 128))], eot=False)
        with self.assertRaises(XmodemError) as cm:
            self.run_parse(data, 128)
        err = cm.exception
        self.assertEqual(err.code, "missing_eot")
        self.assertEqual(err.offset, 133)

    def test_missing_blocks_at_early_eot_lists_gaps(self) -> None:
        n = 2048
        frames = [build_frame((i + 1) & 0xFF, wave_payload(i, n)) for i in range(11)]
        with self.assertRaises(XmodemError) as cm:
            self.run_parse(record(frames), n)
        err = cm.exception
        self.assertEqual(err.code, "missing_blocks")
        self.assertEqual(err.offset, 11 * 133)
        self.assertEqual(err.extra["recovered_blocks"], 11)
        self.assertEqual(err.extra["expected_blocks"], 16)
        self.assertEqual(err.extra["missing_count"], 5)
        self.assertEqual([m["logical_index"] for m in err.extra["missing"]], list(range(11, 16)))
        self.assertEqual([m["wire_block"] for m in err.extra["missing"]], list(range(12, 17)))

    def test_too_many_blocks_vs_declared(self) -> None:
        n = 128  # 只应有 1 块
        frames = [build_frame(1, wave_payload(0, 256)), build_frame(2, wave_payload(1, 256))]
        with self.assertRaises(XmodemError) as cm:
            self.run_parse(record(frames), n)
        self.assertEqual(cm.exception.code, "block_count_mismatch")

    def test_first_eot_wins_and_trailing_eot_counted(self) -> None:
        n = 128
        # 一帧 + 两个 EOT：第一个 EOT 收尾成功，第二个作为残余字节计数。
        data = build_frame(1, wave_payload(0, n)) + bytes([EOT, EOT])
        r, _ = self.run_parse(data, n)
        self.assertEqual(r.eot_offset, 133)
        self.assertEqual(r.record_bytes, 134)
        self.assertEqual(r.trailing_bytes, 1)
        self.assertEqual(self.out.read_bytes(), expected_bytes(0, n))

    def test_bad_declared_length(self) -> None:
        for bad in (0, -1, "128"):
            with self.assertRaises(XmodemError) as cm:
                reconstruct_stream(io.BytesIO(b""), bad, self.out)  # type: ignore[arg-type]
            self.assertEqual(cm.exception.code, "bad_declared_length")

    def test_record_size_limit(self) -> None:
        data = record([build_frame(1, wave_payload(0, 128))])
        with self.assertRaises(XmodemError) as cm:
            self.run_parse(data, 128, max_bytes=10)
        self.assertEqual(cm.exception.code, "record_too_large")

    def test_event_rings_are_bounded_for_long_recording(self) -> None:
        n = 2 * 1024 * 1024  # 16384 块，多次回绕
        k = n // 128
        frames = [build_frame((i + 1) & 0xFF, wave_payload(i, n)) for i in range(k)]
        data = record(frames)
        r, _ = self.run_parse(data, n)
        self.assertEqual(r.recovered_blocks, k)
        self.assertEqual(r.wrap_count, 64)          # 每 256 块一次
        self.assertLessEqual(len(r.events), 200)   # 混合事件环有界
        self.assertLessEqual(len(r.wrap_events), 50)
        self.assertEqual(self.out.stat().st_size, n)
        self.assertEqual(r.sha256, hashlib.sha256(expected_bytes(0, n)).hexdigest())


class ShippedSamplesTests(unittest.TestCase):
    """对仓库附带的七个试跑留档逐个核对。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = json.loads((SAMPLES_DIR / "manifest.json").read_text(encoding="utf-8"))
        cls.tmp = tempfile.TemporaryDirectory()
        cls.tmpdir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_manifest_has_required_three_archives(self) -> None:
        ids = {s["id"] for s in self.manifest}
        for required in ("wrap", "retransmit", "broken-tail"):
            self.assertIn(required, ids)
        for s in self.manifest:
            self.assertTrue((SAMPLES_DIR / s["file"]).is_file(), s["file"])

    def test_each_sample_matches_manifest_expectation(self) -> None:
        for s in self.manifest:
            out = self.tmpdir / f"{s['id']}.bin"
            with self.subTest(sample=s["id"]):
                try:
                    with (SAMPLES_DIR / s["file"]).open("rb") as fh:
                        r = reconstruct_stream(fh, s["declared_length"], out)
                except XmodemError as e:
                    self.assertEqual(s["expect"], "error", f"{s['id']} 意外失败: {e}")
                    self.assertEqual(e.code, s["expected_code"])
                    self.assertIsNotNone(e.offset)
                    continue
                self.assertEqual(s["expect"], "ok", f"{s['id']} 意外成功")
                self.assertEqual(r.sha256, s["reconstructed_sha256"])
                self.assertEqual(out.read_bytes(), expected_bytes(0, s["declared_length"]))
                if s["id"] == "wrap":
                    self.assertEqual(r.wrap_count, 1)
                if s["id"] == "retransmit":
                    self.assertEqual(r.duplicate_blocks, 1)
                    self.assertEqual(r.bad_frames, 3)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient
        from app.server import app

        cls.client = TestClient(app)  # 不进入 with：不触发 lifespan，避免依赖 /data
        cls.manifest = json.loads((SAMPLES_DIR / "manifest.json").read_text(encoding="utf-8"))

    def test_samples_endpoint(self) -> None:
        r = self.client.get("/api/xmodem/samples")
        self.assertEqual(r.status_code, 200)
        ids = {s["id"] for s in r.json()["samples"]}
        self.assertGreaterEqual(len(ids), 7)

    def test_sample_file_endpoint(self) -> None:
        r = self.client.get("/api/xmodem/samples/wrap/file")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, (SAMPLES_DIR / "wrap-255to0.bin").read_bytes())

    def test_home_page_is_reconstruction_workbench(self) -> None:
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("XMODEM-CRC", r.text)
        self.assertIn("/api/xmodem/reconstruct", r.text)

    def test_legacy_range_page_still_served(self) -> None:
        r = self.client.get("/range.html")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Range", r.text)

    def _post_sample(self, sample_id: str, declared: str | None = None):
        s = next(x for x in self.manifest if x["id"] == sample_id)
        path = SAMPLES_DIR / s["file"]
        with path.open("rb") as f:
            return self.client.post(
                "/api/xmodem/reconstruct",
                files={"file": (s["file"], f, "application/octet-stream")},
                data={"declared_length": str(s["declared_length"] if declared is None else declared)},
            ), s

    def test_api_wrap_success_and_download(self) -> None:
        r, s = self._post_sample("wrap")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["wrap_count"], 1)
        dl = self.client.get(body["download_url"])
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.content, expected_bytes(0, s["declared_length"]))
        self.assertIn("attachment", dl.headers.get("content-disposition", ""))

    def test_api_retransmit_success(self) -> None:
        r, s = self._post_sample("retransmit")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["duplicate_blocks"], 1)
        self.assertEqual(body["bad_frames"], 3)
        dl = self.client.get(body["download_url"])
        self.assertEqual(dl.content, expected_bytes(0, s["declared_length"]))

    def test_api_broken_tail_422_with_position(self) -> None:
        r, _ = self._post_sample("broken-tail")
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "truncated_frame")
        self.assertEqual(body["error"]["offset"], 1995)
        self.assertIn("diagnostics", body)

    def test_api_content_conflict_422(self) -> None:
        r, _ = self._post_sample("content-conflict")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"]["code"], "content_conflict")

    def test_api_missing_block_422_lists_missing(self) -> None:
        r, _ = self._post_sample("missing-block")
        self.assertEqual(r.status_code, 422)
        err = r.json()["error"]
        self.assertEqual(err["code"], "missing_blocks")
        self.assertEqual(err["missing_count"], 5)

    def test_api_bad_declared_length_400(self) -> None:
        r, _ = self._post_sample("wrap", declared="abc")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], "bad_declared_length")

    def test_api_job_404_after_unknown_id(self) -> None:
        r = self.client.get("/api/xmodem/jobs/nope/download")
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
