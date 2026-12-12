package queryconfig

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
)

// ErrSealedPairUnknown never discloses paths, descriptor content or nested errors.
var ErrSealedPairUnknown = errors.New("sealed query pair verification UNKNOWN")

// SealedPairArmPin must come from independently trusted bundle evidence, not
// values derived by the caller from whichever self-sealed file it finds.
// RawSHA256 uses the existing sha256:<lowercase hex> convention.
type SealedPairArmPin struct {
	Path           string
	RawSHA256      string
	ConfigRevision string
}

type SealedPairArmVerification struct {
	ConfigRevision                  string `json:"config_revision"`
	RawSHA256                       string `json:"raw_sha256"`
	ConfigDigest                    string `json:"config_digest"`
	KeywordsPerAttempt              int    `json:"keywords_per_attempt"`
	Attempts                        int    `json:"attempts"`
	RareKeywordMaxDocumentFrequency int    `json:"rare_keyword_max_document_frequency"`
}

type SealedPairVerification struct {
	Data GenerationIdentity        `json:"data"`
	DF1  SealedPairArmVerification `json:"df1"`
	DF3  SealedPairArmVerification `json:"df3"`
}

// VerifyLWC500SealedPair is read-only offline verification, not runtime wiring or
// evidence of bundle approval, publication, image contents or live data. data is
// independently trusted synthetic publication identity; ConceptsDigest is NOT
// inferred from the experiment's generic corpus digest. Paths are locators only.
func VerifyLWC500SealedPair(df1, df3 SealedPairArmPin, data GenerationIdentity) (SealedPairVerification, error) {
	unknown := SealedPairVerification{}
	if validateSafeID("project", data.ProjectID) != nil || validateSafeID("generation", data.GenerationID) != nil || validateDigest("concepts", data.ConceptsDigest) != nil {
		return unknown, ErrSealedPairUnknown
	}
	var configs [2]Config
	var arms [2]SealedPairArmVerification
	for i, pin := range []SealedPairArmPin{df1, df3} {
		if validateDigest("raw", pin.RawSHA256) != nil || validateSafeID("revision", pin.ConfigRevision) != nil {
			return unknown, ErrSealedPairUnknown
		}
		config, raw, err := LoadFileCanonicalBytes(pin.Path)
		if err != nil {
			return unknown, ErrSealedPairUnknown
		}
		canonical, err := CanonicalJSON(config)
		rawDigest := fmt.Sprintf("sha256:%x", sha256.Sum256(raw))
		if err != nil || !bytes.Equal(raw, canonical) || rawDigest != pin.RawSHA256 || config.ConfigRevision != pin.ConfigRevision {
			return unknown, ErrSealedPairUnknown
		}
		resolver, err := NewResolver(config)
		if err != nil {
			return unknown, ErrSealedPairUnknown
		}
		effective, err := resolver.Resolve(data)
		if err != nil || !effective.ExactBinding || effective.InputGenerationIdentity != data || effective.Options.KeywordsPerAttempt != 24 || effective.Options.ExpansionAttempts != 3 || effective.Options.RareDocumentFrequency != []int{1, 3}[i] {
			return unknown, ErrSealedPairUnknown
		}
		arms[i] = SealedPairArmVerification{config.ConfigRevision, rawDigest, config.ConfigDigest,
			effective.Options.KeywordsPerAttempt, effective.Options.ExpansionAttempts, effective.Options.RareDocumentFrequency}
		// Compare the complete config, including unused catalogs/bindings. Only
		// independently pinned revision, derived config digest and intended DF
		// differ. CanonicalJSON preserves retrieval-policy list ordering.
		config.ConfigRevision, config.ConfigDigest = "lwc500-pair-comparison", ""
		config.Stages.CandidateMatcher.RareKeywordMaxDocumentFrequency = 1
		configs[i] = config
	}
	left, errLeft := CanonicalJSON(configs[0])
	right, errRight := CanonicalJSON(configs[1])
	if errLeft != nil || errRight != nil || !bytes.Equal(left, right) {
		return unknown, ErrSealedPairUnknown
	}
	return SealedPairVerification{Data: data, DF1: arms[0], DF3: arms[1]}, nil
}
