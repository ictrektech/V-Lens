# V-Lens GPU Profile:通过 model_hub 拉取 PaddleOCR-VL 模型(实施文档)

> 给实施人:本文档是完整需求 + 接口契约 + 实施步骤。照做即可,不需要再设计。
> 参考实现(照抄对象)是 Image Studio,所有引用都标了文件和行号。

## 1. 背景与现状(已完成的部分,不要重做)

V-Lens 已实现:

- **GPU profile(amd-cuda)**:compose 里新增 `ocr-vllm-amd` 服务——vLLM 运行时薄镜像
  (SWR `ictrek/v-lens-ocr`,只是 `vllm/vllm-openai:v0.18.1-cu130` 的封装,权重**不进镜像**),
  挂载平台模型仓库 `${MODEL_HUB_SHARED_MODELS_PATH}:/modelhub:ro`,
  启动参数 `--model /modelhub/export/ms/PaddlePaddle/PaddleOCR-VL-1.5/current
  --served-model-name PaddleOCR-VL-1.5 --trust-remote-code
  --gpu-memory-utilization 0.45 --max-model-len 32768`。
- **应用侧注册**:V-Lens 应用启动时(`backend/app/main.py` 的 startup)用平台注入的
  admin 令牌(`/var/lib/vos-context/access-token`)把 OCR 端点自动注册进 V-Scheduler
  并释放调度:CPU profile 注册 `manual/v-lens-ocr`(paddleocr 协议),
  GPU profile 注册 `manual/PaddleOCR-VL-1.5`(openai 协议,上游 `http://v-lens-ocr:8000/v1`,
  能力 `ocr+vision`)。后台线程重试 10×30s。代码在 `backend/app/services/ocr_service.py`
  的 `register_built_in_ocr_model` / `schedule_background_registration`。
- **兜底**:VL 模型没就绪/网关不可用时,OCR 自动回退镜像内置的 PaddleOCR,识别不中断。

## 2. 缺失的一环(本次要做的事)

**新设备上,model_hub 里可能还没有 PaddleOCR-VL-1.5 这份模型。** 当前没有任何人触发
下载:vLLM 容器起不来,GPU profile 形同虚设。

要做的事(与 Image Studio 完全同款):**启动时调 model_hub 的 API 提交拉取任务,
轮询到下载完成,然后直接从导出目录启动 vLLM。**

## 3. model_hub 服务与 API 契约

- 服务位置:V-Scheduler 应用内的 `v-scheduler-model-hub` 容器,端口 6005,
  在 `vos_default` 网络,DNS 名 `v-scheduler-model-hub`。
- API 地址:环境变量 `MODEL_HUB_API_URL`,默认 `http://v-scheduler-model-hub:6005`
  (image-studio/app/config.py:14-15)。
- 共享存储:`MODEL_HUB_SHARED_MODELS_PATH`(平台注入的宿主机路径),挂到容器 `/modelhub`;
  导出规则 `export/<source>/<model_id>/`,`source=ms` 表示 ModelScope,
  `current` 是平台维护的"当前版本"指针目录。

| 接口 | 说明 | 参考(image-studio/app/services/models.py) |
| --- | --- | --- |
| `POST /api/v1/models/pull` | 提交拉取任务。body:`{"source":"ms","model_id":"PaddlePaddle/PaddleOCR-VL-1.5","name":"PaddleOCR-VL-1.5","force":false,"files":null}`。返回 409 表示同名任务已在进行(视作正常);200 表示已提交 | `pull_model`,models.py:1509-1523 |
| `GET /api/v1/tasks` | 任务列表:`[{task_id, model_id, phase(PENDING/DOWNLOADING/VERIFYING/…), downloaded_bytes, total_bytes}]` | models.py:1538 |
| `POST /api/v1/tasks/{task_id}/cancel` | 取消任务(本需求一般用不到) | models.py:1547 |
| `GET /api/v1/models?status=all` | 各模型状态(ready/pulling/downloading/…) | models.py:1562-1567 |
| `POST /api/v1/models/sync` | 让 model_hub 重扫共享存储(可选用) | models.py:1555-1556 |

**就绪判定**(两条件同时满足,照抄 image-studio `assert_model_hub_ready`,models.py:1670):

1. `GET /api/v1/models?status=all` 里该 `model_id` 状态不是 pulling/downloading;
2. 共享存储里 `…/export/ms/PaddlePaddle/PaddleOCR-VL-1.5/current/model.safetensors`
   实际存在(image-studio 用 `MODEL_FILE_PATTERNS` 在目录里找最大的权重文件,models.py:1497-1503)。

## 4. 实施步骤(推荐方案:ocr-vllm 容器自举)

给 `ocr-vllm-amd` 加一个入口包装脚本,下载、等待、启动全部在 vLLM 容器内完成:

1. 仓库新增 `docker/ocr_vllm_entrypoint.py`(随镜像 COPY 进 ocr-vllm 阶段),逻辑:
   - 读环境变量:`MODEL_HUB_API_URL`(默认 `http://v-scheduler-model-hub:6005`)、
     `MODEL_ID`(默认 `PaddlePaddle/PaddleOCR-VL-1.5`)、
     `EXPORT_PATH`(默认 `/modelhub/export/ms/{MODEL_ID}/current`);
   - 若 `EXPORT_PATH/model.safetensors` 已存在 → 跳过下载,直接启动(**幂等,重启不重复下载**);
   - 否则 `POST /api/v1/models/pull` 提交(409 视作"已在下载");然后每 10s 轮询
     `GET /api/v1/tasks` + 检查权重文件出现,总超时建议 2h(模型 1.9GB);
   - 超时/接口不可达 → 打日志退出(exit 1),交给 compose 的
     `restart: unless-stopped` 自动重拉;不 panic,不影响宿主机;
   - 就绪后 `exec vllm serve --model $EXPORT_PATH --served-model-name PaddleOCR-VL-1.5
     --trust-remote-code --gpu-memory-utilization 0.45 --max-model-len 32768`。
2. Dockerfile 的 `ocr-vllm` 阶段:`COPY docker/ocr_vllm_entrypoint.py /app/`,
   `ENTRYPOINT ["python3", "/app/ocr_vllm_entrypoint.py"]`(覆盖基础镜像的 vllm serve,
   由脚本最终 exec 过去)。
3. compose 的 `ocr-vllm-amd` 增加:
   - `MODEL_HUB_API_URL: ${MODEL_HUB_API_URL:-http://v-scheduler-model-hub:6005}`
   - `MODEL_ID: PaddleOCR-VL-1.5`(与 `--served-model-name` 一致)
   其余(挂载、GPU runtime、别名 `v-lens-ocr`)保持不变。

> 备选方案(可不做):把拉取逻辑放进 V-Lens 应用进程
> (`backend/app/main.py` startup,与 `schedule_background_registration` 并列),
> 好处是下载日志集中在应用;缺点是模型生命周期归了应用容器。推荐方案 A,
> 模型的事归模型容器自己管。

## 5. 不要做的事

- **不要把权重烘焙进镜像**(21.6GB 的教训:推送慢、模型升级要重发镜像;
  Image Studio 也是挂载 model_hub,镜像里只有代码)。
- **不要改 V-Lens 应用里的注册逻辑**(已实现且测试覆盖,模型下载和模型注册是两件事)。
- **不要绕过 model_hub 直接从 ModelScope 下载**(model_hub 统一管理版本与导出目录,
  `current` 指针的语义依赖它)。

## 6. 验收标准

1. **全新设备**(装了 V-Scheduler、model_hub 无此模型):部署 V-Lens amd-cuda →
   自动出现下载任务 → 完成后 vLLM 容器 healthcheck(`/health`)通过 →
   V-Scheduler 目录出现 `manual/PaddleOCR-VL-1.5` 且已 direct 释放 →
   V-Lens 上传发票,OCR 走 VL 模型(应用日志可见网关调用)。
2. **model_hub 已有该模型**:不重复下载(不出现新的 pull 任务),vLLM 直接启动。
3. **model_hub 不可达**:vLLM 容器按重启策略循环重试,V-Lens 主应用与
   CPU 兜底(`manual/v-lens-ocr`)不受影响。
4. `backend` 全量 pytest 通过;新脚本对 model_hub API 的调用有单测(mock httpx)。

## 7. 参考实现(照抄对象,均已核实)

- `image-studio/app/services/models.py`:`pull_model`(1509)、`stop_model`(1529)、
  `fetch_model_hub_states`(1562)、`assert_model_hub_ready`(1670)、
  `MODEL_HUB_API_URL` 默认值(`image-studio/app/config.py:14-15`)。
- `image-studio/ictrek.app/src/docker-compose.yml`:`MODEL_HUB_SHARED_MODELS_PATH`
  的挂载写法(第 11、72 行)。
- 平台现状:model_hub 已导出 `ms/PaddlePaddle/PaddleOCR-VL-1.5`
  (`current/model.safetensors` 1.9GB);现网参考容器参数即本文的 vLLM 启动参数。
- V-Lens 侧已有的注册代码:`backend/app/services/ocr_service.py`
  (`register_built_in_ocr_model`、`schedule_background_registration`)。
