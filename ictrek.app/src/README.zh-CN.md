# V-Lens

单据与文档 OCR 识别、字段级人工复核、报销集归档与结果导出。当前版本以发票为主，后续会支持合同、回单、报关单等普通文件。

- **入口**：VOS 门户左侧「发票管理」，页面运行在同源 iframe 中。
- **识别**：数电 PDF 直接读取内嵌文字层；图片与扫描件走本地 OCR，首次识别会下载中文模型并缓存到应用私有存储。
- **大模型（可选）**：在应用内「设置」中填写任意 OpenAI 兼容服务的密钥即可启用字段拼合与纠错；不配置也能完成上传、识别、复核和导出。
- **数据**：发票记录与原始文件保存在应用私有数据库卷中；升级应用不会丢失数据。

## 首次使用

1. 打开应用，点击「上传」选择 PDF / JPG / PNG 发票。
2. 等待识别完成后，在详情页逐字段复核，低置信度字段会高亮。
3. 勾选发票可批量归类到报销集或导出 Excel / CSV。

## OCR 节点与权重

V-Lens 默认在主节点识别。GPU 方案通过 V-Scheduler 的 Model Hub 拉取 PaddleOCR-VL 权重并导入主节点的 Ollama，CPU 方案使用随 V-Lens 提供的 PP-OCRv4。

1. 用 VOS 管理员账户进入「节点管理」，找到 V-Scheduler 中已加入的分节点。选择「部署」，V-Scheduler 按节点 Profile 启动独立 OCR Worker。
2. Worker 从 V-Scheduler 为该节点挂载的本地或 NFS Model Hub 目录导入权重。请在对应的 Model Hub 准备权重。打开「OCR 模型」卡片查看模型来源和所在节点，点节点名或「模型权重」查看状态，失败后可重试。
3. 模型就绪后自动注册到 V-Scheduler。需要改变 V-Lens 的默认识别位置时，选择「设为默认 OCR 节点」。用「使用主节点」恢复。
4. 在侧栏「关于 → API 文档」查看接口。通过 `GET /api/ocr/models` 获取模型卡片。管理员可用无请求体的 `POST /api/ocr/model/prepare` 重试主节点的 Model Hub 权重准备，也可调用 `GET /api/nodes/deployments/{deployment_id}/health` 查看准备状态，调用无请求体的 `POST /api/nodes/deployments/{deployment_id}/weights` 重试，或用 `PUT /api/nodes/ocr-selection` 提交部署 ID 设置默认节点，部署 ID 为空字符串时恢复主节点。

## 说明

- 多用户数据隔离仍在改造中，请勿在真实多人环境中共享同一安装实例。
