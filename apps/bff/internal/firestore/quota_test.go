package firestore

import (
	"encoding/json"
	"strings"
	"testing"
	"time"

	"google.golang.org/protobuf/types/known/timestamppb"
)

func TestQuotaReservationAccountingDiagnosticReadback(t *testing.T) {
	for _, test := range []struct {
		name  string
		value interface{}
		valid bool
	}{
		{"legacy", nil, false},
		{"reason", map[string]interface{}{"reason": "row_count"}, true},
		{"bounds", map[string]interface{}{"reason": "guidance_over_limit", "actual_scalars": int64(6001), "max_scalars": int64(6000)}, true},
		{"unknown", map[string]interface{}{"reason": "SYNTHETIC_PRIVATE_501"}, false},
		{"extra", map[string]interface{}{"reason": "row_count", "raw": "SYNTHETIC_PRIVATE_501"}, false},
		{"fraction", map[string]interface{}{"reason": "guidance_over_limit", "actual_scalars": 6001.5, "max_scalars": int64(6000)}, false},
		{"unpaired", map[string]interface{}{"reason": "guidance_over_limit", "actual_scalars": int64(6001)}, false},
		{"bad bounds", map[string]interface{}{"reason": "guidance_over_limit", "actual_scalars": int64(6000), "max_scalars": int64(6000)}, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			r := quotaReservationFromData("synthetic", map[string]interface{}{"intent_status": "failed", "settlement_status": "released", "bootstrap_accounting_diagnostic": test.value, "profile_snapshot": map[string]interface{}{"retained": true}})
			if (r.BootstrapAccountingDiagnostic != nil) != test.valid || r.IntentStatus != "failed" || r.ProfileSnapshot["retained"] != true {
				t.Fatalf("readback changed compatibility: %+v", r)
			}
			data, _ := json.Marshal(r)
			if strings.Contains(string(data), "accounting_diagnostic") || strings.Contains(string(data), "SYNTHETIC_PRIVATE_501") {
				t.Fatal("internal diagnostic serialized publicly")
			}
		})
	}
}

func TestQuotaDocID(t *testing.T) {
	if got := QuotaDocID("u", "p"); got != "u__p" {
		t.Fatal(got)
	}
	if got := QuotaDocID("user-1", "proj-2"); got != "user-1__proj-2" {
		t.Fatal(got)
	}
}

func TestQuotaStateFromDataMissingAndNil(t *testing.T) {
	runs, day, last := quotaStateFromData(nil)
	if runs != 0 || day != "" || !last.IsZero() {
		t.Fatalf("nil data = (%d, %q, %v), want zeros", runs, day, last)
	}

	runs, day, last = quotaStateFromData(map[string]interface{}{})
	if runs != 0 || day != "" || !last.IsZero() {
		t.Fatalf("empty data = (%d, %q, %v), want zeros", runs, day, last)
	}
}

func TestQuotaStateFromDataParsesFields(t *testing.T) {
	last := time.Date(2026, 7, 10, 8, 15, 0, 0, time.UTC)
	runs, day, gotLast := quotaStateFromData(map[string]interface{}{
		"runs_today":  int64(2),
		"day_key":     "2026-07-10",
		"last_run_at": timestamppb.New(last),
	})
	if runs != 2 {
		t.Fatalf("runs_today = %d, want 2", runs)
	}
	if day != "2026-07-10" {
		t.Fatalf("day_key = %q, want 2026-07-10", day)
	}
	if !gotLast.Equal(last) {
		t.Fatalf("last_run_at = %v, want %v", gotLast, last)
	}
}

func TestIntFromFirestore(t *testing.T) {
	tests := []struct {
		in   interface{}
		want int
	}{
		{nil, 0},
		{"x", 0},
		{int(3), 3},
		{int32(4), 4},
		{int64(5), 5},
		{float64(6), 6},
		{float32(7), 7},
	}
	for _, tt := range tests {
		if got := intFromFirestore(tt.in); got != tt.want {
			t.Fatalf("intFromFirestore(%T %v) = %d, want %d", tt.in, tt.in, got, tt.want)
		}
	}
}

func TestQuotaReservationPipelineSequenceAndModeReadback(t *testing.T) {
	reservation := quotaReservationFromData("reservation-8", map[string]interface{}{
		"user_id": "owner", "project_id": "project-a", "attempt_id": "attempt-8", "execution_id": "run-8",
		"project_pipeline_sequence": int64(8), "mode": "incremental", "trigger": "source_commit",
	})
	if reservation.ProjectPipelineSequence != 8 || !reservation.ProjectPipelineSequencePresent ||
		reservation.Mode != "incremental" || reservation.Trigger != "source_commit" || reservation.AttemptID != "attempt-8" {
		t.Fatalf("sequence reservation readback lost source witness: %+v", reservation)
	}
	legacy := quotaReservationFromData("legacy", map[string]interface{}{"intent_mode": "full", "trigger": "manual"})
	if legacy.ProjectPipelineSequencePresent || legacy.ProjectPipelineSequence != 0 || legacy.Mode != "full" {
		t.Fatalf("legacy reservation did not remain explicitly unsequenced: %+v", legacy)
	}
	for _, value := range []interface{}{"8", int64(-1), float64(8)} {
		malformed := quotaReservationFromData("malformed", map[string]interface{}{"project_pipeline_sequence": value})
		if !malformed.ProjectPipelineSequencePresent || malformed.ProjectPipelineSequence >= 0 {
			t.Fatalf("malformed sequence %T(%v) was trusted: %+v", value, value, malformed)
		}
	}
}
