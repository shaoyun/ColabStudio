# Colab Studio

面向 Google Colab GPU 算力调度与远程托管服务的原生控制器。基于 **Go (`1.27.3`) + MyGo (`v0.10.0`)** 构建 macOS 桌面应用，同时提供 `-tags headless` 无头模式部署为 Linux Web 控制台与 REST API 服务。

---

## 核心特性

- **10 类开箱即用托管服务**：集成 **H3 Toybox**、**GLM-5.3-Flash**、**Qwen3.8-27B**、**Qwen4-35B-A3B**、**Inkling-2-Mini**、**Faster-Whisper**、**视频超分修复**、**MiniMax-H3-Image**、**Qwen-Image-2.1** 与 **Z-Image-Turbo**，统一通过公网隧道与标准化 API 暴露。
- **多卡抢占策略与双卡接力**：内置多种 GPU 降级优先级链（如 `L4 → A100 → G4`、`L4 → A100 → H100 → G4` 等），自动跳过无权限（400）与已占用（412）型号，并内置轮次与总请求上限防风控。
- **错峰窗口与保活/防漏电熔断**：展示北京时间错峰抢卡参考窗口（`06:00–11:00`、`14:00–20:00`）；默认维持 WebSocket 心跳保活，同时支持按需开关“空闲自动停止”与“单次运行时长上限”。
- **多账号配额监测与排程**：集中查看各 Google 账号剩余 CU 算力单元、活跃 GPU/CPU 运行时并一键释放空闲实例，支持每周定时自动化启停规则。
- **零明文落盘安全架构**：macOS 端使用 Keychain 托管密钥 + AES-256-GCM 加密存储；Linux 无头端使用独立加密保险库与 Bearer Token 鉴权。
- **桌面托盘与双端一致体验**：macOS 原生 WKWebView 容器配备 monochrome Template 托盘图标；Linux 端通过同套前端与 `/api/v1/*` 接口提供同等能力。

---

## 内置托管服务速览

| 服务 | 核心能力 | 依赖 Drive | 默认 GPU | 支持接口 |
| --- | --- | --- | --- | --- |
| **H3 Toybox** (`toybox`) | MiniMax H3 + ComfyUI 交互与备份工作流 | 是 | `L4` | Web UI / 多路实时日志 |
| **GLM-5.3-Flash** (`glm53`) | Project Maya (`sm_120`) EXL3 + DFlash2 推理 | 否 | `G4` | OpenAI + Anthropic |
| **Qwen3.8-27B** (`qwen38`) | 多模态视觉/文本推理（GGUF / BF16） | 否 | `L4` | OpenAI + Anthropic |
| **Qwen4-35B-A3B** (`qwen4`) | 35B/3B MoE 推理（Strata 0.2.27 `strata-q4-lite` 三档 512K / Unsloth GGUF+MTP 1M+视觉） | 否 | `L4` | OpenAI + Anthropic |
| **Inkling-2-Mini** (`inkling2`) | 轻量长上下文推理（Strata 0.2.27 / GGUF） | 否 | `A100` | OpenAI + Anthropic |
| **Faster-Whisper** (`whisper`) | 音视频高精度语音转写服务 | 否 | `T4` | Web UI + OpenAI Audio API |
| **视频超分修复** (`upscaler`) | Real-ESRGAN `SRVGGNetCompact` 实时流式超分 | 否 | `L4` | Web UI + 异步任务与 Range 下载 |
| **MiniMax-H3-Image** (`h3image`) | 33B 6 步原生 4K 文生图与多参考图修图（共享省 67G） | 否 | `G4` | Web UI + OpenAI Images API |
| **Qwen-Image-2.1** (`qwenimage`) | 通义千问旗舰文生图与自然语言多图修图（30.9 GB） | 否 | `A100` | Web UI + OpenAI Images API |
| **Z-Image-Turbo** (`zimage`) | 8 步极速超清写实摄影与重绘（30.6 GB） | 否 | `L4` | Web UI + OpenAI Images API |

详细参数、模型变体与算力消耗参考请见 [内置托管服务目录](docs/services.md)。

---

## 快速开始

### macOS 桌面端

```bash
# 1. 运行桌面应用（开发模式）
go run .

# 2. 构建 .app 与 .dmg 安装包
./scripts/build.sh
```

### Linux 无头服务器

```bash
# 1. 交叉编译 amd64 / arm64 无头服务端（build/linux-<arch>/colabstudio-server）
./scripts/build-linux.sh

# 2. 启动 Web 控制面板与 REST API（默认监听 127.0.0.1:8787）
./colabstudio-server -serve -headless-vault -data-dir /var/lib/colabstudio
```

生产环境可直接参考 [deploy/colabstudio.service](deploy/colabstudio.service) 配置 systemd 守护进程与反向代理。

---

## 文档导航

| 文档 | 内容摘要 |
| --- | --- |
| [认证、凭证与安全模型](docs/auth-and-security.md) | 复用 EasyColab 授权、导入 OAuth 配置、自建 Desktop 客户端，以及 Keychain / 无头 Vault 加密与网关头清洗 |
| [内置托管服务目录](docs/services.md) | 10 类服务的量化变体、上下文档位、兼容 API、GPU 适配范围与 CU 消耗速率参考 |
| [多卡调度、定时与保活监控](docs/scheduling-and-monitoring.md) | 多卡抢占策略链、防风控上限、错峰时段提示、ServiceGuard 防漏电熔断、CU 与运行时管理 |
| [Linux 无头服务与 Web / REST API](docs/linux-web-api.md) | 交叉编译参数、环境变量与 CLI 标志、systemd 配置模板及 `/api/v1/*` 完整端点列表 |
| [开发、架构与测试验证](docs/development.md) | Go 1.27.3 / MyGo v0.10.0 目录结构、双编译标签构建及 Go / JS / Python 自动化测试命令 |

---

## 使用原则与提示

- Google Cloud Desktop OAuth 授权仅面向本人账号自用；请勿使用无限频轮询脚本，保持内置轮次与间隔上限以降低账号风控风险。
- 本项目使用非交互式后台分配接口，但受 Google Colab 服务端单次最长运行时长与配额规则约束，建议按需开启防漏电熔断并定期清理空闲实例。
