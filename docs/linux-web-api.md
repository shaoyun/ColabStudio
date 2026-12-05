# Linux 无头服务与 Web / REST API

除了 macOS 原生桌面端，Colab Studio 还可构建为 `-tags headless` 的单二进制服务运行在 Linux 服务器或容器中，提供完整的 Web 控制台与 REST API。

---

## 构建 Linux 二进制

在源码根目录执行构建脚本即可交叉编译出 `amd64` / `arm64` 的无头 Linux 可执行文件（输出位于 `build/linux-<arch>/colabstudio-server`，默认启用 `CGO_ENABLED=0` 与 `-tags headless`）：

```bash
./scripts/build-linux.sh
# 或仅构建指定架构，例如：
./scripts/build-linux.sh amd64
```

---

## 启动参数与环境变量

无头二进制可通过 `-serve` 启动 Web 管理服务（具体监听地址、数据目录和鉴权配置见下表）：

| CLI 参数 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `-serve` | — | `false` | 开启无头 HTTP Web UI 与 REST API 模式 |
| `-listen` | `COLABSTUDIO_LISTEN` | `127.0.0.1:8787` | HTTP 服务绑定地址与端口 |
| `-data-dir` | `COLABSTUDIO_DATA_DIR` | （系统数据目录） | 存放加密凭证、日志与配置快照的目录 |
| `-token` | `COLABSTUDIO_API_TOKEN` | （自动生成 `api.token` `0600`） | 指定管理端访问 Bearer/Session API Token |
| `-print-token` | — | `false` | 打印当前持久化的 API Token 并退出 |
| `-rotate-token` | — | `false` | 轮换生成新的 API Token 并退出 |
| `-headless-vault` | `COLABSTUDIO_HEADLESS_VAULT` | `false` | 启用无桌面 Keyring 的本地 AES-256-GCM 凭证保险库 |
| — | `COLABSTUDIO_VAULT_KEY` | （自动生成 `vault.key` `0600`） | 自定义无头凭证保险库的主加密密钥（64 位 hex 或 Base64） |

### systemd 服务示例

仓库提供了开箱即用的 systemd 单元模板 [deploy/colabstudio.service](../deploy/colabstudio.service)，通过环境变量配置监听地址与数据目录并直接拉起无头二进制：

```ini
Environment="COLABSTUDIO_LISTEN=127.0.0.1:8787"
Environment="COLABSTUDIO_DATA_DIR=/var/lib/colabstudio"
ExecStart=/usr/local/bin/colabstudio-server
```

> [!IMPORTANT]
> 默认仅监听 `127.0.0.1:8787`。若需通过公网访问，建议保持本地回环监听并配合 Nginx / Caddy 等反向代理启用 HTTPS，结合内置 API Token 进行鉴权。

---

## 核心 HTTP REST API 端点

无头模式下，`web_server.go` 暴露了完整的后端管理、监控与 RPC 代理接口：

### 健康检查与鉴权

- `GET /api/v1/health`：返回服务健康状态（无需登录或供探活使用）。
- `GET /api/auth/session`、`POST /api/auth/login`、`POST /api/auth/logout`：管理 Web 控制台登录会话。
- `POST /api/rpc/{method}`：通用前端桥接 RPC 调用入口，映射 Go 桌面端同等能力。

### 账号用量、状态与运行时管理

- `GET /api/v1/cu`：查询各已配置 Google 账号的 CU 算力配额信息。
- `GET /api/v1/usage`：获取当前资源使用统计。
- `GET /api/v1/status`：聚合运行状态概览。
- `GET /api/v1/runtimes`：列出当前账号下活跃的 Colab 运行时列表。
- `POST /api/v1/runtimes/release`：释放指定的活跃 Colab 运行时。

### 通用服务控制 (`/api/v1/service/*`)

适用于全部 10 类内置托管服务（`toybox`、`glm53`、`qwen38`、`qwen4`、`inkling2`、`whisper`、`upscaler`、`h3image`、`qwenimage`、`zimage`）：

- `GET /api/v1/service/catalog`：获取服务目录、变体、上下文选项与 GPU 费率说明。
- `GET / POST /api/v1/service/config`：读取或保存服务配置（变体、上下文、GPU 等）。
- `GET / POST /api/v1/service/policy`：读取或更新多卡抢占策略（策略链、最大轮次、间隔）。
- `GET / POST /api/v1/service/guard`：读取或更新防漏电熔断规则（空闲停机与最大运行时长）。
- `POST /api/v1/service/start`、`POST /api/v1/service/stop`：启动或停止指定服务。
- `POST /api/v1/service/wake`、`POST /api/v1/service/wake/cancel`：触发或取消定时/待命唤醒。
- `POST /api/v1/service/retry`：重试受阻或异常部署流程。
- `GET /api/v1/service/progress`：获取实时部署阶段与进度。
- `GET /api/v1/service/logs`：拉取实时多通道日志。
- `GET /api/v1/service/credentials`：获取运行中服务的隧道 URL 与访问凭据。

### 兼容端点 (`/api/v1/toybox/*`)

保留对原有 H3 Toybox 独立路由的向后兼容：`start`、`stop`、`wake`、`retry`、`progress`、`logs`、`credentials`。
