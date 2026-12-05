package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"net/mail"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

type ServiceRule struct {
	Enabled bool   `json:"enabled"`
	Days    []int  `json:"days"`
	Start   string `json:"start"`
	End     string `json:"end"`
	Zone    string `json:"zone"`
}
type ServiceGuard struct {
	IdleStopEnabled   bool `json:"idleStopEnabled"`
	IdleStopMinutes   int  `json:"idleStopMinutes"`
	MaxRuntimeEnabled bool `json:"maxRuntimeEnabled"`
	MaxRuntimeHours   int  `json:"maxRuntimeHours"`
}
type AllocationPolicy struct {
	Preset      string `json:"preset"`
	MaxRounds   int    `json:"maxRounds"`
	IntervalSec int    `json:"intervalSec"`
}
type ServiceRecord struct {
	StartupPhase   string                   `json:"startupPhase,omitempty"`
	StartupError   string                   `json:"startupError,omitempty"`
	StartupLog     string                   `json:"startupLog,omitempty"`
	ServiceType    string                   `json:"serviceType,omitempty"`
	Variant        string                   `json:"variant,omitempty"`
	ContextLength  int                      `json:"contextLength,omitempty"`
	LoopEnabled    bool                     `json:"loopEnabled,omitempty"`
	ServicePresets map[string]ServiceOption `json:"servicePresets,omitempty"`
	Accelerator    string                   `json:"accelerator,omitempty"`
	AllocPolicy    AllocationPolicy         `json:"allocPolicy,omitempty"`
	Guard          ServiceGuard             `json:"guard,omitempty"`
	AllocatedAt    time.Time                `json:"allocatedAt,omitempty"`
	LastActiveAt   time.Time                `json:"lastActiveAt,omitempty"`
	ID             string                   `json:"id"`
	Account        string                   `json:"account"`
	Binding        string                   `json:"binding"`
	Runtime        string                   `json:"runtime"`
	Operation      string                   `json:"operation"`
	OperationShape string                   `json:"operationShape,omitempty"`
	PostSent       bool                     `json:"postSent"`
	State          string                   `json:"state"`
	Message        string                   `json:"message"`
	URL            string                   `json:"url"`
	Updated        time.Time                `json:"updated"`
	Heartbeat      time.Time                `json:"heartbeat"`
	Rule           ServiceRule              `json:"rule"`
	RunningWindow  string                   `json:"runningWindow"`
	LastWindow     string                   `json:"lastWindow"`
	Suppressed     string                   `json:"suppressed"`
	StopRequested  bool                     `json:"stopRequested"`
	Folder         string                   `json:"folder"`
	Archive        string                   `json:"archive"`
	BackupTime     time.Time                `json:"backupTime"`
	RemoteRoot     string                   `json:"remoteRoot"`
	RemoteVersion  string                   `json:"remoteVersion,omitempty"`
	RemoteOutdated bool                     `json:"remoteOutdated,omitempty"`
	BackupNonce    string                   `json:"backupNonce"`
	TunnelURL      string                   `json:"tunnelURL,omitempty"`
}
type ServiceStatus struct {
	Operating bool `json:"operating"`
	ServiceRecord
	Manager        bool   `json:"manager"`
	Drive          bool   `json:"drive"`
	DriveAccount   string `json:"driveAccount"`
	Next           string `json:"next"`
	Version        string `json:"version"`
	NamedTunnel    bool   `json:"namedTunnel"`
	TunnelHasToken bool   `json:"tunnelHasToken,omitempty"`
	RequiresDrive  bool   `json:"requiresDrive"`
	ModelName      string `json:"modelName,omitempty"`
	AnthropicURL   string `json:"anthropicURL,omitempty"`
}
type serviceManager struct {
	metricsAttempt time.Time
	metricsRuntime string
	studio         *Studio
	ka             *keepAliveManager
	mu             sync.Mutex
	op             sync.Mutex
	record         ServiceRecord
	file           *os.File
	path           string
	err            error
	onChange       func(ServiceRecord)
	wakeCancel     context.CancelFunc
}

func servicePath() string {
	if os.Getenv("COLABSTUDIO_SMOKE_VAULT") == "1" {
		return filepath.Join(filepath.Dir(store.path), "services.json")
	}
	return filepath.Join(filepath.Dir(configPath()), "services.json")
}
func (s *Studio) services() *serviceManager {
	s.svcOnce.Do(func() {
		m := &serviceManager{studio: s, path: servicePath()}
		m.record = ServiceRecord{State: "stopped", Rule: ServiceRule{Days: []int{1, 2, 3, 4, 5}, Start: "09:00", End: "18:00", Zone: "Asia/Shanghai"}}
		_ = os.MkdirAll(filepath.Dir(m.path), 0700)
		f, e := os.OpenFile(m.path+".lock", os.O_CREATE|os.O_RDWR, 0600)
		if e == nil {
			e = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		}
		if e != nil {
			if f != nil {
				f.Close()
			}
			m.err = errors.New("另一份 ColabStudio 正在管理服务，请回到已打开的应用")
		} else {
			m.file = f
			b, re := os.ReadFile(m.path)
			if re == nil {
				if json.Unmarshal(b, &m.record) != nil {
					m.err = errors.New("服务记录损坏，已暂停自动操作；请保留记录后修复")
				} else if m.record.Runtime == "" && m.record.Operation == "" {
					switch m.record.State {
					case "allocating", "installing", "starting":
						m.record.State = "stopped"
						m.record.Message = "上次启动已中断，已自动恢复为待启动状态"
					}
				}
			} else if !os.IsNotExist(re) {
				m.err = re
			}
		}
		m.ka = newKeepAliveManager(m)
		s.svc = m
		go m.loop()
		if m.err == nil {
			go m.ka.loop()
			m.ka.notify()
		}
	})
	return s.svc
}
func (m *serviceManager) enablePowerHooks() {
	if m == nil || m.ka == nil {
		return
	}
	m.ka.setWakeProvider(func(reason string) func() {
		return platformKeepAwake(reason)
	})
	m.ka.notify()
}
func (m *serviceManager) closeKeepAlive() {
	if m == nil || m.ka == nil {
		return
	}
	m.ka.close()
}
func (m *serviceManager) setOnChange(fn func(ServiceRecord)) {
	m.mu.Lock()
	m.onChange = fn
	m.mu.Unlock()
}
func cloneRecord(r ServiceRecord) ServiceRecord {
	if r.ServicePresets != nil {
		r.ServicePresets = maps.Clone(r.ServicePresets)
	}
	if r.Rule.Days != nil {
		r.Rule.Days = slices.Clone(r.Rule.Days)
	}
	return r
}
func (m *serviceManager) get() ServiceRecord {
	m.mu.Lock()
	defer m.mu.Unlock()
	return cloneRecord(m.record)
}
func (m *serviceManager) put(r ServiceRecord) error {
	r = cloneRecord(r)
	r.Updated = time.Now()
	b, e := json.MarshalIndent(r, "", "  ")
	if e != nil {
		return e
	}
	tmp := m.path + ".tmp"
	f, e := os.OpenFile(tmp, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0600)
	if e != nil {
		return e
	}
	if _, e = f.Write(b); e != nil {
		f.Close()
		return e
	}
	if e = f.Sync(); e != nil {
		f.Close()
		return e
	}
	if e = f.Close(); e != nil {
		return e
	}
	if e = os.Rename(tmp, m.path); e != nil {
		return e
	}
	if dir, e := os.Open(filepath.Dir(m.path)); e == nil {
		_ = dir.Sync()
		dir.Close()
	}
	stored := cloneRecord(r)
	m.mu.Lock()
	m.record = stored
	cb := m.onChange
	m.mu.Unlock()
	if m.ka != nil {
		m.ka.notify()
	}
	if cb != nil {
		cb(cloneRecord(stored))
	}
	return nil
}
func (m *serviceManager) fail(r ServiceRecord, e error) error {
	r.Message = e.Error()
	_ = m.put(r)
	return e
}
func accountBinding(email string) string {
	b := sha256.Sum256([]byte(strings.ToLower(email)))
	return hex.EncodeToString(b[:])
}
func (m *serviceManager) identity(r ServiceRecord) (AccountProfile, error) {
	p, e := m.studio.Profile()
	if e != nil {
		return p, e
	}
	if r.Binding != "" && accountBinding(p.Email) != r.Binding {
		return p, errors.New("当前账号与服务绑定账号不同，自动化已暂停；请连接 " + r.Account)
	}
	return p, nil
}
func normalizeAllocationPolicy(p AllocationPolicy) AllocationPolicy {
	p.Preset = strings.ToLower(strings.TrimSpace(p.Preset))
	switch p.Preset {
	case "", "single", "l4_a100_g4", "t4_l4_a100_g4", "l4_to_g4", "a100_to_g4", "g4_to_l4":
	default:
		p.Preset = "single"
	}
	if p.Preset == "" {
		p.Preset = "single"
	}
	if p.MaxRounds <= 0 {
		if p.Preset == "single" {
			p.MaxRounds = 1
		} else {
			p.MaxRounds = 3
		}
	}
	if p.MaxRounds > 10 {
		p.MaxRounds = 10
	}
	if p.IntervalSec <= 0 {
		p.IntervalSec = 30
	}
	if p.IntervalSec < 15 {
		p.IntervalSec = 15
	}
	if p.IntervalSec > 120 {
		p.IntervalSec = 120
	}
	return p
}

func validateAllocationPolicy(p AllocationPolicy) (AllocationPolicy, error) {
	p.Preset = strings.ToLower(strings.TrimSpace(p.Preset))
	if p.Preset == "" {
		p.Preset = "single"
	}
	switch p.Preset {
	case "single", "l4_a100_g4", "t4_l4_a100_g4", "l4_to_g4", "a100_to_g4", "g4_to_l4":
	default:
		return AllocationPolicy{}, errors.New("不支持的申请策略预置")
	}
	if p.MaxRounds < 0 || p.MaxRounds > 10 {
		return AllocationPolicy{}, errors.New("每轮申请上限仅支持 1 ~ 10 轮（防止频繁重试触发账号风控）")
	}
	if p.IntervalSec != 0 && (p.IntervalSec < 15 || p.IntervalSec > 120) {
		return AllocationPolicy{}, errors.New("重试间隔仅支持 15 ~ 120 秒（防止请求过频触发风控）")
	}
	return normalizeAllocationPolicy(p), nil
}

func allocationQueueForPolicy(r ServiceRecord) []string {
	policy := normalizeAllocationPolicy(r.AllocPolicy)
	switch policy.Preset {
	case "l4_a100_g4":
		return []string{"L4", "A100", "G4"}
	case "t4_l4_a100_g4":
		return []string{"T4", "L4", "A100", "G4"}
	case "l4_to_g4":
		return []string{"L4", "A100", "H100", "G4"}
	case "a100_to_g4":
		return []string{"A100", "H100", "G4"}
	case "g4_to_l4":
		return []string{"G4", "H100", "A100", "L4"}
	default:
		acc, err := machineType(r.Accelerator)
		if err != nil {
			acc = "L4"
		}
		return []string{acc}
	}
}

func allocationPresetLabel(preset string) string {
	switch preset {
	case "l4_a100_g4":
		return "Pro 友好：L4 → A100 → G4"
	case "t4_l4_a100_g4":
		return "含 T4 保底：T4 → L4 → A100 → G4"
	case "l4_to_g4":
		return "L4 → A100 → H100 → G4"
	case "a100_to_g4":
		return "A100 → H100 → G4"
	case "g4_to_l4":
		return "G4 → H100 → A100 → L4"
	default:
		return "指定单卡"
	}
}

func normalizeServiceGuard(g ServiceGuard) ServiceGuard {
	if g.IdleStopMinutes <= 0 {
		g.IdleStopMinutes = 30
	}
	if g.IdleStopMinutes < 15 {
		g.IdleStopMinutes = 15
	}
	if g.IdleStopMinutes > 360 {
		g.IdleStopMinutes = 360
	}
	if g.MaxRuntimeHours <= 0 {
		g.MaxRuntimeHours = 6
	}
	if g.MaxRuntimeHours < 1 {
		g.MaxRuntimeHours = 1
	}
	if g.MaxRuntimeHours > 12 {
		g.MaxRuntimeHours = 12
	}
	return g
}

func validateServiceGuard(g ServiceGuard) (ServiceGuard, error) {
	if g.IdleStopMinutes != 0 && (g.IdleStopMinutes < 15 || g.IdleStopMinutes > 360) {
		return ServiceGuard{}, errors.New("空闲自动释放时长仅支持 15 ~ 360 分钟")
	}
	if g.MaxRuntimeHours != 0 && (g.MaxRuntimeHours < 1 || g.MaxRuntimeHours > 12) {
		return ServiceGuard{}, errors.New("单次最长运行保险丝仅支持 1 ~ 12 小时")
	}
	return normalizeServiceGuard(g), nil
}

func clearRuntimeState(r *ServiceRecord) {
	r.Runtime = ""
	r.RunningWindow = ""
	r.Operation = ""
	r.OperationShape = ""
	r.PostSent = false
	r.StopRequested = false
	r.BackupNonce = ""
	r.RemoteRoot = ""
	r.RemoteVersion = ""
	r.RemoteOutdated = false
	r.URL = ""
	r.StartupPhase = ""
	r.StartupError = ""
	r.StartupLog = ""
	r.AllocatedAt = time.Time{}
	r.LastActiveAt = time.Time{}
}

func normalizeRecord(r ServiceRecord) ServiceRecord {
	r.ServiceType = normalizeServiceType(r.ServiceType)
	r.AllocPolicy = normalizeAllocationPolicy(r.AllocPolicy)
	r.Guard = normalizeServiceGuard(r.Guard)
	if r.ServiceType == ServiceTypeQwen4 && strings.EqualFold(strings.TrimSpace(r.Variant), "strata") {
		r.Variant = "strata_balanced"
		if r.ContextLength == 1048576 {
			r.ContextLength = 524288
		}
	}
	if opt, err := validateServiceConfig(r.ServiceType, r.Accelerator, r.Variant, r.ContextLength); err == nil {
		r.Accelerator = opt.Accelerator
		r.Variant = opt.Variant
		r.ContextLength = opt.ContextLength
	} else {
		def := defaultServiceOption(r.ServiceType)
		if r.Accelerator == "" {
			r.Accelerator = def.Accelerator
		}
		if r.Variant == "" {
			r.Variant = def.Variant
		}
		if r.ContextLength == 0 {
			r.ContextLength = def.ContextLength
		}
	}
	if !variantSupportsLoop(r.ServiceType, r.Variant) {
		r.LoopEnabled = false
	}
	return r
}

func (s *Studio) ServiceCatalog() []ServiceSpec {
	return serviceCatalogList()
}

func (s *Studio) ServiceStatus() ServiceStatus {
	m := s.services()
	r := normalizeRecord(m.get())
	d, _ := loadDriveGrant()
	if r.Folder == "" {
		r.Folder = d.Folder
	}
	namedTunnel, hasToken := namedTunnelActive(r)
	var anthropicURL string
	if r.ServiceType == ServiceTypeGLM53 || r.ServiceType == ServiceTypeQwen38 || r.ServiceType == ServiceTypeQwen4 || r.ServiceType == ServiceTypeInkling2 {
		if u, err := urlForToyboxWithCustom(r.URL, r.TunnelURL); err == nil {
			anthropicURL = strings.TrimRight(u, "/")
		}
	}
	result := ServiceStatus{
		ServiceRecord:  r,
		Manager:        m.err == nil,
		Drive:          d.Refresh != "" || d.Rclone != "",
		DriveAccount:   d.Email,
		Version:        expectedServiceVersion(r.ServiceType),
		NamedTunnel:    namedTunnel,
		TunnelHasToken: hasToken,
		RequiresDrive:  serviceRequiresDrive(r.ServiceType),
		ModelName:      serviceModelName(r),
		AnthropicURL:   anthropicURL,
	}
	if m.err != nil {
		result.Message = m.err.Error()
	}
	if m.op.TryLock() {
		m.op.Unlock()
	} else {
		result.Operating = true
	}
	result.Next = nextWindow(r.Rule, time.Now())
	return result
}
func (s *Studio) StartToybox(confirmed bool) error {
	m := s.services()
	if m.err != nil {
		return m.err
	}
	if !confirmed {
		r := normalizeRecord(m.get())
		return errors.New("请确认启动 " + serviceDisplayName(r.ServiceType) + "（" + r.Accelerator + "）实例并消耗 CU")
	}
	if !m.op.TryLock() {
		return errors.New("服务操作正在进行，请查看进度")
	}
	r := normalizeRecord(m.get())
	r.StartupLog = ""
	if e := m.startStep(&r, "queued", "启动请求已接收，正在检查条件；尚未确认远端启动"); e != nil {
		m.op.Unlock()
		return e
	}
	go func() { defer m.op.Unlock(); _ = m.start(false) }()
	return nil
}
func (m *serviceManager) start(scheduled bool) (err error) {
	defer func() {
		if err != nil {
			m.startFailure(err)
		}
	}()
	r := normalizeRecord(m.get())
	if e := m.startStep(&r, "checking_account", "检查 Colab 账号身份"); e != nil {
		return e
	}
	p, e := m.identity(r)
	if e != nil {
		return m.fail(r, e)
	}
	if serviceRequiresDrive(r.ServiceType) {
		if e = m.startStep(&r, "checking_drive", "检查 Drive 授权与 API 可用性"); e != nil {
			return e
		}
		dt, e := driveAccess(p.Email)
		if e != nil {
			return m.fail(r, e)
		}
		var check any
		if e = driveJSON("GET", "https://www.googleapis.com/drive/v3/files?pageSize=1&fields=files(id)", dt, nil, &check); e != nil {
			if r.Runtime == "" {
				// Checked before waking: no machine exists, so nothing is billing.
				e = errors.New(strings.Replace(e.Error(), "未释放实例", "尚未申请机器，不产生费用", 1))
			}
			return m.fail(r, e)
		}
	}
	if e = m.startStep(&r, "checking_runtime", "连接已分配机器；有现有机器时复用"); e != nil {
		return e
	}
	if e = m.wake(scheduled); e != nil {
		return e
	}
	r = normalizeRecord(m.get())
	// An allocated VM has no supervisor yet: deployment must precede health checks.
	if r.RemoteRoot == "" {
		if _, cfgErr := validateServiceConfig(r.ServiceType, r.Accelerator, r.Variant, r.ContextLength); cfgErr != nil {
			r.Message = "已抢到 " + r.Accelerator + " 实例，但当前服务不兼容此卡（" + cfgErr.Error() + "）；请在上方切换兼容服务再部署，或释放机器"
			_ = m.put(r)
			return errors.New(r.Message)
		}
		return m.deploy(&r)
	}
	expectedVer := expectedServiceVersion(r.ServiceType)
	if !scheduled && !r.StopRequested {
		v, stateErr := m.stateWithRetry(r)
		if stateErr != nil {
			return m.fail(r, stateErr)
		}
		if v.Version == expectedVer && remoteTunnelNeedsUpgrade(r, v) && (v.Stage == "online" || v.Stage == "starting") {
			return m.deployTunnelSupervisorOnly(&r)
		}
		if v.Version != expectedVer || remoteTunnelNeedsUpgrade(r, v) {
			return m.deploy(&r)
		}
	}
	if e = m.inspect(&r); e != nil {
		return m.fail(r, e)
	}
	if r.StopRequested {
		if e = m.command(r, "resume", random()); e != nil {
			return m.fail(r, e)
		}
		r.StopRequested = false
		r.BackupNonce = ""
		r.State = "starting"
		r.Suppressed = ""
	}
	return m.startStep(&r, "done", "启动检查完成；远端运行状态继续自动更新")
}

func (s *Studio) WakeToybox(confirmed bool) error {
	if !confirmed {
		return errors.New("请确认唤醒所选计费机器；该操作只分配机器，不部署服务")
	}
	m := s.services()
	if m.err != nil {
		return m.err
	}
	if !m.op.TryLock() {
		return errors.New("服务操作正在进行，请查看进度")
	}
	r := normalizeRecord(m.get())
	r.StartupError = ""
	r.StartupPhase = ""
	_ = m.put(r)
	go func() { defer m.op.Unlock(); _ = m.wake(false) }()
	return nil
}

func (s *Studio) CancelWake() error {
	m := s.services()
	if m.err != nil {
		return m.err
	}
	m.mu.Lock()
	cancel := m.wakeCancel
	if cancel != nil {
		m.record.Message = "正在停止机器申请，若云端刚分配实例会先完成核对..."
	}
	m.mu.Unlock()
	if cancel == nil {
		return errors.New("当前没有进行中的机器申请")
	}
	cancel()
	return nil
}

func (m *serviceManager) wake(scheduled bool) error {
	r := normalizeRecord(m.get())
	policy := normalizeAllocationPolicy(r.AllocPolicy)
	r.AllocPolicy = policy
	accelerator := r.Accelerator
	if policy.Preset == "single" {
		opt, e := validateServiceConfig(r.ServiceType, r.Accelerator, r.Variant, r.ContextLength)
		if e != nil {
			return m.fail(r, e)
		}
		accelerator = opt.Accelerator
		r.Accelerator = accelerator
		r.Variant = opt.Variant
		r.ContextLength = opt.ContextLength
	} else {
		var e error
		if accelerator, e = machineType(r.Accelerator); e != nil {
			accelerator = "L4"
		}
		r.Accelerator = accelerator
	}
	p, e := m.identity(r)
	if e != nil {
		return m.fail(r, e)
	}
	if _, e = mail.ParseAddress(p.Email); e != nil {
		return m.fail(r, errors.New("需要有效的当前账号邮箱以保护网页访问"))
	}
	if r.ID == "" {
		r.ID = random()
		r.Account = p.Email
		r.Binding = accountBinding(p.Email)
	}
	if r.Runtime != "" {
		_, e := m.studio.proxy(r.Runtime)
		if e != nil {
			return m.fail(r, e)
		}
		return nil
	}

	token, e := access()
	if e != nil {
		return m.fail(r, e)
	}
	wakeMsg := "机器已唤醒，尚未部署；请连接 Drive 后部署并启动，或释放机器停止计费"
	if !serviceRequiresDrive(r.ServiceType) {
		wakeMsg = "机器已唤醒，尚未部署 " + serviceDisplayName(r.ServiceType) + "；可直接部署并启动，或释放机器停止计费"
	}
	if r.Operation != "" {
		if !r.PostSent {
			clearPendingOperation(&r, "")
			if e = m.put(r); e != nil {
				return e
			}
		} else {
			a, e := assignChallengeWithShape(httpClient, tunnelBase, token, r.Operation, accelerator, r.OperationShape)
			if e != nil {
				return m.fail(r, e)
			}
			if !endpointPattern.MatchString(a.Endpoint) {
				r.State = "uncertain"
				return m.fail(r, errors.New("上次申请结果尚未确认，已阻止再次创建；请先核对实例列表"))
			}
			adoptAllocatedRuntime(&r, a.assignment, wakeMsg)
			return m.put(r)
		}
	}
	preExisting, occupiedAccels, e := m.guardDuplicate(token, r)
	if e != nil {
		return m.fail(r, e)
	}
	if key, active, _ := ruleWindow(r.Rule, time.Now()); active {
		r.RunningWindow = key
	}
	if scheduled {
		if _, active, _ := ruleWindow(r.Rule, time.Now()); !active {
			return m.fail(r, errors.New("启动检查期间运行时段已结束，未申请实例"))
		}
	}

	ctx, cancel := context.WithCancel(context.Background())
	m.mu.Lock()
	if m.wakeCancel != nil {
		m.wakeCancel()
	}
	m.wakeCancel = cancel
	m.mu.Unlock()
	defer func() {
		cancel()
		m.mu.Lock()
		m.wakeCancel = nil
		m.mu.Unlock()
	}()

	if policy.Preset != "single" || policy.MaxRounds > 1 {
		return m.wakeWithPolicy(ctx, scheduled, r, token, policy, preExisting, occupiedAccels)
	}

	shapes := candidateAssignShapes(accelerator)
	nbhByShape := make(map[string]string, len(shapes))
	rejectedShapes := make(map[string]bool, len(shapes))
	shapeIdx := 0
	var lastAssignErr error
	var lastOutcomeHint string
	var adopted *assignment

	for attempt := 0; attempt < assignMaxAttempts; {
		if ctx.Err() != nil {
			clearPendingOperation(&r, "已手动停止机器申请")
			_ = m.put(r)
			return errors.New("已停止机器申请")
		}
		if scheduled {
			if _, active, _ := ruleWindow(r.Rule, time.Now()); !active {
				if lastAssignErr != nil {
					return m.finishRejectedAssign(token, r, accelerator, lastAssignErr)
				}
				clearPendingOperation(&r, "")
				return m.fail(r, errors.New("启动检查期间运行时段已结束，未申请实例"))
			}
		}
		var avail []string
		for _, s := range shapes {
			if !rejectedShapes[s] {
				avail = append(avail, s)
			}
		}
		if len(avail) == 0 {
			break
		}
		shape := avail[shapeIdx%len(avail)]
		nbh, ok := nbhByShape[shape]
		if !ok {
			nbh = randomNotebookID()
			nbhByShape[shape] = nbh
		}
		r.Operation = nbh
		r.OperationShape = shape
		r.PostSent = false
		r.State = "allocating"
		r.Message = "正在申请 " + accelerator + "，不会自动更换 GPU 或重复申请"
		r.Suppressed = ""
		if e = m.put(r); e != nil {
			return e
		}
		a, ce := assignChallengeWithShape(httpClient, tunnelBase, token, r.Operation, accelerator, shape)
		if ce != nil {
			if tunnelHTTPStatus(ce) == 400 && len(avail) > 1 {
				rejectedShapes[shape] = true
				shapeIdx = 0
				lastAssignErr = ce
				continue
			}
			clearPendingOperation(&r, "")
			return m.fail(r, ce)
		}
		if endpointPattern.MatchString(a.Endpoint) {
			adopted = &a.assignment
			break
		}
		if a.Endpoint == "" {
			if a.Token == "" {
				clearPendingOperation(&r, "")
				return m.fail(r, errors.New("申请确认令牌缺失，未创建实例"))
			}
			if scheduled {
				if _, active, _ := ruleWindow(r.Rule, time.Now()); !active {
					clearPendingOperation(&r, "")
					return m.fail(r, errors.New("运行时段已结束，未发送创建请求"))
				}
			}
			r.PostSent = true
			if e = m.put(r); e != nil {
				return e
			}
			e = tunnelRequest(assignHTTPClient(), tunnelBase, token, "POST", assignPathWithShape(r.Operation, accelerator, shape), a.Token, &a)
			if e != nil {
				if ca, qerr := assignChallengeWithShape(httpClient, tunnelBase, token, r.Operation, accelerator, shape); qerr == nil && endpointPattern.MatchString(ca.Endpoint) {
					adopted = &ca.assignment
					break
				}
				if na, found := tryAdoptNewCloudAssignment(token, accelerator, preExisting); found {
					adopted = &na
					break
				}
				status := tunnelHTTPStatus(e)
				if status == 0 {
					r.State = "uncertain"
					return m.fail(r, errors.New("申请返回中断（"+e.Error()+"），实例可能已计费；请核对状态，程序不会重复创建"))
				}
				lastAssignErr = e
				lastOutcomeHint = ""
				if status == 400 && len(avail) > 1 {
					rejectedShapes[shape] = true
					shapeIdx = 0
					continue
				}
				if (status == 429 || status == 502 || status == 503 || status == 504) && attempt+1 < assignMaxAttempts {
					attempt++
					shapeIdx++
					if recovered, found := m.waitAndReconcileAssign(token, &r, accelerator, shape, status, attempt, assignMaxAttempts, preExisting); found {
						adopted = &recovered
						break
					}
					continue
				}
				return m.finishRejectedAssign(token, r, accelerator, e)
			}
		}
		if endpointPattern.MatchString(a.Endpoint) {
			adopted = &a.assignment
			break
		}
		lastAssignErr = nil
		lastOutcomeHint = a.Outcome
		return m.finishRejectedAssign(token, r, accelerator, nil, a.Outcome)
	}
	if adopted == nil {
		return m.finishRejectedAssign(token, r, accelerator, lastAssignErr, lastOutcomeHint)
	}
	adoptAllocatedRuntime(&r, *adopted, wakeMsg)
	return m.put(r)
}

func (m *serviceManager) adoptPolicyAllocatedRuntime(r *ServiceRecord, a assignment, matchedAcc string) error {
	actualAcc := strings.ToUpper(strings.TrimSpace(a.Accelerator))
	if actualAcc == "" {
		actualAcc = matchedAcc
	}
	if normAcc, err := machineType(actualAcc); err == nil {
		actualAcc = normAcc
	}
	adoptAllocatedRuntime(r, a, "")
	r.Accelerator = actualAcc
	if _, err := validateServiceConfig(r.ServiceType, actualAcc, r.Variant, r.ContextLength); err == nil {
		r.Message = fmt.Sprintf("已抢到 %s 实例，点击「部署并启动」即可部署 %s（也可在上方先切换兼容服务）", actualAcc, serviceDisplayName(r.ServiceType))
		return m.put(*r)
	}
	if opt, ok := bestOptionForGPU(r.ServiceType, actualAcc); ok {
		r.Variant = opt.Variant
		r.ContextLength = opt.ContextLength
		if r.ServicePresets == nil {
			r.ServicePresets = map[string]ServiceOption{}
		}
		r.ServicePresets[r.ServiceType] = opt
		msg := fmt.Sprintf("已抢到 %s 实例，已自动适配 %s 兼容规格（%s）；点击「部署并启动」即可运行", actualAcc, serviceDisplayName(r.ServiceType), opt.Variant)
		if opt.Variant == "" {
			msg = fmt.Sprintf("已抢到 %s 实例，点击「部署并启动」即可部署 %s（也可切换其他兼容服务）", actualAcc, serviceDisplayName(r.ServiceType))
		}
		r.Message = msg
		return m.put(*r)
	}
	r.Message = fmt.Sprintf("已抢到 %s 实例！当前选中的 %s 不支持此卡，请在上方切换兼容服务后点击「部署并启动」，或及时释放", actualAcc, serviceDisplayName(r.ServiceType))
	return m.put(*r)
}

func (m *serviceManager) wakeWithPolicy(
	ctx context.Context,
	scheduled bool,
	r ServiceRecord,
	token string,
	policy AllocationPolicy,
	preExisting map[string]struct{},
	occupiedAccels map[string]bool,
) error {
	origAccelerator := r.Accelerator
	queue := allocationQueueForPolicy(r)
	allowedSet := make(map[string]bool, len(queue))
	for _, acc := range queue {
		allowedSet[acc] = true
	}
	multiGPU := len(queue) > 1
	totalPosts := 0
	ineligibleAccels := make(map[string]bool, len(queue))
	var lastErr error

	for round := 1; round <= policy.MaxRounds; round++ {
		if ctx.Err() != nil {
			clearPendingOperation(&r, "已手动停止机器申请")
			r.Accelerator = origAccelerator
			_ = m.put(r)
			return errors.New("已停止机器申请")
		}
		if scheduled {
			if _, active, _ := ruleWindow(r.Rule, time.Now()); !active {
				clearPendingOperation(&r, "")
				r.Accelerator = origAccelerator
				return m.fail(r, errors.New("启动检查期间运行时段已结束，已停止排队申请"))
			}
		}
		if round > 1 {
			if na, ok := tryAdoptNewCloudAssignmentInSet(token, preExisting, allowedSet); ok {
				return m.adoptPolicyAllocatedRuntime(&r, na, na.Accelerator)
			}
			var v struct {
				Assignments []assignment `json:"assignments"`
			}
			if ae := tunnelRequest(httpClient, tunnelBase, token, "GET", "assignments?authuser=0", "", &v); ae == nil {
				fresh := make(map[string]bool, len(v.Assignments))
				for _, item := range v.Assignments {
					if acc := strings.ToUpper(strings.TrimSpace(item.Accelerator)); acc != "" {
						fresh[acc] = true
					}
				}
				occupiedAccels = fresh
			}
		}

		candidates := make([]string, 0, len(queue))
		var skipped []string
		for _, acc := range queue {
			if ineligibleAccels[acc] {
				skipped = append(skipped, acc+"(无资格)")
				continue
			}
			if multiGPU && occupiedAccels[acc] {
				skipped = append(skipped, acc+"(已占)")
				continue
			}
			candidates = append(candidates, acc)
		}
		if len(candidates) == 0 {
			clearPendingOperation(&r, "")
			r.Accelerator = origAccelerator
			return m.fail(r, errors.New("目标队列 GPU 当前已不可用（已跳过 "+strings.Join(skipped, "、")+"）；请检查订阅资格或释放已有同型实例"))
		}

		allQuota412 := true
		for _, acc := range candidates {
			if ctx.Err() != nil {
				clearPendingOperation(&r, "已手动停止机器申请")
				r.Accelerator = origAccelerator
				_ = m.put(r)
				return errors.New("已停止机器申请")
			}
			if totalPosts >= assignTotalPostLimit {
				clearPendingOperation(&r, "")
				r.Accelerator = origAccelerator
				return m.fail(r, fmt.Errorf("已达到单次安全申请上限（%d 次请求），已自动停止以免影响账号安全；可稍后手动重试", assignTotalPostLimit))
			}

			skipHint := ""
			if len(skipped) > 0 {
				skipHint = "；已跳过 " + strings.Join(skipped, "、")
			}
			r.Message = fmt.Sprintf("第 %d/%d 轮 · 正在尝试 %s（队列：%s%s；已发 %d/%d 次）", round, policy.MaxRounds, acc, strings.Join(candidates, " → "), skipHint, totalPosts, assignTotalPostLimit)
			r.State = "allocating"

			shapes := candidateAssignShapes(acc)
			acc400Count := 0
			for _, shape := range shapes {
				if ctx.Err() != nil {
					clearPendingOperation(&r, "已手动停止机器申请")
					r.Accelerator = origAccelerator
					_ = m.put(r)
					return errors.New("已停止机器申请")
				}
				if totalPosts >= assignTotalPostLimit {
					clearPendingOperation(&r, "")
					r.Accelerator = origAccelerator
					return m.fail(r, fmt.Errorf("已达到单次安全申请上限（%d 次请求），已自动停止以免影响账号安全；可稍后手动重试", assignTotalPostLimit))
				}
				nbh := randomNotebookID()
				r.Accelerator = acc
				r.Operation = nbh
				r.OperationShape = shape
				r.PostSent = false
				r.Suppressed = ""
				if e := m.put(r); e != nil {
					return e
				}

				a, ce := assignChallengeWithShape(httpClient, tunnelBase, token, nbh, acc, shape)
				if ce != nil {
					st := tunnelHTTPStatus(ce)
					if st == 401 || st == 403 {
						clearPendingOperation(&r, "")
						r.Accelerator = origAccelerator
						return m.fail(r, fmt.Errorf("Colab 账号鉴权或权限受限（HTTP %d），已立即中止申请以保护账号，请检查账号或配额", st))
					}
					lastErr = ce
					allQuota412 = false
					if st == 400 {
						acc400Count++
						continue
					}
					break
				}
				if endpointPattern.MatchString(a.Endpoint) {
					return m.adoptPolicyAllocatedRuntime(&r, a.assignment, acc)
				}
				if a.Token == "" {
					allQuota412 = false
					lastErr = errors.New("申请确认令牌缺失")
					break
				}

				r.PostSent = true
				if e := m.put(r); e != nil {
					return e
				}
				totalPosts++
				pe := tunnelRequest(assignHTTPClient(), tunnelBase, token, "POST", assignPathWithShape(nbh, acc, shape), a.Token, &a)
				if pe == nil {
					if endpointPattern.MatchString(a.Endpoint) {
						return m.adoptPolicyAllocatedRuntime(&r, a.assignment, acc)
					}
					if na, ok := tryAdoptNewCloudAssignmentInSet(token, preExisting, allowedSet); ok {
						return m.adoptPolicyAllocatedRuntime(&r, na, acc)
					}
					allQuota412 = false
					if a.Outcome != "" {
						lastErr = errors.New("Colab 返回 " + a.Outcome)
					}
					break
				}

				if ca, qerr := assignChallengeWithShape(httpClient, tunnelBase, token, nbh, acc, shape); qerr == nil && endpointPattern.MatchString(ca.Endpoint) {
					return m.adoptPolicyAllocatedRuntime(&r, ca.assignment, acc)
				}
				if na, ok := tryAdoptNewCloudAssignmentInSet(token, preExisting, allowedSet); ok {
					return m.adoptPolicyAllocatedRuntime(&r, na, acc)
				}

				st := tunnelHTTPStatus(pe)
				if st == 0 {
					r.State = "uncertain"
					return m.fail(r, errors.New("申请返回中断（"+pe.Error()+"），实例可能已计费；请核对状态，程序不会重复创建"))
				}
				if st == 401 || st == 403 {
					clearPendingOperation(&r, "")
					r.Accelerator = origAccelerator
					return m.fail(r, fmt.Errorf("Colab 账号鉴权或权限受限（HTTP %d），已立即中止申请以保护账号，请检查账号或配额", st))
				}
				lastErr = pe
				if st == 412 {
					occupiedAccels[acc] = true
					break
				}
				allQuota412 = false
				if st == 400 {
					acc400Count++
					continue
				}
				break
			}
			if acc400Count >= len(shapes) {
				ineligibleAccels[acc] = true
			}
			clearPendingOperation(&r, r.Message)
			r.State = "allocating"
		}

		if allQuota412 {
			clearPendingOperation(&r, "")
			r.Accelerator = origAccelerator
			return m.fail(r, errors.New("队列中的 GPU 均返回 HTTP 412（并发实例已达上限），已停止重试；请先释放闲置实例或浏览器 Notebook"))
		}
		if round < policy.MaxRounds {
			r.Accelerator = origAccelerator
			r.Message = fmt.Sprintf("第 %d/%d 轮暂未分配到可用卡（已发 %d/%d 次），等待 %d 秒后进入下一轮（可随时点击“停止申请”）", round, policy.MaxRounds, totalPosts, assignTotalPostLimit, policy.IntervalSec)
			_ = m.put(r)
			timer := time.NewTimer(time.Duration(policy.IntervalSec) * allocRoundWaitScale)
			select {
			case <-ctx.Done():
				timer.Stop()
				clearPendingOperation(&r, "已手动停止机器申请")
				r.Accelerator = origAccelerator
				_ = m.put(r)
				return errors.New("已停止机器申请")
			case <-timer.C:
			}
		}
	}

	clearPendingOperation(&r, "")
	r.Accelerator = origAccelerator
	return m.fail(r, fmt.Errorf("已完成 %d 轮队列申请（%s，共尝试 %d 次），暂未分到可用实例，未产生计费；%s", policy.MaxRounds, strings.Join(queue, " → "), totalPosts, formatAssignRejectDetail(queue[len(queue)-1], lastErr, len(occupiedAccels), "")))
}

func clearPendingOperation(r *ServiceRecord, message string) {
	r.Operation = ""
	r.OperationShape = ""
	r.PostSent = false
	r.State = "stopped"
	r.StartupError = ""
	r.StartupPhase = ""
	r.Message = message
}

func adoptAllocatedRuntime(r *ServiceRecord, a assignment, message string) {
	now := time.Now()
	r.Runtime = mapAssignment(a).Name
	r.Operation = ""
	r.OperationShape = ""
	r.PostSent = false
	r.State = "allocated"
	r.StartupError = ""
	r.StartupPhase = ""
	r.AllocatedAt = now
	r.LastActiveAt = now
	r.Message = message
}

func reconcilePendingOperation(token string, r *ServiceRecord, accelerator string) (string, int, error) {
	ca, ce := assignChallengeWithShape(httpClient, tunnelBase, token, r.Operation, accelerator, r.OperationShape)
	if ce == nil && endpointPattern.MatchString(ca.Endpoint) {
		adoptAllocatedRuntime(r, ca.assignment, "")
		return "recovered", 0, nil
	}
	var v struct {
		Assignments *[]assignment `json:"assignments"`
	}
	if ae := tunnelRequest(httpClient, tunnelBase, token, "GET", "assignments?authuser=0", "", &v); ae != nil {
		return "error", 0, ae
	}
	if v.Assignments == nil {
		return "error", 0, errors.New("实例列表未返回明确结果，暂不解除申请锁定")
	}
	activeCount := len(*v.Assignments)
	if activeCount == 0 {
		return "empty", 0, nil
	}
	if ce == nil && ca.Endpoint == "" {
		return "unconfirmed_empty_nbh", activeCount, nil
	}
	return "has_other", activeCount, nil
}

func formatAssignRejectDetail(accelerator string, postErr error, activeCount int, outcomeHint string) string {
	if postErr != nil {
		switch tunnelHTTPStatus(postErr) {
		case 412:
			if activeCount > 0 {
				return fmt.Sprintf("HTTP 412：账号并发实例数已达上限（云端已有 %d 台运行中），请先释放闲置实例或浏览器 Notebook", activeCount)
			}
			return "HTTP 412：账号并发实例数已达上限，请先释放闲置实例或稍后重试"
		case 400:
			return fmt.Sprintf("HTTP 400：当前订阅等级或配额可能暂不支持 %s 该规格，建议切换机型或检查计算单元", accelerator)
		case 429, 502, 503, 504:
			return fmt.Sprintf("HTTP %d：%s 官方算力池当前繁忙或库存不足，已重试仍未分配，建议稍后重试或切换机型", tunnelHTTPStatus(postErr), accelerator)
		}
		return postErr.Error()
	}
	if outcomeHint != "" {
		return "Colab 返回 " + outcomeHint
	}
	return "可能算力池繁忙或配额不足"
}

func (m *serviceManager) finishRejectedAssign(token string, r ServiceRecord, accelerator string, postErr error, assignOutcome ...string) error {
	outcome, activeCount, _ := reconcilePendingOperation(token, &r, accelerator)
	explicitClientReject := postErr == nil || strings.Contains(postErr.Error(), "HTTP 4")
	outcomeHint := ""
	if len(assignOutcome) > 0 {
		outcomeHint = strings.TrimSpace(assignOutcome[0])
	}
	if outcome == "recovered" {
		if serviceRequiresDrive(r.ServiceType) {
			r.Message = "机器已唤醒，尚未部署；请连接 Drive 后部署并启动，或释放机器停止计费"
		} else {
			r.Message = "机器已唤醒，尚未部署；可直接部署并启动 " + serviceDisplayName(r.ServiceType) + "，或释放机器停止计费"
		}
		return m.put(r)
	}
	if outcome == "empty" || (outcome == "unconfirmed_empty_nbh" && explicitClientReject) {
		detail := formatAssignRejectDetail(accelerator, postErr, activeCount, outcomeHint)
		clearPendingOperation(&r, "")
		return m.fail(r, errors.New("Google Colab 当前未能分配 "+accelerator+" 实例（"+detail+"），未产生计费；可稍后重试或切换其他机型"))
	}
	r.State = "uncertain"
	if postErr != nil {
		return m.fail(r, errors.New(formatAssignRejectDetail(accelerator, postErr, activeCount, outcomeHint)))
	}
	if outcomeHint != "" {
		return m.fail(r, errors.New("申请未返回有效实例（Colab 返回 "+outcomeHint+"），已停止自动重试"))
	}
	return m.fail(r, errors.New("申请未返回有效实例，已停止自动重试"))
}

func (m *serviceManager) reconcileUncertain(r *ServiceRecord) error {
	if r.Runtime != "" || r.Operation == "" {
		return nil
	}
	if !r.PostSent {
		clearPendingOperation(r, "上次申请尚未提交到云端，已自动解除锁定")
		return nil
	}
	token, e := access()
	if e != nil {
		return e
	}
	acc, _ := machineType(r.Accelerator)
	outcome, _, re := reconcilePendingOperation(token, r, acc)
	switch outcome {
	case "recovered":
		r.Message = "已找回云端分配的机器，可继续部署或释放"
		return nil
	case "empty":
		clearPendingOperation(r, "已核对云端实例列表：上次申请未产生实例，已解除锁定，可重新选择机型或启动")
		return nil
	case "unconfirmed_empty_nbh", "has_other":
		r.Message = "云端仍有运行中实例，尚未匹配到上次申请；请前往“实例总览”核对"
		return nil
	default:
		return re
	}
}

type assignResponse struct {
	assignment
	Token   string `json:"token"`
	Outcome string `json:"outcome"`
}

var (
	assignRequestTimeout = 90 * time.Second
	assignMaxAttempts    = 3
	assignRetryDelays    = []time.Duration{6 * time.Second, 10 * time.Second}
	assignTotalPostLimit = 20
	allocRoundWaitScale  = time.Second
)

func assignHTTPClient() *http.Client {
	c := *httpClient
	if c.Timeout > 0 && c.Timeout < assignRequestTimeout {
		c.Timeout = assignRequestTimeout
	}
	return &c
}

func candidateAssignShapes(accelerator string) []string {
	switch strings.ToUpper(strings.TrimSpace(accelerator)) {
	case "L4":
		return []string{""}
	case "T4", "A100":
		return []string{"hm", ""}
	case "G4", "H100":
		return []string{"", "hm"}
	default:
		return []string{""}
	}
}

func tryAdoptNewCloudAssignmentInSet(token string, preExisting map[string]struct{}, allowed map[string]bool) (assignment, bool) {
	var v struct {
		Assignments []assignment `json:"assignments"`
	}
	if e := tunnelRequest(httpClient, tunnelBase, token, "GET", "assignments?authuser=0", "", &v); e != nil {
		return assignment{}, false
	}
	for _, a := range v.Assignments {
		if !endpointPattern.MatchString(a.Endpoint) {
			continue
		}
		if _, old := preExisting[a.Endpoint]; old {
			continue
		}
		acc := strings.ToUpper(strings.TrimSpace(a.Accelerator))
		if len(allowed) > 0 && acc != "" && !allowed[acc] {
			continue
		}
		return a, true
	}
	return assignment{}, false
}

func tryAdoptNewCloudAssignment(token, accelerator string, preExisting map[string]struct{}) (assignment, bool) {
	return tryAdoptNewCloudAssignmentInSet(token, preExisting, map[string]bool{strings.ToUpper(strings.TrimSpace(accelerator)): true})
}

func (m *serviceManager) waitAndReconcileAssign(token string, r *ServiceRecord, accelerator, shape string, status, attempt, maxAttempts int, preExisting map[string]struct{}) (assignment, bool) {
	delay := time.Second
	if len(assignRetryDelays) > 0 {
		idx := attempt - 1
		if idx < 0 {
			idx = 0
		}
		if idx >= len(assignRetryDelays) {
			idx = len(assignRetryDelays) - 1
		}
		delay = assignRetryDelays[idx]
	}
	secs := int(delay / time.Second)
	if secs < 1 {
		secs = 1
	}
	r.Message = fmt.Sprintf("Google Colab %s 算力池繁忙（HTTP %d），%d 秒后进行第 %d/%d 次申请...", accelerator, status, secs, attempt+1, maxAttempts)
	_ = m.put(*r)
	time.Sleep(delay)
	if ca, ce := assignChallengeWithShape(httpClient, tunnelBase, token, r.Operation, accelerator, shape); ce == nil && endpointPattern.MatchString(ca.Endpoint) {
		return ca.assignment, true
	}
	if na, ok := tryAdoptNewCloudAssignment(token, accelerator, preExisting); ok {
		return na, true
	}
	return assignment{}, false
}

func randomNotebookID() string {
	h := sha256.Sum256([]byte(random()))
	b := append([]byte(nil), h[:16]...)
	b[6] = (b[6] & 15) | 64
	b[8] = (b[8] & 63) | 128
	v := hex.EncodeToString(b)
	return v[:8] + "_" + v[8:12] + "_" + v[12:16] + "_" + v[16:20] + "_" + v[20:] + strings.Repeat(".", 8)
}
func assignPathWithShape(id, accelerator, shape string) string {
	if accelerator == "" {
		accelerator = "L4"
	}
	v := url.Values{"authuser": {"0"}, "nbh": {id}, "variant": {"GPU"}, "accelerator": {accelerator}}
	if shape != "" {
		v.Set("shape", shape)
	}
	return "assign?" + v.Encode()
}
func assignPath(id string, types ...string) string {
	accelerator := "L4"
	if len(types) > 0 && types[0] != "" {
		accelerator = types[0]
	}
	return assignPathWithShape(id, accelerator, "")
}
func assignChallengeWithShape(client *http.Client, base, token, id, accelerator, shape string) (assignResponse, error) {
	var a assignResponse
	e := tunnelRequest(client, base, token, "GET", assignPathWithShape(id, accelerator, shape), "", &a)
	return a, e
}
func assignChallenge(client *http.Client, base, token, id string, types ...string) (assignResponse, error) {
	accelerator := "L4"
	if len(types) > 0 && types[0] != "" {
		accelerator = types[0]
	}
	return assignChallengeWithShape(client, base, token, id, accelerator, "")
}

// A login change must not redirect an in-flight service operation to another account.
func (s *Studio) lockAccountChange() (func(), error) {
	if s.svc == nil {
		return func() {}, nil
	}
	if !s.svc.op.TryLock() {
		return nil, errors.New("服务正在申请、保存或释放，请等待当前操作完成后切换账号")
	}
	return s.svc.op.Unlock, nil
}

func machineType(value string) (string, error) {
	value = strings.ToUpper(strings.TrimSpace(value))
	if value == "" {
		value = "L4"
	}
	switch value {
	case "T4", "L4", "A100", "H100", "G4":
		return value, nil
	}
	return "", errors.New("请选择 T4、L4、A100、H100 或 G4 GPU")
}
func (m *serviceManager) setMachineType(value string, confirmed bool) error {
	r := normalizeRecord(m.get())
	if r.Runtime != "" || r.Operation != "" {
		return errors.New("机器已唤醒或申请结果待确认，不能切换类型；请先核对并释放原机器")
	}
	opt, e := validateServiceConfig(r.ServiceType, value, r.Variant, r.ContextLength)
	if e != nil {
		return e
	}
	old, _ := machineType(r.Accelerator)
	if r.Rule.Enabled && old != opt.Accelerator && !confirmed {
		return errors.New("请确认后续定时启动将使用新的计费 GPU 类型")
	}
	r.Accelerator = opt.Accelerator
	opt.LoopEnabled = r.LoopEnabled && variantSupportsLoop(r.ServiceType, opt.Variant)
	r.LoopEnabled = opt.LoopEnabled
	if r.ServicePresets == nil {
		r.ServicePresets = map[string]ServiceOption{}
	}
	r.ServicePresets[r.ServiceType] = opt
	r.Message = "机器类型已设为 " + opt.Accelerator + "，将在下次唤醒或启动时使用"
	return m.put(r)
}
func (m *serviceManager) setServiceConfig(input ServiceConfigInput) error {
	r := normalizeRecord(m.get())
	if r.Operation != "" || r.RemoteRoot != "" {
		return errors.New("服务已部署或申请结果待确认，不能切换服务；请先停止并释放原实例")
	}
	nextType := normalizeServiceType(input.ServiceType)
	if !validServiceType(nextType) {
		return errors.New("不支持的服务类型，请选择 toybox、glm53、qwen38、qwen4、inkling2、whisper、upscaler、h3image、qwenimage 或 zimage")
	}
	oldType := r.ServiceType
	presets := maps.Clone(r.ServicePresets)
	if presets == nil {
		presets = map[string]ServiceOption{}
	}
	oldOpt := ServiceOption{
		Accelerator:   r.Accelerator,
		Variant:       r.Variant,
		ContextLength: r.ContextLength,
		LoopEnabled:   r.LoopEnabled,
	}

	targetAcc := strings.TrimSpace(input.Accelerator)
	targetVar := strings.TrimSpace(input.Variant)
	targetCtx := input.ContextLength
	targetLoop := r.LoopEnabled
	allocatedOnly := r.Runtime != "" && r.RemoteRoot == ""
	if allocatedOnly {
		if targetAcc != "" && !strings.EqualFold(targetAcc, r.Accelerator) {
			return errors.New("机器已唤醒，不能更换 GPU；但可自由绑定兼容 " + r.Accelerator + " 的服务")
		}
		targetAcc = r.Accelerator
	}
	if nextType != oldType {
		preset, hasPreset := presets[nextType]
		if hasPreset {
			if _, perr := validateServiceConfig(nextType, preset.Accelerator, preset.Variant, preset.ContextLength); perr != nil {
				delete(presets, nextType)
				hasPreset = false
			}
		}
		def := defaultServiceOption(nextType)
		if !allocatedOnly && targetAcc == "" {
			if hasPreset && preset.Accelerator != "" {
				targetAcc = preset.Accelerator
			} else {
				targetAcc = def.Accelerator
			}
		}
		if targetVar == "" {
			if hasPreset && preset.Variant != "" {
				targetVar = preset.Variant
			} else {
				targetVar = def.Variant
			}
		}
		if targetCtx == 0 {
			if hasPreset && preset.ContextLength != 0 {
				targetCtx = preset.ContextLength
			} else {
				targetCtx = def.ContextLength
			}
		}
		if input.LoopEnabled != nil {
			targetLoop = *input.LoopEnabled
		} else if hasPreset {
			targetLoop = preset.LoopEnabled
		} else {
			targetLoop = def.LoopEnabled
		}
	} else {
		if targetAcc == "" {
			targetAcc = r.Accelerator
		}
		if targetVar == "" {
			targetVar = r.Variant
		}
		if targetCtx == 0 {
			targetCtx = r.ContextLength
		}
		if input.LoopEnabled != nil {
			targetLoop = *input.LoopEnabled
		}
	}

	opt, e := validateServiceConfig(nextType, targetAcc, targetVar, targetCtx)
	if e != nil && allocatedOnly && strings.TrimSpace(input.Variant) == "" && input.ContextLength == 0 {
		if fallback, ok := bestOptionForGPU(nextType, r.Accelerator); ok {
			opt, e = fallback, nil
		}
	}
	if e != nil {
		return e
	}
	if !variantSupportsLoop(nextType, opt.Variant) {
		targetLoop = false
	}
	opt.LoopEnabled = targetLoop
	if r.Rule.Enabled && (oldType != nextType || r.Accelerator != opt.Accelerator) && !input.Confirmed {
		return errors.New("请确认后续定时启动将使用新的服务与计费 GPU 配置")
	}
	if _, oldErr := validateServiceConfig(oldType, oldOpt.Accelerator, oldOpt.Variant, oldOpt.ContextLength); oldErr == nil {
		if !variantSupportsLoop(oldType, oldOpt.Variant) {
			oldOpt.LoopEnabled = false
		}
		presets[oldType] = oldOpt
	}
	presets[nextType] = opt
	r.ServicePresets = presets
	if nextType != oldType {
		r.StartupPhase = ""
		r.StartupError = ""
		r.StartupLog = ""
	}
	r.ServiceType = nextType
	r.Accelerator = opt.Accelerator
	r.Variant = opt.Variant
	r.ContextLength = opt.ContextLength
	r.LoopEnabled = opt.LoopEnabled
	if allocatedOnly {
		r.Message = "已将当前 " + opt.Accelerator + " 实例绑定为 " + serviceDisplayName(nextType) + "，点击「部署并启动」开始安装"
	} else {
		r.Message = "已切换为 " + serviceDisplayName(nextType) + "（" + opt.Accelerator + "），将在下次唤醒或启动时使用"
	}
	return m.put(r)
}
func (s *Studio) SaveAllocationPolicy(policy AllocationPolicy) error {
	m := s.services()
	if m.err != nil {
		return m.err
	}
	if !m.op.TryLock() {
		return errors.New("服务操作正在进行，暂不能修改申请策略")
	}
	defer m.op.Unlock()
	r := normalizeRecord(m.get())
	if r.Runtime != "" || r.Operation != "" {
		return errors.New("机器已唤醒或正在申请，不能修改申请策略；请先完成或释放实例")
	}
	norm, e := validateAllocationPolicy(policy)
	if e != nil {
		return e
	}
	r.AllocPolicy = norm
	if norm.Preset == "single" && norm.MaxRounds <= 1 {
		r.Message = "申请策略已设为：仅申请当前所选单卡（" + r.Accelerator + "）"
	} else {
		r.Message = fmt.Sprintf("申请策略已设为：%s（最多 %d 轮，每轮间隔 %d 秒，自动跳过已占型号与无资格卡）", allocationPresetLabel(norm.Preset), norm.MaxRounds, norm.IntervalSec)
	}
	return m.put(r)
}

func (s *Studio) SaveServiceGuard(guard ServiceGuard) error {
	m := s.services()
	if m.err != nil {
		return m.err
	}
	if !m.op.TryLock() {
		return errors.New("服务操作正在进行，暂不能修改费用保险丝")
	}
	defer m.op.Unlock()
	norm, e := validateServiceGuard(guard)
	if e != nil {
		return e
	}
	r := normalizeRecord(m.get())
	r.Guard = norm
	if !norm.IdleStopEnabled && !norm.MaxRuntimeEnabled {
		r.Message = "自动回收保险丝已关闭；实例将保持常驻保活直到手动释放或 Colab 原生时限"
	} else {
		var parts []string
		if norm.IdleStopEnabled {
			parts = append(parts, fmt.Sprintf("连续空闲 %d 分钟自动释放", norm.IdleStopMinutes))
		}
		if norm.MaxRuntimeEnabled {
			parts = append(parts, fmt.Sprintf("单次满 %d 小时自动释放", norm.MaxRuntimeHours))
		}
		r.Message = "费用保险丝已保存：" + strings.Join(parts, "；")
	}
	return m.put(r)
}
func (s *Studio) SaveServiceConfig(input ServiceConfigInput) error {
	m := s.services()
	if m.err != nil {
		return m.err
	}
	if !m.op.TryLock() {
		return errors.New("服务操作正在进行，暂不能修改服务配置")
	}
	defer m.op.Unlock()
	return m.setServiceConfig(input)
}
func (s *Studio) SaveMachineType(value string, confirmed bool) error {
	m := s.services()
	if m.err != nil {
		return m.err
	}
	if !m.op.TryLock() {
		return errors.New("服务操作正在进行，暂不能切换机器类型")
	}
	defer m.op.Unlock()
	return m.setMachineType(value, confirmed)
}

// The challenge uses a string variant (GPU); the assignment uses its integer enum.
func (a *assignResponse) UnmarshalJSON(data []byte) error {
	var v struct {
		Endpoint    string          `json:"endpoint"`
		Token       string          `json:"token"`
		Accelerator string          `json:"accelerator"`
		Acc         string          `json:"acc"`
		Outcome     json.RawMessage `json:"outcome"`
		Variant     json.RawMessage `json:"variant"`
		Proxy       runtimeProxy    `json:"runtimeProxyInfo"`
	}
	if e := json.Unmarshal(data, &v); e != nil {
		return e
	}
	variant := 0
	if len(v.Variant) > 0 && string(v.Variant) != "null" {
		if e := json.Unmarshal(v.Variant, &variant); e != nil {
			var label string
			if json.Unmarshal(v.Variant, &label) != nil {
				return errors.New("invalid assignment variant")
			}
			switch strings.ToUpper(strings.TrimSpace(label)) {
			case "GPU", "VARIANT_GPU":
				variant = 1
			case "TPU", "VARIANT_TPU":
				variant = 2
			default:
				variant = 0
			}
		}
	}
	outcome := ""
	if len(v.Outcome) > 0 && string(v.Outcome) != "null" {
		if json.Unmarshal(v.Outcome, &outcome) != nil {
			var code int
			if json.Unmarshal(v.Outcome, &code) == nil && code != 0 {
				outcome = "outcome=" + strconv.Itoa(code)
			}
		}
	}
	a.Endpoint = v.Endpoint
	a.Token = v.Token
	a.Outcome = strings.TrimSpace(outcome)
	a.Accelerator = v.Accelerator
	if a.Accelerator == "" {
		a.Accelerator = v.Acc
	}
	a.Variant = variant
	a.Proxy.URL = v.Proxy.URL
	a.Proxy.Token = v.Proxy.Token
	return nil
}

// Startup diagnostics exist before a remote directory or supervisor exists.
func (m *serviceManager) startStep(r *ServiceRecord, phase, text string) error {
	r.StartupPhase = phase
	r.StartupError = ""
	r.Message = text
	r.StartupLog = boundedStartupLog(r.StartupLog, text)
	return m.put(*r)
}
func boundedStartupLog(prior, text string) string {
	text = redactLog(text)
	if len(text) > 1600 {
		text = text[:1600]
	}
	lines := strings.Split(strings.TrimSpace(prior), "\n")
	if prior == "" {
		lines = nil
	}
	lines = append(lines, time.Now().Format("15:04:05")+" "+text)
	if len(lines) > 100 {
		lines = lines[len(lines)-100:]
	}
	return strings.Join(lines, "\n")
}
func (m *serviceManager) startFailure(err error) {
	r := m.get()
	message := redactLog(err.Error())
	if r.StartupPhase == "failed" && r.StartupError == message {
		return
	}
	r.StartupPhase = "failed"
	r.StartupError = message
	r.StartupLog = boundedStartupLog(r.StartupLog, "启动失败："+message)
	r.Message = "启动失败：" + message
	_ = m.put(r)
}
