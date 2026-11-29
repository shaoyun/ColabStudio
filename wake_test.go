package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func wakeFixture(t *testing.T, transport serviceRoundTrip) *serviceManager {
	t.Helper()
	oldStore, oldHTTP := store, httpClient
	oldDelays := assignRetryDelays
	oldQuotaWait, oldQuotaPoll := unassignQuotaWait, unassignQuotaPoll
	oldRoundScale, oldPostLimit := allocRoundWaitScale, assignTotalPostLimit
	assignRetryDelays = []time.Duration{time.Millisecond, time.Millisecond}
	unassignQuotaWait = 25 * time.Millisecond
	unassignQuotaPoll = 2 * time.Millisecond
	allocRoundWaitScale = time.Millisecond
	t.Cleanup(func() {
		store = oldStore
		httpClient = oldHTTP
		assignRetryDelays = oldDelays
		unassignQuotaWait = oldQuotaWait
		unassignQuotaPoll = oldQuotaPoll
		allocRoundWaitScale = oldRoundScale
		assignTotalPostLimit = oldPostLimit
	})
	store = newCredentialVault(filepath.Join(t.TempDir(), "vault"), &countingKeyStore{})
	token, _ := json.Marshal(Token{Access: "test-access", Until: time.Now().Add(time.Hour)})
	profile, _ := json.Marshal(cachedProfile{Binding: credentialBinding([]byte("test-refresh")), Fetched: time.Now(), Profile: AccountProfile{Email: "test@example.com"}})
	for k, v := range map[string][]byte{"access-token": token, "refresh-token": []byte("test-refresh"), "account-profile": profile} {
		if e := store.Set(k, v); e != nil {
			t.Fatal(e)
		}
	}
	httpClient = &http.Client{Transport: transport}
	return &serviceManager{studio: &Studio{}, path: filepath.Join(t.TempDir(), "service.json"), record: ServiceRecord{State: "stopped"}}
}
func wakeResponse(body string) *http.Response {
	return &http.Response{StatusCode: 200, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body))}
}
func TestWakeWithoutDriveAndReuseExistingMachine(t *testing.T) {
	posts := 0
	endpoint := ""
	notebook := ""
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			if endpoint == "" {
				return wakeResponse(`{"assignments":[]}`), nil
			}
			return wakeResponse(`{"assignments":[{"endpoint":"owned-machine","runtimeProxyInfo":{"url":"https://owned.r.colab.dev","token":"proxy-token"}}]}`), nil
		case strings.HasSuffix(r.URL.Path, "assign"):
			if r.URL.Query().Get("accelerator") != "L4" {
				t.Fatal("unexpected GPU")
			}
			if notebook == "" {
				notebook = r.URL.Query().Get("nbh")
			}
			if notebook != r.URL.Query().Get("nbh") {
				t.Fatal("notebook hash changed")
			}
			if r.Method == "GET" {
				return wakeResponse(`{"token":"challenge"}`), nil
			}
			if r.Header.Get("X-Goog-Colab-Token") != "challenge" {
				t.Fatal("missing challenge")
			}
			posts++
			endpoint = "owned-machine"
			return wakeResponse(`{"endpoint":"owned-machine","variant":1,"accelerator":"L4"}`), nil
		default:
			t.Errorf("waking unexpectedly called %s", r.URL.Host+r.URL.Path)
			return nil, errors.New("unexpected request")
		}
	})
	if e := m.wake(false); e != nil {
		t.Fatal(e)
	}
	r := m.get()
	if r.State != "allocated" || r.Runtime == "" || r.RemoteRoot != "" || posts != 1 {
		t.Fatalf("not allocated: %+v posts=%d", r, posts)
	}
	if e := m.wake(false); e != nil {
		t.Fatal(e)
	}
	if posts != 1 {
		t.Fatal("second wake allocated another VM")
	}
	if e := m.start(false); e == nil || !strings.Contains(e.Error(), "Drive") {
		t.Fatal("deployment should request Drive after waking")
	}
	if m.get().Runtime != r.Runtime {
		t.Fatal("Drive failure lost VM record")
	}
}
func TestLostAllocationResponseNeverPostsAgain(t *testing.T) {
	posts := 0
	notebook := ""
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		if strings.HasSuffix(r.URL.Path, "assignments") {
			return wakeResponse(`{"assignments":[]}`), nil
		}
		if r.Method == "POST" {
			posts++
			return nil, errors.New("connection lost after server accepted request")
		}
		id := r.URL.Query().Get("nbh")
		if notebook == "" {
			notebook = id
		}
		if id != notebook {
			t.Fatal("new allocation id after ambiguous response")
		}
		return wakeResponse(`{"token":"challenge"}`), nil
	})
	if m.wake(false) == nil {
		t.Fatal("expected ambiguous allocation")
	}
	if m.get().State != "uncertain" {
		t.Fatal(m.get().State)
	}
	if m.wake(false) == nil {
		t.Fatal("must keep blocking ambiguous retry")
	}
	if posts != 1 {
		t.Fatalf("allocation posted %d times", posts)
	}
}
func TestEmptyWokenMachineReleasesWithoutDriveOrSupervisor(t *testing.T) {
	released := false
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[{"endpoint":"empty-machine","runtimeProxyInfo":{"url":"https://owned.r.colab.dev","token":"proxy-token"}}]}`), nil
		case strings.Contains(r.URL.Path, "unassign/"):
			if r.Method == "GET" {
				return wakeResponse(`{"token":"challenge"}`), nil
			}
			released = true
			return wakeResponse(`{}`), nil
		default:
			return nil, fmt.Errorf("empty VM must not call backup/kernel: %s", r.URL.Path)
		}
	})
	r := ServiceRecord{ID: "owned", Account: "test@example.com", Binding: accountBinding("test@example.com"), Runtime: mapAssignment(assignment{Endpoint: "empty-machine"}).Name, State: "allocated"}
	if e := m.finishStop(&r); e != nil {
		t.Fatal(e)
	}
	if !released || r.Runtime != "" || r.State != "stopped" {
		t.Fatal("empty machine was not released")
	}
}

func TestStartDeploysWokenMachineBeforeCheckingSupervisor(t *testing.T) {
	kernelRequested := false
	stateRequested := false
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[{"endpoint":"woken","runtimeProxyInfo":{"url":"https://owned.r.colab.dev","token":"proxy-token"}}]}`), nil
		case r.URL.Host == "www.googleapis.com":
			return wakeResponse(`{"files":[]}`), nil
		case strings.HasSuffix(r.URL.Path, "api/kernels") && r.Method == "POST":
			kernelRequested = true
			return nil, errors.New("intentional stop before remote execution")
		case strings.HasSuffix(r.URL.Path, "state.json"):
			stateRequested = true
			return nil, errors.New("supervisor not installed")
		default:
			return nil, fmt.Errorf("unexpected request %s", r.URL.Path)
		}
	})
	if e := persistDrive(driveGrant{Email: "test@example.com", Refresh: "drive-refresh", Token: Token{Access: "drive-access", Until: time.Now().Add(time.Hour)}}); e != nil {
		t.Fatal(e)
	}
	m.record = ServiceRecord{ID: "owned", Account: "test@example.com", Binding: accountBinding("test@example.com"), Runtime: mapAssignment(assignment{Endpoint: "woken"}).Name, State: "allocated"}
	if m.start(false) == nil {
		t.Fatal("expected intentional fixture stop")
	}
	if !kernelRequested || stateRequested {
		t.Fatalf("deployment blocked by missing supervisor: kernel=%v state=%v", kernelRequested, stateRequested)
	}
}

func TestRetryCannotBypassDriveGate(t *testing.T) {
	requests := 0
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		requests++
		return nil, fmt.Errorf("retry without Drive must not execute: %s", r.URL.Path)
	})
	m.record = ServiceRecord{ID: "owned", Account: "test@example.com", Binding: accountBinding("test@example.com"), Runtime: mapAssignment(assignment{Endpoint: "woken"}).Name, State: "allocated"}
	m.studio.svc = m
	m.studio.svcOnce.Do(func() {})
	if e := m.studio.RetryToybox(true); e != nil {
		t.Fatal(e)
	}
	m.op.Lock()
	defer m.op.Unlock()
	if requests != 0 || !strings.Contains(m.get().Message, "Drive") {
		t.Fatalf("retry bypassed Drive: requests=%d message=%s", requests, m.get().Message)
	}
}

func TestRejectedAssignDoesNotLockOperation(t *testing.T) {
	for _, tc := range []struct {
		name        string
		gpu         string
		postStatus  int
		postBody    string
		assignments string
	}{
		{
			name:        "http_200_empty_endpoint",
			gpu:         "A100",
			postStatus:  200,
			postBody:    `{}`,
			assignments: `{"assignments":[]}`,
		},
		{
			name:        "http_503_capacity_empty",
			gpu:         "A100",
			postStatus:  503,
			postBody:    `unavailable`,
			assignments: `{"assignments":[]}`,
		},
		{
			name:        "http_412_with_unrelated_browser_vm",
			gpu:         "H100",
			postStatus:  412,
			postBody:    `too many assignments`,
			assignments: `{"assignments":[{"endpoint":"browser-vm","runtimeProxyInfo":{"url":"https://other.r.colab.dev","token":"other-tok"}}]}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
				switch {
				case strings.HasSuffix(r.URL.Path, "assignments"):
					return wakeResponse(tc.assignments), nil
				case strings.Contains(r.URL.Path, "api/contents/"):
					resp := wakeResponse(`{}`)
					resp.StatusCode = 404
					return resp, nil
				case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
					return wakeResponse(`{"token":"challenge"}`), nil
				case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
					resp := wakeResponse(tc.postBody)
					resp.StatusCode = tc.postStatus
					return resp, nil
				default:
					return nil, fmt.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
				}
			})
			if e := m.setMachineType(tc.gpu, true); e != nil {
				t.Fatal(e)
			}
			err := m.wake(false)
			if err == nil {
				t.Fatal("expected wake error when allocation rejected")
			}
			got := m.get()
			if got.Operation != "" || got.PostSent || got.State != "stopped" {
				t.Fatalf("rejected assign leaked pending lock: op=%q postSent=%v state=%q err=%v", got.Operation, got.PostSent, got.State, err)
			}
			if e := m.setMachineType("L4", true); e != nil {
				t.Fatalf("failed to switch machine type after rejected assign: %v", e)
			}
		})
	}
}

func TestRefreshServiceReconcilesUncertainOperation(t *testing.T) {
	t.Run("clears_when_cloud_has_no_instances", func(t *testing.T) {
		m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
			switch {
			case strings.HasSuffix(r.URL.Path, "assign"):
				return wakeResponse(`{"token":"challenge"}`), nil
			case strings.HasSuffix(r.URL.Path, "assignments"):
				return wakeResponse(`{"assignments":[]}`), nil
			default:
				return nil, fmt.Errorf("unexpected request %s", r.URL.Path)
			}
		})
		m.record = ServiceRecord{
			ID:           "owned",
			Account:      "test@example.com",
			Binding:      accountBinding("test@example.com"),
			Accelerator:  "A100",
			Operation:    "stuck-op",
			PostSent:     true,
			State:        "uncertain",
			StartupPhase: "failed",
			StartupError: "上次申请结果尚未确认，已阻止再次创建；请先核对实例列表",
		}
		m.studio.svc = m
		m.studio.svcOnce.Do(func() {})
		if e := m.studio.RefreshService(); e != nil {
			t.Fatal(e)
		}
		got := m.get()
		if got.Operation != "" || got.PostSent || got.State != "stopped" || got.StartupError != "" {
			t.Fatalf("expected RefreshService to unlock uncertain state, got %+v", got)
		}
		if e := m.setMachineType("L4", true); e != nil {
			t.Fatalf("expected machine type to unlock after reconcile: %v", e)
		}
	})

	t.Run("recovers_runtime_if_operation_allocated", func(t *testing.T) {
		m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
			if strings.HasSuffix(r.URL.Path, "assign") {
				return wakeResponse(`{"endpoint":"recovered-vm","variant":1,"accelerator":"A100"}`), nil
			}
			return nil, fmt.Errorf("unexpected request %s", r.URL.Path)
		})
		m.record = ServiceRecord{
			ID:          "owned",
			Account:     "test@example.com",
			Binding:     accountBinding("test@example.com"),
			Accelerator: "A100",
			Operation:   "stuck-op",
			PostSent:    true,
			State:       "uncertain",
		}
		m.studio.svc = m
		m.studio.svcOnce.Do(func() {})
		if e := m.studio.RefreshService(); e != nil {
			t.Fatal(e)
		}
		got := m.get()
		if got.Runtime == "" || got.Operation != "" || got.PostSent || got.State != "allocated" {
			t.Fatalf("expected RefreshService to adopt recovered runtime, got %+v", got)
		}
	})

	t.Run("runtimes_empty_list_clears_uncertain_operation", func(t *testing.T) {
		m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
			if strings.HasSuffix(r.URL.Path, "assignments") {
				return wakeResponse(`{"assignments":[]}`), nil
			}
			return nil, fmt.Errorf("unexpected request %s", r.URL.Path)
		})
		m.record = ServiceRecord{
			ID:          "owned",
			Account:     "test@example.com",
			Binding:     accountBinding("test@example.com"),
			Accelerator: "L4",
			Operation:   "stuck-op",
			PostSent:    true,
			State:       "uncertain",
		}
		m.studio.compatible = true
		m.studio.svc = m
		m.studio.svcOnce.Do(func() {})
		rows, e := m.studio.Runtimes()
		if e != nil || len(rows) != 0 {
			t.Fatalf("unexpected Runtimes result: rows=%v err=%v", rows, e)
		}
		got := m.get()
		if got.Operation != "" || got.PostSent || got.State != "stopped" {
			t.Fatalf("expected Runtimes() empty check to unlock uncertain state, got %+v", got)
		}
	})
}

func TestAssignInterruptedAdoptsAllocatedInstanceWithoutDuplicatePost(t *testing.T) {
	posts := 0
	gets := 0
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[]}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
			gets++
			if gets == 1 {
				return wakeResponse(`{"token":"challenge"}`), nil
			}
			return wakeResponse(`{"endpoint":"allocated-after-timeout","variant":"VARIANT_GPU","accelerator":"A100"}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
			posts++
			return nil, context.DeadlineExceeded
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	m.record.Accelerator = "A100"
	if e := m.wake(false); e != nil {
		t.Fatalf("expected wake to adopt allocated runtime after timeout, got err=%v", e)
	}
	got := m.get()
	if posts != 1 || gets != 2 || got.State != "allocated" || got.Runtime == "" {
		t.Fatalf("unexpected wake recovery: posts=%d gets=%d record=%+v", posts, gets, got)
	}
}

func TestAssignInterruptedSurfacesTimeoutReasonOnUncertain(t *testing.T) {
	posts := 0
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[]}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
			return wakeResponse(`{"token":"challenge"}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
			posts++
			return nil, context.DeadlineExceeded
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	e := m.wake(false)
	if e == nil {
		t.Fatal("expected wake to fail into uncertain state")
	}
	if !strings.Contains(e.Error(), "申请返回中断") || !strings.Contains(e.Error(), "超时") {
		t.Fatalf("expected error to surface timeout cause, got %q", e.Error())
	}
	if posts != 1 || m.get().State != "uncertain" {
		t.Fatalf("unexpected state: posts=%d state=%q", posts, m.get().State)
	}
	oldClient := httpClient
	httpClient = &http.Client{Timeout: 30 * time.Second}
	t.Cleanup(func() { httpClient = oldClient })
	if got := assignHTTPClient().Timeout; got < 90*time.Second {
		t.Fatalf("assignHTTPClient().Timeout = %v, want >= 90s", got)
	}
}

func TestA100ShapeFallbackFromHighRAMToStandardOn400(t *testing.T) {
	var seenShapes []string
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[]}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
			return wakeResponse(`{"token":"challenge"}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
			shape := r.URL.Query().Get("shape")
			seenShapes = append(seenShapes, shape)
			if shape == "hm" {
				resp := wakeResponse(`bad shape`)
				resp.StatusCode = 400
				return resp, nil
			}
			return wakeResponse(`{"endpoint":"a100-std-vm","variant":1,"accelerator":"A100"}`), nil
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	m.record.Accelerator = "A100"
	if e := m.wake(false); e != nil {
		t.Fatalf("expected A100 fallback to succeed, got %v", e)
	}
	if len(seenShapes) != 2 || seenShapes[0] != "hm" || seenShapes[1] != "" || m.get().State != "allocated" {
		t.Fatalf("unexpected fallback shapes=%v state=%+v", seenShapes, m.get())
	}
}

func TestG4ShapeFallbackToHighRAMOn503(t *testing.T) {
	var seenShapes []string
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[]}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
			return wakeResponse(`{"token":"challenge"}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
			shape := r.URL.Query().Get("shape")
			seenShapes = append(seenShapes, shape)
			if shape == "" {
				resp := wakeResponse(`pool busy`)
				resp.StatusCode = 503
				return resp, nil
			}
			return wakeResponse(`{"endpoint":"g4-hm-vm","variant":1,"accelerator":"G4"}`), nil
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	m.record.Accelerator = "G4"
	if e := m.wake(false); e != nil {
		t.Fatalf("expected G4 503 retry on shape=hm to succeed, got %v", e)
	}
	if len(seenShapes) != 2 || seenShapes[0] != "" || seenShapes[1] != "hm" || m.get().State != "allocated" {
		t.Fatalf("unexpected G4 shapes=%v state=%+v", seenShapes, m.get())
	}
}

func TestAssignDiffAdoptsNewCloudInstanceExcludingPreExisting(t *testing.T) {
	posts := 0
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			if posts == 0 {
				return wakeResponse(`{"assignments":[{"endpoint":"browser-a100-old","variant":1,"accelerator":"A100","runtimeProxyInfo":{"url":"https://old.r.colab.dev","token":"tok-old"}}]}`), nil
			}
			return wakeResponse(`{"assignments":[{"endpoint":"browser-a100-old","variant":1,"accelerator":"A100","runtimeProxyInfo":{"url":"https://old.r.colab.dev","token":"tok-old"}},{"endpoint":"new-a100-vm","variant":1,"accelerator":"A100","runtimeProxyInfo":{"url":"https://new.r.colab.dev","token":"tok-new"}}]}`), nil
		case strings.Contains(r.URL.Path, "api/contents/"):
			resp := wakeResponse(`{}`)
			resp.StatusCode = 404
			return resp, nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
			return wakeResponse(`{"token":"challenge"}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
			posts++
			return nil, context.DeadlineExceeded
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	m.record.Accelerator = "A100"
	if e := m.wake(false); e != nil {
		t.Fatalf("expected wake to adopt new cloud instance via assignments diff, got %v", e)
	}
	got := m.get()
	ep, err := decodeEndpoint(got.Runtime)
	if err != nil || ep != "new-a100-vm" || got.State != "allocated" || posts != 1 {
		t.Fatalf("unexpected diff adoption: ep=%q err=%v posts=%d state=%+v", ep, err, posts, got)
	}
}

func TestAssignErrorClassification412And503(t *testing.T) {
	t.Run("http_412_reports_concurrency_limit", func(t *testing.T) {
		m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
			switch {
			case strings.HasSuffix(r.URL.Path, "assignments"):
				return wakeResponse(`{"assignments":[{"endpoint":"browser-1","variant":1,"accelerator":"L4","runtimeProxyInfo":{"url":"https://b1.r.colab.dev","token":"t1"}}]}`), nil
			case strings.Contains(r.URL.Path, "api/contents/"):
				resp := wakeResponse(`{}`)
				resp.StatusCode = 404
				return resp, nil
			case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
				return wakeResponse(`{"token":"challenge"}`), nil
			case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
				resp := wakeResponse(`too many assignments`)
				resp.StatusCode = 412
				return resp, nil
			default:
				return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
			}
		})
		m.record.Accelerator = "H100"
		err := m.wake(false)
		if err == nil || !strings.Contains(err.Error(), "并发实例数已达上限") || !strings.Contains(err.Error(), "1 台运行中") {
			t.Fatalf("expected clear 412 concurrency message, got %v", err)
		}
	})

	t.Run("http_503_exhausts_retries_with_pool_message", func(t *testing.T) {
		posts := 0
		m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
			switch {
			case strings.HasSuffix(r.URL.Path, "assignments"):
				return wakeResponse(`{"assignments":[]}`), nil
			case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
				return wakeResponse(`{"token":"challenge"}`), nil
			case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
				posts++
				resp := wakeResponse(`unavailable`)
				resp.StatusCode = 503
				return resp, nil
			default:
				return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
			}
		})
		m.record.Accelerator = "A100"
		err := m.wake(false)
		if err == nil || !strings.Contains(err.Error(), "算力池当前繁忙") || posts != 3 || m.get().State != "stopped" {
			t.Fatalf("unexpected 503 retry exhaustion: posts=%d state=%q err=%v", posts, m.get().State, err)
		}
	})
}

func TestAllocationPolicyValidationBounds(t *testing.T) {
	_, _, m, _ := setupIsolatedTestEnv(t, "tok-pol-bounds-1234", nil)
	m.studio.svc = m
	m.studio.svcOnce.Do(func() {})

	if err := m.studio.SaveAllocationPolicy(AllocationPolicy{Preset: "unknown", MaxRounds: 3, IntervalSec: 30}); err == nil {
		t.Fatal("expected unknown preset to fail")
	}
	if err := m.studio.SaveAllocationPolicy(AllocationPolicy{Preset: "l4_to_g4", MaxRounds: 11, IntervalSec: 30}); err == nil {
		t.Fatal("expected MaxRounds > 10 to fail")
	}
	if err := m.studio.SaveAllocationPolicy(AllocationPolicy{Preset: "l4_to_g4", MaxRounds: 3, IntervalSec: 10}); err == nil {
		t.Fatal("expected IntervalSec < 15 to fail")
	}
	if err := m.studio.SaveAllocationPolicy(AllocationPolicy{Preset: "l4_to_g4", MaxRounds: 4, IntervalSec: 20}); err != nil {
		t.Fatalf("valid policy failed: %v", err)
	}
	got := m.get().AllocPolicy
	if got.Preset != "l4_to_g4" || got.MaxRounds != 4 || got.IntervalSec != 20 {
		t.Fatalf("unexpected saved policy: %+v", got)
	}
}

func TestPolicyQueueSkipsOccupiedGPUAndBindsServiceAfterAlloc(t *testing.T) {
	var postAccels []string
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[{"endpoint":"user-browser-l4","variant":1,"accelerator":"L4","runtimeProxyInfo":{"url":"https://l4.r.colab.dev","token":"tok-l4"}}]}`), nil
		case strings.Contains(r.URL.Path, "api/contents/"):
			resp := wakeResponse(`{}`)
			resp.StatusCode = 404
			return resp, nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
			return wakeResponse(`{"token":"challenge"}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
			acc := r.URL.Query().Get("accelerator")
			postAccels = append(postAccels, acc)
			if acc == "A100" {
				resp := wakeResponse(`busy`)
				resp.StatusCode = 503
				return resp, nil
			}
			return wakeResponse(fmt.Sprintf(`{"endpoint":"won-%s","variant":1,"accelerator":%q}`, strings.ToLower(acc), acc)), nil
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	m.record.ServiceType = ServiceTypeGLM53
	m.record.Accelerator = "G4"
	m.record.AllocPolicy = AllocationPolicy{Preset: "l4_to_g4", MaxRounds: 2, IntervalSec: 20}
	if err := m.put(m.record); err != nil {
		t.Fatal(err)
	}
	if err := m.wake(false); err != nil {
		t.Fatalf("policy wake failed: %v", err)
	}
	got := m.get()
	if got.State != "allocated" || got.Accelerator != "H100" {
		t.Fatalf("expected allocated H100, got %+v", got)
	}
	// L4 occupied -> skipped; A100 tried on hm and standard shapes -> 503 -> H100 won immediately.
	for _, acc := range postAccels {
		if acc == "L4" {
			t.Fatalf("should skip occupied L4, saw %v", postAccels)
		}
	}
	// Allocated H100 must allow binding compatible Qwen3.8 or Inkling-2, while rejecting GLM-5.3 (G4-only) and GPU swap.
	if err := m.setServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen38, Accelerator: "L4"}); err == nil {
		t.Fatal("expected swapping GPU on allocated machine to fail")
	}
	if err := m.setServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeQwen38, Confirmed: true}); err != nil {
		t.Fatalf("expected binding Qwen3.8 onto allocated H100 to succeed, got %v", err)
	}
	if m.get().ServiceType != ServiceTypeQwen38 || m.get().Accelerator != "H100" {
		t.Fatalf("unexpected bound config: %+v", m.get())
	}
	if err := m.setServiceConfig(ServiceConfigInput{ServiceType: ServiceTypeGLM53, Confirmed: true}); err == nil {
		t.Fatal("expected binding G4-only GLM-5.3 onto allocated H100 to fail")
	}
}

func TestCancelWakeInterruptsPolicySleep(t *testing.T) {
	posts := 0
	secondAttempt := make(chan struct{})
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[]}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
			return wakeResponse(`{"token":"challenge"}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
			posts++
			if posts == 1 {
				close(secondAttempt)
			}
			resp := wakeResponse(`busy`)
			resp.StatusCode = 503
			return resp, nil
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	allocRoundWaitScale = time.Second
	m.studio.svc = m
	m.studio.svcOnce.Do(func() {})
	m.record.AllocPolicy = AllocationPolicy{Preset: "single", MaxRounds: 3, IntervalSec: 30}
	if err := m.put(m.record); err != nil {
		t.Fatal(err)
	}

	if err := m.studio.WakeToybox(true); err != nil {
		t.Fatal(err)
	}
	<-secondAttempt
	// Give the goroutine a brief moment to hit the 30s round sleep.
	time.Sleep(30 * time.Millisecond)
	if err := m.studio.CancelWake(); err != nil {
		t.Fatalf("CancelWake failed: %v", err)
	}
	m.op.Lock()
	m.op.Unlock()
	if got := m.get(); got.State != "stopped" || got.Operation != "" {
		t.Fatalf("expected cancelled wake to return stopped cleanly, got %+v", got)
	}
}

func TestPolicyCircuitBreakersPostLimitAndAuth403(t *testing.T) {
	t.Run("stops_at_total_post_limit", func(t *testing.T) {
		posts := 0
		m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
			switch {
			case strings.HasSuffix(r.URL.Path, "assignments"):
				return wakeResponse(`{"assignments":[]}`), nil
			case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
				return wakeResponse(`{"token":"challenge"}`), nil
			case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
				posts++
				resp := wakeResponse(`busy`)
				resp.StatusCode = 503
				return resp, nil
			default:
				return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
			}
		})
		assignTotalPostLimit = 3
		m.record.AllocPolicy = AllocationPolicy{Preset: "l4_to_g4", MaxRounds: 5, IntervalSec: 15}
		err := m.wake(false)
		if err == nil || !strings.Contains(err.Error(), "安全申请上限") || posts != 3 {
			t.Fatalf("expected post limit circuit breaker at 3, got posts=%d err=%v", posts, err)
		}
	})

	t.Run("aborts_immediately_on_403", func(t *testing.T) {
		posts := 0
		m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
			switch {
			case strings.HasSuffix(r.URL.Path, "assignments"):
				return wakeResponse(`{"assignments":[]}`), nil
			case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
				return wakeResponse(`{"token":"challenge"}`), nil
			case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
				posts++
				resp := wakeResponse(`forbidden`)
				resp.StatusCode = 403
				return resp, nil
			default:
				return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
			}
		})
		m.record.AllocPolicy = AllocationPolicy{Preset: "l4_to_g4", MaxRounds: 3, IntervalSec: 15}
		err := m.wake(false)
		if err == nil || !strings.Contains(err.Error(), "HTTP 403") || posts != 1 {
			t.Fatalf("expected immediate 403 abort, got posts=%d err=%v", posts, err)
		}
	})
}

func TestProPolicySkipsIneligible400GPUOnSubsequentRounds(t *testing.T) {
	round2PostAccels := []string{}
	posts := 0
	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.HasSuffix(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[]}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "GET":
			return wakeResponse(`{"token":"challenge"}`), nil
		case strings.HasSuffix(r.URL.Path, "assign") && r.Method == "POST":
			posts++
			acc := r.URL.Query().Get("accelerator")
			// Round 1: T4 tries hm & "" (400 twice -> blacklisted), then L4/A100/G4 each hit 503 once = 5 posts.
			if posts > 5 {
				round2PostAccels = append(round2PostAccels, acc)
				if acc == "L4" {
					return wakeResponse(`{"endpoint":"won-l4-r2","variant":1,"accelerator":"L4"}`), nil
				}
			}
			if acc == "T4" {
				resp := wakeResponse(`bad request for t4`)
				resp.StatusCode = 400
				return resp, nil
			}
			resp := wakeResponse(`busy`)
			resp.StatusCode = 503
			return resp, nil
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	m.record.AllocPolicy = AllocationPolicy{Preset: "t4_l4_a100_g4", MaxRounds: 2, IntervalSec: 15}
	if err := m.wake(false); err != nil {
		t.Fatalf("expected round 2 L4 win, got %v", err)
	}
	if m.get().Accelerator != "L4" || len(round2PostAccels) != 1 || round2PostAccels[0] != "L4" {
		t.Fatalf("expected T4(400) to be skipped in round 2 and L4 won immediately, round2=%v record=%+v", round2PostAccels, m.get())
	}
}

func TestServiceGuardIdleAndMaxRuntimeSwitches(t *testing.T) {
	_, _, m, _ := setupIsolatedTestEnv(t, "tok-guard-1234", nil)
	m.studio.svc = m
	m.studio.svcOnce.Do(func() {})

	if err := m.studio.SaveServiceGuard(ServiceGuard{IdleStopEnabled: true, IdleStopMinutes: 5}); err == nil {
		t.Fatal("expected IdleStopMinutes < 15 to fail")
	}
	if err := m.studio.SaveServiceGuard(ServiceGuard{MaxRuntimeEnabled: true, MaxRuntimeHours: 24}); err == nil {
		t.Fatal("expected MaxRuntimeHours > 12 to fail")
	}

	now := time.Now()
	baseRec := ServiceRecord{
		ID:           "g1",
		ServiceType:  ServiceTypeQwen38,
		Runtime:      "compat/Z3VhcmQ=",
		State:        "online",
		AllocatedAt:  now.Add(-48 * time.Hour),
		LastActiveAt: now.Add(-48 * time.Hour),
	}

	// Default guard disabled: keeps running forever (always-on keep-alive preserved).
	rOff := baseRec
	if evaluateGuardStop(&rOff, now) || rOff.StopRequested {
		t.Fatalf("expected disabled guard never to trigger stop: %+v", rOff)
	}

	// Idle stop enabled: does not trigger before threshold, triggers once threshold met.
	rIdle := baseRec
	rIdle.Guard = ServiceGuard{IdleStopEnabled: true, IdleStopMinutes: 30}
	rIdle.LastActiveAt = now.Add(-20 * time.Minute)
	if evaluateGuardStop(&rIdle, now) {
		t.Fatal("idle guard triggered too early")
	}
	rIdle.LastActiveAt = now.Add(-31 * time.Minute)
	if !evaluateGuardStop(&rIdle, now) || !rIdle.StopRequested {
		t.Fatal("expected idle guard to trigger stop after 31m idle")
	}

	// Max runtime fuse: triggers even if LastActiveAt is very recent.
	rMax := baseRec
	rMax.Guard = ServiceGuard{MaxRuntimeEnabled: true, MaxRuntimeHours: 4}
	rMax.AllocatedAt = now.Add(-4*time.Hour - time.Minute)
	rMax.LastActiveAt = now.Add(-time.Minute)
	if !evaluateGuardStop(&rMax, now) || !rMax.StopRequested {
		t.Fatal("expected max runtime fuse to trigger after 4h01m")
	}

	// Ticking tick() with guard enabled and uninstalled machine stops cleanly via releaseUninstalled.
	if err := m.studio.SaveServiceGuard(ServiceGuard{IdleStopEnabled: true, IdleStopMinutes: 30}); err != nil {
		t.Fatalf("SaveServiceGuard valid failed: %v", err)
	}
	if !m.get().Guard.IdleStopEnabled || m.get().Guard.IdleStopMinutes != 30 {
		t.Fatalf("unexpected persisted guard: %+v", m.get().Guard)
	}
}

func TestWakeWithPolicyRestoresAcceleratorOnFailureAndCancel(t *testing.T) {
	oldScale := allocRoundWaitScale
	allocRoundWaitScale = time.Millisecond
	t.Cleanup(func() { allocRoundWaitScale = oldScale })

	m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
		switch {
		case strings.Contains(r.URL.Path, "assignments"):
			return wakeResponse(`{"assignments":[]}`), nil
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "assign"):
			return wakeResponse(`{"token":"xsrf-tok"}`), nil
		case r.Method == http.MethodPost && strings.Contains(r.URL.Path, "assign"):
			resp := wakeResponse(`busy`)
			resp.StatusCode = 503
			return resp, nil
		default:
			return nil, fmt.Errorf("unexpected %s %s", r.Method, r.URL.Path)
		}
	})
	m.record.ServiceType = ServiceTypeToybox
	m.record.Accelerator = "L4"
	m.record.AllocPolicy = AllocationPolicy{Preset: "t4_l4_a100_g4", MaxRounds: 1, IntervalSec: 15}
	if err := m.wake(false); err == nil {
		t.Fatal("expected wake to fail when all GPUs 503")
	}
	if got := m.get().Accelerator; got != "L4" {
		t.Fatalf("expected original Accelerator L4 restored after failure, got %q", got)
	}

	// Cancel mid-sleep must also restore original Accelerator.
	ctx, cancel := context.WithCancel(context.Background())
	m.record.Accelerator = "L4"
	m.record.AllocPolicy = AllocationPolicy{Preset: "a100_to_g4", MaxRounds: 2, IntervalSec: 60}
	go func() {
		time.Sleep(15 * time.Millisecond)
		cancel()
	}()
	if err := m.wakeWithPolicy(ctx, false, m.record, "tok", m.record.AllocPolicy, map[string]struct{}{}, map[string]bool{}); err == nil {
		t.Fatal("expected cancelled wakeWithPolicy error")
	}
	if got := m.get().Accelerator; got != "L4" {
		t.Fatalf("expected original Accelerator L4 restored after cancel, got %q", got)
	}
}

func TestSetServiceConfigDoesNotPoisonPresetsAndRecoversFromStuckBoot(t *testing.T) {
	_, _, m, _ := setupIsolatedTestEnv(t, "tok-preset-1234", nil)
	m.studio.svc = m
	m.studio.svcOnce.Do(func() {})

	// Simulate Toybox having been allocated a T4 via multi-GPU policy.
	if err := m.put(ServiceRecord{
		ID:          "p1",
		ServiceType: ServiceTypeToybox,
		Accelerator: "T4",
		Runtime:     "compat/dDR0ZWQ=",
		State:       "allocated",
	}); err != nil {
		t.Fatal(err)
	}

	// Explicit incompatible variant under allocatedOnly must NOT silently fall back.
	if err := m.setServiceConfig(ServiceConfigInput{
		ServiceType:   ServiceTypeQwen38,
		Variant:       "bf16",
		ContextLength: 999999,
		Confirmed:     true,
	}); err == nil {
		t.Fatal("expected explicit incompatible variant/context on T4 to fail")
	}

	// Switch compatible service (whisper) on T4: must NOT save T4 into ServicePresets["toybox"].
	if err := m.setServiceConfig(ServiceConfigInput{
		ServiceType: ServiceTypeWhisper,
		Confirmed:   true,
	}); err != nil {
		t.Fatalf("switch to whisper on T4: %v", err)
	}
	if _, poisoned := m.get().ServicePresets[ServiceTypeToybox]; poisoned {
		t.Fatalf("incompatible T4 poisoned toybox preset: %+v", m.get().ServicePresets[ServiceTypeToybox])
	}

	// Release machine, then switch back to Toybox cleanly with empty accelerator.
	cur := m.get()
	clearRuntimeState(&cur)
	cur.State = "stopped"
	if err := m.put(cur); err != nil {
		t.Fatal(err)
	}
	if err := m.setServiceConfig(ServiceConfigInput{
		ServiceType: ServiceTypeToybox,
		Confirmed:   true,
	}); err != nil {
		t.Fatalf("switch back to toybox after release failed: %v", err)
	}
	if m.get().ServiceType != ServiceTypeToybox || m.get().Accelerator != "L4" {
		t.Fatalf("unexpected toybox restored config: %+v", m.get())
	}

	// Stuck allocating/installing/starting with Runtime=="" && Operation=="" must auto-reset on RefreshService.
	cur = m.get()
	cur.State = "allocating"
	if err := m.put(cur); err != nil {
		t.Fatal(err)
	}
	if err := m.studio.RefreshService(); err != nil {
		t.Fatalf("RefreshService on stuck allocating: %v", err)
	}
	if m.get().State != "stopped" {
		t.Fatalf("expected stuck allocating to reset to stopped, got %q", m.get().State)
	}
}
