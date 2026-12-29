package router

import (
	"context"
	"io"

	"encoding/json"
	"fmt"
	"github.com/gin-gonic/gin"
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
		case "stream-private":
			w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
			for _, delta := range []string{`{"reasoning_content":"private-one"}`, `{"content":"<thi"}`, `{"content":"nk>private-two</think>go"}`, `{"content":"go"}`} {
				fmt.Fprintf(w, "data: {\"choices\":[{\"index\":0,\"delta\":%s}]}\n\n", delta)
			}
			fmt.Fprint(w, "data: [DONE]\n\n")
			return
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
		return entity.JSONMap{"components": map[string]any{"hello": map[string]any{"obj": map[string]any{"component_name": "Begin", "input_form": map[string]any{"question": "stale"}, "prologue": "stale", "mode": "stale",
			"params": map[string]any{"prologue": text, "mode": "conversational", "inputs": map[string]any{"topic": map[string]any{"type": "line", "name": "Topic"}}},
		}}}}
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
	if err := redisengine.InitWithConfig(t.Context(), f.Config.Redis); err != nil {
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
	bound, sourceAgent, second := utility.GenerateUUID(), "agent", utility.GenerateUUID()
	if err := f.DB.Create(&entity.APIToken{Token: utility.GenerateUUID(), Beta: &bound, TenantID: f.owner, Source: &sourceAgent, DialogID: &agent}).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Create(&entity.UserCanvas{ID: second, Title: &title, UserID: f.owner, Permission: "me", DSL: dsl("second")}).Error; err != nil {
		t.Fatal(err)
	}
	secondLogs := "agentbots/" + second + "/logs/" + message
	call("GET", secondLogs, bound, "", false)
	for _, path := range []string{secondLogs, "agentbots/" + agent + "/logs/" + utility.GenerateUUID()} {
		if got := call("GET", path, f.beta, "", true); len(got.(map[string]any)) != 0 {
			t.Fatal("log escaped its canvas or message")
		}
	}
	call("GET", "agentbots/"+agent+"/logs/invalid%20message", bound, "", false)
	result, _ := json.Marshal(call("GET", logs, f.beta, "", true))
	scoped, _ := json.Marshal(call("GET", logs, bound, "", true))
	if string(scoped) != string(result) {
		t.Fatal("bound log differs")
	}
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
		if item["prologue"] != map[bool]string{true: "published", false: "draft"}[release] || item["mode"] != "conversational" || item["inputs"].(map[string]any)["topic"].(map[string]any)["name"] != "Topic" {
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
	t.Run("private reasoning stays out of the stream and history", func(t *testing.T) {
		app := gin.New()
		f.router.Setup(app)
		server := testsupport.NewHTTP(t, app)
		body := strings.Replace(ask("stream-private"), `"stream":false`, `"stream":true`, 1)
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPost, server.URL+"/api/v1/"+base+"/completions", strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+beta)
		res, err := server.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		raw, err := io.ReadAll(res.Body)
		stream := string(raw)
		if err != nil || res.StatusCode != 200 || !strings.HasSuffix(stream, "data: [DONE]\n\n") || strings.Count(stream, "[DONE]") != 1 || strings.Contains(stream, "private-") || strings.Contains(stream, "reasoning_content") {
			t.Fatal("invalid public stream or private reasoning exposed", res.StatusCode)
		}
		var answer, mid string
		starts, ends, finals, done := 0, 0, 0, 0
		for _, line := range strings.Split(stream, "\n") {
			if !strings.HasPrefix(line, "data: ") || line == "data: [DONE]" {
				continue
			}
			var frame struct {
				Code int
				Data any
			}
			if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &frame); err != nil || frame.Code != 0 || done != 0 {
				t.Fatal("invalid stream envelope", err)
			}
			if frame.Data == true {
				done++
				continue
			}
			d, ok := frame.Data.(map[string]any)
			if !ok || d["session_id"] != sid || finals != 0 {
				t.Fatal("unexpected frame")
			}
			if mid == "" {
				mid, _ = d["id"].(string)
			}
			if len(mid) != 32 || d["id"] != mid {
				t.Fatal("message identity lost")
			}
			text, ok := d["answer"].(string)
			if !ok {
				t.Fatal("missing answer")
			}
			switch {
			case d["final"] == true:
				finals++
				if text != "" || d["reference"] == nil {
					t.Fatal("final frame replays answer or lacks reference")
				}
			case d["final"] != false:
				t.Fatal("missing explicit delta flag")
			case d["start_to_think"] == true:
				starts++
				if text != "" || starts != ends+1 {
					t.Fatal("invalid thinking start")
				}
			case d["end_to_think"] == true:
				ends++
				if text != "" || ends != starts {
					t.Fatal("invalid thinking end")
				}
			default:
				if starts != ends {
					t.Fatal("reasoning sent as visible text")
				}
				answer += text
			}
		}
		if answer != "gogo" || starts == 0 || ends != starts || finals != 1 || done != 1 {
			t.Fatalf("unexpected deltas, answer length=%d, starts=%d ends=%d finals=%d done=%d", len(answer), starts, ends, finals, done)
		}
		var history []byte
		if err := f.Read.QueryRow("SELECT message FROM t_ai_api4conversations WHERE id=$1 AND dialog_id=$2 AND user_id=$3 AND round=3", sid, id, f.owner).Scan(&history); err != nil {
			t.Fatal(err)
		}
		var turns []map[string]any
		if json.Unmarshal(history, &turns) != nil || len(turns) != 7 || turns[6]["id"] != mid || turns[6]["content"] != answer || strings.Contains(string(history), "private-") {
			t.Fatal("incorrect public history")
		}
	})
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

type sharedSearchProbe struct {
	calls atomic.Int64
}

func (p *sharedSearchProbe) RetrievalTest(context.Context, *service.RetrievalTestRequest, string) (*service.RetrievalTestResponse, error) {
	p.calls.Add(1)
	return &service.RetrievalTestResponse{}, nil
}

func TestSharedSearchRetrievalRouteScratch(t *testing.T) {
	f := newChatRESTFixture(t)
	probe := &sharedSearchProbe{}
	f.router.SetSearchbotHandler(handler.NewSearchbotHandler(nil, probe))
	app := gin.New()
	f.router.Setup(app)
	server := testsupport.NewHTTP(t, app)
	for _, tc := range []struct {
		name   string
		token  string
		status int
		code   int
	}{
		{"retrieval_test", f.beta, http.StatusNotFound, 0},
		{"retrieval-test", f.beta, http.StatusNotFound, 0},
		{"retrieval", "", http.StatusOK, 102},
		{"retrieval", f.key, http.StatusOK, 102},
		{"retrieval", f.beta, http.StatusOK, 0},
		{"retrieval", f.jwt, http.StatusOK, 0},
	} {
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPost, server.URL+"/api/v1/searchbots/"+tc.name, strings.NewReader(`{"kb_id":"dataset","question":"text"}`))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if tc.token != "" {
			req.Header.Set("Authorization", "Bearer "+tc.token)
		}
		before := probe.calls.Load()
		resp, err := server.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		var result struct {
			Code    *int   `json:"code"`
			Message string `json:"message"`
		}
		if tc.status == http.StatusOK {
			err = json.NewDecoder(resp.Body).Decode(&result)
		}
		resp.Body.Close()
		if resp.StatusCode != tc.status {
			t.Fatalf("%s: HTTP %d, want %d", tc.name, resp.StatusCode, tc.status)
		}
		wantCalls := int64(0)
		if tc.status == http.StatusOK {
			if err != nil || result.Code == nil || *result.Code != tc.code || resp.Header.Get("Cache-Control") != "no-store" {
				t.Fatalf("retrieval invalid response code or cache policy: %v %v", result, err)
			}
			if tc.code == 0 {
				wantCalls = 1
			} else if result.Message != "Authorization is not valid!" {
				t.Fatalf("unexpected denial: %s", result.Message)
			}
		}
		if got := probe.calls.Load() - before; got != wantCalls {
			t.Fatalf("%s calls %d, want %d", tc.name, got, wantCalls)
		}
	}
}
