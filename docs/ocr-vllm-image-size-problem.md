# OCR GPU 方案镜像体积问题（19.7GB）调查记录

> 状态：问题记录 + 备选方案实测，尚未决策。
> 相关提交：`b481d55 feat(ocr): bootstrap the VL weights from the model hub on first start`
> 本文不随提交入库，仅作讨论底稿。

## 1. 现象

AMD64 CUDA 方案发版时，`v-lens-ocr` 镜像推送需要上传十几 GB 层：

```
=> pushing layer 4cfc416a1007  87.00MB / 8.52GB
=> pushing layer ...            ...    / 5.95GB
=> pushing layer ...            ...    / 2.23GB
```

本地镜像事实（`docker images` / `docker history` 实测，2026-12-01）：

| 镜像 | 大小 |
| --- | --- |
| `vllm/vllm-openai:v0.18.1-cu130`（基础） | 19.66 GB（19,664,955,054 B） |
| `ictrek/v-lens-ocr:amd_20261201_5`（本次） | 19.7 GB |
| `ictrek/v-lens-ocr:amd_20261201_4`（17:47，权重烘焙版） | 21.6 GB |
| `ictrek/v-lens:amd_20261201_5`（V-Lens 主应用） | 2.21 GB |

`v-lens-ocr:amd_20261201_5` 相对基础镜像只多了一层 **6.82 kB**（`COPY docker/ocr_vllm_entrypoint.py`）。

## 2. 体积构成

全部来自 vLLM 官方镜像本身：

```
8.52GB  RUN |7  CUDA_VERSION=13.0.1 ...   （CUDA/cuDNN 运行时依赖）
5.95GB  RUN |6  CUDA_VERSION=13.0.1 ...   （PyTorch 等）
2.23GB  RUN |5  CUDA_VERSION=13.0.1 ...
909MB   RUN |8  ... INSTALL_KV_CONNECTORS
647MB / 506MB / 323MB / 315MB ...
────────────────────────────────────────
19.66GB  合计
```

关键结论：

- **权重不在镜像里**。PaddleOCR-VL-1.5 的 1.93 GB 权重在 model_hub 的共享目录
  （`export/ms/PaddlePaddle/PaddleOCR-VL-1.5/current/model.safetensors`），容器只读挂载。
- 因此"已经走 model_hub 下载"并不能让镜像变小；变大的部分是本机 vLLM 运行时
  （CUDA 13 + torch + 预编译 kernel）。
- 烘焙权重版（`_4`，21.6 GB）比现在多 1.93 GB，正好对应被去掉的权重层；
  即"不烘焙"只省掉模型那份，省不掉运行时。

## 3. 对照：Image Studio 为什么只有 4.15 GB

`image-studio/docker/Dockerfile.amd-cuda`：

```
FROM swr.../nvidia-cuda:amd_12.8.1-cudnn-devel-ubuntu22.04  AS sd-cpp-builder
  └ 编译 stable-diffusion.cpp
FROM swr.../nvidia-cuda:amd_12.8.1-runtime-ubuntu22.04      （最终镜像基础）
  ├ COPY --from=sd-cpp-builder /opt/sd-cpp/bin/sd-cli /usr/local/bin/sd-cli   （218 MB，C++ 二进制）
  ├ apt: python3 / ffmpeg / libwebp / libgomp
  └ pip: fastapi、httpx、pydantic、huggingface_hub …（无 torch、无 vLLM）
```

实测镜像：

| 镜像 | 大小 |
| --- | --- |
| `image-studio-backend:amd_cu128_20261130_weight084` | 4.15 GB |
| `image-studio-backend:amd_20261130_weight084`（CPU） | 702 MB |
| `image-studio-frontend:amd_20261130_weight084` | 63.2 MB |

在运行的 GPU 容器内验证：`which sd-cli` 有值（218 MB），`import torch` **不存在**。

所以 Image Studio 能做薄，是因为它用原生 C++ 推理器（sd-cli）跑扩散模型，
**它本身不托管视觉语言大模型**，不能直接类比"挂 model_hub 就该小"。

## 4. 可行的瘦身路线（均已核实技术可行性）

### 4.1 复用 V-Scheduler 自带的 ollama（新增镜像 0）

- V-Scheduler 的 ollama 容器：`ictrek/ollama_server:amd_20261026`，ollama **0.40.11**，
  镜像 2.32 GB，`runtime: nvidia`，挂载 `${MODEL_HUB_SHARED_MODELS_PATH}:/data`。
- 检查其推理库：`libllama.so.0.7.0` 含 `paddleocr`、`ernie4` 架构字符串；
  `libmtmd.so.0.7.0` 含 `paddleocr`（视觉投影器加载器）。
- **实跑验证**（临时容器，未动现网 ollama）：
  - 模型：ModelScope `megemini/PaddleOCR-VL-GGUF`
    - `PaddleOCR-VL-GGUF.gguf` 935,768,512 B（893 MB）
    - `PaddleOCR-VL-GGUF-mmproj.gguf` 881,770,368 B（841 MB）
    - 合计约 1.7 GB，下载 1 分 42 秒
  - `ollama create paddleocr-vl -f Modelfile`（两个 `FROM`：主模型 + mmproj）→ 成功，1.8 GB
  - 用假发票图 + `OCR:` 提示词：
    - `POST /api/generate`：75.1 s（含首次加载），识别结果正确
    - `POST /v1/chat/completions`（data URI 图片）：0.4 s（热态），识别结果正确
    - `ollama ps`：`3.9 GB  100% GPU  llamacpp  ctx=131072`
- 代价与限制：
  - 只吃 GGUF，不能直接用 model_hub 里的 1.5 safetensors；
  - 共享 ollama 的 `OLLAMA_KEEP_ALIVE=-1m`，闲置 1 分钟卸载，下次需重新加载；
  - 与 qa/embedding/rerank 三个实例共用显存；
  - 版本问题见 4.4。

### 4.2 自建 llama.cpp 薄镜像（约 4 GB）

- 与 Image Studio 同构：`nvidia/cuda:*-runtime` + 编译出的 `llama-server`（约 300 MB）。
- 构建期需要 CUDA 工具链（多阶段构建，最终镜像不含）。
- 模型仍从 model_hub 挂载 GGUF + mmproj，生命周期由自己的容器管理，不耦合调度器。
- 估算 3.5–4 GB，与 image-studio 4.15 GB 同级（未实际构建验证）。

### 4.3 PaddleX / Paddle GPU 服务（约 5–6 GB，未实测）

- 官方推理路径，可直接吃 model_hub 里的 1.5 safetensors（模型目录带 `inference.yml`）。
- 仍是 Python + Paddle 栈，体积约为 vLLM 的一半、llama.cpp 路线的 1.5 倍。

### 4.4 llama.cpp 支持情况

- `paddleocr` 架构已并入 llama.cpp（PR ggml-org/llama.cpp#18825），要求 **≥ b8110**。
- 官方 GGUF：`PaddlePaddle/PaddleOCR-VL-1.6-GGUF`（HF，含 mmproj）。
- **1.5 没有公开 GGUF**：HF 上 1.5 的 gguf 在整理 1.6 仓库时被删除。
  若要保 1.5 精度，需要自己用 `convert_hf_to_gguf.py` 从 model_hub 的
  safetensors 转换主模型 + mmproj（一次性离线，产物约 1.7 GB）。

## 5. 方案对比

| 方案 | 新增镜像 | 模型体积 | 首次/热态 | 备注 |
| --- | --- | --- | --- | --- |
| vLLM（现状） | 19.7 GB | 1.9 GB safetensors | 启动 1–2 min / 几十 ms | 官方镜像，质量/吞吐最稳 |
| 复用调度器 ollama | 0 | 1.7 GB GGUF | 75 s（含加载）/ 0.4 s | 依赖调度器共享服务 |
| 自建 llama.cpp 镜像 | ~4 GB | 1.7 GB GGUF | 同上 | 与 Image Studio 同构，独立 |
| PaddleX / Paddle GPU | ~5–6 GB | 1.9 GB safetensors | 未测 | 官方推理路径 |

## 6. 未决问题

1. **模型版本**：走 GGUF 就用不了 model_hub 里现成的 1.5；用社区 GGUF（v1.0）
   还是自转 1.5，需要质量对比（同一批发票做字段抽取准确率）。
2. **宿主选择**：复用调度器 ollama（0 镜像、共享显存）还是自建薄镜像（~4 GB、独立）。
3. **上下文与显存**：默认 ctx=131072 时 runner 占 3.9 GB；压到 8K 预计约 2 GB（未实测）。
4. **闲置卸载**：`OLLAMA_KEEP_ALIVE=-1m` 会导致偶发请求重新加载，需要评估 P95 延迟。
5. 若改运行时，现有 `ocr-vllm-amd` 服务、`docker/ocr_vllm_entrypoint.py`、
   `V_LENS_OCR_VLLM_AMD_IMAGE` 的打包/发布链路都要相应调整或废弃。

## 7. 复现命令（本次调查）

```bash
# 体积构成
docker image inspect vllm/vllm-openai:v0.18.1-cu130 --format '{{.Size}}'
docker history vllm/vllm-openai:v0.18.1-cu130 --format '{{.Size}}\t{{.CreatedBy}}'
docker history swr.cn-southwest-2.myhuaweicloud.com/ictrek/v-lens-ocr:amd_20261201_5 --format '{{.Size}}\t{{.CreatedBy}}'

# image-studio 对照
docker exec <image-studio-backend-amd-cuda> sh -c 'which sd-cli; python3 -c "import torch"'
docker exec <image-studio-backend-amd-cuda> pip list

# ollama 能力检查
docker cp <ollama>:/usr/lib/ollama/libllama.so.0.7.0 /tmp/
docker cp <ollama>:/usr/lib/ollama/libmtmd.so.0.7.0 /tmp/
grep -a -o paddleocr /tmp/libllama.so.0.7.0 /tmp/libmtmd.so.0.7.0

# GGUF 实测（临时容器，用完即删）
curl -L -o main.gguf   https://modelscope.cn/models/megemini/PaddleOCR-VL-GGUF/resolve/master/PaddleOCR-VL-GGUF.gguf
curl -L -o mmproj.gguf https://modelscope.cn/models/megemini/PaddleOCR-VL-GGUF/resolve/master/PaddleOCR-VL-GGUF-mmproj.gguf
printf 'FROM /models/main.gguf\nFROM /models/mmproj.gguf\n' > Modelfile
docker run -d --name ollama-ocr-test --gpus all \
  -v "$PWD":/models -v ollama-ocr-test:/root/.ollama \
  --entrypoint /usr/bin/ollama \
  swr.cn-southwest-2.myhuaweicloud.com/ictrek/ollama_server:amd_20261026 serve
docker exec ollama-ocr-test ollama create paddleocr-vl -f /models/Modelfile
# 然后用 /api/generate 或 /v1/chat/completions 发图片
```

## 8. 现状

- `b481d55` 已提交并推送：vLLM 版入口脚本 + 首次启动从 model_hub 拉模型，功能可跑通，
  但镜像 19.7 GB。
- 本文提出的替代路线均未落地。`v-lens-ocr:amd_20261201_5` 本地已构建（tag 存在），
  远端是否已推送成功未留在本文档中确认；若确认要换方案，需要重新发版并调整 compose。

## 9. 落地：改用平台 ollama（2026-12-01）

决定：GPU profile 不再发布任何推理镜像，OCR 上游指向 V-Scheduler 自带的 ollama。

设备侧变化：

- 镜像：19.7 GB 的 `v-lens-ocr` 不再构建、不再推送、不再被拉取
- 模型：应用启动时自动向 model_hub 拉 `ms://megemini/PaddleOCR-VL-GGUF` 并注册进
  ollama；已存在则跳过，重启不会重复下载或上传

实测（本机，`ictrek/ollama_server:amd_20261026`，RTX 49 GB）：

| 项 | 数值 |
| --- | --- |
| 首次供给（下载就绪后：上传 1.8 GB + create） | 59.3 s |
| 幂等再次启动 | 0.05 s |
| 热态单张 | 0.3–0.4 s |
| 4 张并发 | 总 1.3 s |
| 显存 | 3.9 GB（ctx 131072） |

踩过的接口约束：

- `POST /api/create` 的 `files` 只接受 blob digest。传绝对路径会报
  `invalid model name`（`from`），传相对路径会报 `invalid digest format`（`files`）。
- 正确流程：`HEAD /api/blobs/<digest>` → 缺失则 `POST` 该 blob → `create` 传 digest 映射。
- 网关只接受 `finish_reason == "stop"` 的回包；跑飞的响应会被判 502 并触发本地 PaddleOCR 兜底。

未完成：精度对比。社区 GGUF 在样例发票上出现过 `2028-11-30`（应为 2026）和金额符号
错误，上线前必须与 1.5 的结果逐字段比对。

## 10. 网关侧的两个硬约束（端到端实测）

用平台 admin 令牌直接打 `/v1/ocr` 验证过：

- **模型名必须写成 `manual/<上游实际暴露的 id>`**。ollama 把 GGUF 暴露成
  `paddleocr-vl`，所以是 `manual/paddleocr-vl`；写成 `manual/PaddleOCR-VL-1.5`
  会去匹配别的上游（现网确实存在一个同名的 vLLM 上游，会误命中）。
- **必须自己注册一个 openai 协议的上游**。平台自动发现的 ollama 上游
  （`v-scheduler/ollama-qa`，protocol `ollama`）调 `/ocr` 返回
  400 "no matching upstream supports this endpoint"；只有指向 ollama `/v1` 的
  openai 上游才支持 OCR。
- `PUT /api/v1/upstreams/{id}` 接受 `models` 字段，所以老设备从 CPU profile
  升级上来时，刷新上游会顺带把旧的 model id 换成 `paddleocr-vl`。
- 上游按**名字**匹配（`v-lens-ocr`），不能按 model id 匹配：目录里可能同时存在
  多个暴露同名模型的上游，按 id 匹配会改写别家的注册。
