# OCR 模型路由与节点运行时故障处理

日期：2026-12-04
范围：本文只讨论 OCR 模型选择方向，以及 192 节点部署失败的复盘与要补的能力。**NFS 挂载问题不在本文范围内。**

## 1. 背景

当前 OCR 有三张托管模型卡片（PaddleOCR-VL 1.6、GLM-OCR、DeepSeek-OCR 3B），能力、显存、速度不同；另有一个内置的 PP-OCRv4（CPU）。用户不应逐个理解卡片差异，也不应在部署失败时反复点按钮。

目标：

1. 用户只选一个 `Auto`，由产品逻辑按任务选模型；高级用户可手动指定。
2. 模型增删、未下载、换版本、下线，都不能让 Auto 失效。
3. 节点运行时失败时，页面要把真实状态暴露给用户/平台，而不是让用户反复试。

## 2. 方向一：Auto 模型路由

### 2.1 策略绑定角色，不绑定模型

模型目录中每个模型带元数据：

- `role`：`fast` / `standard` / `precise` / `fallback`
- `capabilities`：`printed` / `tables` / `handwriting` / `multilingual` / `multi-page`
- `vram_gb`、`load_seconds`、`page_seconds`（实测值）
- `version`、`enabled`

路由策略只引用角色和能力，不写死模型 ID：

| 任务类型 | 首选角色 | 备选 | 资源上限 |
|---|---|---|---|
| 单页、清晰、标准票据 | fast | standard | 0 显存、1 页 |
| 多页、标准版式 | standard | precise | 5GB、20 页 |
| 密集表格、对账单 | precise + tables | standard | 8GB、10 页 |
| 手写、低质量扫描 | precise + handwriting | standard | 8GB、10 页 |
| 多语言、混合版式 | standard + multilingual | precise | 5GB |
| 未知/低置信 | standard | precise | 6GB |

### 2.2 解析顺序

1. 由任务特征得到需要的角色/能力；
2. 从目录里筛 `enabled` 且节点上 `ready` 的候选；
3. 优先已加载的模型（热模型），再按角色优先级；
4. 首选不可用时按 fallback 链降级/升级；
5. 全部不可用：返回明确的“无可用模型，需要准备”，并给出准备入口，不静默失败。

### 2.3 小模型先跑，质量门禁升级

不是所有请求都先分类。默认：

1. 小任务先走 `fast`；
2. 字段完整、置信度达标 → 直接返回；
3. 缺字段、表格错乱、置信度低 → 用 `standard/precise` 重跑同一张图；
4. 用户可手动“用更大模型重跑”。

这样大多数请求不占大显存，大任务才升级。

### 2.4 边界情况

- **卡片少一个**：目录里仍是 `missing`，Auto 跳过；页面显示“未安装”，不是消失。
- **没下载**：`missing/preparing`，Auto 不用；若它是最优，触发准备，同时用备选先跑。
- **新增模型**：目录加一条（角色/能力/显存），自动进入候选，不改代码。
- **更换模型**：改角色映射（如 `standard -> paddleocr-vl-1.7`），策略不变，旧版本保留可回滚。
- **下线模型**：`enabled=false`，保留历史；角色必须有备选。
- **全部不可用**：至少保留一个 `fallback` 角色。PP-OCRv4 目前就是这个角色（CPU、0 显存、永远可用）；删除它之前必须保证有替代的兜底模型。

### 2.5 页面

- 选择器只有 `Auto` + 手动指定；
- Auto 显示“为什么选它”（任务类型 → 角色 → 实际模型）；
- 手动选到未安装模型时显示“未安装/准备中”和准备按钮，不让请求直接失败；
- 结果页显示实际使用的模型，并提供“用更大模型重跑”。

### 2.6 验收标准

- 三个模型任意缺失/未下载/下线，Auto 仍能返回结果或明确的“需要准备”；
- 新增/替换模型只改目录数据；
- 单页清晰票据默认不占用大模型显存；
- 低置信结果能自动升级重跑，并保留两次结果。

## 3. 方向二：192 部署失败的复盘与要补的能力

### 3.1 现象

- 页面显示 192“运行时未就绪”；
- 点部署返回 409 `BUSY`，页面另一处可能弹 `Method Not Allowed`；
- 调度器记录 `vrs_ollama_nodes`：

```
node_id      01M83P7ATQBYZPPRQ3EDE6CHSA
state        remove_failed
owner        665f22b1ac444bdd9f85868884432792
images       scheduler: arm_20261204_catalog166nodes
             ollama:    l4t_20261203
last_error   OLLAMA_NODE_UNAVAILABLE
```

### 3.2 根因

1. 之前的删除/停止操作失败，记录进入 `remove_failed`；
2. 调度器状态机里 `remove_failed` 是死状态：`step` 只做 inspect，`deploy` 只接受 `failed/removed`，所以后续部署永远 `BUSY`；
3. node manager 对 owner/profile/镜像不合法统一返回 `ollama_node_profile_mismatch`，调度器对未知消息统一成 `OLLAMA_NODE_UNAVAILABLE`，错误信息不可区分；
4. V-Lens 页面只显示“运行时未就绪”，没有暴露 `state`/`last_error`，也没有“需要平台修复”的路径，导致用户只能反复点。

排查中确认过：用合法参数直接调 node manager 可以部署成功，说明节点和镜像本身没有问题；问题在调度器记录/状态机与错误映射。

### 3.3 V-Lens 要补的能力

1. **暴露真实状态**
   - 节点卡片显示 `missing / pending / ready / failed / remove_failed` 和 `last_error` 原文；
   - 不再只显示“暂不可用”。

2. **状态驱动的按钮**
   - `remove_failed/failed`：不显示“部署”，显示“需要平台修复”，给出记录 ID、状态、错误、时间和支持信息；
   - `pending`：禁用部署，显示进度；
   - `ready`：只显示“已就绪”，不再给部署/接入按钮；
   - 本地节点（如运行 V-Lens 的主机）不显示“部署后端”，只允许“接入已有”。

3. **不要写别人的数据库**
   - V-Lens 只读调度器状态，不做 `DELETE/UPDATE vrs_ollama_nodes`；
   - 提供“复制诊断信息”，让平台/运维处理；
   - 产品内不出现“修复并删除记录”的动作。

4. **错误码翻译**
   - `BUSY`、`MODE_CONFLICT`、`UNAVAILABLE`、`PROFILE_MISMATCH`、`OWNERSHIP_CONFLICT` 分别给出可执行的下一步；
   - 显示调度器的 `request_id`，方便平台查日志。

5. **部署前预检**
   - 调部署前先读节点状态；
   - 状态是 `remove_failed/failed` 时直接阻止并提示平台修复；
   - 避免用户连点造成更多失败记录。

6. **测试**
   - 增加状态机测试：`missing→pending→ready`、`remove` 失败、`remove_failed`、`BUSY`、`MODE_CONFLICT`、`UNAVAILABLE`；
   - 用假调度器覆盖，不依赖真实节点；
   - 页面测试覆盖“按钮按状态显示/隐藏”。

7. **可观测性**
   - 记录每次部署/接入的节点、请求、状态和 `request_id`；
   - 提供只读的“节点运行时诊断”面板（状态、镜像、owner、最后错误、最近时间）。

8. **运维 Runbook（只读优先）**
   - 调度器数据库：232 的 `v_scheduler`（`192.168.64.42:5432`）；
   - 记录表：`vrs_ollama_nodes`；
   - node manager：controller 容器内 `127.0.0.1:38121`；
   - 遇到 `remove_failed`：不要在产品里改库，按平台流程处理，或由平台提供重置接口。

### 3.4 要向平台反馈的问题

1. `remove_failed` 应该可重试，或提供“重置/重建”接口；`deploy` 应接受该状态；
2. node manager 的错误码要区分：owner 非法、profile 不匹配、镜像非法、节点不可达；
3. 调度器不应把未知错误统一成 `OLLAMA_NODE_UNAVAILABLE`，要保留上游 `msg`；
4. `remove` 在 runtime 已不存在时应视为成功，而不是进入 `remove_failed`。

### 3.5 验收标准

- 页面能准确显示 192 的真实状态和原因；
- `remove_failed` 时页面不再提供无效的部署按钮，而是明确“需要平台修复”；
- 同一节点不会因为连点产生多条失败记录；
- 上述状态机在测试中被覆盖；
- 产品代码不包含对 `vrs_ollama_nodes` 的写操作。

## 4. 不做的事

- 本文不处理 NFS 挂载/`nfs_available` 问题；
- 不在 V-Lens 内直接修改 V-Scheduler 的数据库；
- 不通过删除节点 runtime 来“应用权重方式”。
