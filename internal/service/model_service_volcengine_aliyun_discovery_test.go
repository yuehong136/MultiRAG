package service

import (
	"fmt"
	"net/http"

	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

type discoveryRejectedRegionFactory struct{ calls atomic.Int32 }

func (f *discoveryRejectedRegionFactory) CreateModelDriver(name string, urls map[string]string, suffix models.URLSuffix) (models.ModelDriver, error) {
	f.calls.Add(1)
	return models.NewModelFactory().CreateModelDriver(name, urls, suffix)
}

func TestVolcEngineAliyunDiscoveryInstanceIsolationHTTP(t *testing.T) {
	manager, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"VolcEngine", "Tongyi-Qianwen"} {
		t.Run(name, func(t *testing.T) {
			catalog := manager.FindProvider(name)
			if catalog == nil || catalog.URLSuffix.Models == "" {
				t.Fatal("catalog discovery endpoint missing")
			}
			if name == "VolcEngine" && catalog.URLSuffix.Models != "models" {
				t.Fatalf("Ark models suffix = %q", catalog.URLSuffix.Models)
			}
			var requests atomic.Int32
			server := serviceDiscoveryTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				parts := strings.SplitN(strings.TrimPrefix(r.URL.Path, "/"), "/", 2)
				if len(parts) != 2 {
					t.Error("missing instance path", r.URL.Path)
					w.WriteHeader(http.StatusNotFound)
					return
				}
				id, suffix := parts[0], parts[1]
				if r.Header.Get("Authorization") != "Bearer "+id+"-key" {
					t.Error("credentials crossed instances")
				}
				switch suffix {
				case catalog.URLSuffix.Models:
					if r.Method != http.MethodGet {
						t.Error("discovery method", r.Method)
					}
					if name == "VolcEngine" {
						fmt.Fprintf(w, `{"data":[{"id":%q,"owned_by":"vendor","modalities":{"input_modalities":["text","image"],"output_modalities":["text"]},"features":{"tools":{"function_calling":true}}},{"id":"gone","status":"Shutdown"}]}`, id)
					} else {
						fmt.Fprintf(w, `{"data":[{"id":%q,"owned_by":"vendor"}]}`, id)
					}
				case catalog.URLSuffix.Files:
					fmt.Fprint(w, `{"data":[]}`)
				default:
					t.Error("unexpected provider path", r.URL.Path)
					w.WriteHeader(http.StatusNotFound)
				}
			}))
			defer server.Close()
			urls := map[string]string{"default": server.URL + "/default/", "singapore": server.URL + "/singapore/"}
			provider := &models.Provider{Name: name, URL: urls, URLSuffix: catalog.URLSuffix, ModelDriver: catalog.ModelDriver}
			// Unknown regions without an explicit endpoint fail before factory or
			// network access; discovery must not silently fall back to default.
			invalidRegion, err := EncodeProviderInstanceExtra("unknown", "")
			if err != nil {
				t.Fatal(err)
			}
			key := "default-key"
			if name == "VolcEngine" {
				key = `{"ark_api_key":"default-key","endpoint_id":"ep"}`
			}
			factory := &discoveryRejectedRegionFactory{}
			if driver, api, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", APIKey: key, Extra: invalidRegion}, factory); err == nil || !strings.Contains(err.Error(), "base URL") || driver != nil || api != nil || factory.calls.Load() != 0 || requests.Load() != 0 {
				t.Fatalf("unknown region reached factory/HTTP: %T %v %v", driver, api, err)
			}
			var group sync.WaitGroup
			for _, test := range []struct{ region, base, id string }{
				{"", "", "default"},
				{"singapore", "", "singapore"},
				{"one", server.URL + "/one/", "one"},
				{"two", server.URL + "/two/", "two"},
			} {
				group.Go(func() {
					raw, err := EncodeProviderInstanceExtra(test.region, test.base)
					if err != nil {
						t.Error(err)
						return
					}
					key := test.id + "-key"
					if name == "VolcEngine" {
						key = fmt.Sprintf(`{"api_key":%q,"endpoint_id":"ep"}`, key)
					}
					driver, config, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", APIKey: key, Extra: raw})
					if err != nil {
						t.Error(err)
						return
					}
					for range 3 {
						if err := driver.CheckConnection(t.Context(), config); err != nil {
							t.Error(err)
							return
						}
						if got, err := driver.ListModels(t.Context(), config); err != nil || (len(got) != 1 || got[0].Name != test.id) {
							t.Error(got, err)
							return
						} else if name == "VolcEngine" && (!reflect.DeepEqual(got[0].ModelTypes, []string{"chat", "image2text"}) || got[0].Tools == nil || !got[0].Tools.Support) {
							t.Error("Ark discovery lost modality or tools metadata")
						}
					}
				})
			}
			group.Wait()
			if provider.ModelDriver != catalog.ModelDriver || !reflect.DeepEqual(urls, map[string]string{"default": server.URL + "/default/", "singapore": server.URL + "/singapore/"}) {
				t.Fatal("shared provider state changed")
			}
			if _, _, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", Extra: `{}`}); err == nil {
				t.Fatal("cloud provider instance accepted missing credentials")
			}
		})
	}
}
