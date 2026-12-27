package router

import (
	"context"
	"encoding/json"
	"fmt"
	redisengine "multirag/internal/engine/redis"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

func TestBotLifecycleScratch(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}, &entity.UserCanvas{}, &entity.UserCanvasVersion{}, &entity.TenantLLM{}); err != nil {
		t.Fatal(err)
	}
	var calls atomic.Int64
	model := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body struct {
			Messages []map[string]any
			Model    string
		}
		if r.URL.Path != "/chat/completions" || json.NewDecoder(r.Body).Decode(&body) != nil || len(body.Messages) == 0 || body.Model != "kimi-k2.5" {
			t.Error("invalid model binding")
			http.Error(w, "bad request", 400)
			return
		}
		switch body.Messages[len(body.Messages)-1]["content"] {
		case "fail":
			http.Error(w, "upstream-private-message", 400)
			return
		case "second":
			if len(body.Messages) < 4 || body.Messages[len(body.Messages)-2]["content"] != "answer" {
				t.Error("session lost prior turns")
			}
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}]}`)
	}))
	provider := dao.GetModelProviderManager().FindProvider("Moonshot")
	if provider == nil {
		t.Fatal("missing provider")
	}
	original := provider.URL["default"]
	provider.URL["default"] = model.URL
	t.Cleanup(func() { provider.URL["default"] = original })
	id, other, agent := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	active, title, beta, source := "1", "Scoped Bot", utility.GenerateUUID(), "dialog"
	for _, row := range []any{
		&entity.TenantModelProvider{ID: f.Prefix, TenantID: f.owner, ProviderName: "Moonshot"},
		&entity.TenantModelInstance{ID: f.Prefix + "instance", ProviderID: f.Prefix, InstanceName: "default", APIKey: utility.GenerateUUID(), Extra: "{}"},
		&entity.APIToken{Token: utility.GenerateUUID(), Beta: &beta, TenantID: f.owner, Source: &source, DialogID: &id},
		&entity.Chat{ID: id, TenantID: f.owner, Name: &title, LLMID: "kimi-k2.5@default@Moonshot", LLMSetting: entity.JSONMap{}, PromptConfig: entity.JSONMap{"system": "rules", "prologue": "welcome", "tavily_api_key": "not-for-readback"}, KBIDs: entity.JSONSlice{}, Status: &active},
		&entity.Chat{ID: other, TenantID: f.owner, LLMID: "chat", LLMSetting: entity.JSONMap{}, PromptConfig: entity.JSONMap{}, KBIDs: entity.JSONSlice{}, Status: &active},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	dsl := func(text string) entity.JSONMap {
		return entity.JSONMap{"components": map[string]any{"hello": map[string]any{"obj": map[string]any{"component_name": "Begin", "input_form": map[string]any{"question": "value"}, "prologue": text, "mode": "Agent"}}}}
	}
	if err := f.DB.Create(&entity.UserCanvas{ID: agent, Title: &title, UserID: f.owner, Permission: "me", DSL: dsl("draft")}).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Create(&entity.UserCanvasVersion{ID: utility.GenerateUUID(), UserCanvasID: agent, Release: true, DSL: dsl("published")}).Error; err != nil {
		t.Fatal(err)
	}
	f.router.botHandler = handler.NewBotHandler(service.NewBotService(service.NewAgentService(), service.NewChatSessionService()))
	call := f.serve(t)
	base := "chatbots/" + id
	if redisengine.Get() != nil {
		t.Fatal("expected private Redis client")
	}
	if err := redisengine.Init(&f.Config.Redis); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := redisengine.Close(); err != nil {
			t.Error(err)
		}
	})
	message, task := utility.GenerateUUID(), utility.GenerateUUID()
	logs := "agentbots/" + agent + "/logs/" + message
	for _, auth := range []string{f.key, f.jwt, beta, f.foreign, ""} {
		call("GET", logs, auth, "", false)
	}
	call("GET", logs, f.beta, "", true)
	index := "agent-log-task:" + agent + ":" + message
	trace := task + "-" + message + "-logs"
	f.Journal.Event("reserve-agent-log", map[string]any{"keys": []string{index, trace}})
	t.Cleanup(func() {
		ctx := context.Background()
		if err := f.Redis.Del(ctx, index, trace).Err(); err != nil {
			t.Error(err)
		}
		n, err := f.Redis.Exists(ctx, index, trace).Result()
		f.Journal.Event("agent-log-cleanup", map[string]any{"absent": err == nil && n == 0, "keys": []string{index, trace}})
		if err != nil || n != 0 {
			t.Error("agent log cleanup failed")
		}
	})
	if err := f.Redis.Set(t.Context(), index, `"`+task+`"`, time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	if err := f.Redis.Set(t.Context(), trace, `[{"component_id":"Step","trace":[{"path":"Agent","tool_name":"lookup","elapsed_time":0.1,"arguments":"hidden","result":"hidden"}]}]`, time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	result, _ := json.Marshal(call("GET", logs, f.beta, "", true))
	if strings.Contains(string(result), "hidden") || !strings.Contains(string(result), "lookup") {
		t.Fatalf("unsafe tool timeline: %s", result)
	}
	if err := f.Redis.Set(t.Context(), trace, "invalid", time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	call("GET", logs, f.beta, "", false)
	call("GET", "agentbots/"+other+"/logs/"+message, f.beta, "", false)
	for _, credential := range []string{"", f.key, f.foreign, "invalid"} {
		call("GET", base+"/info", credential, "", false)
		call("POST", base+"/completions", credential, `{"stream":false}`, false)
	}
	call("GET", "chatbots/"+other+"/info", beta, "", false)
	// A matching beta must never be chosen arbitrarily across tenants.
	ambiguous := utility.GenerateUUID()
	for _, tenant := range []string{f.owner, "other-tenant"} {
		if err := f.DB.Create(&entity.APIToken{Token: utility.GenerateUUID(), Beta: &ambiguous, TenantID: tenant, Source: &source, DialogID: &id}).Error; err != nil {
			t.Fatal(err)
		}
	}
	call("GET", base+"/info", ambiguous, "", false)
	call("GET", "agentbots/"+agent+"/inputs", beta, "", false)
	call("GET", "agentbots/"+agent+"/inputs", f.foreign, "", false)
	call("POST", "agentbots/"+agent+"/completions", f.foreign, `{"stream":false}`, false)
	for _, release := range []bool{true, false} {
		item := call("GET", fmt.Sprintf("agentbots/%s/inputs?release=%t", agent, release), f.beta, "", true).(map[string]any)
		if item["prologue"] != map[bool]string{true: "published", false: "draft"}[release] || item["inputs"].(map[string]any)["question"] != "value" {
			t.Fatal("wrong release inputs")
		}
	}
	for _, auth := range []string{beta, f.jwt, f.beta} {
		info := call("GET", base+"/info", auth, "", true).(map[string]any)
		raw, _ := json.Marshal(info)
		if info["has_tavily_key"] != true || info["title"] != title || strings.Contains(string(raw), "not-for-readback") {
			t.Fatal("unsafe info projection")
		}
	}
	sid := call("POST", base+"/completions", beta, `{"stream":false}`, true).(map[string]any)["session_id"].(string)
	if len(sid) != 32 {
		t.Fatal("session ID exceeds Python schema")
	}
	ask := func(question string) string {
		return `{"stream":false,"session_id":"` + sid + `","question":"` + question + `"}`
	}
	call("POST", "chatbots/"+other+"/completions", f.beta, ask("blocked"), false)
	call("POST", base+"/completions", f.foreign, ask("blocked"), false)
	if calls.Load() != 0 {
		t.Fatal("denied request reached provider")
	}
	var ids []string
	for _, question := range []string{"first", "second"} {
		got := call("POST", base+"/completions", beta, ask(question), true).(map[string]any)
		mid, _ := got["id"].(string)
		if got["answer"] != "answer" || got["session_id"] != sid || got["final"] != true || len(mid) != 32 || got["reference"] == nil {
			t.Fatal("bot history response")
		}
		ids = append(ids, mid)
	}
	call("POST", base+"/completions", beta, ask("fail"), false)
	var turns, refs []byte
	if err := f.Read.QueryRow("SELECT message, reference FROM t_ai_api4conversations WHERE id=$1 AND dialog_id=$2 AND user_id=$3 AND round=2", sid, id, f.owner).Scan(&turns, &refs); err != nil {
		t.Fatal(err)
	}
	var messages []map[string]any
	if json.Unmarshal(turns, &messages) != nil || len(messages) != 5 || messages[4]["content"] != "answer" || messages[3]["content"] != "second" {
		t.Fatal("session mutation outside successful turns")
	}
	var references []map[string]any
	if json.Unmarshal(refs, &references) != nil || len(references) != 2 || ids[0] == ids[1] {
		t.Fatal("reference alignment", string(refs))
	}
	for i, mid := range ids {
		if messages[1+i*2]["id"] != mid || messages[2+i*2]["id"] != mid || messages[1+i*2]["created_at"] == nil || messages[2+i*2]["created_at"] == nil {
			t.Fatal("mismatched public and stored ID")
		}
	}
	for _, src := range []any{"agent", "none", "", nil} {
		if err := f.DB.Model(&entity.API4Conversation{}).Where("id = ?", sid).Update("source", src).Error; err != nil {
			t.Fatal(err)
		}
		call("POST", base+"/completions", beta, ask("legacy"), src != "agent")
	}
	if err := f.DB.Model(&entity.Chat{}).Where("id=?", id).Update("status", "0").Error; err != nil {
		t.Fatal(err)
	}
	call("POST", base+"/completions", beta, ask("blocked"), false)
}
