//go:build integration

package admin

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/cli"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/utility"
)

func TestProviderCommandsIntegration(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	f := newAdminFixture(t)
	if err := f.handler.catalog.LoadAllModels("../../configs/all_models.json"); err != nil {
		t.Fatal(err)
	}
	active := "1"
	if err := f.db.AutoMigrate(&entity.APIToken{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	no := false
	other := entity.User{ID: "other", Email: "other@example.invalid", Nickname: "other", Status: &active, IsSuperuser: &no, IsActive: true, IsAuthenticated: true}
	if err := f.db.Create(&other).Error; err != nil {
		t.Fatal(err)
	}
	for _, uid := range []string{"admin", "member", "other"} {
		if err := f.db.Create(&entity.Tenant{ID: uid, Status: &active, LLMID: "demo@primary@vllm"}).Error; err != nil {
			t.Fatal(err)
		}
		if err := f.db.Create(&entity.UserTenant{ID: uid, UserID: uid, TenantID: uid, Role: "owner", InvitedBy: uid, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	f.request(t, "GET", "/all-models", "", f.userToken, 403)
	f.request(t, "GET", "/providers", "", f.userToken, 403)
	f.request(t, "GET", "/roles/staff/default-models", "", f.userToken, 403)
	for _, text := range []string{"LIST AVAILABLE PROVIDERS;", "SHOW PROVIDER 'OpenAI';", "LIST PROVIDER 'OpenAI' MODELS;", "SHOW PROVIDER 'Groq' MODEL 'whisper-large-v3';", "LIST MODELS;", "SHOW MODEL 'bge-m3';", "LIST PROVIDERS;"} {
		if result, err := f.command(t, text); err != nil || result == nil {
			t.Fatalf("admin %s: %v", text, err)
		}
	}
	for i, text := range []string{"SHOW ROLE 'staff' DEFAULT MODELS;", "SET ROLE 'staff' DEFAULT CHAT '42';", "RESET ROLE 'staff' DEFAULT CHAT;", "ADD PROVIDER 'p';", "ADD PROVIDER 'p' INSTANCE 'i';", "ADD PROVIDER 'p' INSTANCE 'i' MODEL 'm';", "DELETE PROVIDER 'p' INSTANCE 'i' MODEL 'm';", "DELETE PROVIDER 'p' INSTANCE 'i';", "DELETE PROVIDER 'p';", "LIST PROVIDER 'p' INSTANCES;", "SHOW PROVIDER 'p' INSTANCE 'i';", "SHOW PROVIDER 'p' INSTANCE 'i' BALANCE;", "CHECK PROVIDER 'p' INSTANCE 'i';", "CHECK PROVIDER 'p' REGION '' KEY 'probe-canary';", "ALTER PROVIDER 'p' INSTANCE 'i' NAME 'j';", "LIST PROVIDER 'p' INSTANCE 'i' MODELS;", "ENABLE PROVIDER 'p' INSTANCE 'i' MODEL 'm';", "DISABLE PROVIDER 'p' INSTANCE 'i' MODEL 'm';"} {
		if _, err := f.command(t, text); err == nil || !strings.Contains(err.Error(), "not supported") || strings.Contains(err.Error(), "probe-canary") {
			t.Fatalf("edition boundary %d: %v", i, err)
		}
	}
	var rows int
	if err := f.reader.QueryRow("select count(*) from tenant_model_provider").Scan(&rows); err != nil || rows != 0 {
		t.Fatal("admin mutations persisted")
	}
	t.Log("7 admin catalog/list commands, 18 edition errors, 3 permission denials, independent SQL readback")
	old := local.GetAdminStatus()
	local.SetAdminStatus(0, "local integration")
	t.Cleanup(func() { local.SetAdminStatus(old.Status, old.Reason) })
	var checks, chats atomic.Int32
	vendor := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer local-canary" {
			t.Error("incorrect provider credential")
		}
		switch r.URL.Path {
		case "/v1/models":
			checks.Add(1)
			fmt.Fprint(w, `{"data":[{"id":"demo"}]}`)
		case "/v1/chat/completions":
			chats.Add(1)
			fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"local answer"}}]}`)
		default:
			t.Errorf("unexpected provider path %s", r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	defer vendor.Close()
	app := gin.New()
	app.Use(handler.NewAuthHandler().AuthMiddleware())
	h := handler.NewProviderHandler(service.NewUserService(), service.NewModelProviderService())
	p := app.Group("/api/v1/providers")
	p.PUT("", h.AddProvider)
	p.DELETE("/:provider_name", h.DeleteProvider)
	p.POST("/:provider_name/connection", h.CheckConnection)
	p.GET("/:provider_name/instances", h.ListProviderInstances)
	p.POST("/:provider_name/instances", h.CreateProviderInstance)
	p.DELETE("/:provider_name/instances", h.DropProviderInstance)
	inst := p.Group("/:provider_name/instances/:instance_name")
	inst.GET("", h.ShowProviderInstance)
	inst.PUT("", h.AlterProviderInstance)
	inst.GET("/connection", h.CheckInstanceConnection)
	inst.POST("/models", h.AddModel)
	inst.PATCH("/models/*model_name", h.AlterModel)
	inst.GET("/models", h.ListInstanceModels)
	inst.DELETE("/models", h.DropInstanceModels)
	app.POST("/api/v1/chat/to_model", h.ChatToModel)
	system := handler.NewSystemHandler(service.NewSystemService())
	app.GET("/api/v1/system/keys", system.ListAPIKeys)
	app.POST("/api/v1/system/keys", system.CreateKey)
	app.DELETE("/api/v1/system/keys/:key", system.DeleteKey)
	app.GET("/api/v1/system/tokens", system.ListAPIKeys)
	app.POST("/api/v1/system/tokens", system.CreateKey)
	app.DELETE("/api/v1/system/tokens/:key", system.DeleteKey)
	api := httptest.NewServer(app)
	defer api.Close()
	u, _ := url.Parse(api.URL)
	client := cli.NewMultiRAGClient("user")
	client.HTTPClient.Host = u.Hostname()
	client.HTTPClient.Port, _ = strconv.Atoi(u.Port())
	member := f.userToken
	otherJWT, err := utility.SignUserJWT(other.ID, server.GetSecretKey())
	if err != nil {
		t.Fatal(err)
	}
	run := func(text string, want bool) {
		t.Helper()
		cmd, err := cli.NewParser(text).Parse(false)
		if err != nil {
			t.Fatalf("parse %s: %v", strings.Fields(text)[0], err)
		}
		result, err := client.ExecuteUserCommand(cmd)
		if key := client.HTTPClient.APIKey; key != "" && strings.Contains(fmt.Sprint(result, err), key) {
			t.Fatal("key in result")
		}
		if (err == nil) != want || strings.Contains(fmt.Sprint(result, err), "local-canary") {
			t.Fatalf("unexpected %s result, success=%v", cmd.Type, err == nil)
		}
	}
	if err := f.db.Model(&entity.User{}).Where("id = ?", "member").Update("access_token", "test-session").Error; err != nil {
		t.Fatal(err)
	}
	client.HTTPClient.LoginToken = member
	run("CREATE KEY;", true)
	key := client.HTTPClient.APIKey
	var count int
	if key == "" || f.reader.QueryRow("select count(*) from t_ai_api_tokens where tenant_id='member' and token=$1", key).Scan(&count) != nil || count != 1 {
		t.Fatal("API key missing after creation")
	}
	run("LIST KEYS;", true)
	run("RESET KEY;", true)
	run("SET KEY '"+key+"';", true)
	run("SET KEY 'rejected-canary';", false)
	if client.HTTPClient.APIKey != key {
		t.Fatal("failed validation changed selected key")
	}
	run("DROP KEY '"+key+"';", true)
	if client.HTTPClient.APIKey != "" || f.reader.QueryRow("select count(*) from t_ai_api_tokens where tenant_id='member'").Scan(&count) != nil || count != 0 {
		t.Fatal("API key not cleared")
	}
	t.Log("created, listed, unset, validated, rejected replacement and deleted scoped API key with SQL readback")
	for owner, jwt := range map[string]string{"member": member, "other": otherJWT} {
		client.HTTPClient.LoginToken = jwt
		run("ADD PROVIDER 'vllm';", true)
		// A repeated PUT acknowledges an existing provider in this tenant.
		const providerQuery = "select count(*), min(id) from tenant_model_provider where tenant_id=$1 and lower(provider_name)='vllm'"
		var first, repeat string
		if err := f.reader.QueryRow(providerQuery, owner).Scan(&count, &first); err != nil || count != 1 || first == "" {
			t.Fatalf("initial provider for %s: %v", owner, err)
		}
		run("ADD PROVIDER 'vllm';", true)
		if err := f.reader.QueryRow(providerQuery, owner).Scan(&count, &repeat); err != nil || count != 1 || repeat != first {
			t.Fatalf("repeated provider PUT changed %s: %v", owner, err)
		}
		run("ADD PROVIDER 'vllm' INSTANCE 'primary' KEY 'local-canary' URL '"+vendor.URL+"/v1';", true)
		run("ADD MODEL 'demo' TO PROVIDER 'vllm' INSTANCE 'primary' CHAT TOKENS 64;", true)
	}
	client.HTTPClient.LoginToken = member
	run("LIST PROVIDER 'vllm' INSTANCES;", true)
	run("SHOW PROVIDER 'vllm' INSTANCE 'primary';", true)
	run("LIST PROVIDER 'vllm' INSTANCE 'primary' MODELS;", true)
	run("CHECK PROVIDER 'vllm' REGION '' KEY 'local-canary' URL '"+vendor.URL+"/v1';", true)
	run("CHECK INSTANCE 'primary' FROM 'vllm';", true)
	run("LIST PROVIDER 'vllm' INSTANCE 'primary' MODELS SYNC;", true)
	run("USE MODEL 'demo@primary@vllm';", true)
	run("CHAT MESSAGE 'hi';", true)
	if chats.Load() != 1 || checks.Load() < 3 {
		t.Fatal("missing driver calls")
	}
	read := func(uid, name, status, expectedKey string) string {
		t.Helper()
		var id, instance, selector, state, key string
		err := f.reader.QueryRow("select i.id,i.instance_name,i.api_key,t.llm_id,m.status from tenant_model_provider p join tenant_model_instance i on p.id=i.provider_id join tenant_model m on m.instance_id=i.id join t_ai_tenants t on p.tenant_id=t.id where p.tenant_id=$1 and m.model_name='demo'", uid).Scan(&id, &instance, &key, &selector, &state)
		if err != nil || instance != name || selector != "demo@"+name+"@vllm" || state != status || key != expectedKey {
			t.Fatalf("unexpected persisted row for %s: %v", uid, err)
		}
		return id
	}
	id := read("member", "primary", "active", "local-canary")
	change := func(method, suffix, body string, want bool) {
		t.Helper()
		req, _ := http.NewRequest(method, api.URL+"/api/v1/providers/vllm/instances/"+suffix, strings.NewReader(body))
		req.Header.Set("Authorization", member)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		raw, _ := io.ReadAll(resp.Body)
		var result struct{ Code *int }
		if json.Unmarshal(raw, &result) != nil || result.Code == nil || (*result.Code == 0) != want || strings.Contains(string(raw), "canary") {
			t.Fatal("invalid update response")
		}
	}
	change("PUT", "primary", `{"llm_name":"legacy","api_key":"wrong"}`, false)
	change("PUT", "primary", `{"model_name":"legacy"}`, false)
	run("ALTER PROVIDER 'vllm' INSTANCE 'primary' NAME 'backup';", true)
	if id != read("member", "backup", "active", "local-canary") {
		t.Fatal("instance identity changed")
	}
	run("ADD PROVIDER 'vllm' INSTANCE 'taken' KEY '' URL '"+vendor.URL+"/v1';", true)
	run("ALTER PROVIDER 'vllm' INSTANCE 'backup' KEY 'wrong' NAME 'taken';", false)
	read("member", "backup", "active", "local-canary")
	run("DISABLE MODEL 'demo' FROM 'vllm' 'backup';", true)
	read("member", "backup", "inactive", "local-canary")
	run("ENABLE MODEL 'demo' FROM 'vllm' 'backup';", true)
	change("PATCH", "backup/models/demo", `{"max_tokens":0,"model_type":["chat","vision"],"extra":{"thinking":true}}`, true)
	var extra string
	if err := f.reader.QueryRow("select extra from tenant_model where instance_id=$1", id).Scan(&extra); err != nil || !strings.Contains(extra, `"max_tokens":0`) || !strings.Contains(extra, `"thinking":true`) {
		t.Fatal("model attributes not persisted")
	}
	run("ALTER PROVIDER 'vllm' INSTANCE 'backup' KEY '';", true)
	read("member", "backup", "active", "")
	client.HTTPClient.LoginToken = otherJWT
	run("ALTER PROVIDER 'vllm' INSTANCE 'backup' NAME 'stolen';", false)
	run("DELETE PROVIDER 'vllm' INSTANCE 'backup';", false)
	client.HTTPClient.LoginToken = member
	run("DELETE PROVIDER 'vllm' INSTANCE 'backup' MODELS 'demo';", true)
	run("DELETE PROVIDER 'vllm' INSTANCE 'backup';", true)
	run("DELETE PROVIDER 'vllm' INSTANCE 'taken';", true)
	run("DELETE PROVIDER 'vllm';", true)
	if err := f.reader.QueryRow("select count(*) from tenant_model_provider where tenant_id='member'").Scan(&rows); err != nil || rows != 0 {
		t.Fatal("provider deletion not committed")
	}
	read("other", "primary", "active", "local-canary")
	t.Logf("2 isolated owners, checks=%d chats=%d, rename + defaults + key + metadata + deletion read back on independent connection", checks.Load(), chats.Load())
}
