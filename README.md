<div align="center">

# Invoice Manager

**开源自部署的中国数电发票 / 增值税电子发票识别、查重与报销单生成工作台**

*Self-hosted Chinese VAT / e-invoice workbench with local PaddleOCR + Vision LLM proofreading, deduplication, and reimbursement export for Docker & NAS.*

一款面向个人报销、小微企业财务与 NAS 玩家的开源发票管理工具：本地 PaddleOCR + AI 视觉大模型（Vision LLM）双引擎交叉核验，20 位全电票号防重，一键导出标准财务报销单 Excel、合并打印 PDF 与归档原件 ZIP。

[![Version](https://img.shields.io/badge/Release-v0.4.0-C2271D.svg)](https://github.com/stone16/Invoice-Manager/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-16A34A.svg)](LICENSE)
[![GHCR Multi-Arch](https://img.shields.io/badge/GHCR-amd64%20%7C%20arm64-2496ED.svg)](https://github.com/stone16/Invoice-Manager/pkgs/container/invoice-manager)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB.svg)](https://www.python.org/)
[![React 18](https://img.shields.io/badge/React-18-61DAFB.svg)](https://react.dev/)

[核心功能](#核心功能一览) · [NAS Docker 3 步部署](#nas-3-步免构建部署) · [模型与离线模式](#4-国内主流模型直连与纯离线模式) · [本地测试与开发](#本地测试与端到端试跑) · [路线图](#路线图)

</div>

<br/>

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/assets/workbench-light.png" alt="Invoice Manager 印鉴账本日间工作台" />
      <br/>
      <sub><b>暖纸日间 · 印鉴账本</b>（清晰票据台账与实时汇总）</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/assets/workbench-dark.png" alt="Invoice Manager 暗房审票夜间工作台" />
      <br/>
      <sub><b>暗房夜间 · 暗房审票</b>（低眩光夜间核对模式）</sub>
    </td>
  </tr>
</table>

---

## 为什么做 Invoice Manager？

月底整理报销最耗时的，从来不是存文件，而是**反复核对票号、金额、税额，排查重复报销，再手动做表贴票**。

- **不想把公司和个人发票传到陌生云端**：纯自部署（Self-Hosted），跑在自己的 NAS 或电脑上，所有票据和原件留在本地数据库。
- **不想被单一 OCR 错字坑到重做**：数电 PDF 直接无损读取矢量文字层；图片与扫描件支持本地 **PaddleOCR** + **AI 视觉大模型（Vision LLM）** 双引擎交叉校对，有差异直接标红定位。
- **不想为了整理几十张发票去买按张计费的商业软件**：MIT 开源协议，不填 API Key 也能纯离线运行。

---

## 核心功能一览

### 1. 印鉴账本 & 暗房审票双主题工作台

- **20 位全电发票号完整展示**：不省略、不截断，支持按票号、销方、项目快速检索，配合 `⌘K` / `Ctrl+K` 快捷命令面板直达常用操作。
- **单 / 多主体清晰切换**：按购买方抬头自动汇总，当前筛选范围内的票据数量、不含税金额、可抵扣税额、价税合计与费用科目 / 税率占比一目了然。
- **勾选即批量处理**：列表中勾选多张票据后，表头直接切换为批量操作栏，可一键修改状态、归入报销集、重新识别、导出或删除。
- **开箱即试**：首次打开空工作台时，可一键载入 **5 张合成演示发票**（覆盖双引擎差异、同票号重复、核定实报核减等典型场景），无需准备真实发票即可体验全流程。

---

### 2. 本地 OCR + AI 视觉双引擎空间对照校对

<p align="center">
  <img src="docs/assets/detail-proofread.png" alt="本地 OCR 与 AI 视觉双引擎空间对照校对" width="960" />
</p>

- **左右分栏原件直看**：右侧直接内联渲染高清 PDF / 图片原件，支持放大缩小、旋转、护眼反色与原件下载，告别切窗口对照。
- **字段 ↔ 票面双向联动**：鼠标悬停或点击左侧任意差异字段，右侧原件自动在对应位置高亮红框提示，一眼确认是 OCR 误认还是模型看偏。
- **一键裁决与手动兜底**：OCR 与 AI 识别不一致时自动标黄提醒，支持逐项点选采纳、整张「全部采纳 AI」，或直接手动输入正确值兜底。
- **票面金额与核定实报分开记**：保留发票原始价税合计的同时，单独记录「核定实报金额」与超标核减备注（如住宿超标自理部分），财务审核与个人对账都不混淆。

---

### 3. 报销集与全流程防重导出

<p align="center">
  <img src="docs/assets/reimbursement-sets.png" alt="报销集管理与财务单据一键导出" width="960" />
</p>

- **精确发票查重，防重复报销**：基于 20 位全电发票号精确查重——同一张发票把 PDF 和截图混在一起上传也能准确拦截；对同日同金额同销方给出疑似重复提醒。
- **红字 / 负数发票自动保留负号**：识别冲红发票时保留负数金额与税额，确保月度或批次汇总金额准确。
- **按批次组建报销集**：按月度或出差项目把发票归集整理，导出前统一检查重复与异常项。
- **财务可直接收单的三件套导出**：
  - **3-Sheet 标准财务报销单 Excel**：包含 **`汇总`**（按科目汇总、自动转换人民币大写金额 + 底部 **`填报人 / 财会审核 / 终审`** 三栏签字区）、**`明细`** 与 **`问题清单`**；
  - **多页合并打印 PDF**：自动按报销集顺序合成为一份连续 PDF，直接送打；
  - **规范命名原件 ZIP**：按统一命名规则打包所有原始发票文件，方便归档留存。

---

<!-- recommended-provider -->
### 4. 国内主流模型直连与纯离线模式

<p align="center">
  <img src="docs/assets/settings-providers.png" alt="国内主流大模型直连与纯本地 OCR 离线模式配置" width="960" />
</p>

在界面左侧「引擎与设置」中随时切换识别方案，配置保存在持久化卷 `/data/.env`，更新容器不丢失：

| 分组 | 支持的服务商 | 说明 |
|---|---|---|
| **国内直连常用** | **通义千问 DashScope**、**DeepSeek**、**智谱 GLM**、**Kimi / Moonshot**、**火山方舟豆包**、**硅基流动 SiliconFlow** | 人民币结算、直连低延迟，预填推荐视觉 / 文本模型 |
| **海外与 OpenAI 兼容聚合** | **OpenAI (GPT)**、**OpenRouter**、**Google Gemini**、**Anthropic Claude**、**自定义 OpenAI 兼容 / 聚合服务** | 原生与 OpenAI 兼容端点直连，同时兼容本地 **Ollama**、自建 vLLM 或企业内部网关 |
| **零成本离线方案** | **纯本地 OCR 模式（免费离线）** | 不填任何 API Key，数电 PDF 矢量提取 + 本地 PaddleOCR 识别，数据完全不出本机 |

> 配置后可先点击「测试连接」验证 Key 与模型可用性，再保存启用；如果部署在多人共享的局域网 NAS 上，可通过环境变量 `LLM_CONFIG_TOKEN` 为模型配置加一层访问口令。

---

## NAS 3 步免构建部署

面向 NAS 与个人服务器用户的标准部署方案：**单镜像、2 个容器（`app` + `db`）、仅暴露 1 个端口 `15173`**，原生提供 `linux/amd64` 与 `linux/arm64` 双架构镜像，已适配 **群晖 Synology、绿联 UGOS Pro、威联通 QNAP、飞牛 fnOS**。

### 命令行 3 步启动（Linux / macOS / Windows / SSH 连 NAS）

```bash
# 1. 下载生产编排文件
curl -fsSLO https://raw.githubusercontent.com/stone16/Invoice-Manager/main/deploy/docker-compose.yml

# 2. 后台拉取并启动服务（无需手建 .env，无需克隆源码）
docker compose up -d

# 3. 确认服务健康（返回 {"status":"ok",...} 即就绪）
curl -fsS http://127.0.0.1:15173/api/health
```

### NAS 图形界面部署

直接复制 [`deploy/docker-compose.yml`](deploy/docker-compose.yml) 粘贴到 NAS 的 Docker Compose / 项目面板中点击部署即可。完整的群晖、绿联、威联通、飞牛图文步骤、数据卷升级与 FAQ 请查看 **[`deploy/README.md`](deploy/README.md)**。

> **访问提示**：浏览器打开 `http://<NAS的IP>:15173`（例如 `http://192.168.1.100:15173`）。部署在 NAS 或远程服务器上时，**请务必将 `<NAS的IP>` 替换为设备实际局域网 IP 或域名，不要使用 `localhost`**。

### 开发者源码启动

```bash
git clone https://github.com/stone16/Invoice-Manager.git
cd Invoice-Manager
docker compose up -d --build
```

| 服务 | NAS / 单镜像部署 | 开发者源码模式 |
|---|---|---|
| Web 界面 | `http://<NAS的IP>:15173` | `http://localhost:15173` |
| API 文档（Swagger） | `http://<NAS的IP>:15173/docs` | `http://localhost:18080/docs` |
| 健康检查 | `http://<NAS的IP>:15173/api/health` | `http://localhost:18080/api/health` |

---

## 本地测试与端到端试跑

仓库测试分为 **L1 / L2 / L3** 三层，以下命令均在**仓库根目录**执行；全部使用 **100% 合成占位发票数据**，不依赖任何真实发票或第三方大模型 API Key。

### 当前已可测范围

- **已覆盖**：`packages/invoice-core` 纯 Python 内核单测（L1）、`backend` 接口/配置/报销集/安全边界单测（L2）、以及合成数电发票的本地脚本与 Docker 全链路 HTTP 闭环（健康检查 → 上传 → 解析 → 查询 → CSV / Excel 导出，L3）。
- **后续补齐**：`invoice-cli` 命令行整文件夹批量查重与归档测试将在下一里程碑补齐。

### L1：纯 Python 内核单测（零 Docker / 零 DB / 零 PaddleOCR）

仅需 Python 3.10+，在仓库外创建干净虚拟环境即可验证 `packages/invoice-core`：

```bash
python3 -m venv /tmp/im-l1-venv
/tmp/im-l1-venv/bin/pip install -e ./packages/invoice-core pytest
/tmp/im-l1-venv/bin/pytest packages/invoice-core/tests -v
```

预期输出摘要：`90 passed`（覆盖字段提取、红字负数票据解析、AI JSON 归一化、双引擎对账、PDF 文本提取与并发渲染、查重与异常风控、3-Sheet Excel 与合并 PDF 导出，以及核心包轻量依赖隔离校验）。

### L2：后端单测与兼容层验证

#### 方式一：Docker 容器运行（推荐，与 GitHub Actions CI 一致）

无需在宿主机安装 `paddlepaddle`，跨 macOS / Linux / Windows 均可一键复现：

```bash
docker build --target backend -t invoice-manager:local-test .
docker run --rm invoice-manager:local-test python -m pytest -v
```

预期输出摘要：`67 passed`（覆盖配置持久化与密钥安全边界、11 个模型预设与连通性校验、工作台汇总与演示数据接口、报销集与三件套导出、SPA 路由与健康检查降级）。如需在同一镜像内复验内核单测，可追加：

```bash
docker run --rm invoice-manager:local-test python -m pytest /packages/invoice-core/tests -v
```

#### 方式二：本机 venv 直跑（备选）

若本机已使用 Python 3.11 并安装完 `backend/requirements.txt` 与 `-e ./packages/invoice-core`，可直接执行：

```bash
cd backend && pytest tests -v
```

### L3：全合成假发票端到端试跑

#### L3(a) 纯 Python 一行命令试跑（零 Docker）

复用 L1 干净虚拟环境，运行内置合成发票脚本 [`scripts/smoke_local_e2e.py`](scripts/smoke_local_e2e.py)：

```bash
/tmp/im-l1-venv/bin/python scripts/smoke_local_e2e.py
```

脚本会在内存中生成一份标准电子普通发票文字层样例（全部采用占位值，不含真实税号、发票号或抬头），自动校验文字层提取、全字段解析与首页 PNG 渲染。预期输出摘要：

```text
[L3-core] PASS | pdf=3260B | text=266 chars | render=1190x1684 PNG (68215B)
[L3-core] fields | invoice_number=00000000000000000001 | issue_date=2025-11-05 | buyer=示例买方科技有限公司 | seller=示例卖方服务有限公司 | amount=1000.00 | tax=60.00 | total=1060.00
```

如需将合成 PDF 或渲染 PNG 落盘检查，可附加 `--output-pdf /tmp/sample-invoice.pdf --output-png /tmp/sample-page1.png`。

#### L3(b) 本地 Docker 全链路 HTTP 闭环

使用独立 Compose 项目名隔离数据卷与网络，向真实 `db` + `backend` 服务跑通「健康检查 → 上传合成 PDF → 轮询解析结果 → 列表/详情查询 → CSV & Excel 内容校验 → 自动清理记录」（注意：`docker-compose.yml` 固定了 `container_name` `invoice_db` / `invoice_backend`，若本机已有正在运行的开发栈或同名容器，请先停止，或按下方排障提示通过 override 文件重置容器名与端口避免冲突）：

```bash
# 1. 启动后端与 PostgreSQL（独立数据卷与网络）
docker compose -p invoice-e2e-smoke up -d --build backend

# 2. 等待健康检查返回 200
curl --retry 15 --retry-all-errors --retry-delay 2 -fsS http://127.0.0.1:18080/api/health

# 3. 跑通 HTTP 端到端闭环（验证后自动删除测试记录；如需保留可加 --keep-record）
/tmp/im-l1-venv/bin/python scripts/smoke_local_e2e.py --api-url http://127.0.0.1:18080

# 4. 清理测试容器、临时卷、本次构建镜像与临时 venv
docker compose -p invoice-e2e-smoke down -v --rmi local
rm -rf /tmp/im-l1-venv
# 可选：如已执行 L2，也可一并清理本地测试镜像
docker image rm invoice-manager:local-test
```

预期输出摘要（其中 `excel` 体积含时间戳元数据，约 5.5 KB，存在数个字节浮动属正常现象）：

```text
{"status":"ok","database":"healthy","service":"发票管理系统"}
[L3-core] PASS | pdf=3260B | text=266 chars | render=1190x1684 PNG (68215B)
[L3-core] fields | invoice_number=00000000000000000001 | issue_date=2025-11-05 | buyer=示例买方科技有限公司 | seller=示例卖方服务有限公司 | amount=1000.00 | tax=60.00 | total=1060.00
[L3-api ] PASS | url=http://127.0.0.1:18080 | id=1 | status=已确认 | list_total=1 | csv=460B | excel=5540B | cleaned_up=True
```

### 排障提示

- **Python 版本与 venv 隔离**：L1 支持 Python 3.10+，建议始终在仓库外临时目录（如 `/tmp/im-l1-venv`）建虚拟环境；L2 因 `backend/requirements.txt` 锁定了 `paddlepaddle==2.6.2`（macOS ARM64 / Python 3.12+ 宿主机通常无对应 wheel），建议优先使用 Docker 容器方式运行。
- **首次启动等待健康检查**：PostgreSQL 初始化与 `uvicorn` 建表需要数秒；若启动后立刻访问 `/api/health` 出现连接重置，等待 3–10 秒重试或运行 `docker compose -p invoice-e2e-smoke ps` 确认状态为 `healthy`。
- **端口或容器名冲突**：`docker-compose.yml` 默认占用 `5435`（DB）、`18080`（Backend）、`15173`（Frontend）并带有固定 `container_name`（`invoice_db` / `invoice_backend`）。若宿主机端口已被占用或已有开发栈运行，可先停止现有栈，或创建临时 override 文件覆盖容器名与端口后启动，并同步调整 `curl` 健康检查 URL 与 `--api-url`。
- **数电 PDF 与图片识别差异**：`smoke_local_e2e.py` 生成的合成数电 PDF 带完整文字层，后端直接通过 `pdfplumber` 快速解析，**不会触发 PaddleOCR 模型下载，也无需配置 LLM Key**；若上传扫描件 PDF 或 JPG/PNG 图片，首次会自动下载 PaddleOCR 中文模型（详见 [`deploy/README.md`](deploy/README.md)）。

---

## 目录结构

```text
Invoice-Manager/
├── packages/invoice-core/     # 纯 Python 发票内核（PDF 文本提取、解析、对账、风控查重、Excel/PDF 导出）
├── backend/                   # FastAPI 异步后端（PostgreSQL、PaddleOCR、多模型适配、报销集与 REST API）
├── frontend/                  # React 18 + TypeScript 前端（印鉴账本 / 暗房审票双主题工作台）
├── deploy/                    # NAS / 单镜像生产部署编排（docker-compose.yml 与中文部署指南）
├── docs/assets/               # 新版实跑截图与 GitHub Social Preview 名片图
├── scripts/                   # 合成发票本地端到端试跑脚本（smoke_local_e2e.py）
├── Dockerfile                 # 多阶段单镜像构建（web → backend → app）
└── docker-compose.yml         # 开发者本地源码编排
```

---

## 常见问题

<details>
<summary><b>Q：不配置大模型 API Key 能正常使用吗？</b></summary>

可以。默认就是**纯本地 OCR 模式**——数电 PDF 直接提取矢量文字层，图片和扫描件用本地 PaddleOCR 识别，无需联网调用任何外部大模型。需要更稳的模糊票面识别与双引擎交叉校验时，再在「引擎与设置」中填入国内或海外模型 Key 即可。
</details>

<details>
<summary><b>Q：支持哪些格式与发票类型？</b></summary>

支持 **PDF、JPG、PNG** 批量上传，重点针对中国**数电发票（全电发票）、增值税电子普通发票、增值税电子专用发票**优化，自动识别红字/负数发票并保留负号。
</details>

<details>
<summary><b>Q：数据存在哪里？隐私安全吗？</b></summary>

全部票据记录、原始文件和配置都保存在你自己的 Docker 卷（PostgreSQL 与本地持久卷 `/data`）中。纯离线模式下数据完全不出本机；开启 AI 视觉模型后，仅在识别时将对应发票发往你所选的模型服务商。
</details>

<details>
<summary><b>Q：老旧 x86 NAS（如 J4125 / N5105）可以运行吗？</b></summary>

可以部署并正常解析**数电 PDF 发票**（直接读取矢量文字层，不依赖 CPU AVX 指令集）。如果老旧无 AVX 的 x86 设备需要识别手机拍照或扫描件图片，详情与限制请参考 [`deploy/README.md`](deploy/README.md) 中的常见问题章节。ARM64 NAS（如群晖 / 绿联 ARM 机型、树莓派、Apple Silicon）不受此限制。
</details>

---

## 路线图

- [x] **v0.1 – v0.3**：PaddleOCR 识别、基础双源比对、Docker 化与早期界面迭代
- [x] **v0.4.0**（当前版本）：单镜像多架构 NAS 3 步部署、11 个国内外模型预设 + 纯离线模式、印鉴账本 / 暗房审票双主题工作台、原件 ↔ 字段空间联动校对、20 位票号精确防重、报销集与 3-Sheet Excel / 合并 PDF / 规范命名 ZIP 一键导出
- [ ] **下一阶段**：OFD / 数电 XML / ZIP 压缩包批量导入
- [ ] **下一阶段**：命令行批量工具（`invoice-cli`），支持整文件夹一键解析、查重与报销打包
- [ ] **规划中**：多用户权限与角色管理、审批流与更多票据类型适配

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源，可自由使用、修改与商业部署，请保留原始版权声明。

欢迎通过 [Issues](../../issues) 反馈问题或提出需求；如果这个项目帮你在月底少加了一小时班，欢迎点一颗 ⭐ Star！

## VOS OCR 模型与权重

在「节点管理 → OCR 模型」查看 PaddleOCR-VL 1.6、GLM-OCR 和 DeepSeek-OCR，均通过 V-Scheduler 的 Ollama 运行，权重使用 GGUF。卡片上的目标来自 V-Scheduler 已就绪的后端。在「节点管理」选择节点并部署或接入 V-Scheduler 的 Ollama。

1. 用 VOS 管理员账户打开卡片，找到目标节点并选择「准备权重」。
2. 自管理节点在模型卡片点击「节点下载」，由该节点的 Model Hub 下载。NFS 自动登记主节点已校验且目标可读取的同一版本。复制方式由 V-Scheduler 将主节点权重传至目标。V-Lens 不创建分节点推理容器。
3. 权重就绪后模型自动加入 V-Scheduler 的 `v-lens-managed-ocr` 上游。常规 OCR 仍默认使用主节点，处理单张发票时可选择已就绪的模型及节点。外部调用使用在 V-Scheduler 授权给模型的 Key。
4. 卡片分别显示「模型就绪」和「已注册」。如果权重已就绪，卡片会继续等待自动注册。切换 V-Scheduler 的权重设置时，旧登记退出可用模型列表，符合新设置的权重就绪后重新登记。

### API

VOS 基路径为 `/app/com.ictrek.v-lens`。从侧栏「关于 → API 文档」打开接口参考。

- `GET /api/ocr/models` 返回 `models[]`，包括字符串 `id`、`name`、`runtime`、`source`，可空 `repository`、布尔值 `primary` 和 `branch`、可空 `provisioning`。新增模型的 `source` 为 `scheduler-ollama`，`repository` 是 Ollama 模型引用，`provisioning` 为 null，状态从节点接口读取。
- `GET /api/ocr/managed/targets` 需要 VOS 管理员 Bearer 令牌。返回 `targets[]`，包含字符串 `id`、`name`、`profile`、下载方式 `method`（`download`、`nfs`、`ssh`），以及以模型 ID 为键的 `models`。状态值为 `missing`、`preparing`、`ready`、`failed`。Model Hub 无法读取时该目标的 `models` 为空。
- `POST /api/ocr/managed/{node_id}/{model_id}/prepare` 需要同一管理员权限。无请求体。`node_id` 使用上一步返回的 ID，主节点为 `primary`。`model_id` 为 `paddleocr-vl-1.6`、`glm-ocr` 或 `deepseek-ocr`。返回 HTTP 202 和 `{"state":"preparing"}` 或 `{"state":"ready"}`。轮询节点接口查看结果。404 表示模型或已就绪节点不存在，503 表示 V-Scheduler 或主节点 Model Hub 不可用，409 可表示该节点已有其他准备任务，可在 V-Scheduler 检查并等待后重试。
- `GET /api/nodes/available` 返回已登录用户可选的 OCR 路由，包含 `model_id`、`node_name` 和 `profile`。调用 V-Scheduler OCR 时用该完整 `model_id`。
- 已有的 `POST /api/nodes/deployments` 为旧客户端保留，返回 409 `OCR_DEPLOY_RUNTIME_IN_SCHEDULER`，请从 V-Scheduler 部署节点后端。

## VOS OCR weights and nodes

Open **Nodes → OCR models**. PaddleOCR-VL 1.6, GLM-OCR Q8_0 and DeepSeek-OCR 3B use GGUF weights and Scheduler-managed Ollama. In **Nodes**, select a node and deploy or attach its V-Scheduler-managed Ollama runtime. As a VOS administrator, select **Prepare weights** on a model card for the appropriate node. A self-managed node downloads in its own Model Hub. NFS automatically registers the exact version verified by the primary and readable on the target. Copy mode transfers verified weights from the primary. Ready models enter the `v-lens-managed-ocr` upstream automatically. Invoice OCR uses the primary node by default. You can choose a ready node and model for an individual invoice. External callers use a V-Scheduler key authorized for the model.

The model card displays **Model ready** and **Registered** independently. Manage runtime start, stop, and deployment in **V-Scheduler → Node Management → Remote Node Backends**. Existing API contracts remain available to legacy clients.

Find the API in the sidebar under **About → API documentation**. Under VOS, prefix routes with `/app/com.ictrek.v-lens`. `GET /api/ocr/models` returns the model cards. For `source: "scheduler-ollama"`, `repository` is the Ollama reference and `provisioning` is null. With a VOS administrator bearer, use `GET /api/ocr/managed/targets` to read target IDs, names, profiles, weight methods (`download`, `nfs`, `ssh`), and per-model statuses (`missing`, `preparing`, `ready`, `failed`). An unreachable Model Hub has an empty status map. Send a bodyless POST to `/api/ocr/managed/{node_id}/{model_id}/prepare` to prepare a model. Use `primary` for the primary node, and one of `paddleocr-vl-1.6`, `glm-ocr`, or `deepseek-ocr` for the model. The response is 202 with `state` of `preparing` or `ready`. Poll the targets endpoint. A 404 means the target or model is unavailable, a 503 means the scheduler or primary Model Hub is unavailable, and a 409 can indicate a conflicting in-progress job. `GET /api/nodes/available` exposes the qualified model ID to authenticated invoice users. Legacy worker deployments can be stopped or removed. The legacy deployment POST now returns 409 with `OCR_DEPLOY_RUNTIME_IN_SCHEDULER`.

分节点识别通过 V-Scheduler 的 `POST /scheduler/api/v1/ollama-nodes/{id}/ocr` 调用已部署的 Ollama，沿用 V-Scheduler 的权重管理模式。需要提供该接口的 V-Scheduler 版本。主节点和分节点均按 OCR 请求限制上下文。

Branch OCR uses `POST /scheduler/api/v1/ollama-nodes/{id}/ocr` on V-Scheduler. The endpoint runs an existing Ollama runtime with a bounded OCR context and the weights already prepared by Model Hub. Upgrade V-Scheduler before using branch OCR.

### 在 V-Scheduler 调用 V-Lens Auto / Call V-Lens Auto through V-Scheduler

Auto 仅在 V-Lens OCR 上游与探测的 Ollama 是同一服务时，把 Ollama 已安装的模型加入本机候选。使用 PaddleOCR 或其他独立 OCR 上游时，Auto 保留配置的模型和已注册的可用节点。调用仍使用 `POST /v1/ocr` 和 `model=v-lens-auto`。

Auto offers installed Ollama models only when V-Lens uses that Ollama service as its OCR upstream. A separate OCR upstream, such as PaddleOCR, uses the configured model and available registered nodes. Call it with `POST /v1/ocr` and `model=v-lens-auto`.


先安装 V-Scheduler 0.0.177 或更新版本，再启动 V-Lens。应用用 VOS 管理上下文自注册 OCR 模型 `v-lens-auto`，每 30 秒续期，90 秒未续期的登记退出可用目录。可在「V-Scheduler → 模型与上游」或 `GET /v1/models` 查看。若未出现，确认两应用都已启动且 V-Lens 能读取 VOS 注册令牌。

Install V-Scheduler 0.0.177 or later before starting V-Lens. V-Lens self-registers `v-lens-auto` with the VOS management context. It renews every 30 seconds and the registration expires after 90 seconds without renewal. Look under **V-Scheduler → Models & upstreams**, or call `GET /v1/models`. If the entry is missing, check both services and the V-Lens registration credential.

```sh
curl -fsS "$VOS_URL/api/com.ictrek.v-scheduler/v1/ocr" \
  -H "Authorization: Bearer $VOS_TOKEN" \
  -F 'model=v-lens-auto' -F 'image=@scan.png'
```

上传单张 PNG、JPEG 或 WebP，最多 10 MiB。响应使用统一 OCR 格式 `ocr.result`，包括 `model`、`text`、`coordinate_space` 和 `blocks[]`。缺少坐标或置信度的文本块保留文本，相应值为 null。V-Lens 决定 OCR 级联，并使用调用者凭证请求具体模型。429 时等待并重试，502 时检查 V-Lens 和底层 OCR 服务，504 表示上游超时。需要结构化发票字段或 PDF 时，使用 V-Lens 的 `POST /api/invoices/extract` 和 `model=auto`。

Send a single PNG, JPEG, or WebP up to 10 MiB. The response is the unified `ocr.result` with `model`, `text`, `coordinate_space`, and `blocks[]`. Text blocks retain their content when geometry or confidence is unavailable, with null in those fields. V-Lens runs the cascade and uses the caller credential for concrete model requests. Retry after a 429, check V-Lens and its OCR backends after a 502, and treat 504 as an upstream timeout. For PDF or structured invoice fields, use V-Lens `POST /api/invoices/extract` with `model=auto`.

### OCR runtime API / OCR 后端 API

`PUT /api/ocr/managed/{node_id}/runtime?mode=managed|existing` requires a VOS system administrator bearer. Use a branch node ID from `GET /api/ocr/managed/targets`. Send no body. `managed` deploys the Scheduler runtime, and `existing` attaches an existing supported runtime. The response is the Scheduler node receipt. Poll `runtime_state` in the target list until `ready`. A 404 means the node is absent. A 409 can indicate an incompatible runtime, node profile, or a deployment conflict. A 503 means the Scheduler or its service credential is unavailable. The model preparation POST also returns 409 `OCR_MANAGED_RUNTIME_NOT_READY` if the runtime is pending.

使用 VOS 系统管理员 Bearer 令牌，无需请求体。节点 ID 从 `GET /api/ocr/managed/targets` 获取。查询参数 `mode=managed` 部署 V-Scheduler 的后端，`mode=existing` 接入已有后端。响应为调度器节点回执。轮询目标接口的 `runtime_state`，直到 `ready`。404 表示节点不存在，409 表示后端、Profile 不兼容或部署冲突，503 表示调度器或服务凭据不可用。后端未就绪时，模型准备接口返回 409 `OCR_MANAGED_RUNTIME_NOT_READY`。

### VAI build notifications

GitHub Actions reports new VAI product builds to the VAI Feishu group using repository secrets `FEISHU_APP_ID`, `FEISHU_APP_SECRET` and `VAI_FEISHU_CHAT_ID`. Failures include job and step details when available, plus a link to the run. VOS store publication is reported separately by vos-publisher.

For image builds, sync `.github/vai_notify.py` with the source and install Python 3. The build host uses `~/.feishu.json` and resolves the unique VAI group unless `VAI_FEISHU_CHAT_ID` is set. Notification failures preserve the build exit code. Covered scripts: `ictrek.app/scripts/build_image.sh`.
