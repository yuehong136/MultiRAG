package router

import (
	"encoding/json"
	"github.com/gin-gonic/gin"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type chatRESTFixture struct {
	*scratch.Services
	owner, jwt, key, beta, foreign string
	router                         *Router
}

func newChatRESTFixture(t *testing.T) *chatRESTFixture {
	t.Helper()
	f := scratch.New(t)
	prevDB, prevKey, prevAdmin, prevStorage := dao.DB, server.GetSecretKey(), local.GetAdminStatus(), storage.GetStorageFactory().GetStorage()
	dao.DB = f.DB
	cfg := filepath.Join(t.TempDir(), "test.yml")
	if os.WriteFile(cfg, []byte("multirag:\n  secret_key: "+utility.GenerateUUID()+"\n"), 0600) != nil || server.Init(cfg) != nil || server.InitVariables(t.Context(), nil) != nil {
		t.Fatal("scratch signing secret")
	}
	server.SetSecretKey(utility.GenerateUUID())
	local.SetAdminStatus(0, "owned REST test")
	storage.GetStorageFactory().SetStorage(f.Store)
	t.Cleanup(func() {
		dao.DB = prevDB
		server.SetSecretKey(prevKey)
		local.SetAdminStatus(prevAdmin.Status, prevAdmin.Reason)
		storage.GetStorageFactory().SetStorage(prevStorage)
	})
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.APIToken{}, &entity.Chat{}, &entity.ChatSession{}, &entity.API4Conversation{}, &entity.Knowledgebase{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	x := &chatRESTFixture{Services: f, owner: f.Prefix + "owner", key: utility.GenerateUUID(), beta: utility.GenerateUUID()}
	for _, id := range []string{x.owner, f.Prefix + "other"} {
		active, token := "1", utility.GenerateUUID()
		for _, row := range []any{&entity.User{ID: id, Email: id + "@example.test", Nickname: id, AccessToken: &token, Status: &active, AccountKind: "local"}, &entity.Tenant{ID: id, LLMID: "chat-example@test@OpenAI", Status: &active}, &entity.UserTenant{ID: id, TenantID: id, UserID: id, Role: "owner", Status: &active}} {
			if err := f.DB.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
		jwt, err := utility.SignUserJWT(id, server.GetSecretKey())
		if err != nil {
			t.Fatal(err)
		}
		if id == x.owner {
			x.jwt = jwt
		} else {
			x.foreign = jwt
		}
	}
	if err := f.DB.Create(&entity.APIToken{Token: x.key, Beta: &x.beta, TenantID: x.owner}).Error; err != nil {
		t.Fatal(err)
	}
	users := service.NewUserService()
	x.router = &Router{authHandler: handler.NewAuthHandler(), userHandler: handler.NewUserHandler(users), chatHandler: handler.NewChatHandler(service.NewChatService(), users), chatSessionHandler: handler.NewChatSessionHandler(service.NewChatSessionService(), users)}
	return x
}
func (f *chatRESTFixture) serve(t *testing.T) func(string, string, string, string, bool) any {
	app := gin.New()
	f.router.Setup(app)
	server := testsupport.NewHTTP(t, app)
	return func(method, path, auth, body string, success bool) any {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), method, server.URL+"/api/v1/"+path, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if auth != "" {
			req.Header.Set("Authorization", "Bearer "+auth)
		}
		resp, err := server.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out struct {
			Code    *int
			Retcode *int
			Data    any
			Message any
		}
		if err = json.NewDecoder(resp.Body).Decode(&out); err != nil {
			t.Fatalf("%s %s %d %v", method, path, resp.StatusCode, err)
		}
		if out.Code == nil {
			out.Code = out.Retcode
		}
		if out.Code == nil || (*out.Code == 0) != success || resp.StatusCode >= 500 && success {
			t.Fatalf("%s %s HTTP %d: %v", method, path, resp.StatusCode, out.Message)
		}
		return out.Data
	}
}

func TestChatRESTSessionLifecycleScratch(t *testing.T) {
	f := newChatRESTFixture(t)
	call := f.serve(t)
	for _, body := range []string{`{"name":"x","top_k":2049}`, `{"name":"x","llm_setting":"bad"}`, `{"name":"x","kb_ids":["missing"]}`, `{"name":"x","dataset_ids":["missing"]}`, `{"name":"x","tenant_id":"foreign"}`} {
		call("POST", "chats", f.jwt, body, false)
	}
	call("POST", "chats", "", `{"name":"unauthorized"}`, false)
	// A legacy display name alone must never grant model access.
	call("POST", "chats", f.key, `{"name":"first"}`, false)
	provider, instance, model := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	for _, record := range []any{
		&entity.TenantModelProvider{ID: provider, TenantID: f.owner, ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: instance, ProviderID: provider, InstanceName: "test", APIKey: "fixture", Status: "active", Extra: "{}"},
		&entity.TenantModel{ID: model, ProviderID: provider, InstanceID: instance, ModelName: "chat-example", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: "{}"},
	} {
		if err := f.DB.Create(record).Error; err != nil {
			t.Fatal(err)
		}
	}
	row := call("POST", "chats", f.key, `{"name":" first ","prompt_config":{"prologue":"hello"},"similarity_threshold":0,"vector_similarity_weight":0,"top_n":0,"do_refer":false}`, true).(map[string]any)
	if row["name"] != "first" || row["tenant_id"] != f.owner || row["llm_id"] != "chat-example@test@OpenAI" || row["similarity_threshold"] != 0.0 || row["vector_similarity_weight"] != 0.0 {
		t.Fatal("chat default or explicit zero lost")
	}
	call("POST", "chats", f.jwt, `{"name":"first"}`, false)
	base := "chats/" + row["id"].(string)
	assertChatRESTReadback(t, f, call, row, base)
	call("PUT", base, f.foreign, `{"name":"stolen"}`, false)
	call("PATCH", base, f.key, `{"kb_ids":["missing"]}`, false)
	call("PUT", base, f.jwt, `{"prompt_config":{"prologue":"updated"},"name":"updated"}`, true)
	call("PATCH", base, f.jwt, `{"prompt_config":{"quote":false}}`, true)
	var name, prologue, binding string
	if err := f.Read.QueryRow("SELECT name,tenant_llm_id,prompt_config->>'prologue' FROM t_ai_dialogs WHERE id=$1 AND tenant_id=$2", row["id"], f.owner).Scan(&name, &binding, &prologue); err != nil || binding != model || name != "updated" || prologue != "updated" {
		t.Fatal("independent SQL update readback", err)
	}
	path := base + "/sessions"
	call("POST", path, f.foreign, "{}", false)
	for _, body := range []string{`{"name":""}`, `{"name":"  "}`, `{"name":2}`} {
		call("POST", path, f.jwt, body, false)
	}
	long := call("POST", path, f.jwt, `{"name":"`+strings.Repeat("名", 300)+`"}`, true).(map[string]any)
	if long["name"] != strings.Repeat("名", 255) {
		t.Fatal("session name must be truncated by rune")
	}
	call("DELETE", path, f.jwt, `{"ids":["`+long["id"].(string)+`"]}`, true)
	create := func() string {
		item := call("POST", path, f.jwt, `{"name":"  My session  ","user_id":"forged"}`, true).(map[string]any)
		if item["name"] != "My session" || item["user_id"] != f.owner || item["messages"].([]any)[0].(map[string]any)["content"] != "updated" {
			t.Fatal("session ownership/prologue")
		}
		return item["id"].(string)
	}
	a, b := create(), create()
	call("DELETE", path, f.foreign, `{"delete_all":true}`, false)
	for _, invalid := range []string{`{"delete_all":true,"ids":[]}`, `{"delete_all":"true"}`, `{"delete_all":false,"delete_all":true}`, `{"delete_all":true}{}`} {
		call("DELETE", path, f.jwt, invalid, false)
	}
	bucket := f.owner + "-downloads"
	id := utility.GenerateUUID()
	for _, key := range []string{id, id + ".upload.json"} {
		if err := f.Store.Put(t.Context(), bucket, key, []byte(key)); err != nil {
			t.Fatal(err)
		}
	}
	msg := `[{"role":"user","files":[{"id":"` + id + `","created_by":"` + f.owner + `"}]}]`
	if err := f.DB.Model(&entity.ChatSession{}).Where("id in ?", []string{a, b}).Update("message", json.RawMessage(msg)).Error; err != nil {
		t.Fatal(err)
	}
	result := call("DELETE", path, f.jwt, `{"ids":["`+a+`","`+a+`","unknown"]}`, true).(map[string]any)
	if result["success_count"] != 1.0 || len(result["errors"].([]any)) != 2 {
		t.Fatal("partial response mismatch")
	}
	f.ReadObject(t, bucket, id, []byte(id))
	storage.GetStorageFactory().SetStorage(nil)
	call("DELETE", path, f.key, `{"delete_all":true}`, false)
	var count int
	check := func(want int) {
		if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_conversations WHERE dialog_id=$1", row["id"]).Scan(&count); err != nil || count != want {
			t.Fatalf("independent SQL count=%d want=%d err=%v", count, want, err)
		}
	}
	check(1)
	storage.GetStorageFactory().SetStorage(f.Store)
	call("DELETE", path, f.key, `{"delete_all":true}`, true)
	check(0)
	if len(f.ObjectKeys(t)) != 0 {
		t.Fatal("unreferenced uploads survived deletion")
	}
}

func assertChatRESTReadback(t *testing.T, f *chatRESTFixture, call func(string, string, string, string, bool) any, row map[string]any, base string) {
	t.Helper()
	other := call("POST", "chats", f.jwt, `{"name":"Second"}`, true).(map[string]any)
	if other["top_n"] != 6.0 || other["top_k"] != 1024.0 || other["do_refer"] != "1" || other["similarity_threshold"] != 0.1 || other["vector_similarity_weight"] != 0.3 {
		t.Fatal("missing values lost their service defaults")
	}
	prompt := other["prompt_config"].(map[string]any)
	params := prompt["parameters"].([]any)
	if prompt["quote"] != true || prompt["system"] == "" || prompt["prologue"] == "" || prompt["empty_response"] == "" || len(params) != 2 || params[0].(map[string]any)["key"] != "knowledge" || params[0].(map[string]any)["optional"] != false || params[1].(map[string]any)["key"] != "date" || params[1].(map[string]any)["optional"] != true {
		t.Fatal("missing prompt defaults", prompt)
	}
	assertZero := func(item map[string]any) {
		t.Helper()
		if item["id"] != row["id"] || item["top_n"] != 0.0 || item["do_refer"] != "0" || item["similarity_threshold"] != 0.0 || item["vector_similarity_weight"] != 0.0 {
			t.Fatal("explicit zero values lost", item)
		}
	}
	assertZero(row)
	for path, count := range map[string]int{"chats": 2, "chats?keywords=first": 1, "chats?keywords=second": 1, "chats?keywords=unknown": 0} {
		items := call("GET", path, f.jwt, "", true).(map[string]any)
		if len(items["chats"].([]any)) != count || items["total"] != float64(count) {
			t.Fatal(path, items)
		}
		if path == "chats?keywords=first" {
			assertZero(items["chats"].([]any)[0].(map[string]any))
		}
		assertZero(call("GET", base, f.key, "", true).(map[string]any))
	}
	call("GET", "chats/unknown", f.jwt, "", false)
	call("POST", "chats", f.jwt, `{"name":"FIRST"}`, false)
	call("PUT", base, f.jwt, `{"name":"SECOND","top_n":3}`, false)
	call("PATCH", base, f.key, `{"name":"SECOND","top_n":3}`, false)
	call("PATCH", base, f.key, `{"prompt_config":[],"top_n":2}`, false)
	call("PATCH", base, f.key, `{"meta_data_filter":false,"top_n":2}`, false)
	call("PATCH", base, f.key, `{"name":"FIRST","do_refer":0}`, true)
	call("GET", base, f.foreign, "", false)
	membership := utility.GenerateUUID()
	active := "1"
	if err := f.DB.Create(&entity.UserTenant{ID: membership, TenantID: f.owner, UserID: f.Prefix + "other", Role: "normal", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	assertZero(call("GET", base, f.foreign, "", true).(map[string]any))
	call("DELETE", base, f.foreign, "", false)
	call("PATCH", base, f.foreign, `{"top_n":1}`, false)
	for _, change := range []map[string]any{{"role": "invite"}, {"role": "normal", "status": "0"}} {
		if err := f.DB.Model(&entity.UserTenant{}).Where("id = ?", membership).Updates(change).Error; err != nil {
			t.Fatal(err)
		}
		call("GET", base, f.foreign, "", false)
	}
	var n int
	if err := f.Read.QueryRow(`SELECT count(*) FROM t_ai_dialogs WHERE tenant_id=$1 AND id=$2 AND name='FIRST' AND top_n=0 AND top_k=1024 AND similarity_threshold=0 AND vector_similarity_weight=0 AND do_refer='0' AND status='1'`, f.owner, row["id"]).Scan(&n); err != nil || n != 1 {
		t.Fatal("independent zero-value SQL readback", n, err)
	}
	call("DELETE", "chats/"+other["id"].(string), f.jwt, "", true)
	call("POST", "chats", f.jwt, `{"name":"SECOND"}`, true)
}
