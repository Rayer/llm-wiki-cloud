package profilederive

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"testing"

	"github.com/rayer/llm-wiki-bff/internal/profilelimits"
)

func TestBootstrapAccountingDiagnostic(t *testing.T) {
	const marker = "SYNTHETIC_PRIVATE_501"
	tests := []struct {
		name, reason string
		change       func(*BootstrapOutput)
	}{
		{"row count", "row_count", func(o *BootstrapOutput) { o.Requirements = nil }},
		{"row identity", "row_identity_or_explanation", func(o *BootstrapOutput) { o.Requirements[0].ID = marker }},
		{"blank explanation", "row_identity_or_explanation", func(o *BootstrapOutput) { o.Requirements[0].Explanation = " \t" }},
		{"disposition", "disposition", func(o *BootstrapOutput) { o.Requirements[0].Disposition = marker }},
		{"guidance missing", "guidance_missing", func(o *BootstrapOutput) { o.CompileGuidance = " " }},
		{"limitation", "limitation_marker", func(o *BootstrapOutput) {
			o.Requirements[0].Disposition = "limitation"
			o.Requirements[0].Explanation = marker
		}},
		{"limit", "guidance_over_limit", func(o *BootstrapOutput) { o.CompileGuidance = strings.Repeat("🙂", 6001) }},
		{"identity before disposition and limit", "row_identity_or_explanation", func(o *BootstrapOutput) {
			o.Requirements[0].ID = marker
			o.Requirements[0].Disposition = marker
			o.CompileGuidance = strings.Repeat("🙂", 6001)
		}},
		{"count before identity", "row_count", func(o *BootstrapOutput) { o.Requirements = append(o.Requirements, RequirementAccounting{ID: marker}) }},
		{"earlier row before later identity", "disposition", func(o *BootstrapOutput) { o.Requirements[0].Disposition = marker; o.Requirements[1].ID = marker }},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			o := BootstrapOutput{CompileGuidance: "safe", Requirements: []RequirementAccounting{{ID: "r1", Disposition: "compile_guidance", Explanation: marker}, {ID: "r2", Disposition: "compile_guidance", Explanation: marker}}}
			tt.change(&o)
			data, _ := json.Marshal(o)
			_, err := NewProvider(&fakeChat{model: "fixture", text: string(data)}).DeriveBootstrap(context.Background(), 1, []Requirement{{ID: "r1", Text: marker}, {ID: "r2", Text: marker}})
			stage, ok := FailureDiagnosticFromError(err)
			if !ok || stage.Stage != FailureStageBootstrapValidate || stage.Class != FailureClassModelAccountingInvalid {
				t.Fatal("existing stage/class changed")
			}
			got := BootstrapAccountingDiagnosticFromError(err)
			want := &AccountingDiagnostic{Reason: tt.reason}
			if tt.reason == "guidance_over_limit" {
				want.ActualScalars = 6001
				want.MaxScalars = 6000
			}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("diagnostic=%+v want=%+v", got, want)
			}
			safe, _ := json.Marshal(got)
			public, _ := json.Marshal(stage)
			if strings.Contains(string(safe), marker) || strings.Contains(string(public), "reason") || strings.Contains(err.Error(), marker) {
				t.Fatal("private evidence leaked")
			}
		})
	}
	if BootstrapAccountingDiagnosticFromError(withFailureDiagnostic(FailureStageBootstrapValidate, FailureClassModelAccountingInvalid, errors.New("row_count "+marker))) != nil {
		t.Fatal("unknown error inferred from text")
	}
	for _, stage := range []string{FailureStageManualValidate, FailureStageBootstrapDecode, FailureStageBootstrapProvider} {
		if BootstrapAccountingDiagnosticFromError(withFailureDiagnostic(stage, FailureClassModelAccountingInvalid, accountingError("row_count", errors.New(marker)))) != nil {
			t.Fatal("diagnostic escaped bootstrap validation scope")
		}
	}
	for _, violation := range []*profilelimits.Violation{
		{Kind: profilelimits.ViolationCompileGuidance, Actual: 6001, Max: 0},
		{Kind: profilelimits.ViolationCompileGuidance, Actual: 6000, Max: 6000},
		{Kind: profilelimits.ViolationRequirementText, Actual: 6001, Max: 6000},
	} {
		if BootstrapAccountingDiagnosticFromError(withFailureDiagnostic(FailureStageBootstrapValidate, FailureClassModelAccountingInvalid, violation)) != nil {
			t.Fatal("invalid typed bound accepted")
		}
	}
	for _, d := range []AccountingDiagnostic{{Reason: marker}, {Reason: "row_count", ActualScalars: 1}, {Reason: "guidance_over_limit", ActualScalars: 6000, MaxScalars: 6000}, {Reason: "guidance_over_limit", ActualScalars: 1}} {
		if d.Valid() {
			t.Fatalf("accepted invalid diagnostic %+v", d)
		}
	}
}
