# 认证、凭证与安全模型

Colab Studio 支持三种 Google 账号授权方式与两套本地凭证存储方案（macOS Keychain + AES-256-GCM 加密保险库，或 Linux 无头加密保险库），确保在零明文落盘的前提下完成 Colab 运行时分配与服务调度。

---

## 三种 Google 授权方式

| 方式 | 适用场景 | 核心机制 | Drive / 大模型权限 |
| --- | --- | --- | --- |
| **1. 复用本地 EasyColab 授权** | 本机已登录过 `google-colab-cli` | 自动检测 `~/.config/colab-cli/token.json` 或 macOS Keychain（`google-colab-cli` / `oauth_token`），无需再次弹窗授权 | 复用既有授权 scope；如使用仅需 Colab 的服务（`glm53`、`qwen38`、`qwen4`、`inkling2`、`whisper`、`upscaler`、`h3image`、`qwenimage`、`zimage`），可配合“跳过 Drive 检查” |
| **2. 导入 OAuth 配置** | 手动粘贴或导入本地 `~/.colab-cli-oauth-config.json` | 支持读取 `installed` / `web` 客户端配置，并携带 `token_usage=remote`（PKCE S256），授权回调页可直接在远程浏览器完成 | 取决于导入 OAuth 客户端已配置的权限范围 |
| **3. 自建 Desktop OAuth 客户端** | 全新设备或需要完整 Drive 自动备份能力 | 在应用内配置 Google Cloud Desktop `client_id` / `client_secret`，通过本机 Loopback 回调完成标准 OAuth 2.0 授权 | 覆盖 Colab + `drive.file` 权限，支持 H3 Toybox 权重备份与恢复 |

> [!TIP]
> 除 **H3 Toybox** 依赖 Google Drive 进行约 60 GB 权重备份与断点续传外，**GLM-5.3-Flash**、**Qwen3.8-27B**、**Qwen4-35B-A3B**、**Inkling-2-Mini**、**Faster-Whisper**、**视频超分修复**、**MiniMax-H3-Image**、**Qwen-Image-2.1** 与 **Z-Image-Turbo** 均支持**免 Drive** 运行。未授予 Drive 权限的账号也可正常拉起这些服务。

---

## 凭证加密与存储策略

### macOS 桌面模式

- **数据密钥**：由操作系统 macOS Keychain 托管（Service: `dev.colabstudio.desktop`，Account: `credential-vault-key-v1`）。
- **加密文件**：账号 Refresh Token 等敏感数据经 **AES-256-GCM** 加密后持久化至：
  `~/Library/Application Support/ColabStudio/credentials.enc`
- **最小留痕**：界面默认不回显密钥明文；服务凭证仅在内存中临时组合或在受保护卡片按需查看。

### Linux 无头模式（`-headless-vault`）

- 当 Linux 服务器无桌面 Keyring/Keychain 时，可通过 `-headless-vault`（或环境变量 `COLABSTUDIO_HEADLESS_VAULT=1`）以及 `-tags headless` 无头服务端启用本地独立密钥模式：
  - 主密钥来自环境变量 `COLABSTUDIO_VAULT_KEY`（32 字节密钥的 64 位十六进制或 Base64），未指定时自动在数据目录生成高权限 `vault.key`（`0600`）。
  - 凭证依旧采用 **AES-256-GCM** 加密存储。
- Web 管理控制台开启独立 API Token 校验（未指定 `COLABSTUDIO_API_TOKEN` 时自动生成 `api.token`，权限 `0600`），支持 `-print-token` 查看当前令牌及 `-rotate-token` 轮换令牌。详情请参阅 [Linux 无头服务与 Web API](linux-web-api.md)。

---

## 远端隧道与网关安全策略

- **Cloudflare Quick Tunnel / Named Tunnel**：所有暴露至公网的模型推理网关与 Web UI 均受网关鉴权与请求头清洗保护。
- **反 Origin 拦截清洗**：在 `templates/llm_gateway.py` 中，代理层会在转发至本机回环推理后端（如 `127.0.0.1:8090`）前主动剥离浏览器透传的 `Origin`、`Referer`、`Sec-Fetch-*`、`X-Forwarded-*`、`CF-*` 请求头，避免后端服务因外网隧道域名不一致而拒绝无头页面请求。
- **自定义 API Key**：桌面与 Web 控制面均会为每个运行中的服务维护独立的访问凭证，可通过界面或 `/api/v1/service/credentials` 接口读取。
