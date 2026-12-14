# V-Lens

单据与文档 OCR 识别、字段级人工复核、报销集归档与结果导出。当前版本以发票为主，后续会支持合同、回单、报关单等普通文件。

- **入口**：VOS 门户左侧「发票管理」，页面运行在同源 iframe 中。
- **识别**：数电 PDF 直接读取内嵌文字层；图片与扫描件走本地 OCR，首次识别会下载中文模型并缓存到应用私有存储。
- **大模型（可选）**：在应用内「设置」中填写任意 OpenAI 兼容服务的密钥即可启用字段拼合与纠错；不配置也能完成上传、识别、复核和导出。
- **数据**：发票记录与原始文件保存在应用私有数据库卷中；升级应用不会丢失数据。

## 离线启动

安装完成且镜像已在本机后，断网开机或重启应用会复用本地镜像，不访问外部镜像仓库；冷启动时 Docker 会自动重建运行目录，无需等待平台先创建。

## 首次使用

1. 打开应用，点击「上传」选择 PDF / JPG / PNG 发票。
2. 等待识别完成后，在详情页逐字段复核，低置信度字段会高亮。
3. 勾选发票可批量归类到报销集或导出 Excel / CSV。

## OCR 模型与权重

V-Lens 默认在主节点识别。在「节点管理 → OCR 模型」，管理员可为已在 V-Scheduler 就绪的节点准备 PaddleOCR-VL 1.6、GLM-OCR 或 DeepSeek-OCR。自管理节点由自己的 Model Hub 下载，其他节点按 V-Scheduler 中的 NFS 或复制设置准备。权重就绪后自动注册到 V-Scheduler 的 V-Lens OCR 上游，发票识别时可选模型与节点。

在「节点管理」选择节点并部署或接入 V-Scheduler 的 Ollama。自管理节点在模型卡片点击「节点下载」。NFS 节点会自动登记主节点已校验且分节点可读取的版本。V-Scheduler 节点修改权重设置后，应用按新设置更新可用模型。

从侧栏「关于 → API 文档」查看 `GET /api/ocr/models`、`GET /api/ocr/managed/targets` 和 `POST /api/ocr/managed/{node_id}/{model_id}/prepare`。准备接口无请求体，主节点 ID 为 `primary`，状态通过节点接口查看。

管理员用 `PUT /api/ocr/managed/{node_id}/runtime?mode=managed` 部署节点后端，或使用 `mode=existing` 接入后端。轮询目标接口的 `runtime_state`，直到 `ready`。

## 说明

- 多用户数据隔离仍在改造中，请勿在真实多人环境中共享同一安装实例。

## 通过网关调用 V-Lens Auto

V-Scheduler 0.0.177 或更新版本支持 V-Lens 自动注册 `v-lens-auto`。打开「V-Scheduler → 模型与上游」可查看调用方式。用 multipart 请求调用 `POST /v1/ocr`，填写 `model=v-lens-auto`，通过 `image` 上传单张不超过 10 MiB 的 PNG、JPEG 或 WebP。V-Lens 执行 OCR 选型和升级重试，网关返回文本与文本块。需要结构化票据字段或处理 PDF 时，使用 V-Lens 的 `POST /api/invoices/extract` 和 `model=auto`。
