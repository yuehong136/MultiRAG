package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

func TestModelListItemWireProjection(t *testing.T) {
	const raw = `{"object":"list","data":[{"id":"org/model@rev","object":"model","owned_by":"tenant","api_key":"not-a-model-attribute"}]}`
	var list ModelList
	if err := json.Unmarshal([]byte(raw), &list); err != nil || list.Object != "list" || len(list.Models) != 1 || list.Models[0] != (ModelListItem{ID: "org/model@rev", Object: "model", OwnedBy: "tenant"}) {
		t.Fatalf("incorrect model inventory: %+v %v", list, err)
	}
	for _, provider := range []string{"DeepSeek", "SiliconFlow", "OpenAI", "TogetherAI"} {
		t.Run(provider, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet {
					t.Error(r.Method)
				}
				if provider == "TogetherAI" {
					_ = json.NewEncoder(w).Encode(list.Models)
					return
				}
				fmt.Fprint(w, raw)
			}))
			driver, err := NewModelFactory().CreateModelDriver(provider, map[string]string{"default": srv.URL}, URLSuffix{Models: "models"})
			if err != nil {
				t.Fatal(err)
			}
			key := "controlled-secret"
			got, err := driver.ListModels(t.Context(), &APIConfig{APIKey: &key})
			want := "org/model@rev"
			if provider == "SiliconFlow" {
				want += "@tenant"
			}
			if err != nil || len(got) != 1 || got[0].Name != want {
				t.Fatal(got, err)
			}
			data, err := json.Marshal(got)
			if err != nil || strings.Contains(string(data), key) || strings.Contains(string(data), "not-a-model-attribute") || strings.Contains(string(data), "owned_by") {
				t.Fatal("non-catalog fields in the response")
			}
		})
	}
	for _, bad := range []string{`{"data":null}`, `{"data":[{"id":"b"},{"id":"b"}]}`, `{"error":{"message":"secret"},"data":[]}`, `{"data":[{"id":"name","owned_by":1}]}`, `{"data":[{"id":"model","object":{}}]}`} {
		if got, err := strictProviderModelNames(strings.NewReader(bad)); err == nil || got != nil || strings.Contains(err.Error(), "secret") {
			t.Fatal("bad list accepted or raw error exposed")
		}
	}
}
