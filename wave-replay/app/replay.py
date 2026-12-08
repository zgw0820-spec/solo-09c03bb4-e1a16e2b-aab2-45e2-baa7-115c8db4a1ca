"""回放页「XMODEM-CRC 串口留档还原」HTTP 接口。

路由前缀 ``/api/xmodem``：

* ``GET  /samples``                  试跑留档清单（回绕 / 重送 / 断尾等）
* ``GET  /samples/{sid}/file``       下载某个示例留档原始二进制（供页面载入）
* ``POST /reconstruct``              multipart 上传留档 + 登记字节数，同步还原
* ``GET  /jobs/{job_id}``            查询还原任务摘要
* ``GET  /jobs/{job_id}/download``   下载还原出的原文件

还原在工作线程中跑流式解析，输出落在服务端任务目录的临时文件；
失败时不保留输出、不提供下载。单 worker 部署（compose 默认），
任务登记为进程内字典 + 磁盘文件，启动时/新增时清理过期任务。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from .xmodem import XmodemError, reconstruct_stream

BASE_DIR = Path(__file__).resolve().parent.parent
SAMPLES_DIR = Path(
    os.environ.get("WAVE_XMODEM_SAMPLES_DIR", str(BASE_DIR / "data" / "xmodem"))
)
JOB_DIR = Path(
    os.environ.get("WAVE_JOB_DIR", str(Path(tempfile.gettempdir()) / "wave-replay-jobs"))
)
MAX_UPLOAD_BYTES = int(os.environ.get("WAVE_MAX_UPLOAD_MB", "512")) * 1024 * 1024
JOB_TTL_SECONDS = int(os.environ.get("WAVE_JOB_TTL_SECONDS", str(6 * 3600)))
MAX_JOBS = int(os.environ.get("WAVE_MAX_JOBS", "50"))

router = APIRouter(prefix="/api/xmodem", tags=["xmodem-replay"])

_ERROR_STATUS = {
    "bad_declared_length": 400,
    "record_too_large": 413,
    "illegal_frame_header": 422,
    "truncated_frame": 422,
    "missing_eot": 422,
    "missing_blocks": 422,
    "block_count_mismatch": 422,
    "content_conflict": 422,
    "unexpected_block": 422,
}


@dataclass
class Job:
    job_id: str
    path: Path
    declared_length: int
    created_at: float
    result: dict[str, Any]


class JobStore:
    """进程内任务登记；输出文件在 JOB_DIR，按 TTL/数量做有界清理。"""

    def __init__(self, job_dir: Path) -> None:
        self.job_dir = job_dir
        self.job_dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self.prune_locked()

    def new_path(self, job_id: str) -> Path:
        return self.job_dir / f"{job_id}.bin"

    def put(self, job: Job) -> None:
        with self._lock:
            self._jobs[job.job_id] = job
            self.prune_locked()

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def prune_locked(self) -> None:
        now = time.time()
        # 先按磁盘文件 TTL 清理（含进程重启后遗留）。
        try:
            for p in self.job_dir.glob("*.bin"):
                try:
                    if now - p.stat().st_mtime > JOB_TTL_SECONDS:
                        p.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass
        # 再按内存登记的数量淘汰最旧任务及其文件。
        if len(self._jobs) > MAX_JOBS:
            old = sorted(self._jobs.values(), key=lambda j: j.created_at)[: len(self._jobs) - MAX_JOBS]
            for job in old:
                self._jobs.pop(job.job_id, None)
                try:
                    job.path.unlink(missing_ok=True)
                except OSError:
                    pass


jobs = JobStore(JOB_DIR)


# ----------------------------------------------------------------- 示例留档

def _load_sample_index() -> list[dict[str, Any]]:
    """读取 manifest.json 并附带文件大小/sha256（启动后首次请求时缓存）。"""
    manifest = SAMPLES_DIR / "manifest.json"
    if not manifest.exists():
        return []
    try:
        entries = json.loads(manifest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    out: list[dict[str, Any]] = []
    for entry in entries if isinstance(entries, list) else entries.get("samples", []):
        if not isinstance(entry, dict) or "id" not in entry or "file" not in entry:
            continue
        path = SAMPLES_DIR / str(entry["file"])
        item = dict(entry)
        item["exists"] = path.is_file()
        if item["exists"]:
            item["size_bytes"] = path.stat().st_size
            item["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        out.append(item)
    return out


_SAMPLE_CACHE: list[dict[str, Any]] | None = None
_SAMPLE_LOCK = threading.Lock()


def sample_index() -> list[dict[str, Any]]:
    global _SAMPLE_CACHE
    with _SAMPLE_LOCK:
        if _SAMPLE_CACHE is None:
            _SAMPLE_CACHE = _load_sample_index()
        return [dict(s) for s in _SAMPLE_CACHE]


def sample_path(sample_id: str) -> Path | None:
    for item in sample_index():
        if item["id"] == sample_id:
            p = SAMPLES_DIR / item["file"]
            return p if p.is_file() else None
    return None


@router.get("/samples")
async def list_samples() -> dict[str, Any]:
    return {"samples": sample_index(), "samples_dir": str(SAMPLES_DIR)}


@router.get("/samples/{sample_id}/file")
async def download_sample(sample_id: str):
    path = sample_path(sample_id)
    if path is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": {"code": "sample_not_found",
                                             "message": f"示例留档 {sample_id} 不存在"}},
        )
    entry = next(s for s in sample_index() if s["id"] == sample_id)
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=entry.get("file", path.name),
    )


# ------------------------------------------------------------------- 还原

def _run_parse(file_obj: Any, declared_length: int, out_path: Path,
               max_bytes: int) -> dict[str, Any]:
    result = reconstruct_stream(
        file_obj, declared_length, out_path, max_bytes=max_bytes
    )
    return result.to_dict()


@router.post("/reconstruct")
async def reconstruct(
    file: UploadFile = File(..., description="串口发送端二进制留档（.bin）"),
    declared_length: str = Form(..., description="仪器登记的录波字节数"),
):
    raw = (declared_length or "").strip()
    if not raw.lstrip("+").isdigit():
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": {
                "code": "bad_declared_length",
                "message": f"仪器登记的录波字节数必须是正整数，实得 {declared_length!r}",
            }},
        )
    length = int(raw)
    if length <= 0:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": {
                "code": "bad_declared_length",
                "message": "仪器登记的录波字节数必须大于 0",
            }},
        )

    await file.seek(0)
    job_id = secrets.token_hex(12)
    out_path = jobs.new_path(job_id)
    try:
        try:
            result = await anyio.to_thread.run_sync(
                _run_parse, file.file, length, out_path, MAX_UPLOAD_BYTES
            )
        except XmodemError as exc:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
            status = _ERROR_STATUS.get(exc.code, 422)
            return JSONResponse(
                status_code=status,
                content={
                    "ok": False,
                    "error": exc.to_dict(),
                    "diagnostics": exc.diagnostics,
                },
            )
        except Exception as exc:  # noqa: BLE001 - 任何意外都清理半成品并返回 JSON
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
            logging.getLogger("wave.xmodem").exception("reconstruct failed")
            return JSONResponse(
                status_code=500,
                content={"ok": False, "error": {
                    "code": "internal_error",
                    "message": f"服务端还原失败：{type(exc).__name__}: {exc}",
                }},
            )
    finally:
        await file.close()

    job = Job(
        job_id=job_id,
        path=out_path,
        declared_length=length,
        created_at=time.time(),
        result=result,
    )
    jobs.put(job)
    return {
        "ok": True,
        "job_id": job_id,
        "download_url": f"/api/xmodem/jobs/{job_id}/download",
        **result,
    }


@router.get("/jobs/{job_id}")
async def get_job(job_id: str) -> JSONResponse:
    job = jobs.get(job_id)
    if job is None or not job.path.exists():
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": {"code": "job_not_found",
                                             "message": "还原任务不存在或已被清理"}},
        )
    return JSONResponse({"ok": True, "job_id": job.job_id,
                         "declared_length": job.declared_length,
                         "download_url": f"/api/xmodem/jobs/{job.job_id}/download",
                         **job.result})


@router.get("/jobs/{job_id}/download")
async def download_job(job_id: str):
    job = jobs.get(job_id)
    if job is None or not job.path.exists():
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": {"code": "job_not_found",
                                             "message": "还原文件不存在或已被清理，请重新上传还原"}},
        )
    filename = f"wave-reconstructed-{job.declared_length}B.bin"
    return FileResponse(
        job.path,
        media_type="application/octet-stream",
        filename=filename,
    )
