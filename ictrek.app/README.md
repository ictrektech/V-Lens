# ictrek.app

V-Lens 的 VOS 交付定义。应用 ID `com.ictrek.v-lens`，仓库 `ictrektech/V-Lens`。

## 目录

| 路径 | 用途 |
| --- | --- |
| `VERSION` | 发布版本，纯 semver（应用显示名 V-Lens，内部代码仍叫 invoice） |
| `src/manifest.yml` | 应用清单：ID、名称、架构、profiles、OAuth2 客户端、存储目录 |
| `src/configs.yml` | VOS 安装表单字段 |
| `src/routers.yml` | 门户侧边栏入口 |
| `src/docker-compose.yml` | AMD64 / ARM64 两套 profile、Traefik 路由、`vos_default` 网络 |
| `src/v-lens/entrypoint.sh` | 容器入口；按 `VOS_MODE` 区分 VOS 与本地模式 |
| `src/icon.png` | 应用图标（256×256 PNG） |
| `scripts/update_version.sh` | 发布入口：自增版本、提交、打触发 tag、推送 |
| `scripts/package.sh` | 生成 pull 模式安装包 `dist/v_lens_<版本>_pull.tar` |
| `scripts/build_image.sh` | 在对应架构的构建机上构建并推送单架构镜像 |
| `dist/` | 构建产物，不提交 |

## 版本与发布

```bash
./ictrek.app/scripts/update_version.sh patch   # 0.1.0 -> 0.1.1
./ictrek.app/scripts/update_version.sh minor
./ictrek.app/scripts/update_version.sh major
```

脚本会自增 `VERSION`、只提交该文件、创建 `vos-v-lens-v<版本>` 触发 tag，并推送分支和 tag。之后的流程由 `.github/workflows/vos-release.yml` 完成：

1. 校验 tag 版本与 `VERSION` 一致；
2. `buildx` 构建并推送 `linux/amd64` + `linux/arm64` 镜像到镜像仓库；
3. `package.sh` 渲染 compose 与清单，生成 pull 模式安装包；
4. 创建公开 Release `v<版本>` 并上传安装包；
5. 把安装包推送到 VOS App Store（未配置 secret 时跳过并打印警告）。

镜像 tag 由版本直接推导，不经过发布表：`amd_v<版本>` / `arm_v<版本>`。

## 手动构建镜像

两种架构各构建一次，必须在对应架构的原生机器上运行（与 garm / V-Scheduler 一致）：

```bash
# AMD64 机器
./ictrek.app/scripts/build_image.sh --target amd --version 0.1.1

# ARM64 机器
./ictrek.app/scripts/build_image.sh --target arm --version 0.1.1
```

产出镜像 `.../v-lens:amd_v0.1.1` 和 `.../v-lens:arm_v0.1.1`，正是
`package.sh` 写入安装包 `.env` 的两个引用。`--no-push` 只构建不推送，用于本机验证。

脚本会拒绝在错误架构的机器上运行，构建后校验 `docker image inspect` 的 Architecture，
并试运行一次 `import app.main`。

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
| `SWR_USERNAME` / `SWR_PASSWORD` | Secret | 镜像仓库登录凭据 |
| `V_LENS_IMAGE_REPO` | Variable（可选） | 覆盖默认镜像仓库 `swr.cn-southwest-2.myhuaweicloud.com/ictrek/v-lens` |
| `APPSTORE_IP` / `APPSTORE_TOKEN` | Secret | VOS App Store 上传凭据；缺省时跳过上传 |

## 已知边界

- VOS 登录校验、按用户隔离（invoices / reimbursement_sets 的 `user_id`）与 V-Scheduler 用户 token 透传已接入；
  本地模式（`VOS_MODE=false`）固定使用 `local` 租户，行为与单用户版一致。
- 后台重识别会继承发起人的 VOS token（仅内存，不落盘）；token 过期后重新上传或手动重试即可。
- V-Scheduler 依赖暂未在清单中声明，等大模型/OCR 接入落地后再加，避免未安装 Scheduler 的设备无法安装本应用。
- 本地 OCR 依赖 PaddleOCR；无 AVX 的 x86 设备对图片/扫描件可能不可用，数电 PDF 不受影响。
