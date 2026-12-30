package service_test

import (
	modelModule "multirag/internal/entity/models"

	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/admin"
	"multirag/internal/cli"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

// The real inventory driver, SQL ownership checks, metadata service, handlers and
// CLI consume every catalog alias. Provider HTTP and route identity are controlled.
func TestExpandedCatalogDiscoveryConsumersHTTPAndSQL(t *testing.T) {
	config := os.Getenv("MULTIRAG_QWEN_CONFIG")
	if config == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned Qwen discovery PostgreSQL config required")
		}
		t.Skip("requires owned Qwen discovery PostgreSQL config")
	}
	j := testsupport.NewCase(t)
	db, read := deepSeekDiscoveryDatabase(t, j, config)
	previous := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = previous })
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal("scratch schema creation failed")
	}
	pm, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	catalogPath := filepath.Join("..", "..", "configs", "all_models.json")
	if err := pm.LoadAllModels(catalogPath); err != nil {
		t.Fatal(err)
	}
	// Read the declared wire metadata independently, including explicit zeros.
	catalogJSON, err := os.ReadFile(catalogPath)
	if err != nil {
		t.Fatal(err)
	}
	var catalog []struct {
		modelModule.SupportedModel
		Output *int     `json:"max_completion_tokens"`
		Alias  []string `json:"alias"`
	}
	if err := json.Unmarshal(catalogJSON, &catalog); err != nil {
		t.Fatal(err)
	}
	if len(catalog) != testsupport.ShippedModelCount {
		t.Fatalf("catalog entries = %d, want %d", len(catalog), testsupport.ShippedModelCount)
	}
	presets := giteeDiscoveryLimits(t)
	var ids []string
	var expected []modelModule.SupportedModel
	seen := map[string]bool{}
	for _, model := range catalog {
		for _, alias := range append([]string{model.Name}, model.Alias...) {
			for _, rawID := range []string{alias, strings.ToUpper(alias)} {
				if seen[rawID] {
					continue
				}
				seen[rawID] = true
				ids = append(ids, rawID)
				row := model.SupportedModel
				row.Name = rawID
				row.MaxOutput = model.Output
				if preset, ok := presets[rawID]; ok {
					if preset.Window != nil {
						row.MaxTokens = preset.Window
					}
					if preset.Output != nil {
						row.MaxOutput = preset.Output
					}
				}
				expected = append(expected, row)
			}
		}
	}
	ids = append(ids, "unknown-provider-qwen")
	expected = append(expected, modelModule.SupportedModel{Name: "unknown-provider-qwen"})
	var fail atomic.Bool
	var calls atomic.Int32
	upstream := deepSeekDiscoveryServer(t, j, "qwen-inventory", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != http.MethodGet || r.URL.Path != "/models" || r.ContentLength > 0 || r.Header.Get("Authorization") != "" {
			t.Error("public discovery changed wire contract or sent credentials")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if fail.Load() {
			fmt.Fprint(w, `{"data":[{"id":"Qwen/Qwen3-32B"},{"id":17}]}`)
			return
		}
		rows := make([]map[string]string, 0, len(ids))
		for _, id := range ids {
			rows = append(rows, map[string]string{"id": id, "owned_by": "controlled-provider"})
		}
		if err := json.NewEncoder(w).Encode(map[string]any{"data": rows}); err != nil {
			t.Error(err)
		}
	}))
	active := "1"
	if err := db.Create(&entity.Tenant{ID: "tenant", Status: &active}).Error; err != nil {
		t.Fatal("fixture tenant creation failed")
	}
	if err := db.Create(&entity.UserTenant{ID: "owner", UserID: "owner", TenantID: "tenant", Role: "owner", InvitedBy: "owner", Status: &active}).Error; err != nil {
		t.Fatal("fixture ownership creation failed")
	}
	if err := db.Create(&entity.TenantModelProvider{ID: "GiteeAI", ProviderName: "GiteeAI", TenantID: "tenant"}).Error; err != nil {
		t.Fatal("fixture provider creation failed")
	}
	extra, _ := json.Marshal(map[string]string{"base_url": upstream.URL, "region": "default"})
	if err := db.Create(&entity.TenantModelInstance{ID: "primary", ProviderID: "GiteeAI", InstanceName: "primary", APIKey: "fixture-private-key", Extra: string(extra), Status: "active"}).Error; err != nil {
		t.Fatal("fixture instance creation failed")
	}
	const registeredName = "BAAI/bge-m3"
	if err := db.Create(&entity.TenantModel{
		ID: "registered-embedding", ProviderID: "GiteeAI", InstanceID: "primary",
		ModelName: registeredName, ModelType: int(entity.ModelTypeEmbedding), Status: "active", Extra: `{"max_tokens":4000}`,
	}).Error; err != nil {
		t.Fatal("fixture model registration failed")
	}
	snapshot := func() string {
		t.Helper()
		var result string
		for _, table := range []string{"t_ai_user_tenants", "tenant_model_provider", "tenant_model_instance", "tenant_model"} {
			var digest string
			if err := read.QueryRowContext(t.Context(), "SELECT md5(COALESCE(jsonb_agg(to_jsonb(t) ORDER BY id)::text,'')) FROM "+table+" t").Scan(&digest); err != nil {
				t.Fatal("independent SQL readback failed")
			}
			result += digest
		}
		return result
	}
	before := snapshot()
	svc := service.NewModelProviderServiceWithCatalog(pm, nil)
	bound, err := svc.GetEmbeddingModel(t.Context(), "tenant", registeredName+"@primary@GiteeAI")
	if err != nil || *bound.ModelName != registeredName || bound.APIConfig.ModelInfo.MaxTokens != 4000 ||
		bound.MaxDimension == nil || *bound.MaxDimension != 1024 || bound.Dimensions == nil {
		t.Fatalf("registered model lost its callable ID, tenant limit or shared dimensions: %v", err)
	}
	if bound.ValidateDimension(&modelModule.EmbeddingConfig{Dimension: 1024}) != nil ||
		bound.ValidateDimension(&modelModule.EmbeddingConfig{Dimension: 1025}) == nil || calls.Load() != 0 {
		t.Fatal("registered model dimension validation reached provider or violated the catalog limit")
	}
	rows, err := svc.ListSupportedModels(t.Context(), "GiteeAI", "primary", "owner")
	if err != nil || !sameDiscoveryRows(t, rows, expected) {
		t.Fatalf("service metadata/order/raw IDs differ: rows=%d expected=%d error=%v", len(rows), len(expected), err)
	}
	gin.SetMode(gin.ReleaseMode)
	app := gin.New()
	app.Use(func(c *gin.Context) {
		if strings.TrimPrefix(c.GetHeader("Authorization"), "Bearer ") != "fixture-qwen-owner" {
			c.AbortWithStatus(http.StatusUnauthorized)
			return
		}
		c.Set("user_id", "owner")
		c.Set("user", &entity.User{ID: "owner"})
		c.Next()
	})
	h := handler.NewModelHandler(svc)
	app.GET("/api/v1/all-models", h.ListAllModels)
	app.GET("/api/v1/all-models/*model_name", h.ShowModel)
	ah := admin.NewHandlerWithCatalog(admin.NewService(), pm)
	app.GET("/api/v1/admin/all-models", ah.ListAllModels)
	app.GET("/api/v1/admin/all-models/*model_name", ah.ShowModel)
	app.GET("/api/v1/providers/:provider_name/instances/:instance_name/models", handler.NewProviderHandler(nil, svc).ListInstanceModels)
	api := deepSeekDiscoveryServer(t, j, "qwen-application", app)
	u, _ := url.Parse(api.URL)
	port, _ := strconv.Atoi(u.Port())
	t.Setenv("HOME", t.TempDir())
	for _, mode := range []string{"user", "admin"} {
		client := cli.NewMultiRAGClient(mode)
		client.HTTPClient.Host, client.HTTPClient.Port, client.HTTPClient.LoginToken = u.Hostname(), port, "fixture-qwen-owner"
		args := &cli.ConnectionArgs{AdminMode: mode == "admin", Host: u.Hostname(), Port: port}
		if !args.AdminMode {
			args.APIKey = "fixture-qwen-owner"
		}
		application, err := cli.NewCLIWithArgs(args)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(application.Cleanup)
		if args.AdminMode {
			application.AdminServerClient.LoginToken = "fixture-qwen-owner"
		}
		execute := application.ExecuteCommand
		command, err := cli.NewParser(`LIST MODELS;`).Parse(mode == "admin")
		if err != nil {
			t.Fatal(err)
		}
		result, err := execute(command)
		{
			list, ok := result.(*cli.CommonResponse)
			if err != nil || !ok || len(list.Data) != testsupport.ShippedModelCount {
				t.Fatalf("user LIST MODELS: %T, %v", result, err)
			}
		}
		for _, tc := range []struct {
			alias, name string
			tokens      float64
		}{
			{"QWEN/QWEN3-ASR-1.7B", "qwen/qwen3-asr-1.7b", 65536},
			{"qwen3-asr-1.7b", "qwen/qwen3-asr-1.7b", 65536},
			{"Qwen3-Embedding-8B", "qwen/qwen3-embedding-8b", 32768},
			{"QWEN/QWEN3.6-27B", "qwen/qwen3.6-27b", 262144},
			{"DEEPSEEK-CHAT", "deepseek-ai/deepseek-v4-flash", 1048576},
			{"qwen-plus", "qwen/qwen-plus", 1000000},
			{"z-ai/glm-4.5v", "zai-org/GLM-4.5V", 65536},
			{"embedding-3", "zai-org/embedding-3", 8192},
			{"jina-embeddings-v3", "jinaai/jina-embeddings-v3", 8192},
			{"BAAI-Bge-Base-1.5", "BAAI/bge-base-en-v1.5", 512},
			{"bge-m3", "BAAI/bge-m3", 8192},
			{"ai21/jamba-large-1.7", "ai21/jamba-large-1.7", 256000},
		} {
			show, err := cli.NewParser("SHOW MODEL '" + tc.alias + "';").Parse(mode == "admin")
			if err != nil {
				t.Fatal(err)
			}
			shown, err := execute(show)
			if err != nil {
				t.Fatal(err)
			}
			detail, ok := shown.(*cli.CommonDataResponse)
			if !ok || detail.Data["name"] != tc.name || detail.Data["context_length"] != tc.tokens {
				t.Fatalf("%s SHOW MODEL %q lost metadata", mode, tc.alias)
			}
		}
		if mode == "user" {
			command, err = cli.NewParser(`LIST PROVIDER 'GiteeAI' INSTANCE 'primary' MODELS SYNC;`).Parse(false)
			if err != nil {
				t.Fatal(err)
			}
			result, err = client.ExecuteUserCommand(command)
			if err != nil {
				t.Fatal(err)
			}
			response, ok := result.(*cli.CommonResponse)
			if !ok {
				t.Fatalf("unexpected CLI response %T", result)
			}
			encoded, err := json.Marshal(response.Data)
			var discovered []modelModule.SupportedModel
			if err != nil || json.Unmarshal(encoded, &discovered) != nil || !reflect.DeepEqual(discovered, expected) {
				t.Fatal("handler/CLI lost metadata or changed inventory identity")
			}
			fail.Store(true)
			if result, err := client.ExecuteUserCommand(command); err == nil || result != nil {
				t.Fatal("malformed provider inventory reported partial success")
			}
		}
	}
	if binary := os.Getenv("MULTIRAG_DISCOVERY_CLI"); binary != "" {
		syntax := `SHOW MODEL 'bge-m3';`
		j.Event("reserve-cli-process", map[string]any{"binary": binary, "syntax": syntax})
		cmd := exec.CommandContext(t.Context(), binary, "-h", u.Host, "-t", "fixture-qwen-owner", "-o", "json", syntax)
		cmd.Dir = t.TempDir()
		cmd.Env = append(os.Environ(), "MULTIRAG_CLI_HISTORY="+filepath.Join(cmd.Dir, "history"))
		output, err := cmd.CombinedOutput()
		var shown []struct {
			Name          string `json:"name"`
			ContextLength int    `json:"context_length"`
			MaxDimension  *int   `json:"max_dimension"`
		}
		if err != nil || json.Unmarshal(output, &shown) != nil || len(shown) != 1 ||
			shown[0].Name != "BAAI/bge-m3" || shown[0].ContextLength != 8192 ||
			shown[0].MaxDimension == nil || *shown[0].MaxDimension != 1024 {
			t.Fatalf("compiled CLI did not follow the merged catalog alias: %v %s", err, output)
		}
		j.Event("cli-process-exit", map[string]any{"pid": cmd.Process.Pid, "exit": cmd.ProcessState.ExitCode(), "resolvedModel": shown[0].Name})
	}
	remoteBefore := calls.Load()
	if result, err := svc.ListSupportedModels(t.Context(), "GiteeAI", "primary", "foreign"); err == nil || result != nil || calls.Load() != remoteBefore {
		t.Fatal("foreign ownership reached provider")
	}
	for _, target := range []string{"/api/v1/all-models", "/api/v1/admin/all-models"} {
		response, err := http.Get(api.URL + target)
		if err != nil {
			t.Fatal(err)
		}
		response.Body.Close()
		if response.StatusCode != http.StatusUnauthorized {
			t.Fatal("unauthenticated catalog accepted")
		}
	}
	if snapshot() != before {
		t.Fatal("catalog, discovery, success or failure changed SQL inventory/bindings")
	}
	j.Event("qwen-consumer-contract", map[string]any{"models": len(catalog), "inventoryRows": len(expected), "knownAliasesAndCapabilities": true, "rawIDsAndOrderPreserved": true, "SQLUnchanged": true, "snapshotBefore": before, "snapshotAfter": snapshot(), "cliParserClient": true, "userCatalogListShow": true, "adminCatalogEditionReadback": true, "registeredModelResolved": true, "identityBoundary": "controlled route middleware", "providerBoundary": "controlled HTTP inventory only"})
}
