package router

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

// Exercise the registered authentication middleware and handlers, then read
// committed state over the fixture's independent SQL connection.
func TestSearchAvatarAndSessionMessagesHTTPAndSQL(t *testing.T) {
	t.Setenv("CHUNK_FEEDBACK_ENABLED", "false")
	f := newChatRESTFixture(t)
	f.router.searchHandler = handler.NewSearchHandler(service.NewSearchService(), service.NewUserService())
	app := gin.New()
	f.router.Setup(app)
	api := testsupport.NewHTTP(t, app)
	request := func(method, path, token, body string, wantHTTP int, wantCode common.ErrorCode) json.RawMessage {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), method, api.URL+"/api/v1/"+path, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		resp, err := api.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var envelope struct {
			Code    *common.ErrorCode
			Data    json.RawMessage
			Message string
		}
		if err := json.NewDecoder(resp.Body).Decode(&envelope); err != nil {
			t.Fatalf("%s %s: HTTP %d: %v", method, path, resp.StatusCode, err)
		}
		if envelope.Code == nil {
			t.Fatalf("%s %s: missing application status", method, path)
		}
		if resp.StatusCode != wantHTTP || *envelope.Code != wantCode {
			t.Fatalf("%s %s: HTTP %d code %v (%s), want HTTP %d code %d", method, path, resp.StatusCode, *envelope.Code, envelope.Message, wantHTTP, wantCode)
		}
		return envelope.Data
	}

	active := "1"
	if err := f.DB.AutoMigrate(&entity.Search{}); err != nil {
		t.Fatal(err)
	}
	original := "original"
	search := entity.Search{ID: utility.GenerateUUID(), Name: "demo", TenantID: f.owner, CreatedBy: f.owner, Avatar: &original, Status: &active, SearchConfig: entity.JSONMap{"keep": true}}
	if err := f.DB.Create(&search).Error; err != nil {
		t.Fatal(err)
	}
	searchPath := "searches/" + search.ID
	checkAvatar := func(want string) {
		t.Helper()
		var avatar string
		var keep bool
		err := f.Read.QueryRow("SELECT avatar,(search_config->>'keep')::boolean FROM t_ai_search WHERE id=$1 AND tenant_id=$2 AND created_by=$2", search.ID, f.owner).Scan(&avatar, &keep)
		if err != nil || avatar != want || !keep {
			t.Fatalf("stored avatar=%q keep=%v err=%v, want %q", avatar, keep, err, want)
		}
	}
	change := `{"name":"demo","search_config":{"new":true},"avatar":"updated"}`
	request("PUT", searchPath, "", change, 401, common.CodeUnauthorized)
	request("PUT", searchPath, f.foreign, change, 200, common.CodeAuthenticationError)
	request("PUT", searchPath, f.jwt, `{"name":"demo","search_config":{},"avatar":123}`, 400, common.CodeBadRequest)
	checkAvatar(original)
	for _, step := range []struct{ body, want string }{
		{change, "updated"},
		{`{"name":"demo","search_config":{}}`, "updated"},
		{`{"name":"demo","search_config":{},"avatar":null}`, "updated"},
		{`{"name":"demo","search_config":{},"avatar":""}`, ""},
	} {
		var got entity.Search
		raw := request("PUT", searchPath, f.jwt, step.body, 200, common.CodeSuccess)
		if err := json.Unmarshal(raw, &got); err != nil || got.ID != search.ID || got.Avatar == nil || *got.Avatar != step.want || got.SearchConfig["new"] != true {
			t.Fatalf("search response %s, want avatar=%q err=%v", raw, step.want, err)
		}
		checkAvatar(step.want)
	}

	chatID, otherID := utility.GenerateUUID(), utility.GenerateUUID()
	for _, id := range []string{chatID, otherID} {
		chat := entity.Chat{ID: id, TenantID: f.owner, LLMID: "example", LLMSetting: entity.JSONMap{}, PromptConfig: entity.JSONMap{}, KBIDs: entity.JSONSlice{}, Status: &active}
		if err := f.DB.Create(&chat).Error; err != nil {
			t.Fatal(err)
		}
	}
	encode := func(v any) json.RawMessage {
		t.Helper()
		raw, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return raw
	}
	messages := []map[string]any{
		{"role": "assistant", "content": "welcome"},
		{"role": "user", "id": "a"}, {"role": "assistant", "id": "a"},
		{"role": "user", "id": "b"}, {"role": "assistant", "id": "b"},
		{"role": "user", "id": "c"}, {"role": "assistant", "id": "c"},
	}
	refs := []any{nil,
		map[string]any{"chunks": []any{map[string]any{"chunk_id": "hit", "kb_id": "kb", "vector": []int{1, 2}}}},
		map[string]any{"chunks": []any{}, "doc_aggs": []string{"keep"}},
	}
	row := entity.ChatSession{ID: utility.GenerateUUID(), DialogID: chatID, UserID: &f.owner, Message: encode(messages), Reference: encode(refs)}
	if err := f.DB.Create(&row).Error; err != nil {
		t.Fatal(err)
	}
	checkSession := func() {
		t.Helper()
		var ok bool
		err := f.Read.QueryRow(`SELECT message=$1::jsonb AND reference=$2::jsonb FROM t_ai_conversations WHERE dialog_id=$3 AND id=$4`, string(encode(messages)), string(encode(refs)), chatID, row.ID).Scan(&ok)
		if err != nil || !ok {
			t.Fatalf("session mismatch, want messages=%s refs=%s err=%v", encode(messages), encode(refs), err)
		}
	}
	path := "chats/" + chatID + "/sessions/" + row.ID + "/messages/b"
	const down = `{"thumbup":false,"feedback":"wrong"}`
	for _, op := range []struct{ method, path, body string }{{"DELETE", path, ""}, {"PUT", path + "/feedback", down}} {
		request(op.method, op.path, "", op.body, 401, common.CodeUnauthorized)
		request(op.method, op.path, f.foreign, op.body, 200, common.CodeAuthenticationError)
		request(op.method, strings.Replace(op.path, chatID, otherID, 1), f.jwt, op.body, 200, common.CodeDataError)
		request(op.method, strings.Replace(op.path, "/messages/b", "/messages/missing", 1), f.jwt, op.body, 200, common.CodeDataError)
	}
	feedback := path + "/feedback"
	request("PUT", feedback, f.jwt, `{"thumbup":"false"}`, 200, common.CodeDataError)
	request("PUT", feedback, f.jwt, `{"thumbup":false,"feedback":2}`, 200, common.CodeDataError)
	request("PUT", feedback, f.jwt, `{"thumbup":false,"thumbup":true}`, 200, common.CodeArgumentError)
	checkSession()
	type responsePayload struct {
		ID        string
		Messages  []map[string]any
		Reference []*struct {
			Chunks  []map[string]any
			DocAggs []string `json:"doc_aggs"`
		}
	}
	for _, step := range []struct {
		body string
		vote bool
	}{
		{down, false},
		{`{"thumbup":true,"feedback":null}`, true},
	} {
		raw := request("PUT", feedback, f.jwt, step.body, 200, common.CodeSuccess)
		var response responsePayload
		if err := json.Unmarshal(raw, &response); err != nil || response.ID != row.ID || len(response.Messages) != 7 || response.Messages[4]["thumbup"] != step.vote {
			t.Fatalf("feedback response %s err=%v", raw, err)
		}
		got := response.Reference
		if len(got) != 3 || got[0] != nil || got[1] == nil || len(got[1].Chunks) != 1 || got[1].Chunks[0]["id"] != "hit" || got[1].Chunks[0]["dataset_id"] != "kb" {
			t.Fatalf("feedback references %s", raw)
		}
		if _, exposed := got[1].Chunks[0]["vector"]; exposed {
			t.Fatal("stored vector exposed in feedback response")
		}
		messages[4]["thumbup"] = step.vote
		if step.vote {
			delete(messages[4], "feedback")
		} else {
			messages[4]["feedback"] = "wrong"
		}
		checkSession()
	}
	raw := request("DELETE", path, f.key, "", 200, common.CodeSuccess)
	var response responsePayload
	if err := json.Unmarshal(raw, &response); err != nil || response.ID != row.ID || len(response.Messages) != 5 || response.Messages[3]["id"] != "c" {
		t.Fatalf("delete response %s err=%v", raw, err)
	}
	got := response.Reference
	if len(got) != 2 || got[0] != nil || got[1] == nil || len(got[1].DocAggs) != 1 || got[1].DocAggs[0] != "keep" {
		t.Fatalf("delete references %s", raw)
	}
	messages = append(messages[:3], messages[5:]...)
	refs = append(refs[:1], refs[2:]...)
	checkSession()
	request("DELETE", path, f.jwt, "", 200, common.CodeDataError)
	checkSession()
}
