package main

import (
	"errors"
	"strings"
)

const (
	ServiceTypeToybox   = "toybox"
	ServiceTypeGLM53    = "glm53"
	ServiceTypeQwen38   = "qwen38"
	ServiceTypeQwen4    = "qwen4"
	ServiceTypeInkling2 = "inkling2"
	ServiceTypeWhisper  = "whisper"
	ServiceTypeUpscaler = "upscaler"

	glm53Version    = "05cb382670ff8cd2f8eb122aecb9b4caaa89d9f0"
	qwen38Version   = "2d9571f8ce46e151f61c6499c99dee6079e1d610"
	qwen4Version    = "85a51187d937d87d799be9a10fa30732ee31432c"
	inkling2Version = "5623ceb47d7a01db827460ce1c23e7818a756625"
	whisperVersion  = "7077686973706572303030303030303030303001"
	upscalerVersion = "75707363616c6572303030303030303030303001"
)

type ServiceOption struct {
	Accelerator   string `json:"accelerator,omitempty"`
	Variant       string `json:"variant,omitempty"`
	ContextLength int    `json:"contextLength,omitempty"`
}

type ServiceConfigInput struct {
	ServiceType   string `json:"serviceType"`
	Accelerator   string `json:"accelerator,omitempty"`
	Variant       string `json:"variant,omitempty"`
	ContextLength int    `json:"contextLength,omitempty"`
	Confirmed     bool   `json:"confirmed,omitempty"`
}

type ServiceVariantSpec struct {
	ID            string   `json:"id"`
	Label         string   `json:"label"`
	Description   string   `json:"description"`
	Accelerators  []string `json:"accelerators"`
	DefaultGPU    string   `json:"defaultGPU"`
	ContextValues []int    `json:"contextValues,omitempty"`
	DefaultCtx    int      `json:"defaultContext,omitempty"`
}

type ServiceLogSpec struct {
	ID    string `json:"id"`
	Label string `json:"label"`
}

type ServiceGPUAdvice struct {
	GPU                string `json:"gpu"`
	Fit                string `json:"fit"`
	Badge              string `json:"badge"`
	CUHourly           string `json:"cuHourly,omitempty"`
	RecommendedVariant string `json:"recommendedVariant,omitempty"`
	RecommendedContext int    `json:"recommendedContext,omitempty"`
	Speed              string `json:"speed"`
	ContextSweetSpot   string `json:"contextSweetSpot"`
	Summary            string `json:"summary"`
}

type ServiceSpec struct {
	ID            string               `json:"id"`
	Name          string               `json:"name"`
	ShortTag      string               `json:"shortTag"`
	Subtitle      string               `json:"subtitle"`
	RequiresDrive bool                 `json:"requiresDrive"`
	Accelerators  []string             `json:"accelerators"`
	DefaultGPU    string               `json:"defaultGPU"`
	Variants      []ServiceVariantSpec `json:"variants,omitempty"`
	ContextValues []int                `json:"contextValues,omitempty"`
	DefaultCtx    int                  `json:"defaultContext,omitempty"`
	GPUMatrix     []ServiceGPUAdvice   `json:"gpuMatrix,omitempty"`
	Logs          []ServiceLogSpec     `json:"logs"`
}

func normalizeServiceType(value string) string {
	switch strings.ToLower(strings.TrimSpace(value)) {
	case "", ServiceTypeToybox, "h3", "h3_toybox":
		return ServiceTypeToybox
	case ServiceTypeGLM53, "glm-5.3", "glm-5.3-flash", "glm5.3":
		return ServiceTypeGLM53
	case ServiceTypeQwen38, "qwen3.8", "qwen3.8-27b", "qwen38_27b":
		return ServiceTypeQwen38
	case ServiceTypeQwen4, "qwen4-35b", "qwen4-35b-a3b", "qwen4_35b", "qwen4_35b_a3b", "qwen4-a3b":
		return ServiceTypeQwen4
	case ServiceTypeInkling2, "inkling-2", "inkling-2-mini", "inkling2-mini", "inkling":
		return ServiceTypeInkling2
	case ServiceTypeWhisper, "faster-whisper", "faster_whisper", "whisper-asr":
		return ServiceTypeWhisper
	case ServiceTypeUpscaler, "realesrgan", "real-esrgan", "video-upscaler", "upscale":
		return ServiceTypeUpscaler
	default:
		return strings.ToLower(strings.TrimSpace(value))
	}
}

func validServiceType(value string) bool {
	switch normalizeServiceType(value) {
	case ServiceTypeToybox, ServiceTypeGLM53, ServiceTypeQwen38, ServiceTypeQwen4, ServiceTypeInkling2, ServiceTypeWhisper, ServiceTypeUpscaler:
		return true
	default:
		return false
	}
}

func defaultServiceOption(serviceType string) ServiceOption {
	switch normalizeServiceType(serviceType) {
	case ServiceTypeGLM53:
		return ServiceOption{Accelerator: "G4", Variant: "2.51", ContextLength: 131072}
	case ServiceTypeQwen38:
		return ServiceOption{Accelerator: "L4", Variant: "gguf", ContextLength: 131072}
	case ServiceTypeQwen4:
		return ServiceOption{Accelerator: "L4", Variant: "gguf_iq4xs", ContextLength: 131072}
	case ServiceTypeInkling2:
		return ServiceOption{Accelerator: "A100", Variant: "sq20", ContextLength: 65536}
	case ServiceTypeWhisper:
		return ServiceOption{Accelerator: "T4", Variant: "large-v3-turbo"}
	case ServiceTypeUpscaler:
		return ServiceOption{Accelerator: "L4", Variant: "x4v3"}
	default:
		return ServiceOption{Accelerator: "L4"}
	}
}

func validateServiceConfig(serviceType, accelerator, variant string, ctxLen int) (ServiceOption, error) {
	st := normalizeServiceType(serviceType)
	if !validServiceType(st) {
		return ServiceOption{}, errors.New("不支持的服务类型，请选择 toybox、glm53、qwen38、qwen4、inkling2、whisper 或 upscaler")
	}

	def := defaultServiceOption(st)
	acc := strings.ToUpper(strings.TrimSpace(accelerator))
	if acc == "" {
		acc = def.Accelerator
	}
	var err error
	if acc, err = machineType(acc); err != nil {
		return ServiceOption{}, err
	}

	v := strings.ToLower(strings.TrimSpace(variant))
	switch st {
	case ServiceTypeToybox:
		if acc == "T4" {
			return ServiceOption{}, errors.New("H3 Toybox 需要至少 22.5 GB 显存，不支持 T4；请选用 L4、A100、H100 或 G4")
		}
		return ServiceOption{Accelerator: acc}, nil

	case ServiceTypeGLM53:
		if acc != "G4" {
			return ServiceOption{}, errors.New("GLM-5.3-Flash 仅支持 Colab G4（RTX PRO 6000 96 GB + 176 GB RAM）")
		}
		if v == "" {
			v = def.Variant
		}
		switch v {
		case "2.51", "3.05", "4.05":
		default:
			return ServiceOption{}, errors.New("GLM-5.3-Flash 量化档位仅支持 2.51、3.05 或 4.05 bpw")
		}
		if ctxLen == 0 {
			ctxLen = def.ContextLength
		}
		if ctxLen != 131072 && ctxLen != 262144 {
			return ServiceOption{}, errors.New("GLM-5.3-Flash 上下文长度仅支持 131072 (131K) 或 262144 (262K)")
		}
		return ServiceOption{Accelerator: acc, Variant: v, ContextLength: ctxLen}, nil

	case ServiceTypeQwen38:
		if acc == "T4" {
			return ServiceOption{}, errors.New("Qwen3.8-27B GGUF 需约 18.6 GB 显存，不支持 T4 (15 GB)；请选用 L4 及以上 GPU")
		}
		if v == "" {
			v = def.Variant
		}
		switch v {
		case "gguf":
			// GGUF supports L4, A100, H100, and G4.
		case "bf16":
			if acc != "H100" && acc != "G4" {
				return ServiceOption{}, errors.New("Qwen3.8-27B BF16 原生权重需要 52 GB+ 显存，仅支持 H100 或 G4；L4/A100 请选用 GGUF 量化版")
			}
		default:
			return ServiceOption{}, errors.New("Qwen3.8-27B 版本仅支持 gguf 或 bf16")
		}
		if ctxLen == 0 {
			ctxLen = def.ContextLength
		}
		switch ctxLen {
		case 32768, 65536, 131072, 262144:
		default:
			return ServiceOption{}, errors.New("Qwen3.8-27B 上下文长度仅支持 32K、65K、131K 或 262K")
		}
		return ServiceOption{Accelerator: acc, Variant: v, ContextLength: ctxLen}, nil

	case ServiceTypeQwen4:
		if acc == "T4" {
			return ServiceOption{}, errors.New("Qwen4-35B-A3B 需至少 L4 (22.5 GB) 显存与充裕内存以容纳 Engram 表与主干权重，不支持 T4 (15 GB)；请选用 L4、A100、H100 或 G4")
		}
		if v == "" {
			v = def.Variant
		}
		switch v {
		case "gguf_iq4xs", "gguf_q4xl", "gguf_q3xl", "strata":
			// All 4 variants support L4, A100, H100, and G4.
		default:
			return ServiceOption{}, errors.New("Qwen4-35B-A3B 版本仅支持 gguf_iq4xs、gguf_q4xl、gguf_q3xl 或 strata")
		}
		if ctxLen == 0 {
			ctxLen = def.ContextLength
		}
		switch ctxLen {
		case 65536, 131072, 262144, 524288, 1048576:
		default:
			return ServiceOption{}, errors.New("Qwen4-35B-A3B 上下文长度仅支持 65K、131K、262K、524K 或 1M")
		}
		return ServiceOption{Accelerator: acc, Variant: v, ContextLength: ctxLen}, nil

	case ServiceTypeInkling2:
		if acc == "T4" {
			return ServiceOption{}, errors.New("Inkling-2-Mini 需至少 16 GB+ 显存与充裕 KV 空间，不支持 T4 (15 GB)；请选用 L4 及以上 GPU")
		}
		if v == "" {
			v = def.Variant
		}
		switch v {
		case "sq20":
			if acc == "L4" {
				return ServiceOption{}, errors.New("Inkling-2-Mini SQ-20 (18.04 GiB + DFlash2 + KV) 建议 A100/H100/G4；L4 (22.5 GB) 请选用 sq15 或 gguf")
			}
		case "sq15", "gguf":
			// Both SQ-15 and GGUF+DSpark support L4, A100, H100, and G4.
		default:
			return ServiceOption{}, errors.New("Inkling-2-Mini 版本仅支持 sq20、sq15 或 gguf")
		}
		if ctxLen == 0 {
			ctxLen = def.ContextLength
		}
		switch ctxLen {
		case 32768, 65536, 131072, 262144:
		default:
			return ServiceOption{}, errors.New("Inkling-2-Mini 上下文长度仅支持 32K、65K、131K 或 262K")
		}
		return ServiceOption{Accelerator: acc, Variant: v, ContextLength: ctxLen}, nil

	case ServiceTypeWhisper:
		if v == "" {
			v = def.Variant
		}
		switch v {
		case "large-v3-turbo", "large-v3", "medium":
		default:
			return ServiceOption{}, errors.New("Faster-Whisper 模型仅支持 large-v3-turbo、large-v3 或 medium")
		}
		return ServiceOption{Accelerator: acc, Variant: v}, nil

	case ServiceTypeUpscaler:
		if v == "" {
			v = def.Variant
		}
		switch v {
		case "x4v3", "anime":
		default:
			return ServiceOption{}, errors.New("视频超分模型仅支持 x4v3（通用修复）或 anime（动漫清晰）")
		}
		return ServiceOption{Accelerator: acc, Variant: v}, nil
	}
	return def, nil
}

func expectedServiceVersion(serviceType string) string {
	switch normalizeServiceType(serviceType) {
	case ServiceTypeGLM53:
		return glm53Version
	case ServiceTypeQwen38:
		return qwen38Version
	case ServiceTypeQwen4:
		return qwen4Version
	case ServiceTypeInkling2:
		return inkling2Version
	case ServiceTypeWhisper:
		return whisperVersion
	case ServiceTypeUpscaler:
		return upscalerVersion
	default:
		return toyboxVersion
	}
}

func serviceRequiresDrive(serviceType string) bool {
	return normalizeServiceType(serviceType) == ServiceTypeToybox
}

func serviceDisplayName(serviceType string) string {
	switch normalizeServiceType(serviceType) {
	case ServiceTypeGLM53:
		return "GLM-5.3-Flash"
	case ServiceTypeQwen38:
		return "Qwen3.8-27B"
	case ServiceTypeQwen4:
		return "Qwen4-35B-A3B"
	case ServiceTypeInkling2:
		return "Inkling-2-Mini"
	case ServiceTypeWhisper:
		return "Faster-Whisper"
	case ServiceTypeUpscaler:
		return "视频超分修复"
	default:
		return "H3 Toybox"
	}
}

func serviceModelName(r ServiceRecord) string {
	st := normalizeServiceType(r.ServiceType)
	switch st {
	case ServiceTypeGLM53:
		v := strings.TrimSpace(r.Variant)
		if v == "" {
			v = "2.51"
		}
		return "glm-5.3-flash-uncensored-" + v + "bpw"
	case ServiceTypeQwen38:
		if strings.EqualFold(strings.TrimSpace(r.Variant), "bf16") {
			return "Qwen/Qwen3.8-27B"
		}
		return "Qwen3.8-27B-UD-Q4_K_M"
	case ServiceTypeQwen4:
		switch strings.ToLower(strings.TrimSpace(r.Variant)) {
		case "gguf_q4xl":
			return "Qwen4-35B-A3B-UD-Q4_K_XL"
		case "gguf_q3xl":
			return "Qwen4-35B-A3B-UD-Q3_K_XL"
		case "strata":
			return "qwen4-35b-a3b-strata"
		default:
			return "Qwen4-35B-A3B-UD-IQ4_XS"
		}
	case ServiceTypeInkling2:
		switch strings.ToLower(strings.TrimSpace(r.Variant)) {
		case "sq15":
			return "inkling-2-mini-sq-15"
		case "gguf":
			return "Inkling-2-Mini-UD-Q4_K_XL"
		default:
			return "inkling-2-mini-sq-20"
		}
	case ServiceTypeWhisper:
		v := strings.TrimSpace(r.Variant)
		if v == "" {
			v = "large-v3-turbo"
		}
		return "faster-whisper-" + v
	case ServiceTypeUpscaler:
		if strings.EqualFold(strings.TrimSpace(r.Variant), "anime") {
			return "realesr-animevideov3"
		}
		return "realesr-general-x4v3"
	default:
		return "MiniMaxAI/MiniMax-H3"
	}
}

func serviceSupervisorTemplate(serviceType string) string {
	switch normalizeServiceType(serviceType) {
	case ServiceTypeGLM53:
		return "templates/glm53_supervisor.py"
	case ServiceTypeQwen38:
		return "templates/qwen38_supervisor.py"
	case ServiceTypeQwen4:
		return "templates/qwen4_supervisor.py"
	case ServiceTypeInkling2:
		return "templates/inkling2_supervisor.py"
	case ServiceTypeWhisper:
		return "templates/whisper_supervisor.py"
	case ServiceTypeUpscaler:
		return "templates/upscaler_supervisor.py"
	default:
		return "templates/toybox_supervisor.py"
	}
}

func serviceDeployFiles(serviceType string) map[string]string {
	switch normalizeServiceType(serviceType) {
	case ServiceTypeGLM53:
		return map[string]string{
			"supervisor.py":      "templates/glm53_supervisor.py",
			"lock.json":          "templates/glm53-lock.json",
			"studio_progress.py": "templates/studio_progress.py",
			"toybox_auth.py":     "templates/toybox_auth.py",
			"llm_gateway.py":     "templates/llm_gateway.py",
		}
	case ServiceTypeQwen38:
		return map[string]string{
			"supervisor.py":       "templates/qwen38_supervisor.py",
			"lock.json":           "templates/qwen38-lock.json",
			"download.py":         "templates/toybox_download.py",
			"studio_progress.py":  "templates/studio_progress.py",
			"toybox_auth.py":      "templates/toybox_auth.py",
			"llm_gateway.py":      "templates/llm_gateway.py",
			"qwen_bf16_server.py": "templates/qwen_bf16_server.py",
		}
	case ServiceTypeQwen4:
		return map[string]string{
			"supervisor.py":      "templates/qwen4_supervisor.py",
			"lock.json":          "templates/qwen4-lock.json",
			"download.py":        "templates/toybox_download.py",
			"studio_progress.py": "templates/studio_progress.py",
			"toybox_auth.py":     "templates/toybox_auth.py",
			"llm_gateway.py":     "templates/llm_gateway.py",
		}
	case ServiceTypeInkling2:
		return map[string]string{
			"supervisor.py":      "templates/inkling2_supervisor.py",
			"lock.json":          "templates/inkling2-lock.json",
			"download.py":        "templates/toybox_download.py",
			"studio_progress.py": "templates/studio_progress.py",
			"toybox_auth.py":     "templates/toybox_auth.py",
			"llm_gateway.py":     "templates/llm_gateway.py",
		}
	case ServiceTypeWhisper:
		return map[string]string{
			"supervisor.py":      "templates/whisper_supervisor.py",
			"lock.json":          "templates/whisper-lock.json",
			"studio_progress.py": "templates/studio_progress.py",
			"toybox_auth.py":     "templates/toybox_auth.py",
			"whisper_server.py":  "templates/whisper_server.py",
		}
	case ServiceTypeUpscaler:
		return map[string]string{
			"supervisor.py":      "templates/upscaler_supervisor.py",
			"lock.json":          "templates/upscaler-lock.json",
			"studio_progress.py": "templates/studio_progress.py",
			"toybox_auth.py":     "templates/toybox_auth.py",
			"upscaler_server.py": "templates/upscaler_server.py",
		}
	default:
		files := map[string]string{
			"supervisor.py":      "templates/toybox_supervisor.py",
			"lock.json":          "templates/toybox-lock.json",
			"download.py":        "templates/toybox_download.py",
			"studio_progress.py": "templates/studio_progress.py",
		}
		for name, source := range webTemplateFiles {
			files[name] = source
		}
		return files
	}
}

func serviceAllowedLogKinds(serviceType string) map[string]bool {
	switch normalizeServiceType(serviceType) {
	case ServiceTypeGLM53, ServiceTypeQwen38, ServiceTypeQwen4, ServiceTypeInkling2:
		return map[string]bool{
			"deployment": true,
			"engine":     true,
			"gateway":    true,
			"tunnel":     true,
		}
	case ServiceTypeWhisper, ServiceTypeUpscaler:
		return map[string]bool{
			"deployment": true,
			"gateway":    true,
			"tunnel":     true,
		}
	default:
		return map[string]bool{
			"deployment": true,
			"toybox":     true,
			"comfyui":    true,
			"tunnel":     true,
		}
	}
}

func serviceCatalogList() []ServiceSpec {
	specs := []ServiceSpec{
		{
			ID:            ServiceTypeToybox,
			Name:          "H3 Toybox",
			ShortTag:      "H3",
			Subtitle:      "MiniMax H3 · ComfyUI 音视频/图像生成",
			RequiresDrive: true,
			Accelerators:  []string{"L4", "A100", "H100", "G4"},
			DefaultGPU:    "L4",
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:              "L4",
					Fit:              "recommended",
					Badge:            "默认 · 性价比",
					Speed:            "720P / 480P 标准生成速度",
					ContextSweetSpot: "常规图文与短视频工作流",
					Summary:          "22.5 GB 显存满足 H3 + ComfyUI 按需装载，CU 消耗最低、日常首选。",
				},
				{
					GPU:              "A100",
					Fit:              "recommended",
					Badge:            "高速 · 1080P 充裕",
					Speed:            "高分辨率 / 长视频生成明显提速",
					ContextSweetSpot: "1080P 出图与连续多节点视频任务",
					Summary:          "40 GB 显存大幅减少权重频繁换入换出，适合 1080P 及高频批量工作流。",
				},
				{
					GPU:              "H100",
					Fit:              "supported",
					Badge:            "旗舰 · 极速生成",
					Speed:            "FP8 / BF16 算力吞吐极高",
					ContextSweetSpot: "高密度批量生成与重度工作流",
					Summary:          "80 GB 显存算力强劲但 CU 费率明显更高，仅建议重负载集中渲染时启用。",
				},
				{
					GPU:              "G4",
					Fit:              "supported",
					Badge:            "大显存 · 性价比偏低",
					Speed:            "可稳定运行",
					ContextSweetSpot: "超大显存多任务工作流",
					Summary:          "96 GB RTX PRO 6000 可运行 Toybox，但音视频渲染性价比不如 L4/A100。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "toybox", Label: "Toybox"},
				{ID: "comfyui", Label: "ComfyUI"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
		{
			ID:            ServiceTypeGLM53,
			Name:          "GLM-5.3-Flash",
			ShortTag:      "GLM",
			Subtitle:      "Project Maya · EXL3 + DFlash2 (~102 tok/s)",
			RequiresDrive: false,
			Accelerators:  []string{"G4"},
			DefaultGPU:    "G4",
			Variants: []ServiceVariantSpec{
				{ID: "2.51", Label: "2.51 bpw · 极速推荐 (98.1 GiB)", Description: "102.3 tok/s @ 131K", Accelerators: []string{"G4"}, DefaultGPU: "G4"},
				{ID: "3.05", Label: "3.05 bpw · 均衡推荐 (117.5 GiB)", Description: "~93 tok/s @ 131K", Accelerators: []string{"G4"}, DefaultGPU: "G4"},
				{ID: "4.05", Label: "4.05 bpw · Q4 高精度 (153.8 GiB)", Description: "71.8 tok/s @ 131K", Accelerators: []string{"G4"}, DefaultGPU: "G4"},
			},
			ContextValues: []int{131072, 262144},
			DefaultCtx:    131072,
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:              "L4",
					Fit:              "unsupported",
					Badge:            "显存不足",
					Speed:            "不可运行",
					ContextSweetSpot: "需 96 GB 显存",
					Summary:          "最小 2.51bpw EXL3 权重打包空间即需约 98.1 GiB，L4 (22.5 GB) 无法装载。",
				},
				{
					GPU:              "A100",
					Fit:              "unsupported",
					Badge:            "显存不足",
					Speed:            "不可运行",
					ContextSweetSpot: "需 96 GB 显存",
					Summary:          "Colab A100 (40 GB) 显存不足以加载 GLM-5.3-Flash EXL3 权重与 KV Cache。",
				},
				{
					GPU:              "H100",
					Fit:              "unsupported",
					Badge:            "显存与架构不匹配",
					Speed:            "不可运行",
					ContextSweetSpot: "仅支持 G4 Blackwell",
					Summary:          "H100 80 GB 仍无法完整容纳最小 98.1 GiB 权重需求，且 Maya 引擎按 G4 sm_120 编译。",
				},
				{
					GPU:                "G4",
					Fit:                "recommended",
					Badge:              "唯一推荐 · ~102 tok/s",
					RecommendedVariant: "2.51",
					RecommendedContext: 131072,
					Speed:              "2.51bpw ~102.3 tok/s · 3.05bpw ~93 tok/s · 4.05bpw ~71.8 tok/s",
					ContextSweetSpot:   "131K (k8v4 KV) 速度最佳，可升至 262K",
					Summary:            "96 GB RTX PRO 6000 + 176 GiB 内存独家支持 EXL3 + DFlash2 极速推理。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "engine", Label: "Maya 引擎"},
				{ID: "gateway", Label: "API 网关"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
		{
			ID:            ServiceTypeQwen38,
			Name:          "Qwen3.8-27B",
			ShortTag:      "Q38",
			Subtitle:      "Unsloth GGUF + DFlash2 + 查找加速 / 原生 BF16 · 多模态推理",
			RequiresDrive: false,
			Accelerators:  []string{"L4", "A100", "H100", "G4"},
			DefaultGPU:    "L4",
			Variants: []ServiceVariantSpec{
				{ID: "gguf", Label: "UD-Q4_K_M GGUF + DFlash2 (18.6 GB · 推荐)", Description: "llama.cpp CUDA12 + 视觉 + DFlash2/上下文查找", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "L4"},
				{ID: "bf16", Label: "BF16 原生满血 (51.8 GB · 需 H100/G4)", Description: "Transformers + Triton 融合算子", Accelerators: []string{"H100", "G4"}, DefaultGPU: "H100"},
			},
			ContextValues: []int{32768, 65536, 131072, 262144},
			DefaultCtx:    131072,
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:                "L4",
					Fit:                "recommended",
					Badge:              "日常推荐 · GGUF+DFlash2",
					RecommendedVariant: "gguf",
					RecommendedContext: 131072,
					Speed:              "单路常驻 80~140 tok/s，代码/文档查找场景可达 300+ tok/s",
					ContextSweetSpot:   "65K ~ 131K（显存吃紧时自动降级 q4_0 KV/部分层卸载）",
					Summary:            "22.5 GB 显存刚好装入 18.6 GB UD-Q4_K_M + mmproj + DFlash2，综合性价比最优；不支持 BF16。",
				},
				{
					GPU:                "A100",
					Fit:                "recommended",
					Badge:              "全层常驻 · q8_0 KV",
					RecommendedVariant: "gguf",
					RecommendedContext: 131072,
					Speed:              "GGUF 全层 GPU 常驻，大上下文不掉速",
					ContextSweetSpot:   "131K ~ 262K（40 GB 空间充裕，无需卸载模型层）",
					Summary:            "40 GB 显存同时容纳权重、q8_0 KV Cache 与视觉编码器，长文档与多轮代码首选；不支持 BF16。",
				},
				{
					GPU:                "H100",
					Fit:                "supported",
					Badge:              "满血原生 BF16",
					RecommendedVariant: "bf16",
					RecommendedContext: 131072,
					Speed:              "BF16 (51.8 GB) 原生全精度推理 + Triton 融合算子",
					ContextSweetSpot:   "131K 原生精度优先，亦可切 GGUF 跑 262K 高并发",
					Summary:            "80 GB 显存可运行无损 BF16 原生权重，适合对量化极其敏感的代码与数学推演。",
				},
				{
					GPU:                "G4",
					Fit:                "supported",
					Badge:              "262K 满血 BF16",
					RecommendedVariant: "bf16",
					RecommendedContext: 262144,
					Speed:              "BF16 262K 全上下文满血直出",
					ContextSweetSpot:   "262K 超长上下文满血运行",
					Summary:            "96 GB 显存可让 BF16 在 262K 上下文仍留出充裕空间；日常使用更推荐 L4/A100 跑 GGUF 省 CU。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "engine", Label: "推理引擎"},
				{ID: "gateway", Label: "API 网关"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
		{
			ID:            ServiceTypeQwen4,
			Name:          "Qwen4-35B-A3B",
			ShortTag:      "Q4",
			Subtitle:      "Unsloth Dynamic v3.1 GGUF+MTP · Strata 0.2.25 q4_lite · 1M 上下文",
			RequiresDrive: false,
			Accelerators:  []string{"L4", "A100", "H100", "G4"},
			DefaultGPU:    "L4",
			Variants: []ServiceVariantSpec{
				{ID: "gguf_iq4xs", Label: "Unsloth UD-IQ4_XS + Engram/MTP (20.5 GB 主干 · L4 推荐)", Description: "llama.cpp CUDA12 + SSD/RAM Engram 卸载 + 内嵌 MTP + 视觉", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "L4"},
				{ID: "gguf_q4xl", Label: "Unsloth UD-Q4_K_XL + Engram/MTP (24.7 GB 主干 · A100+ 满血)", Description: "Unsloth 旗舰 4-bit（95.0% 综合精度），L4 自动启用 --moe-cache-mib", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "A100"},
				{ID: "gguf_q3xl", Label: "Unsloth UD-Q3_K_XL + Engram/MTP (19.4 GB 主干 · 省显存长上下文)", Description: "3-bit 动态量化，L4 下可留出更多显存给 262K~524K 上下文", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "L4"},
				{ID: "strata", Label: "Strata 0.2.25 + PR #7774 (q4_lite + Q8 MTP · 1M 上下文)", Description: "基于 Strata v0.2.25 与 PR #7774 编译 q4_lite 引擎，支持 UD-Q4_K_M + Q8 MTP + CPU Vision", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "A100"},
			},
			ContextValues: []int{65536, 131072, 262144, 524288, 1048576},
			DefaultCtx:    131072,
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:                "L4",
					Fit:                "recommended",
					Badge:              "性价比推荐 · UD-IQ4_XS",
					RecommendedVariant: "gguf_iq4xs",
					RecommendedContext: 131072,
					Speed:              "Engram 表 (11.5 GB) 卸载至 CPU mmap，全层常驻 + 内嵌 MTP (depth=2) 提速 ~1.3x",
					ContextSweetSpot:   "65K ~ 262K（仅 10 层 2-head 稀疏注意力，KV 极其省显存；UD-Q4_K_XL 自动启用 --moe-cache-mib）",
					Summary:            "22.5 GB 显存配 Unsloth UD-IQ4_XS + mmproj + MTP 仅约 21.4 GB，CU 消耗低、响应快。",
				},
				{
					GPU:                "A100",
					Fit:                "recommended",
					Badge:              "全速推荐 · UD-Q4_K_XL / Strata",
					RecommendedVariant: "gguf_q4xl",
					RecommendedContext: 262144,
					Speed:              "Unsloth UD-Q4_K_XL + MTP 实测 A100 可达 ~216-219 tok/s；Strata q4_lite 支持 1M 长文并发",
					ContextSweetSpot:   "131K ~ 524K（q8_0 KV 全层常驻不换出，Strata int8 KV 可轻松开到 1M）",
					Summary:            "40 GB 显存完整容纳 UD-Q4_K_XL 主干、q8_0 KV 与 MTP；也适合首跑 Strata PR #7774（需约 3~5 分钟编译）。",
				},
				{
					GPU:                "H100",
					Fit:                "supported",
					Badge:              "极速 · 1M 原生上下文",
					RecommendedVariant: "strata",
					RecommendedContext: 1048576,
					Speed:              "Strata v0.2.25 q4_lite + Q8_0 MTP / Unsloth UD-Q4_K_XL 满带宽极速首字与长文吞吐",
					ContextSweetSpot:   "262K ~ 1M 原生上下文无压力",
					Summary:            "80 GB 显存配合 Strata q4_lite 与 Q8_0 MTP 边车可直开 1,048,576 上下文与高并发。",
				},
				{
					GPU:                "G4",
					Fit:                "supported",
					Badge:              "96GB 极限长上下文",
					RecommendedVariant: "strata",
					RecommendedContext: 1048576,
					Speed:              "Blackwell 96 GB 显存 + 176 GB RAM 全专家常驻 + 1M 原生上下文",
					ContextSweetSpot:   "524K ~ 1M 长仓库代理（Agentic Coding）与长视频多模态任务",
					Summary:            "显存与主机内存均极其充裕；日常代码对话 L4/A100 跑 GGUF 性价比更高。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "engine", Label: "Strata / llama.cpp"},
				{ID: "gateway", Label: "API 网关"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
		{
			ID:            ServiceTypeInkling2,
			Name:          "Inkling-2-Mini",
			ShortTag:      "IK2",
			Subtitle:      "Strata 0.2.25 (SQ-20/15 + DFlash2) · GGUF + DSpark · 视觉推理",
			RequiresDrive: false,
			Accelerators:  []string{"L4", "A100", "H100", "G4"},
			DefaultGPU:    "A100",
			Variants: []ServiceVariantSpec{
				{ID: "sq20", Label: "Strata SQv2-20 + DFlash2 (19.4 GB · 推荐 A100+)", Description: "Colab A100 80GB 实测 ~320 tok/s，自带 Vision + DFlash2", Accelerators: []string{"A100", "H100", "G4"}, DefaultGPU: "A100"},
				{ID: "sq15", Label: "Strata SQ-15 + DFlash2 (14.3 GB · L4 推荐)", Description: "L4 22.5 GB 充裕余量，Strata 原生加速", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "L4"},
				{ID: "gguf", Label: "Unsloth UD-Q4_K_XL + DSpark (18.8 GB · llama.cpp)", Description: "llama.cpp CUDA12 + 视觉 + DSpark/上下文查找", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "L4"},
			},
			ContextValues: []int{32768, 65536, 131072, 262144},
			DefaultCtx:    65536,
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:                "L4",
					Fit:                "recommended",
					Badge:              "L4 推荐 · SQ-15 / GGUF",
					RecommendedVariant: "sq15",
					RecommendedContext: 65536,
					Speed:              "SQ-15 Strata 原生加速 / UD-Q4_K_XL ~43 tok/s",
					ContextSweetSpot:   "32K ~ 65K（SQ-20 19.4 GB 对 L4 偏紧已禁用）",
					Summary:            "优先选 Strata SQ-15 (14.3 GB) 或 Unsloth GGUF+DSpark，22.5 GB 显存稳定不爆显存。",
				},
				{
					GPU:                "A100",
					Fit:                "recommended",
					Badge:              "最佳性能拍档 · SQv2-20",
					RecommendedVariant: "sq20",
					RecommendedContext: 65536,
					Speed:              "Strata SQv2-20 + DFlash2 在 Colab A100 80GB 实测中位 ~320 tok/s，40GB 稳定高速",
					ContextSweetSpot:   "32K ~ 65K（长上下文超过 ~60K 后接受率下降会掉速）",
					Summary:            "Inkling-2-Mini 综合速度与 CU 成本的最佳搭配，默认一键首选。",
				},
				{
					GPU:                "H100",
					Fit:                "supported",
					Badge:              "长上下文极速 · 131K",
					RecommendedVariant: "sq20",
					RecommendedContext: 131072,
					Speed:              "300+ tok/s 档位且 65K~131K 掉速明显更缓",
					ContextSweetSpot:   "65K ~ 131K 长上下文稳定高速",
					Summary:            "80 GB 显存提供极充裕 KV Cache 与带宽余量，适合长上下文连续交互。",
				},
				{
					GPU:                "G4",
					Fit:                "supported",
					Badge:              "96GB 极限长上下文",
					RecommendedVariant: "sq20",
					RecommendedContext: 131072,
					Speed:              "Strata SQv2-20 与 GGUF+DSpark 均全速运行",
					ContextSweetSpot:   "131K ~ 262K 超长上下文余量充裕",
					Summary:            "适合极端长上下文场景；单路常规使用 A100 性价比更高。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "engine", Label: "Strata / 推理引擎"},
				{ID: "gateway", Label: "API 网关"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
		{
			ID:            ServiceTypeWhisper,
			Name:          "Faster-Whisper",
			ShortTag:      "ASR",
			Subtitle:      "批量音视频转写 · ~10x 速 · SRT/TXT/OpenAI API",
			RequiresDrive: false,
			Accelerators:  []string{"T4", "L4", "A100", "H100", "G4"},
			DefaultGPU:    "T4",
			Variants: []ServiceVariantSpec{
				{ID: "large-v3-turbo", Label: "large-v3-turbo · 极速推荐 (~1.6 GB)", Description: "T4 ~10x 实时转写，多语种高精度", Accelerators: []string{"T4", "L4", "A100", "H100", "G4"}, DefaultGPU: "T4"},
				{ID: "large-v3", Label: "large-v3 · 最高精度 (~3.1 GB)", Description: "复杂口音与专有名词识别更稳", Accelerators: []string{"T4", "L4", "A100", "H100", "G4"}, DefaultGPU: "T4"},
				{ID: "medium", Label: "medium · 超轻量 (~1.5 GB)", Description: "长音频吞吐更快、显存极省", Accelerators: []string{"T4", "L4", "A100", "H100", "G4"}, DefaultGPU: "T4"},
			},
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:                "T4",
					Fit:                "recommended",
					Badge:              "保底秒开 · 性价比之王",
					RecommendedVariant: "large-v3-turbo",
					Speed:              "约 10x 实时速转写（100h 音频约 11~12 CU）",
					ContextSweetSpot:   "语音转写、播客/会议纪要、字幕批量生产",
					Summary:            "T4 几乎随开随到且费率仅约 1.24 CU/h，非常适合作为日常转写或双卡接力保底卡。",
				},
				{
					GPU:                "L4",
					Fit:                "recommended",
					Badge:              "更高吞吐 · ~15x 速",
					RecommendedVariant: "large-v3-turbo",
					Speed:              "FP16 Tensor Core 加速，并发批量更快",
					ContextSweetSpot:   "large-v3 高精度大批量音视频处理",
					Summary:            "22.5 GB 显存轻松容纳 large-v3，并发转写大量长视频耗时更短。",
				},
				{
					GPU:                "A100",
					Fit:                "supported",
					Badge:              "高速吞吐",
					RecommendedVariant: "large-v3",
					Speed:              "ultra-fast 批量字幕处理",
					ContextSweetSpot:   "多文件并发队列与超大规模音视频库",
					Summary:            "若已抢到 A100 可顺便挂跑批量转写；单纯转写用 T4/L4 成本更低。",
				},
				{
					GPU:                "H100",
					Fit:                "supported",
					Badge:              "Ultra 高并发",
					RecommendedVariant: "large-v3",
					Speed:              "Ultra 旗舰高速批转",
					ContextSweetSpot:   "已开 H100 时复用批量字幕处理",
					Summary:            "Ultra 账号若已开启 H100 可直接复用转写；日常选 T4/L4 更划算。",
				},
				{
					GPU:                "G4",
					Fit:                "supported",
					Badge:              "大模型顺带可用",
					RecommendedVariant: "large-v3",
					Speed:              "满速批量转写",
					ContextSweetSpot:   "已开 G4 时零切换复用",
					Summary:            "单为音频转写开 G4 不划算，适合抢到 G4 后顺带处理字幕。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "gateway", Label: "服务与 API"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
		{
			ID:            ServiceTypeUpscaler,
			Name:          "视频超分修复",
			ShortTag:      "SR",
			Subtitle:      "Real-ESRGAN x4v3 + NVENC 管道零落盘直出 1080p/4K",
			RequiresDrive: false,
			Accelerators:  []string{"T4", "L4", "A100", "H100", "G4"},
			DefaultGPU:    "L4",
			Variants: []ServiceVariantSpec{
				{ID: "x4v3", Label: "realesr-general-x4v3 · 通用写实/人像", Description: "支持可调降噪强度，适合真人和老片超分", Accelerators: []string{"T4", "L4", "A100", "H100", "G4"}, DefaultGPU: "L4"},
				{ID: "anime", Label: "realesr-animevideov3 · 动漫与二创", Description: "线条锐利、压缩伪影清理更干净", Accelerators: []string{"T4", "L4", "A100", "H100", "G4"}, DefaultGPU: "L4"},
			},
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:                "T4",
					Fit:                "supported",
					Badge:              "轻量保底 · 360p/480p",
					RecommendedVariant: "x4v3",
					Speed:              "720p→1080p 速度慢于 L4，适合先保底开跑",
					ContextSweetSpot:   "480p 修复或 2 秒效果试跑",
					Summary:            "T4 可跑通用超分（已启用逐帧 batch=1 防爆显存），重活更建议 L4 省单元。",
				},
				{
					GPU:                "L4",
					Fit:                "recommended",
					Badge:              "综合最省 · 实测 ~0.12 CU/条",
					RecommendedVariant: "x4v3",
					Speed:              "30 秒 720p→1080p 约 98 秒完成，h264_nvenc 直出",
					ContextSweetSpot:   "720p → 1080p / 4K 流水线修复、先 2 秒试跑",
					Summary:            "实测 L4 比 T4 快 5 倍以上，单位产出 CU 成本反而更低；首选推荐。",
				},
				{
					GPU:                "A100",
					Fit:                "recommended",
					Badge:              "4K 批量高速",
					RecommendedVariant: "x4v3",
					Speed:              "更高 FP16 吞吐，4K 输出与高帧率视频明显更快",
					ContextSweetSpot:   "720p/1080p → 4K 高帧率批量精修",
					Summary:            "40 GB 显存跑 4K 超分非常充裕，抢到 A100 后批量出片极快。",
				},
				{
					GPU:                "H100",
					Fit:                "supported",
					Badge:              "Ultra 极速精修",
					RecommendedVariant: "x4v3",
					Speed:              "FP16 极限吞吐，4K 60fps 大批量提速明显",
					ContextSweetSpot:   "Ultra 账号高分辨率长片批量精修",
					Summary:            "Ultra 旗舰显存与算力充沛；日常 1080p 修复用 L4 单位成本更低。",
				},
				{
					GPU:                "G4",
					Fit:                "supported",
					Badge:              "高分辨率充裕",
					RecommendedVariant: "x4v3",
					Speed:              "96 GB 显存高帧率连续输出无压力",
					ContextSweetSpot:   "超长 4K 视频批量修复",
					Summary:            "单卡算力强劲但 CU 单价高，适合长片高并发处理。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "gateway", Label: "超分与编码"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
	}
	return applyGPUHourlyRates(specs)
}

func gpuHourlyRateLabel(gpu string) string {
	switch strings.ToUpper(strings.TrimSpace(gpu)) {
	case "T4":
		return "~1.24 CU/h"
	case "L4":
		return "~2.33 CU/h"
	case "A100":
		return "~8.16 CU/h"
	case "G4":
		return "~10 CU/h"
	case "H100":
		return "Ultra 专属"
	default:
		return ""
	}
}

func applyGPUHourlyRates(specs []ServiceSpec) []ServiceSpec {
	for i := range specs {
		for j := range specs[i].GPUMatrix {
			if specs[i].GPUMatrix[j].CUHourly == "" {
				specs[i].GPUMatrix[j].CUHourly = gpuHourlyRateLabel(specs[i].GPUMatrix[j].GPU)
			}
		}
	}
	return specs
}

func serviceTraySummary(r ServiceRecord) (label, badge, bgColor string) {
	norm := normalizeRecord(r)
	label = serviceDisplayName(norm.ServiceType) + " · " + norm.Accelerator
	switch norm.State {
	case "online":
		return label, "在线", "#287553"
	case "allocated":
		return label, "已唤醒", "#d97706"
	case "allocating", "uncertain":
		return label, "申请中", "#d97706"
	case "installing", "starting":
		return label, "部署中", "#d97706"
	case "draining", "backing_up", "backup_ready", "releasing":
		return label, "停止中", "#d97706"
	case "failed":
		return label, "失败", "#dc2626"
	case "disconnected":
		return label, "连接异常", "#dc2626"
	case "lost":
		return label, "已结束", "#64748b"
	default:
		return label, "未启动", "#64748b"
	}
}

func bestOptionForGPU(serviceType, accelerator string) (ServiceOption, bool) {
	st := normalizeServiceType(serviceType)
	acc, err := machineType(accelerator)
	if err != nil {
		return ServiceOption{}, false
	}
	def := defaultServiceOption(st)
	for _, spec := range serviceCatalogList() {
		if spec.ID != st {
			continue
		}
		for _, adv := range spec.GPUMatrix {
			if !strings.EqualFold(adv.GPU, acc) {
				continue
			}
			if adv.Fit == "unsupported" {
				return ServiceOption{}, false
			}
			variant := adv.RecommendedVariant
			if variant == "" {
				variant = def.Variant
			}
			ctx := adv.RecommendedContext
			if ctx == 0 {
				ctx = def.ContextLength
			}
			if opt, err := validateServiceConfig(st, acc, variant, ctx); err == nil {
				return opt, true
			}
		}
		break
	}
	if opt, err := validateServiceConfig(st, acc, def.Variant, def.ContextLength); err == nil {
		return opt, true
	}
	return ServiceOption{}, false
}
