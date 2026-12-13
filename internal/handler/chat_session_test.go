package handler_test

import (
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport/scratch"
)

func TestChatSessionGetAndUpdateScratch(t *testing.T) {
	f := scratch.New(t)
	old := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = old })
	if err := f.DB.AutoMigrate(&entity.Chat{}, &entity.ChatSession{}, &entity.Tenant{}, &entity.User{}, &entity.UserTenant{}); err != nil {
		t.Fatal(err)
	}
	active, disabled, actor, member, foreign := "1", "0", "owner", "member", "foreign"
	name, icon := "initial", "avatar.png"
	for _, user := range []string{actor, member, foreign} {
		for _, row := range []any{&entity.User{ID: user, Status: &active, Email: user + "@example.invalid", Nickname: user}, &entity.Tenant{ID: user, Status: &active}, &entity.UserTenant{ID: user, TenantID: user, UserID: user, Status: &active, Role: "owner"}} {
			if err := f.DB.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := f.DB.Create(&entity.UserTenant{ID: "joined", TenantID: actor, UserID: member, Status: &active, Role: "normal"}).Error; err != nil {
		t.Fatal(err)
	}
	for id, tenant := range map[string]string{"one": actor, "two": actor, "hidden": actor, "theirs": foreign} {
		status := active
		if id == "hidden" {
			status = disabled
		}
		if err := f.DB.Create(&entity.Chat{ID: id, TenantID: tenant, Name: &id, Status: &status, Icon: &icon, PromptConfig: entity.JSONMap{"prologue": "hello"}, LLMSetting: entity.JSONMap{}, KBIDs: entity.JSONSlice{}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	wrapped := json.RawMessage(`{"messages":[{"role":"assistant","content":"hello"},{"role":"user","content":"q"}]}`)
	refs := json.RawMessage(`[{"chunks":[{"chunk_id":"c","content_with_weight":"text","doc_id":"doc","docnm_kwd":"title","kb_id":"dataset","vector":[1],"position_int":[1,2],"document_metadata":{"large":9007199254740993}}],"doc_aggs":[{"doc_id":"doc"}]},[]]`)
	for id, chat := range map[string]string{"legacy": "one", "other": "two", "foreign": "theirs", "hidden": "hidden"} {
		if err := f.DB.Create(&entity.ChatSession{ID: id, DialogID: chat, UserID: &actor, Name: &name, Message: wrapped, Reference: refs}).Error; err != nil {
			t.Fatal(err)
		}
	}
	svc := service.NewChatSessionService()
	h := handler.NewChatSessionHandler(svc, nil)
	api := gin.New()
	api.Use(func(c *gin.Context) {
		if actor := c.GetHeader("X-Actor"); actor != "" {
			c.Set("user", &entity.User{ID: actor})
		}
	})
	api.GET("/chats", handler.NewChatHandler(service.NewChatService(), nil).ListChats)
	api.GET("/chats/:chat_id/sessions", h.ListChatSessions)
	api.GET("/chats/:chat_id/sessions/:session_id", h.GetSession)
	api.PATCH("/chats/:chat_id/sessions/:session_id", h.UpdateSession)
	send := func(user, method, path, body string, code common.ErrorCode) any {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("X-Actor", user)
		w := httptest.NewRecorder()
		api.ServeHTTP(w, req)
		var env struct {
			Code    common.ErrorCode
			Data    any
			Message string
		}
		dec := json.NewDecoder(w.Body)
		dec.UseNumber()
		if err := dec.Decode(&env); err != nil || w.Code != 200 || env.Code != code || env.Message == "" {
			t.Fatal(user, method, path, w.Code, env, err)
		}
		if (body == "" || body == "{}") && method == "PATCH" && env.Message != "Request body cannot be empty" {
			t.Fatal(env)
		}
		return env.Data
	}
	list := send(actor, "GET", "/chats?page=2&page_size=1&orderby=id&desc=false", "", 0).(map[string]any)
	if list["total"] != json.Number("2") || len(list["chats"].([]any)) != 1 || list["chats"].([]any)[0].(map[string]any)["id"] != "two" {
		t.Fatal(list)
	}
	if got := send(actor, "GET", "/chats?keywords=one", "", 0).(map[string]any); got["total"] != json.Number("1") {
		t.Fatal(got)
	}
	path := "/chats/one/sessions/legacy"
	read := func() string {
		t.Helper()
		var row string
		if err := f.Read.QueryRow("select row_to_json(t)::text from t_ai_conversations t where id='legacy'").Scan(&row); err != nil {
			t.Fatal(err)
		}
		return row
	}
	before := read()
	send("", "GET", path, "", common.CodeUnauthorized)
	send(member, "GET", path, "", common.CodeAuthenticationError)
	send(foreign, "PATCH", path, `{"name":"denied"}`, common.CodeAuthenticationError)
	send(actor, "GET", "/chats/hidden/sessions/hidden", "", common.CodeAuthenticationError)
	for _, id := range []string{"foreign", "other", "missing"} {
		send(actor, "GET", "/chats/one/sessions/"+id, "", common.CodeDataError)
		send(actor, "PATCH", "/chats/one/sessions/"+id, `{"name":"denied"}`, common.CodeDataError)
	}
	for _, body := range []string{"", "{}", `{"name":"a","name":"b"}`, `{"name":"a"}{}`} {
		send(actor, "PATCH", path, body, common.CodeArgumentError)
	}
	for _, body := range []string{`{"name":" "}`, `{"name":3}`, `{"reference":[]}`, `{"messages":[]}`, `{"message":null}`} {
		send(actor, "PATCH", path, body, common.CodeDataError)
	}
	send(actor, "PATCH", path, `{"not_a_field":"bad"}`, common.CodeExceptionError)
	if read() != before {
		t.Fatal("rejected operation changed persisted state")
	}
	detail := send(actor, "GET", path, "", 0).(map[string]any)
	if detail["chat_id"] != "one" || detail["avatar"] != icon || len(detail["messages"].([]any)) != 2 || detail["dialog_id"] != nil || detail["message"] != nil {
		t.Fatal(detail)
	}
	chunk := detail["reference"].([]any)[0].(map[string]any)["chunks"].([]any)[0].(map[string]any)
	if chunk["id"] != "c" || chunk["document_id"] != "doc" || chunk["dataset_id"] != "dataset" || chunk["vector"] != nil || chunk["document_metadata"].(map[string]any)["large"] != json.Number("9007199254740993") {
		t.Fatal(chunk)
	}
	row := send(actor, "GET", "/chats/one/sessions", "", 0).([]any)[0].(map[string]any)
	if row["chat_id"] != "one" || len(row["messages"].([]any)) != 2 {
		t.Fatal(row)
	}
	rename := `{"name":"  ` + strings.Repeat("字", 270) + `  ","user_id":"spoof","chat_id":"other","dialog_id":"other","id":"spoof"}`
	result := send(actor, "PATCH", path, rename, 0).(map[string]any)
	if result["name"] != strings.Repeat("字", 255) || result["avatar"] != nil || result["user_id"] != actor || result["chat_id"] != "one" {
		t.Fatal(result)
	}
	var unchanged bool
	if err := f.Read.QueryRow("select name=$1 and user_id=$2 and dialog_id='one' and message=$3::jsonb and reference=$4::jsonb from t_ai_conversations where id='legacy'", strings.Repeat("字", 255), actor, string(wrapped), string(refs)).Scan(&unchanged); err != nil || !unchanged {
		t.Fatal("unexpected rename side effect", err)
	}
	if _, err := svc.SetChatSession(member, &service.SetChatSessionRequest{SessionID: "legacy", Name: "stolen"}); err == nil {
		t.Fatal("legacy rename bypassed ownership")
	}
	created, err := svc.SetChatSession(actor, &service.SetChatSessionRequest{DialogID: "one", Name: "new", IsNew: true})
	if err != nil || !strings.HasPrefix(string(created.Message), "[") {
		t.Fatal(created, err)
	}
	reopened := send(actor, "GET", "/chats/one/sessions/"+created.ID, "", 0).(map[string]any)
	if reopened["messages"].([]any)[0].(map[string]any)["content"] != "hello" {
		t.Fatal(reopened)
	}
	f.Journal.Event("chat-session-readback", map[string]any{"id": created.ID, "sql_rename_length": 255, "references_preserved": true, "total": 2})
}
