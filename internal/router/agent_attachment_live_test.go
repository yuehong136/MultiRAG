package router

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/entity"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

func TestAgentSharedDownloadScratch(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.UserCanvas{}); err != nil {
		t.Fatal(err)
	}
	agentID, sessionID, other, doc := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	f.Journal.Event("reserve-agent-download", map[string]any{"agent": agentID, "sessions": []string{sessionID, other}, "document": doc})
	if err := f.DB.Create(&entity.UserCanvas{ID: agentID, UserID: f.owner}).Error; err != nil {
		t.Fatal(err)
	}
	source := "agent"
	for id, role := range map[string]string{sessionID: "assistant", other: "user"} {
		history, err := json.Marshal([]map[string]any{
			{"role": role, "downloads": []map[string]any{{"doc_id": doc, "shared": true}}},
			{"role": "assistant", "downloads": []map[string]any{{"doc_id": doc}}},
		})
		if err != nil {
			t.Fatal(err)
		}
		if err = f.DB.Create(&entity.API4Conversation{ID: id, DialogID: agentID, UserID: f.owner, Message: history, Source: &source}).Error; err != nil {
			t.Fatal(err)
		}
	}
	blob := []byte("{\"code\":124,\"result\":\"accepted\"}")
	if err := f.Store.Put(t.Context(), f.owner, doc, blob); err != nil {
		t.Fatal(err)
	}
	f.ReadObject(t, f.owner, doc, blob)

	app := gin.New()
	f.router.Setup(app)
	server := testsupport.NewHTTP(t, app)
	path := "/api/v1/agents/attachments/" + doc
	scope := "?ext=json&filename=result.json&agent_id=" + agentID + "&session_id="
	get := func(action, query, auth string, want int) {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), http.MethodGet, server.URL+path+action+query, nil)
		if err != nil {
			t.Fatal(err)
		}
		if auth != "" {
			req.Header.Set("Authorization", "Bearer "+auth)
		}
		resp, err := server.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		body, err := io.ReadAll(resp.Body)
		if err != nil || resp.StatusCode != want || bytes.Equal(body, blob) != (want == 200) {
			t.Fatalf("download status %d, expected %d, bytes %d", resp.StatusCode, want, len(body))
		}
		if action == "/download" && (resp.Header.Get("Cache-Control") != "no-store" || resp.Header.Get("X-Content-Type-Options") != "nosniff") {
			t.Fatal("missing attachment response headers")
		}
	}
	get("/download", "", f.jwt, 200)
	get("/download", "", f.key, 200)
	get("/download", "", f.foreign, 404)
	get("/download", scope+sessionID, f.beta, 200)
	before := f.Store.Calls
	get("/download", scope+other, f.beta, 404)
	get("/download", scope+utility.GenerateUUID(), f.beta, 404)
	get("/download", scope+sessionID+"&session_id="+other, f.beta, 401)
	get("/download", scope+sessionID+"&agent_id="+agentID, f.beta, 401)
	get("/download", "", f.beta, 401)
	get("/download", scope+sessionID, "", 401)
	get("/preview", scope+sessionID, f.beta, 401)
	if result := f.DB.Model(&entity.APIToken{}).Where("tenant_id = ?", f.owner).Update("beta", nil); result.Error != nil || result.RowsAffected != 1 {
		t.Fatal("failed to revoke shared access")
	}
	get("/download", scope+sessionID, f.beta, 401)
	if f.Store.Calls != before || len(f.ObjectKeys(t)) != 1 {
		t.Fatal("denied shares must never read the object or alter storage")
	}
	f.ReadObject(t, f.owner, doc, blob)
}
