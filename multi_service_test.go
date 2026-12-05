package main

import (
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestG4MachineTypeAndAssignPath(t *testing.T) {
	got, err := machineType("g4")
	if err != nil || got != "G4" {
		t.Fatalf("machineType(g4) = %q, %v; want G4, nil", got, err)
	}
	if t4, err := machineType("t4"); err != nil || t4 != "T4" {
		t.Fatalf("machineType(t4) = %q, %v; want T4, nil", t4, err)
	}
	if _, err := machineType("V100"); err == nil {
		t.Fatal("expected machineType(V100) to fail")
	}
	if _, err := validateServiceConfig(ServiceTypeToybox, "T4", "", 0); err == nil {
		t.Fatal("expected Toybox on T4 to fail")
	}
	if opt, err := validateServiceConfig(ServiceTypeWhisper, "T4", "", 0); err != nil || opt.Accelerator != "T4" {
		t.Fatalf("expected Whisper on T4 to succeed, got %+v, %v", opt, err)
	}
	if opt, err := validateServiceConfig(ServiceTypeUpscaler, "T4", "", 0); err != nil || opt.Accelerator != "T4" {
		t.Fatalf("expected Upscaler on T4 to succeed, got %+v, %v", opt, err)
	}
	catalog := serviceCatalogList()
	if len(catalog) != 10 {
		t.Fatalf("expected 10 services in catalog, got %d", len(catalog))
	}
	if catalog[0].GPUMatrix[0].CUHourly == "" {
		t.Fatal("expected CUHourly rate label on GPU matrix cards")
	}
	if h100Rate := gpuHourlyRateLabel("H100"); !strings.Contains(h100Rate, "CU/h") {
		t.Fatalf("expected H100 CUHourly label to contain CU/h, got %q", h100Rate)
	}

	g4Path := assignPath("nb-g4", "G4")
	if !strings.Contains(g4Path, "accelerator=G4") {
		t.Fatalf("assignPath(G4) = %q, missing accelerator=G4", g4Path)
	}
	if strings.Contains(g4Path, "shape=hm") {
		t.Fatalf("assignPath(G4) = %q, should not set shape=hm", g4Path)
	}
	if !strings.Contains(g4Path, "variant=GPU") {
		t.Fatalf("assignPath(G4) = %q, expected variant=GPU", g4Path)
	}
}

func TestWakeGLM53UsesG4WithoutDrive(t *testing.T) {
	var seenPaths []string
	m := wakeFixture(t, func(req *http.Request) (*http.Response, error) {
		seenPaths = append(seenPaths, req.URL.RequestURI())
		if req.Method == http.MethodGet && strings.Contains(req.URL.Path, "/tun/m/assign") && strings.Contains(req.URL.RawQuery, "accelerator=G4") {
			return wakeResponse(`{"token":"xsrf-g4"}`), nil
		}
		if req.Method == http.MethodPost && strings.Contains(req.URL.Path, "/tun/m/assign") && strings.Contains(req.URL.RawQuery, "accelerator=G4") {
			return wakeResponse(`{"endpoint":"m-s-g4","token":"rt-tok","accelerator":"G4","variant":"GPU"}`), nil
		}
		if req.Method == http.MethodGet && strings.Contains(req.URL.Path, "/v1beta/runtimes") {
			return wakeResponse(`{"runtimes":[{"name":"runtimes/m-s-g4","runtimeSpec":{"variant":"VARIANT_GPU","accelerator":"G4"}}]}`), nil
		}
		return wakeResponse(`{}`), nil
	})
	if err := m.setServiceConfig(ServiceConfigInput{
		ServiceType:   ServiceTypeGLM53,
		Variant:       "3.05",
		ContextLength: 262144,
		Confirmed:     true,
	}); err != nil {
		t.Fatalf("setServiceConfig(glm53): %v", err)
	}
	if err := m.wake(false); err != nil {
		t.Fatalf("wake(glm53): %v", err)
	}
	r := m.get()
	if r.ServiceType != ServiceTypeGLM53 || r.Accelerator != "G4" || r.Runtime != "compat/bS1zLWc0" {
		t.Fatalf("unexpected record after wake: %+v", r)
	}
	foundG4Post := false
	for _, p := range seenPaths {
		if strings.Contains(p, "accelerator=G4") {
			foundG4Post = true
		}
	}
	if !foundG4Post {
		t.Fatalf("expected assign request with accelerator=G4, got %v", seenPaths)
	}
}

func TestServiceCatalogValidationAndPresetPreservation(t *testing.T) {
	_, s, m, _ := setupIsolatedTestEnv(t, "tok-catalog-123456", nil)

	catalog := s.ServiceCatalog()
	if len(catalog) != 10 {
		t.Fatalf("ServiceCatalog len = %d, want 10", len(catalog))
	}
	byID := map[string]ServiceSpec{}
	for _, spec := range catalog {
		byID[spec.ID] = spec
	}
	if !byID[ServiceTypeToybox].RequiresDrive || byID[ServiceTypeGLM53].RequiresDrive || byID[ServiceTypeQwen38].RequiresDrive || byID[ServiceTypeQwen4].RequiresDrive || byID[ServiceTypeInkling2].RequiresDrive || byID[ServiceTypeWhisper].RequiresDrive || byID[ServiceTypeUpscaler].RequiresDrive || byID[ServiceTypeH3Image].RequiresDrive || byID[ServiceTypeQwenImage].RequiresDrive || byID[ServiceTypeZImage].RequiresDrive {
		t.Fatalf("unexpected RequiresDrive flags: %+v", byID)
	}

	// GLM-5.3 validation
	for _, badAcc := range []string{"L4", "A100", "H100"} {
		if _, err := validateServiceConfig(ServiceTypeGLM53, badAcc, "2.51", 131072); err == nil {
			t.Fatalf("expected glm53 to reject accelerator %s", badAcc)
		}
	}
	if _, err := validateServiceConfig(ServiceTypeGLM53, "G4", "5.0", 131072); err == nil {
		t.Fatal("expected glm53 to reject invalid variant 5.0")
	}
	if _, err := validateServiceConfig(ServiceTypeGLM53, "G4", "2.51", 65536); err == nil {
		t.Fatal("expected glm53 to reject context 65536")
	}
	for _, tier := range []string{"2.51", "3.05", "4.05"} {
		for _, ctx := range []int{131072, 262144} {
			opt, err := validateServiceConfig(ServiceTypeGLM53, "G4", tier, ctx)
			if err != nil || opt.Accelerator != "G4" || opt.Variant != tier || opt.ContextLength != ctx {
				t.Fatalf("valid glm53 (%s, %d) -> %+v, %v", tier, ctx, opt, err)
			}
		}
	}

	// Qwen3.8 validation
	for _, badAcc := range []string{"L4", "A100"} {
		if _, err := validateServiceConfig(ServiceTypeQwen38, badAcc, "bf16", 131072); err == nil {
			t.Fatalf("expected qwen38 bf16 to reject %s", badAcc)
		}
	}
	for _, okAcc := range []string{"H100", "G4"} {
		if _, err := validateServiceConfig(ServiceTypeQwen38, okAcc, "bf16", 131072); err != nil {
			t.Fatalf("expected qwen38 bf16 to accept %s: %v", okAcc, err)
		}
	}
	for _, okAcc := range []string{"L4", "A100", "H100", "G4"} {
		for _, ctx := range []int{32768, 65536, 131072, 262144} {
			if _, err := validateServiceConfig(ServiceTypeQwen38, okAcc, "gguf", ctx); err != nil {
				t.Fatalf("expected qwen38 gguf (%s, %d) valid: %v", okAcc, ctx, err)
			}
		}
	}

	// Inkling-2-Mini validation
	if _, err := validateServiceConfig(ServiceTypeInkling2, "L4", "sq20", 65536); err == nil {
		t.Fatal("expected inkling2 sq20 to reject L4")
	}
	for _, okAcc := range []string{"A100", "H100", "G4"} {
		if _, err := validateServiceConfig(ServiceTypeInkling2, okAcc, "sq20", 65536); err != nil {
			t.Fatalf("expected inkling2 sq20 to accept %s: %v", okAcc, err)
		}
	}
	for _, v := range []string{"sq15", "gguf"} {
		for _, okAcc := range []string{"L4", "A100", "H100", "G4"} {
			if _, err := validateServiceConfig(ServiceTypeInkling2, okAcc, v, 65536); err != nil {
				t.Fatalf("expected inkling2 %s (%s) valid: %v", v, okAcc, err)
			}
		}
	}

	// Qwen4-35B-A3B validation
	if opt, err := validateServiceConfig(ServiceTypeQwen4, "T4", "strata_compact", 131072); err != nil || opt.Accelerator != "T4" || opt.Variant != "strata_compact" {
		t.Fatalf("expected qwen4 T4 strata_compact valid, got %+v, %v", opt, err)
	}
	for _, badVar := range []string{"gguf_iq4xs", "strata_balanced", "strata_ultra"} {
		if _, err := validateServiceConfig(ServiceTypeQwen4, "T4", badVar, 131072); err == nil {
			t.Fatalf("expected qwen4 T4 to reject %s", badVar)
		}
	}
	if _, err := validateServiceConfig(ServiceTypeQwen4, "L4", "bad_variant", 131072); err == nil {
		t.Fatal("expected qwen4 to reject invalid variant")
	}
	if _, err := validateServiceConfig(ServiceTypeQwen4, "L4", "gguf_iq4xs", 32768); err == nil {
		t.Fatal("expected qwen4 to reject 32768 context")
	}
	for _, v := range []string{"strata_compact", "strata_balanced", "strata_ultra"} {
		if _, err := validateServiceConfig(ServiceTypeQwen4, "L4", v, 1048576); err == nil {
			t.Fatalf("expected qwen4 %s to reject 1M (1048576) context", v)
		}
		for _, ctx := range []int{65536, 131072, 262144, 524288} {
			opt, err := validateServiceConfig(ServiceTypeQwen4, "A100", v, ctx)
			if err != nil || opt.Accelerator != "A100" || opt.Variant != v || opt.ContextLength != ctx {
				t.Fatalf("expected qwen4 %s (A100, %d) valid: %+v, %v", v, ctx, opt, err)
			}
		}
	}
	for _, v := range []string{"gguf_iq4xs", "gguf_q4xl", "gguf_q3xl"} {
		for _, okAcc := range []string{"L4", "A100", "H100", "G4"} {
			for _, ctx := range []int{65536, 131072, 262144, 524288, 1048576} {
				opt, err := validateServiceConfig(ServiceTypeQwen4, okAcc, v, ctx)
				if err != nil || opt.Accelerator != okAcc || opt.Variant != v || opt.ContextLength != ctx {
					t.Fatalf("expected qwen4 %s (%s, %d) valid: %+v, %v", v, okAcc, ctx, opt, err)
				}
			}
		}
	}
	if opt, err := validateServiceConfig(ServiceTypeQwen4, "L4", "strata", 524288); err != nil || opt.Variant != "strata_balanced" {
		t.Fatalf("expected legacy alias strata -> strata_balanced, got %+v, %v", opt, err)
	}

	// Image generation services validation (MiniMax-H3-Image, Qwen-Image-2.1, Z-Image-Turbo)
	for _, st := range []string{ServiceTypeH3Image, ServiceTypeQwenImage, ServiceTypeZImage} {
		if _, err := validateServiceConfig(st, "T4", "", 0); err == nil {
			t.Fatalf("expected %s to reject T4", st)
		}
		for _, okAcc := range []string{"L4", "A100", "H100", "G4"} {
			opt, err := validateServiceConfig(st, okAcc, "", 0)
			if err != nil || opt.Accelerator != okAcc {
				t.Fatalf("expected %s on %s valid, got %+v, %v", st, okAcc, opt, err)
			}
		}
	}
	if normalizeServiceType("qwen4-35b-a3b") != ServiceTypeQwen4 {
		t.Fatalf("normalizeServiceType qwen4-35b-a3b = %q", normalizeServiceType("qwen4-35b-a3b"))
	}
	if got := serviceModelName(ServiceRecord{ServiceType: ServiceTypeQwen4, Variant: "strata_compact"}); got != "qwen4-35b-a3b-compact" {
		t.Fatalf("serviceModelName qwen4 strata_compact = %q", got)
	}
	if got := serviceModelName(ServiceRecord{ServiceType: ServiceTypeQwen4, Variant: "strata_balanced"}); got != "qwen4-35b-a3b-balanced" {
		t.Fatalf("serviceModelName qwen4 strata_balanced = %q", got)
	}
	if got := serviceModelName(ServiceRecord{ServiceType: ServiceTypeQwen4, Variant: "strata_ultra"}); got != "qwen4-35b-a3b-ultra" {
		t.Fatalf("serviceModelName qwen4 strata_ultra = %q", got)
	}

	// LoopEnabled toggle: supported only on Qwen4 Strata tiers, cleared when switching to GGUF or other service.
	loopTrue := true
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen4, Accelerator: "A100", Variant: "strata_balanced", ContextLength: 131072, LoopEnabled: &loopTrue}); err != nil {
		t.Fatalf("enable loop on qwen4 strata_balanced: %v", err)
	}
	if !m.get().LoopEnabled {
		t.Fatal("expected LoopEnabled=true on qwen4 strata_balanced")
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen4, Accelerator: "A100", Variant: "gguf_q4xl", ContextLength: 262144}); err != nil {
		t.Fatalf("switch qwen4 to gguf_q4xl: %v", err)
	}
	if m.get().LoopEnabled {
		t.Fatal("expected LoopEnabled cleared when switching to gguf_q4xl")
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen4, Accelerator: "L4", Variant: "strata_balanced", ContextLength: 131072, LoopEnabled: &loopTrue}); err != nil {
		t.Fatalf("re-enable loop on qwen4 strata_balanced: %v", err)
	}
	if err := s.SaveMachineType("A100", true); err != nil {
		t.Fatalf("SaveMachineType(A100) while loop enabled: %v", err)
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen38, Accelerator: "L4", Variant: "gguf", ContextLength: 131072}); err != nil {
		t.Fatalf("switch away to qwen38: %v", err)
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen4}); err != nil {
		t.Fatalf("switch back to qwen4 after SaveMachineType: %v", err)
	}
	if !m.get().LoopEnabled {
		t.Fatal("expected LoopEnabled=true preserved in preset after SaveMachineType")
	}

	// Preset preservation across switches
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeGLM53, Variant: "3.05", ContextLength: 262144}); err != nil {
		t.Fatalf("switch to glm53: %v", err)
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen38, Accelerator: "H100", Variant: "bf16", ContextLength: 65536}); err != nil {
		t.Fatalf("switch to qwen38 bf16: %v", err)
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeGLM53}); err != nil {
		t.Fatalf("switch back to glm53: %v", err)
	}
	r := m.get()
	if r.ServiceType != ServiceTypeGLM53 || r.Accelerator != "G4" || r.Variant != "3.05" || r.ContextLength != 262144 {
		t.Fatalf("expected preset restoration for glm53, got %+v", r)
	}

	// Scheduled rule requires confirmation when changing service/GPU
	r.Rule.Enabled = true
	if err := m.put(r); err != nil {
		t.Fatalf("m.put rule enabled: %v", err)
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen38, Confirmed: false}); err == nil {
		t.Fatal("expected unconfirmed service switch with enabled rule to fail")
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen38, Confirmed: true}); err != nil {
		t.Fatalf("confirmed service switch failed: %v", err)
	}

	// Allocated-only instance allows binding compatible service, while GPU change and deployed instance block switches
	r = m.get()
	r.Runtime = "runtimes/m-s-active"
	if err := m.put(r); err != nil {
		t.Fatalf("m.put runtime: %v", err)
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeToybox, Accelerator: "L4", Confirmed: true}); err == nil {
		t.Fatal("expected SaveServiceConfig changing GPU while runtime is active to fail")
	}
	r.RemoteRoot = "/content/.colabstudio/m-s-active"
	if err := m.put(r); err != nil {
		t.Fatalf("m.put remoteRoot: %v", err)
	}
	if err := s.SaveServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeToybox, Confirmed: true}); err == nil {
		t.Fatal("expected SaveServiceConfig while deployed runtime is active to fail")
	}
}

func TestLegacyRecordNormalizationAndLockfileParity(t *testing.T) {
	norm := normalizeRecord(ServiceRecord{State: "stopped"})
	if norm.ServiceType != ServiceTypeToybox || norm.Accelerator != "L4" {
		t.Fatalf("normalizeRecord legacy = %+v", norm)
	}
	normQ := normalizeRecord(ServiceRecord{ServiceType: "qwen3.8", Accelerator: "H100", Variant: "bf16"})
	if normQ.ServiceType != ServiceTypeQwen38 || normQ.ContextLength != 131072 {
		t.Fatalf("normalizeRecord qwen38 = %+v", normQ)
	}

	normQ4 := normalizeRecord(ServiceRecord{ServiceType: "qwen4-35b-a3b", Accelerator: "A100", Variant: "strata", ContextLength: 1048576})
	if normQ4.ServiceType != ServiceTypeQwen4 || normQ4.Variant != "strata_balanced" || normQ4.ContextLength != 524288 {
		t.Fatalf("normalizeRecord qwen4 legacy = %+v", normQ4)
	}
	if got := normalizeServiceType("MiniMaxAI/MiniMax-H3-Image"); got != ServiceTypeH3Image {
		t.Fatalf("normalizeServiceType MiniMax-H3-Image = %q", got)
	}
	if got := normalizeServiceType("Qwen-Image-2.1"); got != ServiceTypeQwenImage {
		t.Fatalf("normalizeServiceType Qwen-Image-2.1 = %q", got)
	}
	if got := normalizeServiceType("Z-Image-Turbo"); got != ServiceTypeZImage {
		t.Fatalf("normalizeServiceType Z-Image-Turbo = %q", got)
	}

	for st, expectedVer := range map[string]string{
		ServiceTypeGLM53:     glm53Version,
		ServiceTypeQwen38:    qwen38Version,
		ServiceTypeQwen4:     qwen4Version,
		ServiceTypeInkling2:  inkling2Version,
		ServiceTypeWhisper:   whisperVersion,
		ServiceTypeUpscaler:  upscalerVersion,
		ServiceTypeH3Image:   h3ImageVersion,
		ServiceTypeQwenImage: qwenImageVersion,
		ServiceTypeZImage:    zImageVersion,
	} {
		files := serviceDeployFiles(st)
		lockSrc, ok := files["lock.json"]
		if !ok {
			t.Fatalf("%s missing lock.json in serviceDeployFiles", st)
		}
		for dst, src := range files {
			raw, err := templates.ReadFile(src)
			if err != nil || len(raw) == 0 {
				t.Fatalf("templates.ReadFile(%q -> %q) failed: %v (len=%d)", dst, src, err, len(raw))
			}
			if src == lockSrc {
				var parsed struct {
					Version string `json:"version"`
				}
				if err := json.Unmarshal(raw, &parsed); err != nil {
					t.Fatalf("parse %s: %v", src, err)
				}
				if parsed.Version != expectedVer {
					t.Fatalf("%s version = %q, want %q", src, parsed.Version, expectedVer)
				}
			}
		}
	}
}

func TestLLMModelLoadProgressLogsAndTemplates(t *testing.T) {
	if st := parseLLMModelLoad("loading shards...", "glm-5.3-flash-uncensored-2.51bpw"); st.Phase != "loading" {
		t.Fatalf("expected loading phase, got %+v", st)
	}
	if st := parseLLMModelLoad("INFO:     Uvicorn running on http://127.0.0.1:8090\nModel loaded", "Qwen/Qwen3.8-27B"); st.Phase != "loaded" {
		t.Fatalf("expected loaded phase, got %+v", st)
	}
	if st := parseLLMModelLoad("torch.OutOfMemoryError: CUDA out of memory", "Qwen/Qwen3.8-27B"); st.Phase != "error" {
		t.Fatalf("expected error phase, got %+v", st)
	}
	if st := parseLLMModelLoad("[ImageServer] Model loaded: Qwen/Qwen-Image-2.1", "Qwen/Qwen-Image-2.1"); st.Phase != "loaded" {
		t.Fatalf("expected image loaded phase, got %+v", st)
	}
	if st := parseLLMModelLoad("[ImageServer] Model ready: Tongyi-MAI/Z-Image-Turbo", "Tongyi-MAI/Z-Image-Turbo"); st.Phase != "loaded" {
		t.Fatalf("expected image model ready phase, got %+v", st)
	}
	if st := parseLLMModelLoad("[ImageServer] Load failed: CUDA out of memory", "MiniMaxAI/MiniMax-H3-Image"); st.Phase != "error" {
		t.Fatalf("expected image load failed phase, got %+v", st)
	}
	if err := validateTransfer(&TransferProgress{
		Phase:          "downloading",
		CurrentFile:    "transformer_diffusers_diffusion_pytorch_model-00001-of-00012.safetensors",
		FileIndex:      1,
		TotalFiles:     7,
		VerifiedFiles:  0,
		CurrentBytes:   1024,
		FileBytes:      4096,
		CompletedBytes: 1024,
		TotalBytes:     8192,
	}); err != nil {
		t.Fatalf("expected sanitized image transfer filename to pass validateTransfer: %v", err)
	}
	if err := validateTransfer(&TransferProgress{
		Phase:       "downloading",
		CurrentFile: "transformer/diffusers_model.safetensors",
		FileIndex:   1,
		TotalFiles:  7,
	}); err == nil {
		t.Fatal("expected un-sanitized slash filename to fail validateTransfer")
	}

	now := time.Now()
	rdSame := readinessFromStateForVersion(remoteState{
		Stage:     "online",
		Health:    true,
		Heartbeat: float64(now.Unix()),
		URL:       "https://example.trycloudflare.com",
		Version:   glm53Version,
	}, glm53Version, now)
	if rdSame == nil || rdSame.Outdated || rdSame.Version != glm53Version {
		t.Fatalf("expected non-outdated readiness, got %+v", rdSame)
	}
	rdOld := readinessFromStateForVersion(remoteState{
		Stage:     "online",
		Health:    true,
		Heartbeat: float64(now.Unix()),
		URL:       "https://example.trycloudflare.com",
		Version:   "0000000000000000000000000000000000000001",
	}, qwen38Version, now)
	if rdOld == nil || !rdOld.Outdated {
		t.Fatalf("expected outdated readiness, got %+v", rdOld)
	}

	if got := serviceSupervisorTemplate(ServiceTypeGLM53); got != "templates/glm53_supervisor.py" {
		t.Fatalf("supervisor template glm53 = %q", got)
	}
	if got := serviceSupervisorTemplate(ServiceTypeQwen38); got != "templates/qwen38_supervisor.py" {
		t.Fatalf("supervisor template qwen38 = %q", got)
	}
	if got := serviceSupervisorTemplate(ServiceTypeQwen4); got != "templates/qwen4_supervisor.py" {
		t.Fatalf("supervisor template qwen4 = %q", got)
	}
	if got := serviceSupervisorTemplate(ServiceTypeInkling2); got != "templates/inkling2_supervisor.py" {
		t.Fatalf("supervisor template inkling2 = %q", got)
	}
	if got := serviceSupervisorTemplate(ServiceTypeToybox); got != "templates/toybox_supervisor.py" {
		t.Fatalf("supervisor template toybox = %q", got)
	}
	for _, imgType := range []string{ServiceTypeH3Image, ServiceTypeQwenImage, ServiceTypeZImage} {
		if got := serviceSupervisorTemplate(imgType); got != "templates/image_supervisor.py" {
			t.Fatalf("supervisor template %s = %q", imgType, got)
		}
		imgKinds := serviceAllowedLogKinds(imgType)
		if !imgKinds["deployment"] || !imgKinds["gateway"] || !imgKinds["tunnel"] || imgKinds["engine"] || imgKinds["comfyui"] {
			t.Fatalf("unexpected %s allowed log kinds: %+v", imgType, imgKinds)
		}
	}

	llmKinds := serviceAllowedLogKinds(ServiceTypeInkling2)
	if !llmKinds["engine"] || !llmKinds["gateway"] || llmKinds["comfyui"] || llmKinds["toybox"] {
		t.Fatalf("unexpected inkling2 allowed log kinds: %+v", llmKinds)
	}
	qwen4Kinds := serviceAllowedLogKinds(ServiceTypeQwen4)
	if !qwen4Kinds["engine"] || !qwen4Kinds["gateway"] || qwen4Kinds["comfyui"] || qwen4Kinds["toybox"] {
		t.Fatalf("unexpected qwen4 allowed log kinds: %+v", qwen4Kinds)
	}
	toyboxKinds := serviceAllowedLogKinds(ServiceTypeToybox)
	if !toyboxKinds["comfyui"] || !toyboxKinds["toybox"] || toyboxKinds["engine"] {
		t.Fatalf("unexpected toybox allowed log kinds: %+v", toyboxKinds)
	}

	// Ensure ToyboxLogs rejects invalid kind per service type
	_, s, m, _ := setupIsolatedTestEnv(t, "tok-logs-123456", nil)
	if err := m.put(ServiceRecord{ServiceType: ServiceTypeGLM53, Accelerator: "G4", Variant: "2.51", ContextLength: 131072, State: "online", Runtime: "runtimes/m-s-x", RemoteRoot: "/content/.colabstudio/x"}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.ToyboxLogs("comfyui"); err == nil {
		t.Fatal("expected ToyboxLogs(comfyui) to be rejected on glm53")
	}
}

func TestWebServerMultiServiceRESTEndpoints(t *testing.T) {
	const testToken = "test-multi-service-token-123456"
	var mu sync.Mutex
	var unassigned []string
	var deleted []string

	srv, s, m, _ := setupIsolatedTestEnv(t, testToken, func(req *http.Request) (*http.Response, error) {
		u := req.URL.String()
		mu.Lock()
		defer mu.Unlock()
		switch {
		case strings.Contains(u, "/oauth2/v2/userinfo"):
			return mockJSONResponse(http.StatusOK, map[string]string{"email": "tester@example.com", "name": "Tester"}), nil
		case strings.Contains(u, "/tun/m/assignments"):
			return mockJSONResponse(http.StatusOK, map[string]any{
				"assignments": []map[string]any{
					{
						"endpoint":         "m-s-idle",
						"accelerator":      "G4",
						"runtimeProxyInfo": map[string]any{"url": "https://mock-proxy.googleusercontent.com", "token": "mock-proxy-tok"},
					},
				},
			}), nil
		case strings.Contains(u, "/tun/m/unassign/"):
			if req.Method == http.MethodGet {
				return mockJSONResponse(http.StatusOK, map[string]any{"token": "xsrf-unassign"}), nil
			}
			unassigned = append(unassigned, req.URL.Path)
			return mockJSONResponse(http.StatusOK, map[string]any{"ok": true}), nil
		case req.Method == http.MethodDelete && strings.Contains(u, "colaboratory.googleapis.com"):
			deleted = append(deleted, req.URL.Path)
			return mockJSONResponse(http.StatusOK, map[string]any{"done": true}), nil
		default:
			return mockJSONResponse(http.StatusOK, map[string]any{}), nil
		}
	})
	seedLoggedInAccount(t, s, false)
	h := srv.Handler()

	// 1. GET /api/v1/service/catalog
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/api/v1/service/catalog", nil)
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"glm53"`) || !strings.Contains(rec.Body.String(), `"qwen38"`) || !strings.Contains(rec.Body.String(), `"qwen4"`) || !strings.Contains(rec.Body.String(), `"inkling2"`) {
		t.Fatalf("catalog = %d: %s", rec.Code, rec.Body.String())
	}

	// 2. POST /api/v1/service/config valid glm53
	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(`{"serviceType":"glm53","variant":"3.05","contextLength":262144}`))
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"accelerator":"G4"`) {
		t.Fatalf("config glm53 = %d: %s", rec.Code, rec.Body.String())
	}

	// 3. POST /api/v1/service/config invalid qwen38 bf16 on L4 -> 409
	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(`{"serviceType":"qwen38","accelerator":"L4","variant":"bf16","contextLength":131072}`))
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusConflict {
		t.Fatalf("invalid qwen38 bf16/L4 = %d, want 409 (%s)", rec.Code, rec.Body.String())
	}

	// 4. POST /api/v1/service/config valid qwen38 gguf on L4
	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(`{"serviceType":"qwen38","accelerator":"L4","variant":"gguf","contextLength":131072}`))
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"modelName":"Qwen3.8-27B-UD-Q4_K_M"`) {
		t.Fatalf("config qwen38 = %d: %s", rec.Code, rec.Body.String())
	}

	// 5. POST /api/v1/service/config valid inkling2 sq20 on A100 & GET /api/v1/service/credentials
	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(`{"serviceType":"inkling2","accelerator":"A100","variant":"sq20","contextLength":65536}`))
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"modelName":"inkling-2-mini-sq-20"`) {
		t.Fatalf("config inkling2 = %d: %s", rec.Code, rec.Body.String())
	}

	r := m.get()
	r.URL = "https://inkling-test.trycloudflare.com"
	if err := m.put(r); err != nil {
		t.Fatal(err)
	}
	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodGet, "/api/v1/service/credentials", nil)
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"serviceType":"inkling2"`) || !strings.Contains(rec.Body.String(), `"modelName":"inkling-2-mini-sq-20"`) || !strings.Contains(rec.Body.String(), `"anthropicBaseURL":"https://inkling-test.trycloudflare.com"`) {
		t.Fatalf("credentials = %d: %s", rec.Code, rec.Body.String())
	}

	// 5.5 POST /api/v1/service/config valid qwen4 strata_balanced 512K on A100, rejects 1M on strata_balanced & GET /api/v1/service/credentials
	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(`{"serviceType":"qwen4","accelerator":"A100","variant":"strata_balanced","contextLength":1048576}`))
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusConflict {
		t.Fatalf("invalid qwen4 strata_balanced 1M = %d, want 409 (%s)", rec.Code, rec.Body.String())
	}

	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(`{"serviceType":"qwen4","accelerator":"A100","variant":"strata_balanced","contextLength":524288,"loopEnabled":true}`))
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"modelName":"qwen4-35b-a3b-balanced"`) || !strings.Contains(rec.Body.String(), `"loopEnabled":true`) {
		t.Fatalf("config qwen4 = %d: %s", rec.Code, rec.Body.String())
	}
	rq4 := m.get()
	rq4.URL = "https://qwen4-test.trycloudflare.com"
	if err := m.put(rq4); err != nil {
		t.Fatal(err)
	}
	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodGet, "/api/v1/service/credentials", nil)
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"serviceType":"qwen4"`) || !strings.Contains(rec.Body.String(), `"modelName":"qwen4-35b-a3b-balanced"`) || !strings.Contains(rec.Body.String(), `"anthropicBaseURL":"https://qwen4-test.trycloudflare.com"`) {
		t.Fatalf("qwen4 credentials = %d: %s", rec.Code, rec.Body.String())
	}

	// 6. releaseUninstalled on uninstalled GLM-5.3 runtime releases without Drive backup
	r = m.get()
	r.ServiceType = ServiceTypeGLM53
	r.Accelerator = "G4"
	r.Runtime = "compat/" + base64.RawURLEncoding.EncodeToString([]byte("m-s-idle"))
	r.RemoteRoot = ""
	r.State = "allocated"
	r.StopRequested = true
	if err := m.put(r); err != nil {
		t.Fatal(err)
	}
	if err := m.releaseUninstalled(&r); err != nil {
		t.Fatalf("releaseUninstalled: %v", err)
	}
	if len(unassigned) != 1 || r.State != "stopped" || r.Runtime != "" {
		t.Fatalf("expected runtime unassign release, unassigned=%d state=%q runtime=%q (deleted=%d)", len(unassigned), r.State, r.Runtime, len(deleted))
	}
}

func TestServiceTraySummary(t *testing.T) {
	cases := []struct {
		rec     ServiceRecord
		label   string
		badge   string
		bgColor string
	}{
		{
			rec:     ServiceRecord{State: "stopped"},
			label:   "H3 Toybox · L4",
			badge:   "未启动",
			bgColor: "#64748b",
		},
		{
			rec:     ServiceRecord{ServiceType: ServiceTypeGLM53, Accelerator: "G4", State: "online"},
			label:   "GLM-5.3-Flash · G4",
			badge:   "在线",
			bgColor: "#287553",
		},
		{
			rec:     ServiceRecord{ServiceType: ServiceTypeQwen38, Accelerator: "H100", State: "installing"},
			label:   "Qwen3.8-27B · H100",
			badge:   "部署中",
			bgColor: "#d97706",
		},
		{
			rec:     ServiceRecord{ServiceType: ServiceTypeQwen38, Accelerator: "L4", State: "failed"},
			label:   "Qwen3.8-27B · L4",
			badge:   "失败",
			bgColor: "#dc2626",
		},
		{
			rec:     ServiceRecord{ServiceType: ServiceTypeInkling2, Accelerator: "A100", State: "online"},
			label:   "Inkling-2-Mini · A100",
			badge:   "在线",
			bgColor: "#287553",
		},
	}
	for _, tc := range cases {
		label, badge, bg := serviceTraySummary(tc.rec)
		if label != tc.label || badge != tc.badge || bg != tc.bgColor {
			t.Fatalf("serviceTraySummary(%+v) = (%q, %q, %q), want (%q, %q, %q)", tc.rec, label, badge, bg, tc.label, tc.badge, tc.bgColor)
		}
	}
}

func TestServiceCatalogGPUAdviceConsistency(t *testing.T) {
	gpus := []string{"L4", "A100", "H100", "G4"}
	for _, spec := range serviceCatalogList() {
		if len(spec.GPUMatrix) < len(gpus) {
			t.Fatalf("%s GPUMatrix len = %d, want >= %d", spec.ID, len(spec.GPUMatrix), len(gpus))
		}
		seen := map[string]bool{}
		allowed := map[string]bool{}
		for _, a := range spec.Accelerators {
			allowed[a] = true
		}
		for _, adv := range spec.GPUMatrix {
			if seen[adv.GPU] {
				t.Fatalf("%s duplicate GPU entry %s", spec.ID, adv.GPU)
			}
			seen[adv.GPU] = true
			if adv.Badge == "" || adv.Speed == "" || adv.ContextSweetSpot == "" || adv.Summary == "" {
				t.Fatalf("%s/%s has empty GPU advice field: %+v", spec.ID, adv.GPU, adv)
			}
			switch adv.Fit {
			case "recommended", "supported":
				if !allowed[adv.GPU] {
					t.Fatalf("%s/%s fit=%s not in Accelerators %v", spec.ID, adv.GPU, adv.Fit, spec.Accelerators)
				}
				if _, err := validateServiceConfig(spec.ID, adv.GPU, adv.RecommendedVariant, adv.RecommendedContext); err != nil {
					t.Fatalf("%s/%s invalid recommended combo (%q, %d): %v", spec.ID, adv.GPU, adv.RecommendedVariant, adv.RecommendedContext, err)
				}
			case "unsupported":
				if allowed[adv.GPU] {
					t.Fatalf("%s/%s marked unsupported yet listed in Accelerators", spec.ID, adv.GPU)
				}
			default:
				t.Fatalf("%s/%s unexpected fit %q", spec.ID, adv.GPU, adv.Fit)
			}
		}
		for _, g := range append(append([]string{}, gpus...), spec.Accelerators...) {
			if !seen[g] {
				t.Fatalf("%s missing GPU %s in GPUMatrix", spec.ID, g)
			}
		}
	}
}

func TestSetMachineTypeUpdatesPreset(t *testing.T) {
	_, _, m, _ := setupIsolatedTestEnv(t, "tok-preset-123456", nil)
	if err := m.setMachineType("A100", true); err != nil {
		t.Fatalf("setMachineType(A100): %v", err)
	}
	if err := m.setServiceConfig(ServiceConfigInput{
		ServiceType: ServiceTypeGLM53,
		Confirmed:   true,
	}); err != nil {
		t.Fatalf("switch to glm53: %v", err)
	}
	if err := m.setServiceConfig(ServiceConfigInput{
		ServiceType: ServiceTypeToybox,
		Confirmed:   true,
	}); err != nil {
		t.Fatalf("switch back to toybox: %v", err)
	}
	r := normalizeRecord(m.get())
	if r.Accelerator != "A100" {
		t.Fatalf("expected toybox preset accelerator A100 preserved, got %q", r.Accelerator)
	}
}

func TestCodeReviewRegressions(t *testing.T) {
	remoteSrc, err := os.ReadFile("service_remote.go")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(remoteSrc), "svc_type in ('glm53','qwen38')") {
		t.Fatal("service_remote.go still hardcodes svc_type in ('glm53','qwen38') instead of svc_type!='toybox'")
	}
	if !strings.Contains(string(remoteSrc), "if svc_type!='toybox':") {
		t.Fatal("service_remote.go missing svc_type!='toybox' gateway check")
	}
	tunnelSrc, err := os.ReadFile("tunnel.go")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(tunnelSrc), `strings.TrimPrefix(r.RemoteRoot, "/")`) {
		t.Fatal("tunnel.go still strips leading slash from RemoteRoot instead of remoteServiceDir(r.ID)")
	}
}

func TestServiceRecordDeepCloneConcurrent(t *testing.T) {
	_, _, m, _ := setupIsolatedTestEnv(t, "tok-clone-123456", nil)
	if err := m.setServiceConfig(ServiceConfigInput{
		ServiceType:   ServiceTypeQwen38,
		Accelerator:   "L4",
		Variant:       "gguf",
		ContextLength: 131072,
		Confirmed:     true,
	}); err != nil {
		t.Fatalf("seed qwen38: %v", err)
	}
	// Invalid change must not mutate cached presets in memory.
	if err := m.setServiceConfig(ServiceConfigInput{
		ServiceType:   ServiceTypeQwen38,
		Accelerator:   "L4",
		Variant:       "bf16",
		ContextLength: 131072,
		Confirmed:     true,
	}); err == nil {
		t.Fatal("expected invalid qwen38 L4/bf16 to fail")
	}
	rCheck := m.get()
	if rCheck.ServicePresets[ServiceTypeQwen38].Variant != "gguf" {
		t.Fatalf("failed setServiceConfig polluted preset: %+v", rCheck.ServicePresets[ServiceTypeQwen38])
	}

	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 25; j++ {
				snap := m.get()
				if snap.ServicePresets != nil {
					snap.ServicePresets["mutated"] = ServiceOption{Accelerator: "T4"}
				}
				if len(snap.Rule.Days) > 0 {
					snap.Rule.Days[0] = 99
				}
			}
		}()
	}
	for i := 0; i < 20; i++ {
		acc := "L4"
		if i%2 == 1 {
			acc = "A100"
		}
		_ = m.setMachineType(acc, true)
	}
	wg.Wait()
	if _, exists := m.get().ServicePresets["mutated"]; exists {
		t.Fatal("caller map mutation leaked into serviceManager state")
	}
}

func TestRemoteServiceDirPath(t *testing.T) {
	dir, err := remoteServiceDir("svc_abc-1")
	if err != nil || dir != "/content/.colabstudio/svc_abc-1" {
		t.Fatalf("remoteServiceDir = %q, %v", dir, err)
	}
	if _, err := remoteServiceDir("../etc"); err == nil {
		t.Fatal("expected invalid service id to fail")
	}
}

func TestLLMFinishStopWaitsForDrainingAndReconcileGone(t *testing.T) {
	var released int
	var drained bool
	stage := "online"

	_, s, m, _ := setupIsolatedTestEnv(t, "tok-drain-123456", func(req *http.Request) (*http.Response, error) {
		u := req.URL.String()
		switch {
		case strings.Contains(u, "/oauth2/v2/userinfo"):
			return mockJSONResponse(http.StatusOK, map[string]string{"email": "tester@example.com", "name": "Tester"}), nil
		case strings.Contains(u, "/tun/m/assignments"):
			return mockJSONResponse(http.StatusOK, map[string]any{
				"assignments": []map[string]any{
					{
						"endpoint":         "m-s-llm-stop",
						"accelerator":      "A100",
						"runtimeProxyInfo": map[string]any{"url": "https://mock-proxy.googleusercontent.com", "token": "mock-proxy-tok"},
					},
				},
			}), nil
		case strings.Contains(u, "state.json"):
			b, _ := json.Marshal(map[string]any{
				"owner":     "llm-stop-1",
				"binding":   accountBinding("tester@example.com"),
				"stage":     stage,
				"busy":      false,
				"health":    true,
				"heartbeat": float64(time.Now().Unix()),
				"version":   qwen38Version,
			})
			return mockJSONResponse(http.StatusOK, map[string]any{"content": base64.StdEncoding.EncodeToString(b), "format": "base64"}), nil
		case strings.Contains(u, "command.json") && req.Method == http.MethodPut:
			drained = true
			return mockJSONResponse(http.StatusOK, map[string]any{}), nil
		case strings.Contains(u, "/tun/m/unassign/"):
			if req.Method == http.MethodGet {
				return mockJSONResponse(http.StatusOK, map[string]any{"token": "xsrf-llm"}), nil
			}
			released++
			return mockJSONResponse(http.StatusOK, map[string]any{"ok": true}), nil
		default:
			return mockJSONResponse(http.StatusOK, map[string]any{}), nil
		}
	})
	seedLoggedInAccount(t, s, false)
	rec := ServiceRecord{
		ID:            "llm-stop-1",
		Account:       "tester@example.com",
		Binding:       accountBinding("tester@example.com"),
		ServiceType:   ServiceTypeQwen38,
		Accelerator:   "A100",
		Variant:       "gguf",
		ContextLength: 131072,
		Runtime:       "compat/" + base64.RawURLEncoding.EncodeToString([]byte("m-s-llm-stop")),
		RemoteRoot:    ".colabstudio/llm-stop-1",
		State:         "online",
		StopRequested: true,
	}
	if err := m.put(rec); err != nil {
		t.Fatal(err)
	}
	if err := m.finishStop(&rec); err != nil {
		t.Fatalf("finishStop phase 1: %v", err)
	}
	if !drained || released != 0 || rec.State != "draining" {
		t.Fatalf("expected drain before release, drained=%v released=%d state=%q", drained, released, rec.State)
	}
	stage = "draining"
	if err := m.finishStop(&rec); err != nil {
		t.Fatalf("finishStop phase 2: %v", err)
	}
	if released != 1 || rec.State != "stopped" || rec.Runtime != "" {
		t.Fatalf("expected clean release once draining, released=%d state=%q runtime=%q", released, rec.State, rec.Runtime)
	}

	// reconcileGone for releasing LLM without Archive must stop, not mark lost.
	goneRec := ServiceRecord{
		ID:          "llm-gone-1",
		ServiceType: ServiceTypeGLM53,
		Runtime:     "compat/" + base64.RawURLEncoding.EncodeToString([]byte("m-s-other")),
		RemoteRoot:  ".colabstudio/llm-gone-1",
		State:       "releasing",
	}
	gone, err := m.reconcileGone(&goneRec)
	if err != nil || !gone || goneRec.State != "stopped" {
		t.Fatalf("reconcileGone = (%v, %v, %q), want (true, nil, stopped)", gone, err, goneRec.State)
	}
}

func TestRotateAPITokenPreservesOldTokenOnSyncFailure(t *testing.T) {
	_, s, m, _ := setupIsolatedTestEnv(t, "tok-rotate-123456", func(req *http.Request) (*http.Response, error) {
		u := req.URL.String()
		switch {
		case strings.Contains(u, "/oauth2/v2/userinfo"):
			return mockJSONResponse(http.StatusOK, map[string]string{"email": "tester@example.com", "name": "Tester"}), nil
		case strings.Contains(u, "/tun/m/assignments"):
			return mockJSONResponse(http.StatusOK, map[string]any{
				"assignments": []map[string]any{
					{
						"endpoint":         "m-s-rot",
						"accelerator":      "A100",
						"runtimeProxyInfo": map[string]any{"url": "https://mock-proxy.googleusercontent.com", "token": "mock-proxy-tok"},
					},
				},
			}), nil
		case strings.Contains(u, "state.json"):
			b, _ := json.Marshal(map[string]any{
				"owner":     "rot-id-1",
				"binding":   accountBinding("tester@example.com"),
				"stage":     "online",
				"busy":      false,
				"health":    true,
				"heartbeat": float64(time.Now().Unix()),
				"version":   qwen38Version,
			})
			return mockJSONResponse(http.StatusOK, map[string]any{"content": base64.StdEncoding.EncodeToString(b), "format": "base64"}), nil
		case strings.Contains(u, "api/contents/"):
			return mockJSONResponse(http.StatusInternalServerError, map[string]any{"error": "mock put failure"}), nil
		default:
			return mockJSONResponse(http.StatusOK, map[string]any{}), nil
		}
	})
	seedLoggedInAccount(t, s, false)
	rec := ServiceRecord{
		ID:            "rot-id-1",
		Account:       "tester@example.com",
		Binding:       accountBinding("tester@example.com"),
		ServiceType:   ServiceTypeQwen38,
		Accelerator:   "A100",
		Variant:       "gguf",
		ContextLength: 131072,
		Runtime:       "compat/" + base64.RawURLEncoding.EncodeToString([]byte("m-s-rot")),
		RemoteRoot:    ".colabstudio/rot-id-1",
		State:         "online",
	}
	if err := m.put(rec); err != nil {
		t.Fatal(err)
	}
	if err := store.Set("toybox-api-rot-id-1", []byte("sk-toybox-old-secret-keep")); err != nil {
		t.Fatal(err)
	}
	if err := s.RotateToyboxAPIToken(true); err == nil {
		t.Fatal("expected RotateToyboxAPIToken to fail on remote staging error")
	}
	got, err := store.Get("toybox-api-rot-id-1")
	if err != nil || string(got) != "sk-toybox-old-secret-keep" {
		t.Fatalf("expected old token preserved after sync failure, got %q (%v)", string(got), err)
	}
}

func TestWhisperAndUpscalerStatusOmitsAnthropicURLAndTwoPhaseToyboxStop(t *testing.T) {
	const testToken = "tok-tool-status-1234"
	srv, s, m, _ := setupIsolatedTestEnv(t, testToken, func(req *http.Request) (*http.Response, error) {
		if strings.Contains(req.URL.String(), "/oauth2/v2/userinfo") {
			return mockJSONResponse(http.StatusOK, map[string]string{"email": "tester@example.com", "name": "Tester"}), nil
		}
		return mockJSONResponse(http.StatusOK, map[string]any{}), nil
	})
	seedLoggedInAccount(t, s, false)
	h := srv.Handler()

	for _, st := range []string{ServiceTypeWhisper, ServiceTypeUpscaler, ServiceTypeH3Image, ServiceTypeQwenImage, ServiceTypeZImage} {
		def := defaultServiceOption(st)
		if err := m.put(ServiceRecord{
			ID:          "tool-" + st,
			Account:     "tester@example.com",
			Binding:     accountBinding("tester@example.com"),
			ServiceType: st,
			Accelerator: def.Accelerator,
			Variant:     def.Variant,
			State:       "online",
			URL:         "https://tool-demo.trycloudflare.com",
		}); err != nil {
			t.Fatal(err)
		}
		if got := s.ServiceStatus().AnthropicURL; got != "" {
			t.Fatalf("%s unexpectedly exposed AnthropicURL=%q", st, got)
		}
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, "/api/v1/service/credentials", nil)
		req.Header.Set("Authorization", "Bearer "+testToken)
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"anthropicBaseURL":""`) {
			t.Fatalf("%s credentials unexpectedly included anthropicBaseURL: %d %s", st, rec.Code, rec.Body.String())
		}
	}

	// Verify Toybox finishStop waits for remote stage=="draining" && !busy before writing backup.
	var actions []string
	var stageMu sync.Mutex
	stage := "online"
	m2 := wakeFixture(t, func(req *http.Request) (*http.Response, error) {
		u := req.URL.String()
		switch {
		case strings.Contains(u, "assignments"):
			return wakeResponse(`{"assignments":[{"endpoint":"m-s-tb","runtimeProxyInfo":{"url":"https://tb.r.colab.dev","token":"tok"}}]}`), nil
		case strings.Contains(u, "state.json"):
			stageMu.Lock()
			stNow := stage
			stageMu.Unlock()
			b, _ := json.Marshal(remoteState{
				Owner:     "tb-1",
				Binding:   accountBinding("test@example.com"),
				Version:   toyboxVersion,
				Stage:     stNow,
				Busy:      false,
				Health:    true,
				Heartbeat: float64(time.Now().Unix()),
			})
			wrap, _ := json.Marshal(map[string]string{"format": "text", "content": string(b)})
			return wakeResponse(string(wrap)), nil
		case req.Method == http.MethodPut && strings.Contains(u, "command.json"):
			var putReq struct {
				Content string `json:"content"`
			}
			raw, _ := io.ReadAll(req.Body)
			_ = json.Unmarshal(raw, &putReq)
			decoded, _ := base64.StdEncoding.DecodeString(putReq.Content)
			var cmd struct {
				Action string `json:"action"`
			}
			_ = json.Unmarshal(decoded, &cmd)
			stageMu.Lock()
			actions = append(actions, cmd.Action)
			stageMu.Unlock()
			return wakeResponse(`{}`), nil
		default:
			return wakeResponse(`{}`), nil
		}
	})
	recTB := ServiceRecord{
		ID:            "tb-1",
		Account:       "test@example.com",
		Binding:       accountBinding("test@example.com"),
		ServiceType:   ServiceTypeToybox,
		Accelerator:   "L4",
		Runtime:       "compat/bS1zLXRi",
		RemoteRoot:    "content/.colabstudio/tb-1",
		StopRequested: true,
	}
	if err := m2.finishStop(&recTB); err != nil {
		t.Fatalf("toybox finishStop phase 1: %v", err)
	}
	if recTB.BackupNonce != "" || recTB.State != "draining" || len(actions) != 1 || actions[0] != "drain" {
		t.Fatalf("expected only drain on phase 1 before remote draining, actions=%v state=%q nonce=%q", actions, recTB.State, recTB.BackupNonce)
	}
	stageMu.Lock()
	stage = "draining"
	stageMu.Unlock()
	if err := m2.finishStop(&recTB); err != nil {
		t.Fatalf("toybox finishStop phase 2: %v", err)
	}
	if recTB.BackupNonce == "" || len(actions) != 2 || actions[1] != "backup" {
		t.Fatalf("expected backup after remote confirmed draining, actions=%v nonce=%q", actions, recTB.BackupNonce)
	}
}

func TestImageServicesModelNameProgressRESTAndWebSecurity(t *testing.T) {
	// 1. serviceModelName for all 3 image services
	if got := serviceModelName(ServiceRecord{ServiceType: ServiceTypeH3Image}); got != "MiniMaxAI/MiniMax-H3-Image" {
		t.Fatalf("serviceModelName h3image = %q", got)
	}
	if got := serviceModelName(ServiceRecord{ServiceType: ServiceTypeQwenImage}); got != "Qwen/Qwen-Image-2.1" {
		t.Fatalf("serviceModelName qwenimage = %q", got)
	}
	if got := serviceModelName(ServiceRecord{ServiceType: ServiceTypeZImage}); got != "Tongyi-MAI/Z-Image-Turbo" {
		t.Fatalf("serviceModelName zimage = %q", got)
	}

	// 2. REST /api/v1/service/config switching & preset preservation
	const testToken = "tok-img-rest-123456"
	srv, s, m, _ := setupIsolatedTestEnv(t, testToken, func(req *http.Request) (*http.Response, error) {
		u := req.URL.String()
		if strings.Contains(u, "/oauth2/v2/userinfo") {
			return mockJSONResponse(http.StatusOK, map[string]string{"email": "tester@example.com", "name": "Tester"}), nil
		}
		return mockJSONResponse(http.StatusOK, map[string]any{}), nil
	})
	seedLoggedInAccount(t, s, false)
	h := srv.Handler()

	// Reject T4 for image services
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(`{"serviceType":"h3image","accelerator":"T4"}`))
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusConflict {
		t.Fatalf("h3image on T4 = %d, want 409 (%s)", rec.Code, rec.Body.String())
	}

	// Switch to h3image (A100), then qwenimage (H100), then zimage (L4), then back to h3image to check preset
	for _, tc := range []struct {
		body      string
		wantAcc   string
		wantModel string
	}{
		{`{"serviceType":"h3image","accelerator":"A100"}`, "A100", "MiniMaxAI/MiniMax-H3-Image"},
		{`{"serviceType":"qwenimage","accelerator":"H100"}`, "H100", "Qwen/Qwen-Image-2.1"},
		{`{"serviceType":"zimage","accelerator":"L4"}`, "L4", "Tongyi-MAI/Z-Image-Turbo"},
	} {
		rec = httptest.NewRecorder()
		req = httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(tc.body))
		req.Header.Set("Authorization", "Bearer "+testToken)
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"accelerator":"`+tc.wantAcc+`"`) || !strings.Contains(rec.Body.String(), `"modelName":"`+tc.wantModel+`"`) {
			t.Fatalf("POST %s = %d: %s", tc.body, rec.Code, rec.Body.String())
		}
	}

	rec = httptest.NewRecorder()
	req = httptest.NewRequest(http.MethodPost, "/api/v1/service/config", strings.NewReader(`{"serviceType":"h3image"}`))
	req.Header.Set("Authorization", "Bearer "+testToken)
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"accelerator":"A100"`) {
		t.Fatalf("expected h3image preset A100 preserved, got %d: %s", rec.Code, rec.Body.String())
	}
	if m.get().ServicePresets[ServiceTypeQwenImage].Accelerator != "H100" {
		t.Fatalf("expected qwenimage preset H100 preserved, got %+v", m.get().ServicePresets[ServiceTypeQwenImage])
	}

	// 3. syncRemoteWebAccess uploads image_server.py + toybox_auth.py + web-auth.json and uses executeOwned cleanly
	oldHTTP := httpClient
	oldRunCode := runCode
	t.Cleanup(func() {
		httpClient = oldHTTP
		runCode = oldRunCode
	})
	var uploaded []string
	var executedCode string
	httpClient = &http.Client{Transport: serviceRoundTrip(func(req *http.Request) (*http.Response, error) {
		p := req.URL.Path
		switch {
		case req.Method == http.MethodPut && strings.Contains(p, "/api/contents/"):
			uploaded = append(uploaded, p)
			return mockJSONResponse(http.StatusOK, map[string]any{"path": p}), nil
		case req.Method == http.MethodPost && strings.HasSuffix(p, "/api/kernels"):
			return mockJSONResponse(http.StatusCreated, map[string]any{"id": "kern-img-1"}), nil
		case req.Method == http.MethodDelete && strings.Contains(p, "/api/kernels/"):
			return mockJSONResponse(http.StatusNoContent, map[string]any{}), nil
		default:
			return mockJSONResponse(http.StatusOK, map[string]any{}), nil
		}
	})}
	runCode = func(_ runtimeProxy, kernel, code string, untilBusy bool) error {
		if kernel != "kern-img-1" || untilBusy {
			t.Fatalf("unexpected runCode args: kernel=%q untilBusy=%v", kernel, untilBusy)
		}
		executedCode = code
		return nil
	}

	imgRec := ServiceRecord{
		ID:          "svc_h3img-1",
		Binding:     accountBinding("tester@example.com"),
		ServiceType: ServiceTypeH3Image,
		RemoteRoot:  "content/.colabstudio/svc_h3img-1",
	}
	if err := syncRemoteWebAccess(runtimeProxy{URL: "https://img-proxy.r.colab.dev", Token: "proxy-tok"}, imgRec, "web-pass-1234", "sk-toybox-img-token-1234"); err != nil {
		t.Fatalf("syncRemoteWebAccess(h3image): %v", err)
	}
	joined := strings.Join(uploaded, "\n")
	for _, want := range []string{"toybox_auth.py.staging", "image_server.py.staging", "web-auth.json.staging"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("expected upload of %q in %v", want, uploaded)
		}
	}
	if !strings.Contains(executedCode, `"image_server.py"`) || !strings.Contains(executedCode, "auth-status.json") {
		t.Fatalf("unexpected syncRemoteWebAccess verification script:\n%s", executedCode)
	}
}
