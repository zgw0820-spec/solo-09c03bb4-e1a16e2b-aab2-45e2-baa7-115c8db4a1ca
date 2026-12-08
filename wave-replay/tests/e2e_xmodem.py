#!/usr/bin/env python3
"""XMODEM 留档还原端到端验证：真实 uvicorn 进程 + HTTP 上传/下载。

默认自管一个 uvicorn 子进程（端口 8012），也可用 --base-url 指向
`docker compose up` 暴露的服务，例如：

    .venv/bin/python tests/e2e_xmodem.py --base-url http://127.0.0.1:8000

覆盖：首页/旧页、示例清单与示例文件、七个随附留档的上传还原、
成功样例的下载字节逐字节核对、失败样例的 422/错误码/偏移、
登记长度校验、任务 404。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.sample import expected_bytes  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))


def wait_health(client: httpx.Client, base: str) -> bool:
    for _ in range(100):
        try:
            r = client.get(f"{base}/healthz", timeout=2)
            if r.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.3)
    return False


def run_checks(base: str) -> int:
    client = httpx.Client(base_url=base, timeout=60.0)

    check("healthz 200", client.get("/healthz").status_code == 200)

    home = client.get("/")
    check("首页是 XMODEM 还原工作台",
          home.status_code == 200 and "XMODEM-CRC" in home.text
          and "/api/xmodem/reconstruct" in home.text)

    legacy = client.get("/range.html")
    check("旧版 Range 面板仍可访问 /range.html",
          legacy.status_code == 200 and "串段" in legacy.text)

    r = client.get("/api/xmodem/samples")
    check("GET /api/xmodem/samples 200", r.status_code == 200, str(r.status_code))
    samples = r.json().get("samples", []) if r.status_code == 200 else []
    ids = {s["id"] for s in samples}
    check("清单含回绕/重送/断尾三个必备样例",
          {"wrap", "retransmit", "broken-tail"} <= ids, f"ids={sorted(ids)}")
    check("清单共 7 个样例", len(samples) == 7, f"n={len(samples)}")

    # 示例文件下载与磁盘一致
    s0 = next(s for s in samples if s["id"] == "wrap")
    rf = client.get(f"/api/xmodem/samples/wrap/file")
    disk = (ROOT / "data" / "xmodem" / s0["file"]).read_bytes()
    check("示例文件接口返回原始留档", rf.status_code == 200 and rf.content == disk)

    for s in samples:
        path = ROOT / "data" / "xmodem" / s["file"]
        with path.open("rb") as fh:
            resp = client.post(
                "/api/xmodem/reconstruct",
                files={"file": (s["file"], fh, "application/octet-stream")},
                data={"declared_length": str(s["declared_length"])},
            )
        label = f"样例 {s['id']}（N={s['declared_length']}）"
        if s["expect"] == "ok":
            ok = resp.status_code == 200 and resp.json().get("ok") is True
            check(f"{label} 上传还原 200", ok, f"status={resp.status_code} body={resp.text[:200]}")
            if not ok:
                continue
            body = resp.json()
            dl = client.get(body["download_url"])
            want = expected_bytes(0, s["declared_length"])
            dl_ok = (dl.status_code == 200 and dl.content == want
                     and hashlib.sha256(dl.content).hexdigest() == s["reconstructed_sha256"])
            cd = dl.headers.get("content-disposition", "")
            check(f"{label} 下载文件逐字节等于原档规则且 sha256 相符", dl_ok,
                  f"bytes={len(dl.content) if dl.status_code == 200 else '-'}")
            check(f"{label} 下载带 attachment 文件名",
                  "attachment" in cd and f"{s['declared_length']}B.bin" in cd, cd)
            if s["id"] == "wrap":
                check("回绕样例记录 wrap_count=1 且定位逻辑 255",
                      body.get("wrap_count") == 1
                      and body["wrap_events"][0]["logical_index"] == 255,
                      f"wrap_count={body.get('wrap_count')}")
            if s["id"] == "retransmit":
                check("重送样例 dup=1 bad=3 new=32",
                      body.get("duplicate_blocks") == 1 and body.get("bad_frames") == 3
                      and body.get("new_blocks") == 32,
                      f"dup={body.get('duplicate_blocks')} bad={body.get('bad_frames')} new={body.get('new_blocks')}")
        else:
            ok = (resp.status_code == 422
                  and resp.json().get("ok") is False
                  and resp.json()["error"]["code"] == s["expected_code"]
                  and isinstance(resp.json()["error"].get("offset"), int))
            err = resp.json().get("error", {}) if resp.status_code == 422 else {}
            check(f"{label} 按预期拒绝 {s['expected_code']} 并给出偏移",
                  ok, f"status={resp.status_code} code={err.get('code')} offset={err.get('offset')}")
            check(f"{label} 失败响应带诊断事件",
                  bool(resp.json().get("diagnostics")) if resp.status_code == 422 else False)

    # 登记长度非法
    wrap_path = ROOT / "data" / "xmodem" / "wrap-255to0.bin"
    with wrap_path.open("rb") as fh:
        resp = client.post(
            "/api/xmodem/reconstruct",
            files={"file": ("wrap.bin", fh, "application/octet-stream")},
            data={"declared_length": "not-a-number"},
        )
    check("非法登记长度返回 400 bad_declared_length",
          resp.status_code == 400 and resp.json()["error"]["code"] == "bad_declared_length",
          f"status={resp.status_code}")

    resp = client.get("/api/xmodem/jobs/does-not-exist/download")
    check("未知任务下载返回 404", resp.status_code == 404)

    client.close()
    failed = [n for n, ok, _ in results if not ok]
    print(f"\n端到端检查 {len(results)} 项，失败 {len(failed)} 项")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="", help="指向已运行服务则不自起进程")
    parser.add_argument("--port", type=int, default=8012)
    args = parser.parse_args()

    if args.base_url:
        return run_checks(args.base_url.rstrip("/"))

    data = ROOT / "data" / "sample.bin"
    if not data.exists() or data.stat().st_size < 4 * 1024 * 1024:
        subprocess.run([sys.executable, str(ROOT / "scripts" / "make_sample.py"),
                        "--out", str(data), "--size", "4194304"], check=True)

    (ROOT / "traces").mkdir(exist_ok=True)
    env = os.environ.copy()
    env.update({
        "WAVE_DATA": str(data),
        "WAVE_CHUNK_SIZE": "65536",
        "WAVE_INTERLEAVE_DELAY": "0.05",
        "WAVE_INTENT_LOG": str(ROOT / "traces" / "intent-xmodem.log"),
    })
    log = open(ROOT / "traces" / "e2e-xmodem-server.out", "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.server:app",
         "--host", "127.0.0.1", "--port", str(args.port), "--workers", "1"],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        with httpx.Client() as client:
            if not wait_health(client, f"http://127.0.0.1:{args.port}"):
                print("服务未就绪，服务器日志末尾：")
                log.flush()
                print((ROOT / "traces" / "e2e-xmodem-server.out").read_text()[-3000:])
                return 2
        return run_checks(f"http://127.0.0.1:{args.port}")
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())
