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
	ServiceTypeWhisper   = "whisper"
	ServiceTypeUpscaler  = "upscaler"
	ServiceTypeH3Image   = "h3image"
	ServiceTypeQwenImage = "qwenimage"
	ServiceTypeZImage    = "zimage"

	glm53Version     = "05cb382670ff8cd2f8eb122aecb9b4caaa89d9f0"
	qwen38Version    = "2d9571f8ce46e151f61c6499c99dee6079e1d610"
	qwen4Version     = "e41f3637798568c4e0f7844bf14c217bbbe0f6a1"
	inkling2Version  = "5623ceb47d7a01db827460ce1c23e7818a756627"
	whisperVersion   = "7077686973706572303030303030303030303001"
	upscalerVersion  = "75707363616c6572303030303030303030303001"
	h3ImageVersion   = "6833696d61676530303030303030303030303001"
	qwenImageVersion = "7177656e696d6167653030303030303030303001"
	zImageVersion    = "7a696d6167653030303030303030303030303001"
)

type ServiceOption struct {
	Accelerator   string `json:"accelerator,omitempty"`
	Variant       string `json:"variant,omitempty"`
	ContextLength int    `json:"contextLength,omitempty"`
	LoopEnabled   bool   `json:"loopEnabled,omitempty"`
}

type ServiceConfigInput struct {
	ServiceType   string `json:"serviceType"`
	Accelerator   string `json:"accelerator,omitempty"`
	Variant       string `json:"variant,omitempty"`
	ContextLength int    `json:"contextLength,omitempty"`
	LoopEnabled   *bool  `json:"loopEnabled,omitempty"`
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
	SupportsLoop  bool     `json:"supportsLoop,omitempty"`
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
	case ServiceTypeH3Image, "h3-image", "h3_image", "minimax-h3-image", "minimax_h3_image", "minimaxai/minimax-h3-image":
		return ServiceTypeH3Image
	case ServiceTypeQwenImage, "qwen-image", "qwen_image", "qwen-image-2.1", "qwen_image_21", "qwen/qwen-image-2.1":
		return ServiceTypeQwenImage
	case ServiceTypeZImage, "z-image", "z_image", "z-image-turbo", "z_image_turbo", "tongyi-mai/z-image-turbo":
		return ServiceTypeZImage
	default:
		return strings.ToLower(strings.TrimSpace(value))
	}
}

func validServiceType(value string) bool {
	switch normalizeServiceType(value) {
	case ServiceTypeToybox, ServiceTypeGLM53, ServiceTypeQwen38, ServiceTypeQwen4, ServiceTypeInkling2, ServiceTypeWhisper, ServiceTypeUpscaler, ServiceTypeH3Image, ServiceTypeQwenImage, ServiceTypeZImage:
		return true
	default:
		return false
	}
}

func variantSupportsLoop(serviceType, variant string) bool {
	if normalizeServiceType(serviceType) != ServiceTypeQwen4 {
		return false
	}
	switch strings.ToLower(strings.TrimSpace(variant)) {
	case "strata_compact", "strata_balanced", "strata_ultra", "strata":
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
		return ServiceOption{Accelerator: "L4", Variant: "strata_balanced", ContextLength: 131072}
	case ServiceTypeInkling2:
		return ServiceOption{Accelerator: "A100", Variant: "sq20", ContextLength: 65536}
	case ServiceTypeWhisper:
		return ServiceOption{Accelerator: "T4", Variant: "large-v3-turbo"}
	case ServiceTypeUpscaler:
		return ServiceOption{Accelerator: "L4", Variant: "x4v3"}
	case ServiceTypeH3Image:
		return ServiceOption{Accelerator: "G4"}
	case ServiceTypeQwenImage:
		return ServiceOption{Accelerator: "A100"}
	case ServiceTypeZImage:
		return ServiceOption{Accelerator: "L4"}
	default:
		return ServiceOption{Accelerator: "L4"}
	}
}

func validateServiceConfig(serviceType, accelerator, variant string, ctxLen int) (ServiceOption, error) {
	st := normalizeServiceType(serviceType)
	if !validServiceType(st) {
		return ServiceOption{}, errors.New("不支持的服务类型，请选择 toybox、glm53、qwen38、qwen4、inkling2、whisper、upscaler、h3image、qwenimage 或 zimage")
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
		if v == "" {
			v = def.Variant
		}
		if v == "strata" {
			v = "strata_balanced"
		}
		isStrataTier := false
		switch v {
		case "strata_balanced", "strata_ultra", "strata_compact":
			isStrataTier = true
		case "gguf_iq4xs", "gguf_q4xl", "gguf_q3xl":
			isStrataTier = false
		default:
			return ServiceOption{}, errors.New("Qwen4-35B-A3B 版本仅支持 strata_compact、strata_balanced、strata_ultra、gguf_iq4xs、gguf_q4xl 或 gguf_q3xl")
		}
		if acc == "T4" && v != "strata_compact" {
			return ServiceOption{}, errors.New("T4 (15 GB) 仅支持 Strata Compact 档位 (strata_compact)；其他版本请选用 L4、A100、H100 或 G4")
		}
		if ctxLen == 0 {
			ctxLen = def.ContextLength
		}
		if isStrataTier {
			switch ctxLen {
			case 65536, 131072, 262144, 524288:
			case 1048576:
				return ServiceOption{}, errors.New("Strata 0.2.27 的 .strata 档位最高支持 512K (524288) 上下文，如需 1M 请选用 Unsloth GGUF 变体")
			default:
				return ServiceOption{}, errors.New("Qwen4-35B-A3B (.strata) 上下文长度仅支持 65K、131K、262K 或 512K")
			}
		} else {
			switch ctxLen {
			case 65536, 131072, 262144, 524288, 1048576:
			default:
				return ServiceOption{}, errors.New("Qwen4-35B-A3B (Unsloth GGUF) 上下文长度仅支持 65K、131K、262K、524K 或 1M")
			}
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

	case ServiceTypeH3Image:
		if acc == "T4" {
			return ServiceOption{}, errors.New("MiniMax-H3-Image (33B · 4K) 需要至少 22 GB 显存，不支持 T4；请选用 L4、A100、H100 或 G4（推荐）")
		}
		return ServiceOption{Accelerator: acc}, nil

	case ServiceTypeQwenImage:
		if acc == "T4" {
			return ServiceOption{}, errors.New("Qwen-Image-2.1 需要至少 20 GB+ 显存与充裕编码空间，不支持 T4；请选用 L4、A100（推荐）、H100 或 G4")
		}
		return ServiceOption{Accelerator: acc}, nil

	case ServiceTypeZImage:
		if acc == "T4" {
			return ServiceOption{}, errors.New("Z-Image-Turbo 需要至少 20 GB+ 显存（约 30.6 GB BF16 权重），不支持 T4；请选用 L4（推荐）、A100、H100 或 G4")
		}
		return ServiceOption{Accelerator: acc}, nil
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
	case ServiceTypeH3Image:
		return h3ImageVersion
	case ServiceTypeQwenImage:
		return qwenImageVersion
	case ServiceTypeZImage:
		return zImageVersion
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
	case ServiceTypeH3Image:
		return "MiniMax-H3-Image"
	case ServiceTypeQwenImage:
		return "Qwen-Image-2.1"
	case ServiceTypeZImage:
		return "Z-Image-Turbo"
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
		case "strata_compact":
			return "qwen4-35b-a3b-compact"
		case "strata_ultra":
			return "qwen4-35b-a3b-ultra"
		case "gguf_iq4xs":
			return "Qwen4-35B-A3B-UD-IQ4_XS"
		case "gguf_q4xl":
			return "Qwen4-35B-A3B-UD-Q4_K_XL"
		case "gguf_q3xl":
			return "Qwen4-35B-A3B-UD-Q3_K_XL"
		default:
			return "qwen4-35b-a3b-balanced"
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
	case ServiceTypeH3Image:
		return "MiniMaxAI/MiniMax-H3-Image"
	case ServiceTypeQwenImage:
		return "Qwen/Qwen-Image-2.1"
	case ServiceTypeZImage:
		return "Tongyi-MAI/Z-Image-Turbo"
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
	case ServiceTypeH3Image, ServiceTypeQwenImage, ServiceTypeZImage:
		return "templates/image_supervisor.py"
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
	case ServiceTypeH3Image:
		return map[string]string{
			"supervisor.py":      "templates/image_supervisor.py",
			"lock.json":          "templates/h3image-lock.json",
			"download.py":        "templates/toybox_download.py",
			"studio_progress.py": "templates/studio_progress.py",
			"toybox_auth.py":     "templates/toybox_auth.py",
			"image_server.py":    "templates/image_server.py",
		}
	case ServiceTypeQwenImage:
		return map[string]string{
			"supervisor.py":      "templates/image_supervisor.py",
			"lock.json":          "templates/qwenimage-lock.json",
			"download.py":        "templates/toybox_download.py",
			"studio_progress.py": "templates/studio_progress.py",
			"toybox_auth.py":     "templates/toybox_auth.py",
			"image_server.py":    "templates/image_server.py",
		}
	case ServiceTypeZImage:
		return map[string]string{
			"supervisor.py":      "templates/image_supervisor.py",
			"lock.json":          "templates/zimage-lock.json",
			"download.py":        "templates/toybox_download.py",
			"studio_progress.py": "templates/studio_progress.py",
			"toybox_auth.py":     "templates/toybox_auth.py",
			"image_server.py":    "templates/image_server.py",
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
	case ServiceTypeWhisper, ServiceTypeUpscaler, ServiceTypeH3Image, ServiceTypeQwenImage, ServiceTypeZImage:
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
			Subtitle:      "Strata 0.2.27 (q4_lite 三档 + MTP) · Unsloth GGUF 1M/视觉",
			RequiresDrive: false,
			Accelerators:  []string{"T4", "L4", "A100", "H100", "G4"},
			DefaultGPU:    "L4",
			Variants: []ServiceVariantSpec{
				{ID: "strata_balanced", Label: "Strata 0.2.27 Balanced + MTP (22.6 GB · 96.8% 甜点推荐 · 512K)", Description: "官方 strata-q4-lite + PLE + MTP 无损提速（可选开启 Loop 2 steps 深度思考，最高 512K，CUDA 暂不含识图）", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "L4", ContextValues: []int{65536, 131072, 262144, 524288}, DefaultCtx: 131072, SupportsLoop: true},
				{ID: "strata_ultra", Label: "Strata 0.2.27 Ultra + MTP (28.1 GB · 97.6% 近无损 · 512K)", Description: "官方最高精度 .strata 档位，A100 40GB 全常驻并自动搭配 PLE-Q8_0（可选 Loop 2 steps）", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "A100", ContextValues: []int{65536, 131072, 262144, 524288}, DefaultCtx: 262144, SupportsLoop: true},
				{ID: "strata_compact", Label: "Strata 0.2.27 Compact + MTP (11.5 GB · 89.3% · T4 15GB 可启)", Description: "极致省显存/体积，15GB T4 即可完整加载（可选 Loop 2 steps），追求极致精度可选 Balanced/Ultra", Accelerators: []string{"T4", "L4", "A100", "H100", "G4"}, DefaultGPU: "T4", ContextValues: []int{65536, 131072, 262144, 524288}, DefaultCtx: 131072, SupportsLoop: true},
				{ID: "gguf_iq4xs", Label: "Unsloth UD-IQ4_XS + Engram/MTP + 视觉 (20.5 GB · 1M 上下文)", Description: "llama.cpp CUDA12 + SSD/RAM Engram 卸载 + 内嵌 MTP + 视觉 + 1M 上下文", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "L4", ContextValues: []int{65536, 131072, 262144, 524288, 1048576}, DefaultCtx: 131072},
				{ID: "gguf_q4xl", Label: "Unsloth UD-Q4_K_XL + Engram/MTP + 视觉 (24.7 GB · 1M 上下文)", Description: "Unsloth 旗舰 4-bit + 视觉 + 1M 上下文，L4 自动启用 --moe-cache-mib", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "A100", ContextValues: []int{65536, 131072, 262144, 524288, 1048576}, DefaultCtx: 262144},
				{ID: "gguf_q3xl", Label: "Unsloth UD-Q3_K_XL + Engram/MTP + 视觉 (19.4 GB · 1M 上下文)", Description: "3-bit 动态量化 + 视觉 + 1M 上下文，L4 下可留出更多显存给超长上下文", Accelerators: []string{"L4", "A100", "H100", "G4"}, DefaultGPU: "L4", ContextValues: []int{65536, 131072, 262144, 524288, 1048576}, DefaultCtx: 131072},
			},
			ContextValues: []int{65536, 131072, 262144, 524288, 1048576},
			DefaultCtx:    131072,
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:                "T4",
					Fit:                "supported",
					Badge:              "轻量保底 · Compact",
					RecommendedVariant: "strata_compact",
					RecommendedContext: 131072,
					Speed:              "11.49 GB Compact + MTP (0.38 GB) 可装入 15 GB 显存，11.52 GB PLE-Q4 零显存驻留/按需读取",
					ContextSweetSpot:   "65K ~ 131K（仅支持 strata_compact；追求高精度建议 L4+ 跑 Balanced/Ultra）",
					Summary:            "约 1.24 CU/h 即可启动 Qwen4-35B-A3B，仅支持 strata_compact。",
				},
				{
					GPU:                "L4",
					Fit:                "recommended",
					Badge:              "性价比推荐 · Balanced",
					RecommendedVariant: "strata_balanced",
					RecommendedContext: 131072,
					Speed:              "Strata Balanced (96.8% 一致率) + MTP 无损提速；超出显存部分自动由内存/硬盘按需加载",
					ContextSweetSpot:   "65K ~ 262K（最高 512K）；若需 1M 上下文或识图请选 Unsloth UD-IQ4_XS",
					Summary:            "22.5 GB 显存配 Strata Balanced (22.64 GB) + PLE-Q4 效果与性价比最佳，免编译秒级就绪。",
				},
				{
					GPU:                "A100",
					Fit:                "recommended",
					Badge:              "全速推荐 · Ultra / 全 GPU Engram",
					RecommendedVariant: "strata_ultra",
					RecommendedContext: 262144,
					Speed:              "Strata Ultra (97.6%) + PLE-Q8_0 常驻（可选 Loop 2 steps），或 Unsloth UD-Q4_K_XL @ 262K 自动全 GPU Engram + --no-mmproj-offload + MTP×3",
					ContextSweetSpot:   "131K ~ 512K（需 1M 或识图选 Unsloth GGUF；与 G4 仅差 ~1.8 CU/h，长上下文首选 G4）",
					Summary:            "40 GB 显存下 Strata Ultra 全常驻且 PLE 升级 Q8_0；GGUF 通过卸载 mmproj 腾出 1.24 GB 稳装全 GPU Engram 与 CUDA Graph。",
				},
				{
					GPU:                "H100",
					Fit:                "supported",
					Badge:              "旗舰 · Ultra 512K",
					RecommendedVariant: "strata_ultra",
					RecommendedContext: 524288,
					Speed:              "Strata Ultra + PLE-Q8_0 + MTP 满带宽极速首字与长文吞吐",
					ContextSweetSpot:   "262K ~ 512K（或切 Unsloth UD-Q4_K_XL 跑 1M 上下文与视觉识图）",
					Summary:            "80 GB 显存全常驻 Ultra 与 512K int8 KV Cache 无压力。",
				},
				{
					GPU:                "G4",
					Fit:                "recommended",
					Badge:              "同成本强推荐 · 96GB 全显存 1M",
					RecommendedVariant: "gguf_q4xl",
					RecommendedContext: 1048576,
					Speed:              "Blackwell 1792 GB/s 带宽：UD-Q4_K_XL + Engram 全显存常驻 + q8_0 KV + MTP×3 + batch 4096 预填充",
					ContextSweetSpot:   "262K ~ 1M 原生上下文 / 视觉，或 Strata Ultra 512K（~10 CU/h，比 A100 更高性价比）",
					Summary:            "CU 费率与 A100 (~8.16 CU/h) 接近但显存翻倍至 96 GB、带宽高 ~15%，长上下文重负载比 A100 更值。",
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
			Subtitle:      "Strata 0.2.27 (SQ-20/15 + DFlash2) · GGUF + DSpark · 视觉推理",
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
		{
			ID:            ServiceTypeH3Image,
			Name:          "MiniMax-H3-Image",
			ShortTag:      "H3I",
			Subtitle:      "33B · 6步原生4K (16MP) · 135 GB (与 H3 共享省 67G)",
			RequiresDrive: false,
			Accelerators:  []string{"L4", "A100", "H100", "G4"},
			DefaultGPU:    "G4",
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:              "L4",
					Fit:              "supported",
					Badge:            "分层卸载可用 · 2K",
					Speed:            "22.5 GB 显存自动开启 Group Offloading + NVMe 分层卸载，出图较慢可出 2K",
					ContextSweetSpot: "2048×2048 轻量试画与偶发单张修图",
					Summary:          "L4 可借助 Diffusers leaf_level NVMe 分层卸载运行 33B 管线；重度 4K 商业出图强烈建议 G4。",
				},
				{
					GPU:              "A100",
					Fit:              "supported",
					Badge:            "40GB 稳定运行 · 4K 块解码",
					Speed:            "40 GB 显存启用分层卸载 + VAE Tiling 防 OOM，支持原生 4K 多参考图编辑",
					ContextSweetSpot: "2K ~ 4K 原生生成与双图指令修图",
					Summary:          "40 GB 显存明显加快 DiT 推理；G4 仅高 ~1.8 CU/h 但享 96 GB 显存 + 176 GB 内存热备更值。",
				},
				{
					GPU:              "H100",
					Fit:              "supported",
					Badge:            "80GB 旗舰内存热备",
					Speed:            "80 GB 显存 + 大内存触发官方 ComponentsManager 内存热备轮换，6 步极速直出",
					ContextSweetSpot: "大批量 4K/16MP 商业海报与高并发",
					Summary:          "High-RAM H100 跑满 BF16 ComponentsManager，CU 单价高于 G4。",
				},
				{
					GPU:              "G4",
					Fit:              "recommended",
					Badge:            "官方推荐 · ComponentsManager",
					Speed:            "96 GB Blackwell + 176 GB DDR5 内存开启官方 ComponentsManager 自动热备轮换，6 步原生 4K 秒级切换",
					ContextSweetSpot: "4K/16MP 超宽海报、双语排版与 1~2 张参考图指令修图",
					Summary:          "最适合 33B DiT + 32B VLM 编码器的主机配置，若本地/云盘已存在 MiniMax-H3 权重自动零拷贝复用 66.7 GB 编码器。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "gateway", Label: "生图与 API"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
		{
			ID:            ServiceTypeQwenImage,
			Name:          "Qwen-Image-2.1",
			ShortTag:      "QWI",
			Subtitle:      "旗舰文生图与多图指令修图 · 30.9 GB BF16",
			RequiresDrive: false,
			Accelerators:  []string{"L4", "A100", "H100", "G4"},
			DefaultGPU:    "A100",
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:              "L4",
					Fit:              "supported",
					Badge:            "分层加载 · 省 CU",
					Speed:            "DiffSynth 自动按 22.5 GB 显存上限按需换入 DiT/编码器，适合低成本出图",
					ContextSweetSpot: "1024×1024 文生图与单/双图自然语言修图",
					Summary:          "30.9 GB BF16 在 L4 上通过 DiffSynth 分层显存管理稳跑，换图时略有换入开销。",
				},
				{
					GPU:              "A100",
					Fit:              "recommended",
					Badge:            "全量常驻推荐 · ~40 步极快",
					Speed:            "40 GB 显存一次性容纳 30.9 GB 全权重与激活，激活大显存常驻加速 0 卸载",
					ContextSweetSpot: "高频文生图、双语排版与双图主体融合修图",
					Summary:          "权重全驻留显存免去模块反复换出，出图速度与 CU 成本平衡最佳；默认推荐。",
				},
				{
					GPU:              "H100",
					Fit:              "supported",
					Badge:            "80GB 旗舰吞吐",
					Speed:            "BF16 算力峰值极快，全模块显存锁定",
					ContextSweetSpot: "批量商业海报渲染与 API 高并发",
					Summary:          "算力最强但 CU 单价高；单人常规创作推荐 A100 或 G4。",
				},
				{
					GPU:              "G4",
					Fit:              "recommended",
					Badge:            "96GB 充裕全速",
					Speed:            "Blackwell 高带宽全显存常驻 + 大分辨率充裕激活空间",
					ContextSweetSpot: "3:2 / 16:9 商业大图与多图融合批处理",
					Summary:          "CU 费率与 A100 接近，显存更宽裕、高分辨率修图无压力。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "gateway", Label: "生图与 API"},
				{ID: "tunnel", Label: "网页连接"},
			},
		},
		{
			ID:            ServiceTypeZImage,
			Name:          "Z-Image-Turbo",
			ShortTag:      "ZIT",
			Subtitle:      "8 步极速写实生图与重绘 · 30.6 GB BF16",
			RequiresDrive: false,
			Accelerators:  []string{"L4", "A100", "H100", "G4"},
			DefaultGPU:    "L4",
			GPUMatrix: []ServiceGPUAdvice{
				{
					GPU:              "L4",
					Fit:              "recommended",
					Badge:            "日常推荐 · 8步省 CU",
					Speed:            "8 步蒸馏采样极其轻量，22.5 GB 显存配 DiffSynth 分层管理即可快速出片",
					ContextSweetSpot: "1024×1024 人像摄影、中英文海报与图生图重绘",
					Summary:          "约 2.33 CU/h 即可跑 Z-Image-Turbo 8 步极速出图，性价比首选。",
				},
				{
					GPU:              "A100",
					Fit:              "recommended",
					Badge:            "全常驻 · 秒级连抽",
					Speed:            "40 GB 显存完全容纳 30.6 GB BF16 权重，8 步单张秒级完成",
					ContextSweetSpot: "连续批量抽卡与实时 OpenAI Images API 网关",
					Summary:          "全常驻无换入开销，连抽多张或对外提供 API 响应最快。",
				},
				{
					GPU:              "H100",
					Fit:              "supported",
					Badge:            "Ultra 极速连抽",
					Speed:            "8 步极限算力吞吐",
					ContextSweetSpot: "高并发 API 服务或批量物料生产",
					Summary:          "Ultra 账号高并发首选；个人日常开 L4 或 A100 更划算。",
				},
				{
					GPU:              "G4",
					Fit:              "supported",
					Badge:            "96GB 全常驻",
					Speed:            "Blackwell 96 GB 显存全常驻秒级出图",
					ContextSweetSpot: "高分辨率图生图重绘与并发调用",
					Summary:          "性能充沛，抢不到 L4/A100 时可作为高性价比大显存替代。",
				},
			},
			Logs: []ServiceLogSpec{
				{ID: "deployment", Label: "部署"},
				{ID: "gateway", Label: "生图与 API"},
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
		return "~18 CU/h"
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
