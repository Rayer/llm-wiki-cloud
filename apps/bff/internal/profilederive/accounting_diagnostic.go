package profilederive

import (
	"errors"

	"github.com/rayer/llm-wiki-bff/internal/profileaccounting"
	"github.com/rayer/llm-wiki-bff/internal/profilelimits"
)

type AccountingDiagnostic = profileaccounting.Diagnostic

type accountingValidationError struct {
	diagnostic AccountingDiagnostic
	cause      error
}

func (e *accountingValidationError) Error() string { return e.cause.Error() }
func (e *accountingValidationError) Unwrap() error { return e.cause }

func accountingError(reason string, cause error) error {
	return &accountingValidationError{diagnostic: AccountingDiagnostic{Reason: reason}, cause: cause}
}

// BootstrapAccountingDiagnosticFromError accepts only the bootstrap accounting
// failure envelope and typed validator evidence. Unknown errors are omitted.
func BootstrapAccountingDiagnosticFromError(err error) *AccountingDiagnostic {
	failure, ok := FailureDiagnosticFromError(err)
	if !ok || failure.Stage != FailureStageBootstrapValidate || failure.Class != FailureClassModelAccountingInvalid {
		return nil
	}
	var accounting *accountingValidationError
	if errors.As(err, &accounting) && accounting.diagnostic.Valid() {
		copy := accounting.diagnostic
		return &copy
	}
	var violation *profilelimits.Violation
	if errors.As(err, &violation) && violation.Kind == profilelimits.ViolationCompileGuidance {
		d := AccountingDiagnostic{Reason: "guidance_over_limit", ActualScalars: violation.Actual, MaxScalars: violation.Max}
		if d.Valid() {
			return &d
		}
	}
	return nil
}
