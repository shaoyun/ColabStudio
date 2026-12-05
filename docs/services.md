# 内置托管服务目录

Colab Studio 当前内置 **7 类托管服务**，覆盖从多模态交互、本地大语言模型推理到语音转写与视频画质增强的常见 Colab GPU 工作负载。

---

## 服务总览

| 服务 ID | 名称 | 核心用途 | 是否依赖 Drive | 默认 GPU | 可用 GPU 范围 |
| --- | --- | --- | --- | --- | --- |
| `toybox` | **H3 Toybox** | MiniMax H3 角色交互与 ComfyUI 创作工作流 | 是（`drive.file`） | `L4` | `L4` / `A100` / `H100` / `G4` |
| `glm53` | **GLM-5.3-Flash** | Project Maya（`sm_120`）高吞吐 EXL3 + DFlash2 推理 | 否 | `G4` | `G4` |
| `qwen38` | **Qwen3.8-27B** | 多模态视觉/文本推理（GGUF + DFlash2 / BF16） | 否 | `L4`（随变体） | `L4` / `A100` / `H100` / `G4` |
| `qwen4` | **Qwen4-35B-A3B** | 35B/3B MoE 推理（Strata 0.2.27 `strata-q4-lite` 三档 / Unsloth GGUF 1M+视觉） | 否 | `L4` | `T4` / `L4` / `A100` / `H100` / `G4` |
| `inkling2` | **Inkling-2-Mini** | 轻量长上下文文本/推理（Strata 0.2.27 / GGUF） | 否 | `A100`（随变体） | `L4` / `A100` / `H100` / `G4` |
| `whisper` | **Faster-Whisper** | 音视频高精度语音转写服务与 Web UI | 否 | `T4` | `T4` / `L4` / `A100` / `H100` / `G4` |
| `upscaler` | **视频超分修复** | Real-ESRGAN `SRVGGNetCompact` 实时流式超分 | 否 | `L4` | `T4` / `L4` / `A100` / `H100` / `G4` |

---

## 各服务规格与接口详情

### 1. H3 Toybox (`toybox`)

- **功能**：部署 MiniMax H3 应用后端与 ComfyUI 节点环境，提供公网穿透地址与多路实时日志。
- **权重管理**：首次部署需下载约 60 GB 模型权重；启用 Drive 授权后自动执行分片备份（8 MiB 分片上传，单文件上限 50 GiB），后续重建实例时优先从 Drive 秒级恢复。
- **日志通道**：`deployment`、`toybox`、`comfyui`、`tunnel`。

### 2. GLM-5.3-Flash (`glm53`)

- **推理后端**：Project Maya（面向 Blackwell `sm_120` 架构），仅支持 **G4（96 GB VRAM）** 运行时。
- **量化变体**：`2.51` bpw EXL3 + DFlash2（默认，约 102 tok/s）、`3.05`、`4.05`。
- **上下文档位**：`131072`（默认）、`262144`。
- **对外接口**：同时兼容 OpenAI API（`/v1/chat/completions`、`/v1/models`）与 Anthropic Messages API（`/v1/messages`）。

### 3. Qwen3.8-27B (`qwen38`)

- **量化变体**：
  - `gguf`：基于 `llama-server` 的 `UD-Q4_K_M` + `mmproj` 视觉投影 + DFlash2 投机解码，适配 `L4` / `A100` / `H100` / `G4`。
  - `bf16`：全精度变体，适配 `H100` / `G4`。
- **上下文档位**：`32768`、`65536`、`131072`（默认）、`262144`。
- **对外接口**：OpenAI 与 Anthropic 双协议兼容。

### 4. Qwen4-35B-A3B (`qwen4`)

- **量化与引擎变体**（免 Drive，支持 Strata 0.2.27 与 Unsloth GGUF 双路线）：
  - **Strata `v0.2.27`（控制面 `0.1.74.4` + 官方预编译 `strata-q4-lite-0.1.74`，免编译）**：对接 `strata-engine/Qwen4-35B-A3B-Strata` 官方仓库，自动搭配 `PLE-Q4`（11.52 GB，默认）或 `PLE-Q8_0`（21.76 GB，系统内存 `>= 60 GiB` 且磁盘充裕时自动升级），默认开启无损 `MTP.strata`（0.38 GB）投机加速，自动转换 HF tokenizer（`pre=qwen35`）；`.strata` 档位当前最高支持 **512K**（`524288`）上下文，Linux CUDA 版暂不含 `.strata` 识图。
    - `strata_balanced`（默认，L4+）：22.64 GB 主包，96.8% 一致率（高确定词改动 0.13%），日常甜点推荐。
    - `strata_ultra`（L4+，A100+ 推荐）：28.08 GB 主包，97.6% 一致率（高确定词改动 0.04%），`A100` 40GB 全常驻。
    - `strata_compact`（支持 **T4 15GB** 及以上）：11.49 GB 主包，89.3% 一致率，面向 T4 / 小显存环境秒开。
  - **Unsloth Dynamic v3.1 GGUF（`llama.cpp` `b12977+`，支持 1M 上下文 + 视觉识图，`L4`+）**：
    - `gguf_iq4xs`（L4 推荐）：Unsloth `UD-IQ4_XS`（20.5 GB 主干）+ `mmproj-BF16` + 11.52 GB Engram CPU mmap 按需卸载（`--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`）+ 内嵌 `draft-mtp`（depth=2）。
    - `gguf_q4xl`：Unsloth `UD-Q4_K_XL`（24.7 GB 主干），`A100`+ 全层常驻，`L4` 显存不足时自动开启 `--moe-cache-mib`。
    - `gguf_q3xl`：Unsloth `UD-Q3_K_XL`（19.4 GB 主干），更省显存、适合 `L4` 高上下文。
- **上下文档位**：`.strata` 变体为 `65536`、`131072`（默认）、`262144`、`524288`（512K）；Unsloth GGUF 变体支持 `65536`、`131072`、`262144`、`524288`、`1048576`（1M 原生）。
- **对外接口**：OpenAI 与 Anthropic 双协议兼容，支持 Hybrid Thinking（`xhigh` / `high` / `low` / `off`）；视觉图片输入请选用 Unsloth GGUF 变体。

### 5. Inkling-2-Mini (`inkling2`)

- **量化变体**：
  - `sq20`（默认）：Strata `v0.2.27`（控制面 `0.1.74.4` / 引擎 `0.1.73`）`SQv2-20` + `DFlash2`，适配 `A100` / `H100` / `G4`（默认 `A100`）。
  - `sq15`：Strata `v0.2.27`（控制面 `0.1.74.4` / 引擎 `0.1.73`）`SQ-15`，适配 `L4` / `A100` / `H100` / `G4`。
  - `gguf`：Unsloth `UD-Q4_K_XL` + `DSpark`，适配 `L4` / `A100` / `H100` / `G4`。
- **上下文档位**：`32768`、`65536`（默认）、`131072`、`262144`。
- **对外接口**：OpenAI 与 Anthropic 双协议兼容，网关层会自动清理浏览器透传的 `Origin` / `Referer` 等请求头，保证隧道环境下 Strata 正常响应。

### 6. Faster-Whisper (`whisper`)

- **模型变体**：`large-v3-turbo`（默认）、`large-v3`、`medium`。
- **接口与功能**：
  - 内置可视化 Web UI。
  - 兼容 OpenAI Audio API：`POST /v1/audio/transcriptions`、`GET /v1/models`。
  - 支持输出格式：`json`、`verbose_json`、`srt`、`vtt`、`text`。

### 7. 视频超分修复 (`upscaler`)

- **超分模型**：Real-ESRGAN `SRVGGNetCompact`（支持 `x4v3` 默认模型与 `anime` 动漫模型）。
- **流式管线**：解码 -> 超分推理 -> 视频重编码全程流式处理，不在云端磁盘落盘海量中间帧图片：
  - 在 `T4` / `L4` / `G4` 且分辨率 `<= 4096px` 时优先使用 `h264_nvenc` 硬件编码，在 `A100` / `H100` 上自动回退 `libx264`，音频流采用 `aac` 重封。
- **接口与功能**：
  - 内置任务提交与预览 Web UI。
  - 任务 API：`POST /v1/upscale/jobs`、`GET /v1/upscale/jobs/{id}`、`GET /v1/upscale/jobs/{id}/download`（支持 HTTP `Range` 206 断点下载与视频拖动播放）。

---

## GPU 参考算力消耗速率

| GPU 型号 | 参考消耗速率 | 说明 |
| --- | --- | --- |
| `T4` | `~1.24 CU/h` | 轻量语音转写、基础推理或小分辨率视频任务 |
| `L4` | `~2.33 CU/h` | 日常主力卡，兼顾性价比与稳定性 |
| `A100` | `~8.16 CU/h` | 高带宽大显存卡，适合中型模型与高并发 |
| `G4` | `~10 CU/h` | 96 GB 显存（Blackwell），GLM-5.3-Flash 专用及大上下文推荐 |
| `H100` | `~18 CU/h` | 80 GB 显存，实测约 `18.05 CU/h`（需 Ultra / 高阶订阅配额方可使用） |
