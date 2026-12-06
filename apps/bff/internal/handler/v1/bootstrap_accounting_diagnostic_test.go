package v1

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"reflect"
	"strings"
	"testing"
	"time"

	scopedfirestore "github.com/rayer/llm-wiki-bff/internal/firestore"
	"github.com/rayer/llm-wiki-bff/internal/pipelinequota"
	"github.com/rayer/llm-wiki-bff/internal/profilederive"
	"github.com/rayer/llm-wiki-bff/internal/profileruntime"
	"go.opentelemetry.io/otel"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
)

func TestPipelineBootstrapAccountingDiagnostic(t *testing.T) {
	const marker = "SYNTHETIC_PRIVATE_501"
	var logs bytes.Buffer
	priorLog := log.Writer()
	log.SetOutput(&logs)
	t.Cleanup(func() { log.SetOutput(priorLog) })
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	priorTracer := otel.GetTracerProvider()
	otel.SetTracerProvider(provider)
	t.Cleanup(func() { otel.SetTracerProvider(priorTracer); _ = provider.Shutdown(context.Background()) })
	t.Cleanup(func() {
		evidence := logs.String()
		for _, span := range recorder.Ended() {
			evidence += fmt.Sprint(span.Attributes(), span.Events())
		}
		for _, private := range []string{marker, "bootstrap_accounting_diagnostic", "actual_scalars", "max_scalars", "row_identity_or_explanation", "guidance_over_limit"} {
			if strings.Contains(evidence, private) {
				t.Errorf("private diagnostic leaked in logs/traces: %s", private)
			}
		}
	})
	for _, reason := range []string{"row_identity_or_explanation", "guidance_over_limit", "exact", "unknown"} {
		t.Run(reason, func(t *testing.T) {
			f := newRuntimeFixture(t)
			state, _ := f.save(t, 0, "Synthetic requirement")
			store := f.dispatcher.Handler.firestore
			id := "synthetic-reservation"
			_, reserved, err := store.ReserveQuotaForPipelineIntent(f.ctx, id, f.user, f.project, pipelinequota.Limits{DailyLimit: 5}, time.Now().UTC(), pipelinequota.ModeFull, false, false, 1, 0, 0)
			if err != nil || !reserved {
				t.Fatalf("reserve: %v reserved=%v", err, reserved)
			}
			r, _, err := store.GetPipelineIntent(f.ctx, f.user, f.project, id)
			if err != nil || r.IntentStatus != "preparing" {
				t.Fatalf("preparing: %v status=%s", err, r.IntentStatus)
			}
			output := profilederive.BootstrapOutput{CompileGuidance: "safe", Requirements: []profilederive.RequirementAccounting{{ID: state.Requirements[0].ID, Disposition: "compile_guidance", Explanation: marker}}}
			switch reason {
			case "row_identity_or_explanation":
				output.Requirements[0].ID = marker
			case "guidance_over_limit":
				output.CompileGuidance = marker + strings.Repeat("🙂", 6001-len(marker))
			case "exact":
				output.CompileGuidance = strings.Repeat("🙂", 6000)
			}
			data, _ := json.Marshal(output)
			provider := &deterministicFakeProfileProvider{text: string(data)}
			f.dispatcher.Provider = profilederive.NewProvider(provider)
			if reason == "unknown" {
				provider.model = "\ninvalid"
			}
			work := profileruntime.Work{UserID: f.user, ProjectID: f.project, ID: id, AttemptID: r.AttemptID, Kind: "pipeline"}
			wrong := work
			wrong.AttemptID = "wrong"
			ref := scopedfirestore.Collection(store.Raw(), "pipeline_quota_reservations").Doc(id)
			before, _ := ref.Get(f.ctx)
			if err = f.dispatcher.executePipelineIntent(f.ctx, f.repo, wrong); err != nil {
				t.Fatal(err)
			}
			after, _ := ref.Get(f.ctx)
			if !after.UpdateTime.Equal(before.UpdateTime) || provider.calls != 0 {
				t.Fatal("wrong attempt wrote or called provider")
			}
			// Exercise the actual preparation path without invoking a downstream job in
			// the valid 6000-scalar control.
			if reason == "exact" {
				err = f.dispatcher.preparePipelineIntent(f.ctx, f.repo, store, r)
			} else {
				err = f.dispatcher.executePipelineIntent(f.ctx, f.repo, work)
			}
			if err != nil {
				t.Fatal(err)
			}
			got, _, err := store.GetPipelineIntent(f.ctx, f.user, f.project, id)
			if err != nil {
				t.Fatal(err)
			}
			raw, _ := ref.Get(f.ctx)
			if reason == "exact" {
				if got.IntentStatus != "ready" || got.SettlementStatus != "pending" {
					t.Fatal("exact control failed")
				}
				if _, ok := raw.Data()["bootstrap_accounting_diagnostic"]; ok {
					t.Fatal("success has diagnostic")
				}
				return
			}
			if got.IntentStatus != "failed" || got.SettlementStatus != "released" || got.ExecutionID != "" || got.Outcome != "NOT_INVOKED" {
				t.Fatal("existing terminal failure changed")
			}
			if reason != "unknown" && (got.IntentErrorStage != "bootstrap_output_validate" || got.IntentErrorCode != "model_accounting_invalid") {
				t.Fatal("stage/class changed")
			}
			quotaRef := scopedfirestore.Collection(store.Raw(), "pipeline_quota").Doc(scopedfirestore.QuotaDocID(f.user, f.project))
			q1, _ := quotaRef.Get(f.ctx)
			if q1.Data()["runs_today"] != int64(0) {
				t.Fatal("manual quota was not refunded")
			}
			if err = f.dispatcher.executePipelineIntent(f.ctx, f.repo, work); err != nil {
				t.Fatal(err)
			}
			// A duplicate callback with a different typed reason cannot replace the first.
			if err = f.dispatcher.failPipelineIntentPreparation(f.ctx, store, r, bootstrap501Error()); err != nil {
				t.Fatal(err)
			}
			replay, _ := ref.Get(f.ctx)
			q2, _ := quotaRef.Get(f.ctx)
			if !raw.UpdateTime.Equal(replay.UpdateTime) || !q1.UpdateTime.Equal(q2.UpdateTime) || provider.calls != 1 {
				t.Fatal("replay rewrote receipt or released twice")
			}
			public, _ := json.Marshal(pipelineIntentStatusDTO(got))
			project, _ := scopedfirestore.Collection(store.Raw(), "projects").Doc(f.user + "_" + f.project).Get(f.ctx)
			projectData, _ := json.Marshal(project.Data())
			for _, b := range [][]byte{public, projectData} {
				if strings.Contains(string(b), marker) || strings.Contains(string(b), "accounting_diagnostic") {
					t.Fatal("private metadata projected")
				}
			}
			want := map[string]interface{}{"reason": reason}
			if reason == "guidance_over_limit" {
				want["actual_scalars"] = int64(6001)
				want["max_scalars"] = int64(6000)
			}
			diagnostic, exists := raw.Data()["bootstrap_accounting_diagnostic"]
			if reason == "unknown" {
				if exists {
					t.Fatal("unknown diagnostic must be omitted")
				}
				return
			}
			if !reflect.DeepEqual(diagnostic, want) {
				t.Fatalf("terminal diagnostic=%v want=%v", diagnostic, want)
			}
			if got.BootstrapAccountingDiagnostic == nil || got.BootstrapAccountingDiagnostic.Reason != reason {
				t.Fatal("internal read omitted diagnostic")
			}
		})
	}
}

func bootstrap501Error() error {
	data := `{"compile_guidance":"safe","requirements":[]}`
	_, err := profilederive.NewProvider(&deterministicFakeProfileProvider{text: data}).DeriveBootstrap(context.Background(), 1, []profilederive.Requirement{{ID: "r1", Text: "synthetic"}})
	return err
}

func TestPipelineBootstrapAccountingDiagnosticTransactionFences(t *testing.T) {
	for _, tc := range []struct {
		name, attempt, user, project, status, stage, code string
		reason                                            string
		reject, omit                                      bool
	}{
		{name: "source projection", reason: "row_count"},
		{name: "legacy callback", omit: true},
		{name: "unknown reason", reason: "SYNTHETIC_PRIVATE_501", omit: true},
		{name: "other stage", stage: "pipeline_invocation", reason: "row_count", omit: true},
		{name: "other class", code: "unknown", reason: "row_count", omit: true},
		{name: "wrong attempt", attempt: "wrong", reason: "row_count", reject: true},
		{name: "wrong user", user: "wrong", reason: "row_count", reject: true},
		{name: "wrong project", project: "wrong", reason: "row_count", reject: true},
		{name: "wrong status", status: "ready", reason: "row_count", reject: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newRuntimeFixture(t)
			store := f.dispatcher.Handler.firestore
			ref := scopedfirestore.Collection(store.Raw(), "pipeline_quota_reservations").Doc("fenced")
			// Model an already admitted source-commit reservation. Exercise its existing
			// project projection and quota release in the actual failure transaction.
			_, err := ref.Set(f.ctx, map[string]interface{}{"user_id": f.user, "project_id": f.project, "attempt_id": "attempt", "intent_status": "preparing", "settlement_status": "pending", "trigger": "source_commit", "budget_class": "source_commit"})
			if err != nil {
				t.Fatal(err)
			}
			qref := scopedfirestore.Collection(store.Raw(), "pipeline_quota").Doc(scopedfirestore.QuotaDocID(f.user, f.project))
			if _, err = qref.Set(f.ctx, map[string]interface{}{"active_reservation_id": "fenced", "runs_today": int64(1)}); err != nil {
				t.Fatal(err)
			}
			before, _ := ref.Get(f.ctx)
			qb, _ := qref.Get(f.ctx)
			attempt, user, project, status, stage, code := "attempt", f.user, f.project, "preparing", "bootstrap_output_validate", "model_accounting_invalid"
			if tc.attempt != "" {
				attempt = tc.attempt
			}
			if tc.user != "" {
				user = tc.user
			}
			if tc.project != "" {
				project = tc.project
			}
			if tc.status != "" {
				status = tc.status
			}
			if tc.stage != "" {
				stage = tc.stage
			}
			if tc.code != "" {
				code = tc.code
			}
			var diagnostic *profilederive.AccountingDiagnostic
			if tc.reason != "" {
				diagnostic = &profilederive.AccountingDiagnostic{Reason: tc.reason}
			}
			err = store.FailPipelineIntent(f.ctx, "fenced", attempt, user, project, status, stage, code, "Safe failure", diagnostic)
			after, _ := ref.Get(f.ctx)
			qa, _ := qref.Get(f.ctx)
			if tc.reject {
				if err == nil || !before.UpdateTime.Equal(after.UpdateTime) || !qb.UpdateTime.Equal(qa.UpdateTime) {
					t.Fatal("identity/status fence wrote data")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			got, _, err := store.GetPipelineIntent(f.ctx, f.user, f.project, "fenced")
			if err != nil || got.IntentStatus != "failed" || got.SettlementStatus != "released" {
				t.Fatal("failure settlement changed")
			}
			_, exists := after.Data()["bootstrap_accounting_diagnostic"]
			if exists == tc.omit {
				t.Fatalf("metadata exists=%v omit=%v", exists, tc.omit)
			}
			projectRef := scopedfirestore.Collection(store.Raw(), "projects").Doc(f.user + "_" + f.project)
			p, _ := projectRef.Get(f.ctx)
			b, _ := json.Marshal(p.Data())
			if p.Data()["pipeline_automation_failure_stage"] != stage || strings.Contains(string(b), "accounting_diagnostic") || strings.Contains(string(b), "SYNTHETIC_PRIVATE_501") {
				t.Fatal("project projection changed")
			}
			if err = store.FailPipelineIntent(f.ctx, "fenced", "attempt", f.user, f.project, "preparing", "bootstrap_output_validate", "model_accounting_invalid", "Safe failure", &profilederive.AccountingDiagnostic{Reason: "disposition"}); err != nil {
				t.Fatal(err)
			}
			replay, _ := ref.Get(f.ctx)
			if !after.UpdateTime.Equal(replay.UpdateTime) {
				t.Fatal("terminal callback filled in or overwrote diagnostic")
			}
		})
	}
}
