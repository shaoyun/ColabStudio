package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

func TestMachineTypeDefaultValidationAndLock(t *testing.T) {
	if v, e := machineType(""); e != nil || v != "L4" {
		t.Fatal(v, e)
	}
	m := wakeFixture(t, func(*http.Request) (*http.Response, error) {
		t.Fatal("saving type must not contact cloud")
		return nil, nil
	})
	if e := m.setMachineType("A100", false); e != nil {
		t.Fatal(e)
	}
	if m.get().Accelerator != "A100" {
		t.Fatal("type not persisted")
	}
	if e := m.setMachineType("T4", false); e == nil {
		t.Fatal("unsupported type accepted")
	}
	r := m.get()
	r.Operation = "pending"
	m.record = r
	if e := m.setMachineType("L4", true); e == nil {
		t.Fatal("changed uncertain allocation")
	}
	r.Operation = ""
	r.Runtime = "compat/owned"
	m.record = r
	if e := m.setMachineType("L4", true); e == nil {
		t.Fatal("changed allocated VM")
	}
	r.Runtime = ""
	r.Rule.Enabled = true
	m.record = r
	if e := m.setMachineType("H100", false); e == nil {
		t.Fatal("scheduled type changed without confirmation")
	}
	if e := m.setMachineType("H100", true); e != nil {
		t.Fatal(e)
	}
}
func TestSelectedGPUReachesChallengeAndAllocation(t *testing.T) {
	for _, gpu := range []string{"L4", "A100", "H100"} {
		t.Run(gpu, func(t *testing.T) {
			gets, posts := 0, 0
			m := wakeFixture(t, func(r *http.Request) (*http.Response, error) {
				if strings.HasSuffix(r.URL.Path, "assignments") {
					return wakeResponse(`{"assignments":[]}`), nil
				}
				if r.URL.Query().Get("accelerator") != gpu {
					t.Fatalf("wanted %s, got %s", gpu, r.URL.Query().Get("accelerator"))
				}
				if r.Method == "GET" {
					gets++
					return wakeResponse(fmt.Sprintf(`{"token":"challenge","variant":"GPU","acc":%q}`, gpu)), nil
				}
				posts++
				return wakeResponse(fmt.Sprintf(`{"endpoint":"machine","variant":1,"accelerator":%q}`, gpu)), nil
			})
			if e := m.setMachineType(gpu, true); e != nil {
				t.Fatal(e)
			}
			if e := m.wake(false); e != nil {
				t.Fatal(e)
			}
			if gets != 1 || posts != 1 || m.get().Accelerator != gpu || m.get().State != "allocated" {
				t.Fatalf("GET=%d POST=%d state=%+v", gets, posts, m.get())
			}
		})
	}
}
func TestAssignmentVariantAcceptsBothWireFormats(t *testing.T) {
	for _, input := range []string{`{"token":"challenge","variant":"GPU","acc":"A100"}`, `{"endpoint":"machine","variant":1,"accelerator":"A100"}`} {
		var a assignResponse
		if e := json.Unmarshal([]byte(input), &a); e != nil {
			t.Fatal(e)
		}
		if a.Variant != 1 || a.Accelerator != "A100" {
			t.Fatal("lost variant/accelerator")
		}
	}
	for _, tc := range []struct {
		raw         string
		wantVariant int
		wantOutcome string
	}{
		{`{"token":"challenge","variant":"VARIANT_GPU","acc":"L4","outcome":"QUOTA_EXCEEDED"}`, 1, "QUOTA_EXCEEDED"},
		{`{"token":"challenge","variant":"","accelerator":"A100"}`, 0, ""},
		{`{"token":"challenge","variant":"VARIANT_UNSPECIFIED","outcome":4}`, 0, "outcome=4"},
	} {
		var a assignResponse
		if e := json.Unmarshal([]byte(tc.raw), &a); e != nil {
			t.Fatalf("unmarshal %s failed: %v", tc.raw, e)
		}
		if a.Variant != tc.wantVariant || a.Outcome != tc.wantOutcome {
			t.Fatalf("for %s got variant=%d outcome=%q, want %d %q", tc.raw, a.Variant, a.Outcome, tc.wantVariant, tc.wantOutcome)
		}
	}
}

func TestCandidateAssignShapesAndURL(t *testing.T) {
	cases := map[string][]string{
		"L4":   {""},
		"A100": {"hm", ""},
		"G4":   {"", "hm"},
		"H100": {"", "hm"},
	}
	for gpu, want := range cases {
		got := candidateAssignShapes(gpu)
		if len(got) != len(want) {
			t.Fatalf("candidateAssignShapes(%s) = %v, want %v", gpu, got, want)
		}
		for i := range want {
			if got[i] != want[i] {
				t.Fatalf("candidateAssignShapes(%s)[%d] = %q, want %q", gpu, i, got[i], want[i])
			}
		}
	}
	if u := assignPathWithShape("nb1", "A100", "hm"); !strings.Contains(u, "shape=hm") {
		t.Fatalf("expected shape=hm in %q", u)
	}
	if u := assignPathWithShape("nb1", "L4", ""); strings.Contains(u, "shape=") {
		t.Fatalf("unexpected shape param in %q", u)
	}
}
