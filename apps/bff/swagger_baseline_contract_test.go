package main

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"

	docs "github.com/rayer/llm-wiki-bff/docs"
	"gopkg.in/yaml.v3"
)

func readFullSwaggerArtifacts(t *testing.T) map[string]map[string]any {
	t.Helper()
	artifacts := make(map[string]map[string]any)
	for _, name := range []string{"json", "yaml", "docs"} {
		data := []byte(docs.SwaggerInfo.ReadDoc())
		if name != "docs" {
			var err error
			data, err = os.ReadFile("docs/swagger." + name)
			if err != nil {
				t.Fatal(err)
			}
		}
		if name == "yaml" {
			var document map[string]any
			if err := yaml.Unmarshal(data, &document); err != nil {
				t.Fatal(err)
			}
			var err error
			data, err = json.Marshal(document)
			if err != nil {
				t.Fatal(err)
			}
		}
		var document map[string]any
		if err := json.Unmarshal(data, &document); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		artifacts[name] = document
	}
	return artifacts
}

func TestSwaggerFullArtifactConsistency(t *testing.T) {
	artifacts := readFullSwaggerArtifacts(t)
	// ReadDoc renders unset template metadata that swag omits from JSON/YAML.
	for _, key := range []string{"host", "schemes"} {
		if _, present := artifacts["json"][key]; !present && (artifacts["docs"][key] == nil || artifacts["docs"][key] == "" || reflect.DeepEqual(artifacts["docs"][key], []any{})) {
			delete(artifacts["docs"], key)
		}
	}
	for _, name := range []string{"yaml", "docs"} {
		if !reflect.DeepEqual(artifacts["json"], artifacts[name]) {
			t.Errorf("%s Swagger differs structurally from JSON", name)
			for key, got := range artifacts[name] {
				if !reflect.DeepEqual(got, artifacts["json"][key]) {
					t.Logf("differing top-level key: %s", key)
				}
			}
		}
	}
}

func TestSwaggerExistingSchemaContracts(t *testing.T) {
	properties := map[string]map[string]string{
		"gcs.WikiPage": {
			"added_at":           `{"type":"string"}`,
			"content_updated_at": `{"type":"string","x-nullable":true}`,
		},
		"handler.PipelineFailureDiagnostic": {
			"byok_failure_reason": `{"type":"string","enum":["authentication","quota","billing","permission","model_configuration"]}`,
		},
		"query.AIOperationFailure": {"actionable_reason": `{"type":"string"}`},
		"releasenotes.ContentResponse": {
			"requested_product_version": `{"type":"string"}`, "canonical_product_version": `{"type":"string"}`,
			"legacy_alias": `{"type":"boolean"}`, "legacy_fallback": `{"type":"boolean"}`,
		},
		"releasenotes.IndexResponse": {
			"component_details_status": `{"type":"string"}`,
			"current_components":       `{"type":"array","items":{"$ref":"#/definitions/releasenotes.PublicComponent"}}`,
			"compatibility_aliases":    `{"type":"array","items":{"$ref":"#/definitions/releasenotes.PublicAlias"}}`,
		},
		"releasenotes.PublicAlias": {
			"requested_version": `{"type":"string"}`, "canonical_version": `{"type":"string"}`, "legacy_row_version": `{"type":"string"}`,
		},
		"releasenotes.PublicComponent": {
			"component": `{"type":"string"}`, "product_version": `{"type":"string"}`, "commit": `{"type":"string"}`,
			"image_tag": `{"type":"string"}`, "image_digest": `{"type":"string"}`, "revision": `{"type":"string"}`,
			"deployment_id": `{"type":"string"}`, "job_name": `{"type":"string"}`, "source_sha": `{"type":"string"}`,
		},
	}
	for name, document := range readFullSwaggerArtifacts(t) {
		t.Run(name, func(t *testing.T) {
			definitions := document["definitions"].(map[string]any)
			for model, fields := range properties {
				raw, ok := definitions[model]
				if !ok {
					t.Errorf("missing definition %s", model)
					continue
				}
				definition := raw.(map[string]any)
				if required, ok := definition["required"]; ok {
					t.Errorf("%s adds required constraints: %v", model, required)
				}
				actual := definition["properties"].(map[string]any)
				if (model == "releasenotes.PublicAlias" || model == "releasenotes.PublicComponent") && len(actual) != len(fields) {
					t.Errorf("%s exposes unexpected fields: %v", model, actual)
				}
				for field, schema := range fields {
					var want any
					if err := json.Unmarshal([]byte(schema), &want); err != nil {
						t.Fatal(err)
					}
					if !reflect.DeepEqual(actual[field], want) {
						t.Errorf("%s.%s = %v, want %v", model, field, actual[field], want)
					}
				}
			}
		})
	}
}
