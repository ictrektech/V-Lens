# 发票 OCR 解析问题报告

记录时间：2026-12-02
环境：VOS 线上，`VOS_MODE=true`

## 1. 现象

发票 `id=3`（文件名 `ocr-test-invoice.png`）原图清晰，Scheduler OCR 能返回完整文字，但页面字段全部为空：

- 发票号码、开票日期、购方、销方有值
- 项目名称、金额、税额、价税合计为空
- 状态停在 `REVIEWING`（待校对）
- 左侧金额汇总框显示“待补录”

数据库实际状态：

```
invoices:      item_name / amount / tax_amount / total_with_tax = NULL
ocr_results:   raw_text 完整，但上述字段 = NULL
llm_results:   0 行
parsing_diffs: 0 行
```

`ocr_results.raw_text` 内容：

```
电子发票（普通发票）
发票号码：26310000008800000101
开票日期：2026年11月30日
购买方名称：四川测试科技有限公司
销售方名称：北京文具用品有限公司
项目名称：办公用品
金额：100.00税率：13%税额：13.00
价税合计：113.00
```

## 2. 根因

### 2.1 字段正则不匹配该发票格式（主因）

`packages/invoice-core/src/invoice_core/extract.py` 旧规则：

| 字段 | 旧规则要求 | 实际文本 |
|---|---|---|
| `total_with_tax` | `价税合计` 后必须有 `¥/￥` | `价税合计：113.00` |
| `amount` | `金额` 后不能有冒号 | `金额：100.00` |
| `tax_amount` | `税额` 后不能有冒号 | `税额：13.00` |
| `item_name` | 必须是 `*类别*名称` | `项目名称：办公用品` |

用这段原文实测旧规则，只能提取发票号、日期、购方、销方、税率。

已修正上述四条（代码已改，未部署）。修正后实测 9 个字段全部提取：

```
invoice_number=26310000008800000101
issue_date=2026-11-30
buyer_name=四川测试科技有限公司
seller_name=北京文具用品有限公司
item_name=办公用品
amount=100.00
tax_rate=13%
tax_amount=13.00
total_with_tax=113.00
```

### 2.2 同一张发票被并发解析，唯一约束冲突

日志：

```
IntegrityError duplicate key value violates unique constraint "ocr_results_invoice_id_key"
```

原因：`process_invoice` 有多个入口（上传、`POST /{id}/process`、`batch-reprocess`）。两个请求同时处理同一张票时，都先删除旧结果再插入新结果，第二个插入撞上 `invoice_id` 唯一约束，整个事务回滚。

已修：在 `backend/app/services/invoice_service.py` 增加按 `invoice_id` 的 `asyncio.Lock`，同一张票串行处理（代码已改，未部署）。

### 2.3 Scheduler OCR 上游被熔断

测试期间 `v-lens-ocr` 上游曾指向临时 worker，worker 删除后请求连续失败，Scheduler 将其置为 `circuit_open`，期间 OCR 返回 502/429。

已恢复：上游 `base_url` 为 `http://v-scheduler-ollama:11434/v1`，状态 healthy，`model_ids=["paddleocr-vl"]`。

注意：`POST /api/v1/upstreams/{id}/refresh` 会把模型列表刷成空（`no_models`），不要顺手调用；需要恢复时重新 `PUT` 上游并声明模型。

### 2.4 进程内 PaddleOCR 在 ARM 上失败

Scheduler OCR 不可用时，应用回退到进程内 PaddleOCR，日志：

```
PaddleOCR failed ... Tensor holds no memory
```

结果 `raw_text` 为空，进一步导致字段为空。该回退路径在 ARM 环境不可靠。

## 3. Scheduler 模型入口的差异（重点）

`/api/v1/models` 返回的模型带 `kind`、`capabilities`、`endpoints`；`/v1/models` 只返回 `id/name/owned_by`。

与 OCR 相关的两个入口：

```json
{
  "id": "paddleocr-vl",
  "kind": "chat",
  "capabilities": ["chat", "completion", "ocr", "vision"],
  "endpoints": ["chat_completions", "ocr"],
  "upstream_kind": "manual"
}
```

```json
{
  "id": "paddleocr-vl:latest",
  "kind": "chat",
  "capabilities": ["chat", "completion", "vision"],
  "endpoints": ["chat_completions"],
  "upstream_kind": "local"
}
```

实测同一个 `POST /v1/ocr`、同一张图：

| 模型名 | 结果 |
|---|---|
| `manual/paddleocr-vl` | HTTP 200，30.9 秒，返回完整文字 |
| `v-scheduler/ollama-qa/paddleocr-vl:latest` | HTTP 400，`no matching upstream supports this endpoint` |

`manual/paddleocr-vl` 是手动注册的上游 `v-lens-ocr`，声明了 `ocr` 端点：
`base_url=http://v-scheduler-ollama:11434/v1`，`protocol=openai`。

`paddleocr-vl:latest` 属于 Scheduler 自带的 ollama 池（`v-scheduler/ollama-qa`），自动发现只登记聊天端点。

将同一个模型以 manual 上游重新注册（模型 id `paddleocr-vl:latest`）后调用 `/v1/ocr`：

```
HTTP 503 SCHEDULER_BINDING_MISSING
scheduler resource binding is missing; approve and bind node, executor and model resources before managed inference
```

临时上游已删除，Scheduler 恢复原状。

`/scheduler/api/v1/executors` 中存在大量 `com.ictrek.v-scheduler.ollama` 执行器，指向
`http://v-scheduler-ollama-qa:11535/v1`，但 `paddleocr-vl:latest` 仍缺模型级绑定。

结论：`paddleocr-vl:latest` 走的是 Scheduler managed inference，需要平台侧完成 model binding；manual 上游是旁路，不需要 binding，可以正常 OCR。

### Image Studio 的做法不适用于 V-Lens

Image Studio 在 v-router 注册服务时声明：

```json
"scheduler": {
  "app_id": "com.ictrek.image-studio",
  "binding_endpoint": "/api/v1/scheduler/binding",
  "executor_base_url": "http://image-studio-backend:5000",
  "upstream_url": "http://image-studio-backend:5000"
}
```

Scheduler 主动调用它的 `/api/v1/scheduler/binding` 下发模型绑定。它的模型跑在 Image Studio 自己的进程里。

V-Lens 的 OCR 模型不在 V-Lens 进程里，而在 Scheduler 的 ollama 里。给 V-Lens 加 binding 端点不会让 Scheduler 把 ollama 的模型绑定给 V-Lens，因此该方案不成立。

## 4. 前端模型分组问题

`frontend/src/components/LLMConfigModal.tsx`：

```ts
const ocrModels = vModels.filter((m) => m.ocr);
const visionModels = vModels.filter((m) => !m.ocr);
```

问题：

1. 所有非 OCR 模型（文本、embedding、rerank）都被归入“视觉 / 多模态模型”。
2. OCR 卡片点击时执行 `setModel(m.id)`，覆盖视觉模型选择，导致 OCR 和多模态只能二选一。
3. 截图中的 `v-scheduler/ollama-qa/paddleocr-vl:latest` 被标 `OCR` 且 `使用中`，但它没有 `ocr` 端点，不能用于 `/v1/ocr`。

后端 `backend/app/services/model_registry.py` 目前调用 `/v1/models`，丢失了 `kind/capabilities/endpoints`，前端只能按名字猜。

## 5. 相关配置（当前线上）

```
V_SCHEDULER_OCR_MODEL=manual/paddleocr-vl
V_SCHEDULER_MODEL=v-scheduler/ollama-qa/paddleocr-vl:latest
OCR_MODEL_NAME=paddleocr-vl
OCR_MODEL_REPO=megemini/PaddleOCR-VL-GGUF
OCR_MODEL_HUB_URL=http://v-scheduler-model-hub:6005
```

Scheduler 上游：

```
v-lens-ocr
  kind=manual, protocol=openai
  base_url=http://v-scheduler-ollama:11434/v1
  model_ids=["paddleocr-vl"]
  owner=com.ictrek.v-scheduler
```

## 6. 未完成项

1. 正则修复、并发锁、前端分组改动均未部署到线上容器。
2. `paddleocr-vl:latest` 的 `SCHEDULER_BINDING_MISSING` 未解决，需要 Scheduler 侧模型绑定。
3. LLM 视觉解析返回 429/503，未排查完；`llm_results` 一直为空。
4. 多模态补充逻辑仍是无条件并行（`asyncio.gather(ocr_task, llm_task)`），并非“OCR 主路径 + 条件触发”。
5. 分节点 GPU 部署功能代码已提交（commit `d4191a4`），但测试部署已删除，当前未运行。

## 7. 建议的解决顺序

1. 部署主应用：正则修复 + 并发锁。
2. 用发票 3 重新解析，确认字段填满。
3. 修前端分组：OCR 组只放 `endpoints` 含 `ocr` 的模型；`:latest` 归视觉组；OCR/文本/多模态三个选择独立。
4. 后端模型列表改调 `/api/v1/models`，按 `kind/capabilities` 分类，过滤 embedding/rerank。
5. LLM 视觉改条件触发：OCR 缺关键字段或校验失败时才调用，只补空缺、不覆盖可信值。
6. 若必须让 `paddleocr-vl:latest` 走 `/v1/ocr`：在 Scheduler 完成模型绑定，或由平台侧把该模型标记 `ocr` 端点。

## 8. 复现命令

```bash
C=vos-app-com-ictrek-v-lens-01m8tby3aymcpwxk77pt31a15d-app-arm-cuda-1
D=vos-app-com-ictrek-v-lens-01m8tby3aymcpwxk77pt31a15d-invoice-db-1

# 查看 OCR 原文
docker exec $D psql -At -U postgres -d invoice_db \
  -c "select raw_text from ocr_results where invoice_id=3"

# 查看字段
docker exec $D psql -U postgres -d invoice_db \
  -c "select id,status,item_name,amount,tax_amount,total_with_tax from invoices where id=3"

# 实测 manual 上游 OCR
T=$(docker exec $C cat /var/lib/vos-context/access-token)
curl -sS -X POST http://127.0.0.1:22888/v1/ocr \
  -H "Authorization: Bearer $T" \
  -F 'model=manual/paddleocr-vl' \
  -F 'image=@/tmp/inv3.png;type=image/png'

# 实测 :latest（预期 400）
curl -sS -X POST http://127.0.0.1:22888/v1/ocr \
  -H "Authorization: Bearer $T" \
  -F 'model=v-scheduler/ollama-qa/paddleocr-vl:latest' \
  -F 'image=@/tmp/inv3.png;type=image/png'
```

## 9. 2026-12-02 实测补充与修复记录

以下结论全部来自当日线上实测（网关 `http://127.0.0.1:22888`，admin 令牌）。

### 9.1 卡片 2（`v-scheduler/ollama-qa/paddleocr-vl:latest`）应用侧确认无解

| 尝试 | 结果 |
|---|---|
| `PUT /api/v1/model-routing` `direct:true` 释放绑定 | 接口返回 200，但 `/v1/ocr` **0.003 秒返回 400**——网关按模型声明的 `endpoints` 是否含 `ocr` 过滤，不看 direct 标志 |
| `PUT /api/v1/upstreams/v-scheduler/ollama-qa` 补 `ocr` 端点 | **409** `STATE_CONFLICT`："only API-created upstreams can be changed here" |
| `DELETE` 该 upstream | 同样 **409**。平台托管记录（`kind=local`，调度器每次重启自动重建）应用侧不可改、不可删 |

结论：卡片 2 只能由平台管理员在 Scheduler 内部完成模型绑定/端点声明；应用侧接口全部被明确拒绝。**V-Lens 一律走卡片 1（manual upstream）思路，卡片 2 在界面上不再展示为 OCR 选项。**

### 9.2 卡片 1 的来历（实测证据）

- 镜像里只有注册代码，没有模型、没有注册记录。
- 注册记录 `v-lens-ocr`（`kind=manual`，`created_at=2026-12-01T08:25:57Z`）存在**网关数据库**中，由应用启动代码调用 `POST /api/v1/upstreams` 写入。
- 模型文件 `paddleocr-vl:latest`（ID `97c7081b7d06`，1.8GB）在 ollama 数据卷中，来自 modelhub 下载；调度器整机重建后仍在（持久卷）。
- 卡片 2 的 upstream `v-scheduler/ollama-qa` 的 `base_url` 是 `http://v-scheduler-ollama:11535/v1`，与卡片 1 指向的 `11434` 是**同一台 ollama 容器的两个端口**——两张卡片是同一份权重的两个入口。
- 下载的角色：模型文件进 ollama 后，平台自动扫描生成卡片 2；卡片 1 的路由从"有牌无货"变为可用。**一次下载同时喂饱两张卡片。**

### 9.3 换名注册思路端到端验证通过（路线 B）

`ollama cp paddleocr-vl:latest invoice-ocr-vl` 起别名 → `POST /api/v1/upstreams` 注册 manual upstream（声明 `ocr` 端点）→ `PUT /api/v1/model-routing` `direct:true`（格式 `<upstream_id>/<model>`）→ `/v1/ocr` 实测 **HTTP 200，发票字段完整返回（495 秒）**。验证后测试 upstream、别名、direct 标志均已清理/还原。

**注意：模型名不可与平台自动发现的名字撞车**（`paddleocr-vl:latest` 撞车时路由被平台截胡），新模型请使用不同名称或别名。

### 9.4 真正的运行时瓶颈：内存不足导致 ollama runner 被杀

- 机器 16GB 统一内存，GPU（Orin）仅剩 ~1.3Gi，模型 **95% 跑在 CPU**；swap 6.6/7.6Gi。
- 默认 `OLLAMA_CONTEXT_LENGTH=24576` 下推理中途崩溃：`model runner has unexpectedly stopped` / `llama-server chat error ... EOF`（OOM kill）。
- `/api/chat` 显式 `options.num_ctx=2048` 实测**跑通**（CPU 推理 1023 秒，字段完整）。OCR 用不到 24k 上下文；建议换大内存机器，或调低 `OLLAMA_CONTEXT_LENGTH`。

### 9.5 本次代码修复（对应 §7.3 / §7.4）

- 后端 `backend/app/services/model_registry.py`：`fetch_v_scheduler_models` 优先调用管理目录 `/api/v1/models`（经 `scheduler_admin.gateway_base()`，admin 令牌），按 `kind/capabilities/endpoints` 精确分类：`ocr` 仅当端点/能力声明 `ocr`；`vision` 仅当声明 `vision`；过滤 `embedding/rerank/tts/asr/unknown`；管理目录不可用时回退原 `/v1/models` 名称猜测逻辑。
- 前端 `frontend/src/components/LLMConfigModal.tsx`：V-Scheduler 模型分三组独立展示——OCR（仅真支持 `/v1/ocr` 的模型）、视觉/多模态（`vision && !ocr`）、文本模型（其余 chat），选择互不覆盖。
- 端点声明修复（节点功能遗留尾巴）：`backend/app/routers/nodes.py` 的 `_model_payload` 与 `backend/app/services/ocr_service.py` 的启动注册，`protocol=openai` 时原先只声明 `["chat_completions"]` 端点——按 §9.1 实测的网关行为，缺 `ocr` 端点声明会导致节点 worker/重启后的主模型**无法被 `/v1/ocr` 路由**。已改为 `["chat_completions", "ocr"]`。
- 验证：`tsc && vite build` 通过；`pytest tests/test_nodes.py tests/test_tenant_isolation.py` **16 passed**。

### 9.6 本地镜像替换脚本与一次数据卷事故记录

- 新增 `scripts/dev_swap.sh`：本地构建（`build_image.sh --no-push --no-feishu`，tag 与线上引用一致）后用 compose `up -d --force-recreate --pull never` 把新镜像换进跑着的 VOS 容器，并轮询容器内 `/api/health` 等待就绪。项目名/服务名/镜像引用一律从目标容器的 compose labels 读取——**对平台托管的 compose 文件操作必须带 `-p <project>`**，否则会生成同名服务的第二套容器。
- 事故记录（已恢复）：首次替换脚本漏了 `-p`，compose 以目录名 `rendered` 为项目名另起了一套容器，其 postgres 与平台 postgres **挂载同一数据卷**并发写入，损坏 WAL 尾部（`invalid magic number` / `PANIC: could not locate a valid checkpoint record`）。恢复：停库 → 备份数据目录 → `pg_resetwal` 重置 WAL → 起库，**数据零丢失**（3 张发票、3 条 OCR 结果完好），备份保留在 `/tmp/vlens_db_backup/`。stray 项目容器已 `down` 清除。教训：平台 compose 文件只能带正确项目名操作；共享数据卷的容器绝不允许第二个实例并发挂载。
- 待办：线上容器为旧镜像，需重新构建部署后生效（§6.1 的正则修复与并发锁同批部署）；§6.5（LLM 视觉条件触发）仍待实现。
