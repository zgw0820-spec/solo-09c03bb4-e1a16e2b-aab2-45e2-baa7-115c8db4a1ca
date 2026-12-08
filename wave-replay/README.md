# wave-replay · 录波回放：XMODEM-CRC 串口留档还原

老录波仪的原始文件取不到时，值班员可在**回放页**上传「当次串口发送端的
二进制留档」，填入仪器登记的录波字节数，服务端按 XMODEM-CRC 规则把发送
记录还原成原文件供复盘。本仓库同时保留上一版「Range 字节取段 / 共用句柄
串段复现」面板（`/range.html`，接口与测试不变）。

---

## 一、XMODEM-CRC 留档还原（本次主功能）

### 1. 规则实现（与需求逐条对应）

- 只处理由 **SOH(`0x01`) 数据帧**与 **EOT(`0x04`)** 组成的 XMODEM-CRC
  发送记录，从首块开始；每帧数据固定 **128 字节**，整帧 133 字节：
  `SOH | 块号 | 块号反码 | 128B 数据 | CRC16/XMODEM(大端)`。
- **块号反码不符或 CRC 不符的块不计入录波**，只登记为坏帧（含偏移、帧序、
  线号与具体原因）；后续读到同线号的**有效重送**才补上该逻辑块。
- 同一逻辑块的有效重送：**内容相同只算一次**（去重计数）；**内容不同立即
  拒绝**（`content_conflict`，给出冲突帧偏移）。
- 块号线号按 8 位回绕：`255 → 0` 后的帧是**新逻辑块**。解析器用滚动逻辑
  序号（而非裸线号）定位块，回绕多次也不会串块；回绕事件单独记录。
- 读到**第一个 EOT** 时，必须同时满足：有效块从首块起**连续**、块数
  `⌈登记字节数 N / 128⌉` 与原档长度相符，才生成下载；**最后一块截断到
  N 字节**（帧内填充字节丢弃）。
- 以下情况返回 422/400 与**记录内字节偏移 + 中文原因**，本次不给下载：

  | 错误码 | 触发条件 | 位置字段 |
  | --- | --- | --- |
  | `illegal_frame_header` | 帧首字节既不是 SOH 也不是 EOT | `offset`（非法字节处）+ `byte` |
  | `truncated_frame` | SOH 帧剩余字节不足 132（断帧） | `offset`（帧首）+ 应有/实有字节 |
  | `missing_eot` | 读到 EOF 仍无 EOT | `offset`（EOF 位置） |
  | `missing_blocks` | 第一个 EOT 时连续块数 < `⌈N/128⌉` | `offset`（EOT）+ 缺失逻辑块/线号清单 |
  | `block_count_mismatch` | 有效块数多于登记长度应有块数 | `offset`（EOT） |
  | `content_conflict` | 同块有效重送内容不一致 | `offset`（冲突帧）+ 逻辑块号/线号 |
  | `unexpected_block` | 有效帧线号不符合发送顺序且不对应已收块 | `offset` |
  | `bad_declared_length` | 登记长度非正整数（表单层 400） | — |
  | `record_too_large` | 留档超过 `WAVE_MAX_UPLOAD_MB`（默认 512MB，413） | `offset` |

  失败响应同时带 `diagnostics`：累计计数器、有界事件时间线、坏帧明细、
  回绕明细，页面据此把「位置 + 原因」完整展示给值班员。

### 2. 内存有界设计

解析器（`app/xmodem.py`）按固定帧长顺序推进：输入侧只做 `1` 字节帧头与
`132` 字节帧体的小块读取（测试用包装流断言单次读不超过 132B，EOT 后
残余按 64KiB 计数丢弃）；每个确认的新块按逻辑序号 `seek + write` 到磁盘
任务文件，内存中只有当前帧、128B 载荷、计数器和 `deque(maxlen=...)`
定长事件环（时间线 200 / 坏帧 100 / 回绕 50；缺失清单最多回显 200 条）。
上传经 python-multipart  SpooledTemporaryFile（超过 1MB 落盘）。
**额外内存不随录波长度增长**；2 MiB（16384 块、64 次回绕）样例测试通过，
事件环长度严格有界。

### 3. Docker Compose 启动（要求方式）

```bash
cd wave-replay
docker compose up --build        # 或 docker-compose up --build
# 浏览器打开 http://localhost:8000/
```

- 镜像基于 `python:3.11-slim`，构建时安装依赖、生成旧面板用 4MiB 只读
  样例，并把 `data/xmodem/` 试跑留档 `COPY` 进镜像 `/app/data/xmodem`。
- 服务单 worker；健康检查 `GET /healthz`；页面在 `/`，旧面板在 `/range.html`。
- 可用环境变量：`WAVE_XMODEM_SAMPLES_DIR`（示例目录）、`WAVE_JOB_DIR`
  （还原输出目录，默认 `/tmp/wave-replay-jobs`）、`WAVE_MAX_UPLOAD_MB`
  （默认 512）、`WAVE_JOB_TTL_SECONDS`（默认 6h）、`WAVE_MAX_JOBS`（默认 50）。
- 还原任务输出保留在容器内任务目录，下载后仍可重复下载；超量/超时自动清理。

> 本交付所在沙箱**没有 docker CLI 与守护进程**，因此 Compose 未在本机实跑
> （见文末「验证与余项」）；compose YAML、Dockerfile 步骤已逐项静态核对，
> 依赖在 Python 3.11 虚拟环境中按同一版本实装，服务以与容器相同的
> `uvicorn app.server:app --workers 1` 方式实跑并通过全部端到端检查。

### 4. 本地直接运行（无 Docker 时）

```bash
cd wave-replay
python3 -m venv .venv                      # Debian 需 python3-venv；或用 get-pip.py
.venv/bin/python -m pip install -r requirements.txt
# 生成/刷新试跑留档（仓库已附带生成产物，通常无需重跑）
.venv/bin/python scripts/make_xmodem_samples.py
# 旧面板需要 data/sample.bin（仓库已附带 4MiB；缺失时）：
.venv/bin/python scripts/make_sample.py --out data/sample.bin --size 4194304
bash scripts/run_server.sh start           # http://127.0.0.1:8000/
# 或：.venv/bin/python -m uvicorn app.server:app --host 127.0.0.1 --port 8000
```

### 5. 网页试跑：随附留档

`data/xmodem/` 由 `scripts/make_xmodem_samples.py` 确定性生成，
`manifest.json` 登记每个样例的登记长度、预期结果与 SHA-256：

| 卡片 id | 文件 | 登记 N | 内容与预期 |
| --- | --- | --- | --- |
| `wrap` 回绕 | `wrap-255to0.bin` (34315B) | 33000（258 块） | 线号 1..255 后 **255→0** 计新块；末块 104B 有效；**成功**，还原 33000B |
| `retransmit` 重送 | `retransmit.bin` (4789B) | 4096（32 块） | 3 个坏 CRC/坏反码帧均由有效重送补齐；1 次相同内容重送去重；**成功** |
| `broken-tail` 断尾 | `broken-tail-frame.bin` (2055B) | 2048（16 块） | 末帧仅 60B 即中断；**失败 `truncated_frame` @偏移1995** |
| `missing-eot` | `missing-eot.bin` (1064B) | 1024 | 8 个完整帧后无 EOT；**失败 `missing_eot` @1064** |
| `content-conflict` | `content-conflict.bin` (1198B) | 1024 | 同块第二次有效重送内容不同；**失败 `content_conflict` @1064** |
| `missing-block` | `missing-block.bin` (1464B) | 2048 | 11 块后提前 EOT；**失败 `missing_blocks`，缺逻辑 12–16 块** |
| `bad-header` | `bad-header.bin` (137B) | 512 | 首块后出现非法帧头 `0x02`；**失败 `illegal_frame_header` @133** |

页面每张卡片有「载入表单」（自动填好登记字节数）与「直接试跑」
（载入并立即提交）；也可自行选择/拖拽任意留档文件并手填 N。
成功后显示核对摘要（块数、去重/坏帧/回绕计数、EOT 偏移、输出 SHA-256、
首块十六进制预览）与下载按钮；失败时显示错误码、原因、偏移徽标、
缺失块清单和坏帧/事件时间线，并明确提示本次不提供下载。

### 6. HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/xmodem/samples` | 试跑留档清单（含大小、sha256、预期） |
| GET | `/api/xmodem/samples/{id}/file` | 下载示例留档原始二进制 |
| POST | `/api/xmodem/reconstruct` | multipart：`file`（留档）+ `declared_length`（N 字符串）。成功 200 返回摘要与 `download_url`；规则失败 422（长度非法 400 / 超限 413） |
| GET | `/api/xmodem/jobs/{id}` | 查询还原任务摘要 |
| GET | `/api/xmodem/jobs/{id}/download` | 下载还原文件 `wave-reconstructed-{N}B.bin`（`application/octet-stream` + attachment） |

命令行手动验证示例：

```bash
curl -s -F "file=@data/xmodem/wrap-255to0.bin" -F "declared_length=33000" \
  http://127.0.0.1:8000/api/xmodem/reconstruct | python3 -m json.tool
curl -OJ http://127.0.0.1:8000/api/xmodem/jobs/<job_id>/download
```

### 7. 目录结构（新增/改动）

```
app/
  xmodem.py        【新】流式 XMODEM-CRC 解析/还原核心、CRC16、帧构造、错误模型
  replay.py        【新】/api/xmodem 路由、示例清单、任务登记与下载、有界清理
  server.py        【改】include_router(xmodem_router)（静态挂载之前）
  control.py/store.py/sample.py   旧 Range 面板后端（未改逻辑）
web/
  index.html        【重写】XMODEM 留档还原工作台（上传/登记/示例/结果/错误定位）
  range.html        【新，由旧 index.html 保留】旧 Range 取段面板
data/xmodem/        【新】7 个试跑留档 + manifest.json（生成产物，随镜像 COPY）
scripts/
  make_xmodem_samples.py 【新】确定性生成回绕/重送/断尾等留档与清单
tests/
  test_xmodem.py    【新】33 项核心 + 样例 + FastAPI TestClient 测试
  e2e_xmodem.py     【新】自管 uvicorn 的 27 项 HTTP 端到端检查
Dockerfile / docker-compose.yml / requirements.txt / .dockerignore 【改】
```

---

## 二、验证方式与实测结果（本机 Python 3.11.2 + FastAPI 0.165.2 + uvicorn 0.56.0）

```bash
.venv/bin/python tests/test_xmodem.py     # 33 项：CRC 向量、帧布局、裁剪、
                                          # 回绕(起始线号1与0两种)、坏帧补送、
                                          # 相同去重、冲突拒绝、各类定位、
                                          # 2MiB 长录波事件环有界、7 样例、
                                          # TestClient 接口与下载逐字节核对
.venv/bin/python tests/e2e_xmodem.py       # 27 项：自起 uvicorn(:8012) 真实 HTTP，
                                          # 7 样例上传/下载/错误码/偏移、页面、旧页
.venv/bin/python tests/test_unit.py        # 旧 Range 单元 16 项，全部 PASS
.venv/bin/python tests/e2e_check.py        # 旧 Range 端到端 37 项，失败 0
```

本次交付前实测：

1. **CRC 实现正确**：`crc16_xmodem(b"123456789") == 0x31C3` 标准校验向量。
2. **七个随附留档全部符合 manifest 预期**：两个成功样例下载字节与
   `app.sample.expected_bytes(0,N)` 逐字节一致且 SHA-256 相符；
   五个失败样例的错误码、偏移（1995/1064/1064/1463/133）全部命中。
3. **回绕**：`wrap` 样例 258 块，`wrap_count=1`，回绕事件定位逻辑第 256 块
   （0 基 index 255）线号 255→0；另有用例验证首块线号为 0 的变体在逻辑
   256 处回绕。
4. **重送语义**：`retransmit` 样例 `bad_frames=3 / duplicate=1 / new=32`，
   还原 4096B 哈希正确；冲突样例在第二帧偏移 1064 被拒。
5. **内存有界**：2 MiB / 16384 块合成记录解析成功、输出长度精确 2MiB、
   64 次回绕计数正确，而事件环分别被截到 ≤200 / ≤50；输入流读取长度
   断言帧解析阶段 ≤132B。
6. **接口与页面**：`tests/e2e_xmodem.py` 27/27 PASS（含 multipart 上传、
   下载 Content-Disposition、422 错误体、400/404）；两个页面的内联 JS
   均通过 `node --check` 语法校验。
7. **无回归**：旧 `tests/test_unit.py` 16/16、旧 `tests/e2e_check.py`
   37/37 全部通过（同一 `app.server` 挂载新路由后，Range 三阶段语义、
   单句柄 PID 不变等行为不变）。
8. **部署产物静态核对**：`docker-compose.yml` 通过 YAML 解析且字段完整；
   `requirements.txt` 中 `python-multipart==0.0.34` 已在本机 PyPI 实装；
   Dockerfile 引用的 `scripts/make_sample.py` 参数与 chmod 行为已核对；
   `.dockerignore` 不会排除 `data/xmodem/**`。

机器可读/可复跑的证据即上述测试输出；服务端 e2e 日志在
`traces/e2e-xmodem-server.out`（运行 `tests/e2e_xmodem.py` 时生成）。

---

## 三、设计备注、边界与未完成事项

- **未在本机实跑 Docker Compose**：当前沙箱无 `docker` CLI 且无守护进程
  （也无 sudo 安装）。已用等价方式验证：同一 Python 版本、同一组依赖版本、
  同一 uvicorn 启动命令均实跑通过；compose/Dockerfile 仅做静态与构建步骤
  核对。在有 Docker 的环境执行 `docker compose up --build` 应可直接起服务，
  但这一步的真实镜像构建/容器内验证留待交付环境执行。
- **未做真实浏览器点击自动化**（环境无 Chromium/Playwright）：页面逻辑经
  JS 语法检查 + 后端 API 全链路 e2e 覆盖；建议交付后在浏览器按三张
  「直接试跑」卡片人工过一遍交互（这也是题目要求的网页试跑入口）。
- 定位为值班内网/本机工具，**未做鉴权与 TLS**（与旧版一致）；上传上限
  默认 512MB，可经 `WAVE_MAX_UPLOAD_MB` 调整。
- 解析器对首块线号采用「首个有效帧锚定」（标准 XMODEM 首块线号 1 与
  首块线号 0 的变体都能正确还原）；线号序列按停等发送记录的顺序语义
  解析，跨 256 周期的同号重送按「最近已填同余块」比对。题目要求的
  回绕/重送/断尾场景与全部随附样例均按此验证。
- 旧 Range 面板（`/range.html`）及其测试、traces 保持原样可用；新首页
  与旧面板互相加了导航链接。
