FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WAVE_DATA=/data/sample.bin \
    WAVE_CHUNK_SIZE=65536 \
    WAVE_INTERLEAVE_DELAY=0.05 \
    WAVE_XMODEM_SAMPLES_DIR=/app/data/xmodem \
    WAVE_JOB_DIR=/tmp/wave-replay-jobs \
    WAVE_MAX_UPLOAD_MB=512

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY web ./web
COPY scripts ./scripts
# 网页试跑用的 XMODEM-CRC 留档（回绕 / 重送 / 断尾等，由
# scripts/make_xmodem_samples.py 生成并随仓库交付）。
COPY data/xmodem ./data/xmodem

# 只读录波样例：构建时生成并置为 0444（旧 Range 取段面板使用）
RUN python scripts/make_sample.py --out /data/sample.bin --size 4194304 \
    && chmod 0444 /data/sample.bin

EXPOSE 8000

# 单 worker：所有请求共用同一服务进程；XMODEM 解析在工作线程中流式进行
CMD ["uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
