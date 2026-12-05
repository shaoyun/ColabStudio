# 开发、架构与测试验证

本文档面向参与 Colab Studio 二次开发、桌面端打包或自动化验证的开发者。

---

## 技术栈与核心依赖

- **Go 版本**：`1.27.3`（见 [go.mod](../go.mod)）
- **桌面壳框架**：`github.com/egoist/mygo v0.10.0`（macOS WKWebView 原生容器与系统托盘集成）
- **网络库**：`golang.org/x/net v0.59.0`（WebSocket / 网络通信）
- **前端界面**：原生 HTML / CSS / ES Modules（`web/` 目录下提供桌面桥接与 Web/REST 兼容桥接 `web/web-bridge.js`）
- **远端模板**：`templates/` 目录内包含由 Go 通过 `//go:embed` 嵌入并在 Colab Jupyter 内核中执行的 Python 引导、网关与监控脚本。

---

## 仓库目录结构

| 路径 | 职责说明 |
| --- | --- |
| `*.go`（根目录） | 核心调度、Google OAuth、Colab API 客户端、CU 监控、Jupyter WebSocket、多卡策略、防漏电熔断、Web 服务与托盘逻辑（如 `services.go`、`service_catalog.go`、`web_server.go`、`tray.go`） |
| `web/` | 前端单页控制台（`index.html`、`app.js`、`telemetry.js`、`web-bridge.js`、`styles.css`） |
| `templates/` | 远端部署与统一网关模板（如 `llm_gateway.py` 等嵌入脚本） |
| `resources/` | 应用图标（`icon.png`）与 macOS monochrome 模板托盘图标（`tray-icon.png`） |
| `scripts/` | 桌面/Linux 构建脚本与端到端自动化测试集 |
| `deploy/` | Linux systemd 部署单元模板（[colabstudio.service](../deploy/colabstudio.service)） |
| `docs/` | 拆分后的专题技术文档 |

---

## 本地编译与打包

### macOS 桌面应用（`.app` / `.dmg`）

```bash
# 本地开发运行
go run .

# 构建 macOS .app 与 .dmg 安装包
./scripts/build.sh
```

> [!NOTE]
> 系统托盘图标使用 `//go:embed resources/tray-icon.png`，按 macOS 菜单栏 Template Image 规范制作（64×64 纯黑 Alpha 透明单色图），可随系统深浅色外观自动反色适配。

### Linux 无头服务端

```bash
./scripts/build-linux.sh
```

---

## 质量检查与测试套件

项目内置完整的 Go 编译/竞态检查、前端语法校验及 Python 自动化验证脚本：

### 1. Go 静态检查与单元测试（含桌面端与 headless 双标签）

```bash
go vet ./...
go vet -tags headless ./...
go test -race ./...
go test -tags headless -race ./...
```

### 2. 前端 JS 语法校验

```bash
node --check web/app.js web/web-bridge.js web/telemetry.js
```

### 3. UI 与功能专项验证脚本

```bash
# UI 端到端冒烟/交互验证
./scripts/test-ui.sh

# Python 核心逻辑、鉴权、调度与服务端测试
python3 scripts/test-toybox.py
python3 scripts/test-toybox-auth.py
python3 scripts/test-toybox-openai.py
python3 scripts/test-progress.py
python3 scripts/test-telemetry.py
python3 scripts/test-supervisor-upgrade.py
python3 scripts/test-llm-services.py
python3 scripts/test-tool-services.py
python3 scripts/test-image-services.py
```
