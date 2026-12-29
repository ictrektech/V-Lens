# ictrek.app

V-Lens 的 VOS 交付定义。应用 ID `com.ictrek.v-lens`，仓库 `ictrektech/V-Lens`。

## 目录

| 路径 | 用途 |
| --- | --- |
| `VERSION` | 发布版本，纯 semver（应用显示名 V-Lens，内部代码仍叫 invoice） |
| `src/manifest.yml` | 应用清单：ID、名称、架构、profiles、OAuth2 客户端、存储目录 |
| `src/configs.yml` | VOS 安装表单字段 |
| `src/routers.yml` | 门户侧边栏入口 |
| `src/docker-compose.yml` | AMD64 / ARM64 各 CPU 与 GPU 四套 profile、Traefik 路由、`vos_default` 网络 |
| `src/v-lens/entrypoint.sh` | 容器入口；按 `VOS_MODE` 区分 VOS 与本地模式 |
| `src/icon.png` | 应用图标（256×256 PNG） |
| `scripts/update_version.sh` | 发布入口：自增版本、提交、打触发 tag、推送 |
| `scripts/package.sh` | 从飞书发布表读取最新镜像 tag，生成 pull 模式安装包 `dist/v_lens_<版本>_pull.tar` |
| `scripts/build_image.sh` | 在对应架构的构建机上构建并推送单架构镜像，push 后把 tag 写入飞书发布表 |
| `dist/` | 构建产物，不提交 |

## 版本与发布

镜像 tag 与发布版本解耦：构建机产出 `amd_YYYYMMDD[_N]` / `arm_YYYYMMDD[_N]` 日期 tag 并写入飞书发布表，打包时取每列最新 tag 拼接 `仓库:tag`。

```bash
./ictrek.app/scripts/update_version.sh patch   # 0.1.0 -> 0.1.1
./ictrek.app/scripts/update_version.sh minor
./ictrek.app/scripts/update_version.sh major
```

脚本会自增 `VERSION`、只提交该文件、创建 `vos-v-lens-v<版本>` 触发 tag，并推送分支和 tag。之后的流程由 `.github/workflows/vos-release.yml` 完成：

1. 校验 tag 版本与 `VERSION` 一致；
2. `package.sh` 从飞书发布表读取 `v-lens` 列最新镜像 tag，渲染 compose 与清单，生成 pull 模式安装包；
3. 创建公开 Release `v<版本>` 并上传安装包；
4. 把安装包推送到 VOS App Store（缺少凭据会导致商店任务失败）。

CI 不构建镜像；发布前必须先在构建机上跑 `build_image.sh` 并确认飞书写入成功。

## 手动构建镜像

两种架构各构建一次，必须在对应架构的原生机器上运行（与 garm / V-Scheduler 一致）：

```bash
# AMD64 机器
./ictrek.app/scripts/build_image.sh            # 或显式 --target amd

# ARM64 机器
./ictrek.app/scripts/build_image.sh --target arm
```

镜像 tag 自动生成为 `amd_YYYYMMDD`（ARM 为 `arm_YYYYMMDD`），同一天重复构建会覆盖同名 tag，不再自动加 `_2`、`_3`；push 成功后自动把 tag 写进飞书发布表（`v-lens` 列不存在时会自动创建，缺失的日期行会插到数据区顶部）。构建机需要 `~/.feishu.json`（字段 `feishu_app_id` / `feishu_app_secret`）。

常用选项：`--no-push` 只构建不推送、`--no-feishu` 跳过飞书写入、`--dry-run` 只打印计划、`--sheet` 覆盖目标 sheet、`--tag` / `--suffix` 自定义 tag、`--feishu-only` 补登已有 tag。

脚本会拒绝在错误架构的机器上运行，构建后校验 `docker image inspect` 的 Architecture，并试运行一次 `import app.main`。

## OCR 模型

- **所有 profile（amd/arm × CPU/GPU）**：不在本应用里起推理容器，OCR 上游直接指向
  V-Scheduler 自带的 ollama（OpenAI 兼容接口，`http://v-scheduler-ollama:11434/v1`），
  承载 PaddleOCR-VL 视觉语言模型，目录名为 `manual/paddleocr-vl`，V-Lens 默认使用它。
  模型权重来自平台模型仓库（`export/ms/...`），不随镜像分发；应用首次启动时自动
  向 model_hub 拉取 GGUF 并注册进 ollama，已有则跳过，无需人工在设备上操作。
- **注册全自动**：应用启动时读取平台注入的上下文令牌（admin 权限），把上述上游
  注册进 V-Scheduler 并释放调度（后台带重试）；部署即出现在目录中，普通用户零操作。
- 构建注意：发布只构建推送应用镜像（`ictrek/v-lens`），不再有独立的 OCR 运行时镜像；
  平台设备无需为大模型镜像额外付出下载与磁盘。

## 部署后验证（无需人工配置）

注册是应用启动时自动完成的，管理员没有手工步骤。部署后如需确认：

- V-Scheduler 目录（或模型配置弹窗）应出现 `manual/paddleocr-vl`；
- 应用容器日志有 `registered and released (direct)` 字样即为注册成功；
- 权重下载完成前识别暂不可用（首次登录横幅会显示下载进度），就绪后自动恢复。

## 本地启动不受影响

`VOS_MODE` 是唯一的模式开关，默认 `false`：

| 部署方式 | VOS_MODE | 行为 |
| --- | --- | --- |
| 仓库根 `docker-compose.yml` | `false` | 后端热重载、前端 Vite、独立端口，开发用 |
| `deploy/docker-compose.yml` | `false` | 单镜像 + 数据库，NAS/测试用 |
| VOS 安装包 | `true` | 走 `VOS_APP_STORAGE_PATH`、`vos_default` 网络、Traefik 路由 |

入口脚本在 `VOS_MODE=false` 时等价于镜像 CMD；后端在本地模式保留 CORS，VOS 模式下由同源网关转发。

## CI 需要的仓库配置

| 名称 | 类型 | 说明 |
| --- | --- | --- |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | Secret | 飞书应用凭据，打包时读取发布表 |
| `FEISHU_SPREADSHEET_TOKEN` | Secret（可选） | 覆盖默认发布表格 token |

## 已知边界

- VOS 登录校验、按用户隔离（invoices / reimbursement_sets 的 `user_id`）与 V-Scheduler 用户 token 透传已接入；
  本地模式（`VOS_MODE=false`）固定使用 `local` 租户，行为与单用户版一致。
- 后台重识别会继承发起人的 VOS token（仅内存，不落盘）；token 过期后重新上传或手动重试即可。
- OCR 全部走 V-Scheduler 的 ollama 上游（权重经 model_hub 自动准备）；本地模式
  （`VOS_MODE=false`）没有内置 OCR 引擎，需配置 `OCR_SERVICE_URL` 才能识别图片/扫描件。
- V-Scheduler 依赖暂未在清单中声明，等大模型/OCR 接入落地后再加，避免未安装 Scheduler 的设备无法安装本应用。

## Immediate VOS publication

The release administrator configures `VOS_DISPATCH_TOKEN` in the restricted `vos-appstore` environment. Store credentials stay exclusively in `ictrektech/vos-publisher`.

The release workflow submits the release digest to the central publisher and waits for the stable download to match the packaged bytes. Check the appstore job for the delivery link. If it fails, retry the failed job for the same release. Developers need no local dispatch credentials or central repository access.

### VOS dependency lookup

Packaging reads [verified stable versions](https://github.com/ictrektech/vos-publisher/tree/catalog/versions)
without a source repository token. If a record is missing or invalid, check the
publisher's delivery result and run `catalog-sync` before retrying.
