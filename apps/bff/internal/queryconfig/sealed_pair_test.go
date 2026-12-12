package queryconfig_test

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/rayer/llm-wiki-bff/internal/queryconfig"
	"github.com/rayer/llm-wiki-bff/internal/queryquality"
)

func pairConfig(t *testing.T, df int) queryconfig.Config {
	t.Helper()
	c := validConfig(t) // Existing synthetic builder, never a research artifact.
	c.ConfigRevision = fmt.Sprintf("synthetic-df%d", df)
	c.Stages.CandidateMatcher.RareKeywordMaxDocumentFrequency = df
	c.ProjectBindings[0].ProjectID = "synthetic-project"
	c.ProjectBindings[0].GenerationID = "synthetic-generation"
	c.ProjectBindings[0].ConceptsDigest = "sha256:" + strings.Repeat("f", 64)
	return c
}

func pairData() queryconfig.GenerationIdentity {
	return queryconfig.GenerationIdentity{ProjectID: "synthetic-project", GenerationID: "synthetic-generation", ConceptsDigest: "sha256:" + strings.Repeat("f", 64)}
}

func writePairArm(t *testing.T, c queryconfig.Config) queryconfig.SealedPairArmPin {
	t.Helper()
	c.ConfigDigest = ""
	sealed, err := queryconfig.Seal(c)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := queryconfig.CanonicalJSON(sealed)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "descriptor.json")
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	// Fixture registry models independent expected bundle pins, not production approval.
	return queryconfig.SealedPairArmPin{Path: path, RawSHA256: fmt.Sprintf("sha256:%x", sha256.Sum256(raw)), ConfigRevision: sealed.ConfigRevision}
}

func assertPairUnknown(t *testing.T, df1, df3 queryconfig.SealedPairArmPin, data queryconfig.GenerationIdentity) {
	t.Helper()
	got, err := queryconfig.VerifyLWC500SealedPair(df1, df3, data)
	if !errors.Is(err, queryconfig.ErrSealedPairUnknown) || !reflect.DeepEqual(got, queryconfig.SealedPairVerification{}) {
		t.Fatalf("verification must return only zero projection and typed UNKNOWN: %v", err)
	}
	if err.Error() != "sealed query pair verification UNKNOWN" {
		t.Fatal("verification exposed input-derived diagnostics")
	}
}

func TestSealedPairCanonicalExactBindingProjection(t *testing.T) {
	df1, df3 := writePairArm(t, pairConfig(t, 1)), writePairArm(t, pairConfig(t, 3))
	got, err := queryconfig.VerifyLWC500SealedPair(df1, df3, pairData())
	if err != nil {
		t.Fatal(err)
	}
	if got.Data != pairData() || got.DF1.ConfigRevision != df1.ConfigRevision || got.DF3.ConfigRevision != df3.ConfigRevision || got.DF1.RawSHA256 != df1.RawSHA256 || got.DF3.RawSHA256 != df3.RawSHA256 {
		t.Fatal("projection did not retain the independent pins and exact publication identity")
	}
	for i, arm := range []queryconfig.SealedPairArmVerification{got.DF1, got.DF3} {
		if arm.KeywordsPerAttempt != 24 || arm.Attempts != 3 || arm.RareKeywordMaxDocumentFrequency != []int{1, 3}[i] || !strings.HasPrefix(arm.ConfigDigest, "sha256:") {
			t.Fatal("projection did not reflect resolved K24/N3/DF")
		}
	}
	sealed, err := queryconfig.Seal(pairConfig(t, 1))
	if err != nil || got.DF1.ConfigDigest != sealed.ConfigDigest {
		t.Fatal("semantic digest differs from existing seal")
	}
	again, err := queryconfig.VerifyLWC500SealedPair(df1, df3, pairData())
	if err != nil || !reflect.DeepEqual(got, again) {
		t.Fatal("projection is not deterministic")
	}
	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	for _, private := range []string{df1.Path, df3.Path, "technical-v1", "domain-neutral-technical-v1", "deepseek"} {
		if bytes.Contains(raw, []byte(private)) {
			t.Fatal("projection exposed descriptor content or location")
		}
	}
	copyPath := filepath.Join(t.TempDir(), "another-locator.json")
	content, err := os.ReadFile(df1.Path)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(copyPath, content, 0o600); err != nil {
		t.Fatal(err)
	}
	df1.Path = copyPath
	moved, err := queryconfig.VerifyLWC500SealedPair(df1, df3, pairData())
	if err != nil || !reflect.DeepEqual(got, moved) {
		t.Fatal("path was used as identity")
	}
}

func TestSealedPairIndependentPinsCannotBeReplacedByResealing(t *testing.T) {
	df1, df3 := writePairArm(t, pairConfig(t, 1)), writePairArm(t, pairConfig(t, 3))
	for name, change := range map[string]func(*queryconfig.SealedPairArmPin){
		"missing raw":      func(p *queryconfig.SealedPairArmPin) { p.RawSHA256 = "" },
		"wrong raw":        func(p *queryconfig.SealedPairArmPin) { p.RawSHA256 = "sha256:" + strings.Repeat("a", 64) },
		"wrong revision":   func(p *queryconfig.SealedPairArmPin) { p.ConfigRevision = "another-exact-revision" },
		"missing revision": func(p *queryconfig.SealedPairArmPin) { p.ConfigRevision = "" },
	} {
		t.Run(name, func(t *testing.T) { bad := df3; change(&bad); assertPairUnknown(t, df1, bad, pairData()) })
	}
	changed := pairConfig(t, 3)
	changed.Stages.ResultSelector.Limit++
	newFile := writePairArm(t, changed)
	df3.Path = newFile.Path // The original independent raw pin stays fixed.
	assertPairUnknown(t, df1, df3, pairData())
	assertPairUnknown(t, newFile, df1, pairData()) // Correct pins do not excuse swapped DF.
}

func TestSealedPairRejectsEveryOtherValidSealedDifference(t *testing.T) {
	changes := map[string]func(*queryconfig.Config){
		"evidence threshold":    func(c *queryconfig.Config) { c.Stages.CandidateMatcher.EvidenceThreshold++ },
		"selection":             func(c *queryconfig.Config) { c.Stages.ResultSelector.Limit++ },
		"exploration":           func(c *queryconfig.Config) { c.Stages.ResultSelector.ExplorationSlots++ },
		"expansion model alias": func(c *queryconfig.Config) { c.Stages.QueryExpander.Model = "deepseek-flash" },
		"synthesis model":       func(c *queryconfig.Config) { c.Stages.AnswerSynthesizer.Model = "deepseek-flash" },
		"reasoning":             func(c *queryconfig.Config) { c.Stages.AnswerSynthesizer.Reasoning = "high" },
		"fallback routing": func(c *queryconfig.Config) {
			c.Stages.AnswerSynthesizer.NoEvidencePolicy = queryconfig.ModelPriorFallbackPolicy
		},
		"binding source": func(c *queryconfig.Config) { c.ProjectBindings[0].Source = queryconfig.SourceLegacyCompatibility },
		"binding profile": func(c *queryconfig.Config) {
			c.ProjectBindings[0].ProfileID = c.Profiles[0].ID
			c.ProjectBindings[0].ProfileDigest = c.Profiles[0].ProfileDigest
		},
		"binding prompt": func(c *queryconfig.Config) {
			c.ProjectBindings[0].PromptID = c.Stages.QueryExpander.DefaultPromptID
			c.ProjectBindings[0].PromptDigest = c.Stages.QueryExpander.DefaultPromptDigest
		},
		"unused binding": func(c *queryconfig.Config) {
			b := c.ProjectBindings[0]
			b.ProjectID = "another-synthetic-project"
			c.ProjectBindings = append(c.ProjectBindings, b)
		},
		"unused catalog profile": func(c *queryconfig.Config) {
			p := c.Profiles[1]
			p.ID = "extra-synthetic-profile"
			p.ProfileDigest, _ = (queryquality.RetrievalProfile{ID: p.ID, CriterionPolicy: p.CriterionPolicy}).Digest()
			c.Profiles = append(c.Profiles, p)
		},
		"profile policy": func(c *queryconfig.Config) {
			c.Profiles[1].CriterionPolicy.GoalsToExpand = []string{"comparison", "explanation"}
			c.Profiles[1].ProfileDigest, _ = (queryquality.RetrievalProfile{ID: c.Profiles[1].ID, CriterionPolicy: c.Profiles[1].CriterionPolicy}).Digest()
			c.ProjectBindings[0].ProfileDigest = c.Profiles[1].ProfileDigest
		},
	}
	for name, change := range changes {
		t.Run(name, func(t *testing.T) {
			c := pairConfig(t, 3)
			change(&c)
			// Reseal and repin deliberately: valid seals and individual pins alone
			// do not prove the pair has only the allowed DF difference.
			assertPairUnknown(t, writePairArm(t, pairConfig(t, 1)), writePairArm(t, c), pairData())
		})
	}
}

func TestSealedPairRequiresPublishedExactBindingAndK24N3(t *testing.T) {
	for name, change := range map[string]func(*queryconfig.Config){
		"no binding default fallback": func(c *queryconfig.Config) { c.ProjectBindings = nil },
		"wrong project":               func(c *queryconfig.Config) { c.ProjectBindings[0].ProjectID = "wrong-project" },
		"wrong generation":            func(c *queryconfig.Config) { c.ProjectBindings[0].GenerationID = "wrong-generation" },
		"wrong concepts":              func(c *queryconfig.Config) { c.ProjectBindings[0].ConceptsDigest = "sha256:" + strings.Repeat("b", 64) },
		"wrong K":                     func(c *queryconfig.Config) { c.Stages.QueryExpander.KeywordsPerAttempt = 23 },
		"wrong N":                     func(c *queryconfig.Config) { c.Stages.QueryExpander.Attempts = 2 },
		"wrong DF":                    func(c *queryconfig.Config) { c.Stages.CandidateMatcher.RareKeywordMaxDocumentFrequency = 1 },
	} {
		t.Run(name, func(t *testing.T) {
			c1, c3 := pairConfig(t, 1), pairConfig(t, 3)
			change(&c1)
			change(&c3)
			assertPairUnknown(t, writePairArm(t, c1), writePairArm(t, c3), pairData())
		})
	}
	df1, df3 := writePairArm(t, pairConfig(t, 1)), writePairArm(t, pairConfig(t, 3))
	for _, missing := range []queryconfig.GenerationIdentity{{}, {ProjectID: "synthetic-project", GenerationID: "synthetic-generation"}, {ProjectID: "synthetic-project", GenerationID: "", ConceptsDigest: pairData().ConceptsDigest}} {
		assertPairUnknown(t, df1, df3, missing)
	}
}

func TestSealedPairPreservesRetrievalPolicyListOrder(t *testing.T) {
	c1, c3 := pairConfig(t, 1), pairConfig(t, 3)
	for i, c := range []*queryconfig.Config{&c1, &c3} {
		c.Profiles[1].CriterionPolicy.GoalsToExpand = []string{"explanation", "comparison"}
		if i == 1 {
			c.Profiles[1].CriterionPolicy.GoalsToExpand = []string{"comparison", "explanation"}
		}
		c.Profiles[1].ProfileDigest, _ = (queryquality.RetrievalProfile{ID: c.Profiles[1].ID, CriterionPolicy: c.Profiles[1].CriterionPolicy}).Digest()
		c.ProjectBindings[0].ProfileDigest = c.Profiles[1].ProfileDigest
	}
	assertPairUnknown(t, writePairArm(t, c1), writePairArm(t, c3), pairData())
}

func TestSealedPairRejectsNoncanonicalTamperedAndUntrustedFiles(t *testing.T) {
	for _, fault := range []string{"noncanonical", "tampered seed", "symlink", "writable", "missing"} {
		t.Run(fault, func(t *testing.T) {
			df1, df3 := writePairArm(t, pairConfig(t, 1)), writePairArm(t, pairConfig(t, 3))
			raw, err := os.ReadFile(df3.Path)
			if err != nil {
				t.Fatal(err)
			}
			switch fault {
			case "noncanonical":
				raw = append(raw, '\n')
			case "tampered seed":
				raw = bytes.ReplaceAll(raw, []byte(queryconfig.SeedPolicy), []byte("untrusted-seed-policy"))
			case "symlink":
				link := filepath.Join(t.TempDir(), "alias.json")
				if err := os.Symlink(df3.Path, link); err != nil {
					t.Fatal(err)
				}
				df3.Path = link
			case "writable":
				if err := os.Chmod(df3.Path, 0o666); err != nil {
					t.Fatal(err)
				}
			case "missing":
				df3.Path = filepath.Join(t.TempDir(), "secret-unavailable.json")
			}
			if fault == "noncanonical" || fault == "tampered seed" {
				if err := os.WriteFile(df3.Path, raw, 0o600); err != nil {
					t.Fatal(err)
				}
				df3.RawSHA256 = fmt.Sprintf("sha256:%x", sha256.Sum256(raw))
			}
			assertPairUnknown(t, df1, df3, pairData())
		})
	}
}
