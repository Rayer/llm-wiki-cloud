// Package profileaccounting defines the bounded internal value shared by the
// bootstrap validator and reservation store, without provider dependencies.
package profileaccounting

// Diagnostic is internal reservation metadata, never a public failure receipt
// or observability label. Bounds are present only for guidance limits.
type Diagnostic struct {
	Reason        string `json:"reason" firestore:"reason"`
	ActualScalars int    `json:"actual_scalars,omitempty" firestore:"actual_scalars,omitempty"`
	MaxScalars    int    `json:"max_scalars,omitempty" firestore:"max_scalars,omitempty"`
}

func (d Diagnostic) Valid() bool {
	switch d.Reason {
	case "guidance_over_limit":
		return d.ActualScalars > d.MaxScalars && d.MaxScalars > 0
	case "row_count", "row_identity_or_explanation", "disposition", "guidance_missing", "limitation_marker":
		return d.ActualScalars == 0 && d.MaxScalars == 0
	default:
		return false
	}
}
