package handler_test

import (
	"context"
	"encoding/json"
	"errors"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/router"
	"multirag/internal/service"
	"multirag/internal/testsupport/scratch"
)

func TestAgentReleaseHTTPPostgres(t *testing.T) {
	f := scratch.New(t)
	old := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = old })
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(f.DB.AutoMigrate(&entity.User{}, &entity.UserTenant{}, &entity.Tenant{}, &entity.UserCanvas{}, &entity.UserCanvasVersion{}))
	owner, other, id := f.Prefix+"owner", f.Prefix+"other", f.Prefix+"canvas"
	active := "1"
	for _, uid := range []string{owner, other} {
		must(f.DB.Create(&entity.User{ID: uid, Nickname: uid, Email: uid + "@example.invalid", Status: &active}).Error)
		must(f.DB.Create(&entity.Tenant{ID: uid, Status: &active}).Error)
	}
	title := "Original"
	must(f.DB.Create(&entity.UserCanvas{ID: id, UserID: owner, Title: &title, Permission: "me", CanvasCategory: "agent_canvas", DSL: entity.JSONMap{"input": "draft"}}).Error)
	engine := gin.New()
	engine.Use(func(c *gin.Context) {
		if who := c.GetHeader("X-Test-User"); who != "" {
			c.Set("user", &entity.User{ID: who})
		}
	})
	h := handler.NewAgentHandler(service.NewAgentService())
	router.RegisterAgentExecutionRoutes(engine.Group("/api/v1"), h)
	const agents = "/api/v1/agents"
	engine.GET(agents, h.ListAgents)
	path := agents + "/" + id
	request := func(actor, method, url, payload string, want common.ErrorCode) json.RawMessage {
		t.Helper()
		req := httptest.NewRequest(method, url, strings.NewReader(payload))
		req.Header.Set("X-Test-User", actor)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		engine.ServeHTTP(w, req)
		var body struct {
			Code *common.ErrorCode
			Data json.RawMessage
		}
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.Code == nil || *body.Code != want {
			t.Fatalf("%s %s: expected %v, got %s (%v)", method, url, want, w.Body.String(), err)
		}
		if method == "PUT" && want == common.CodeSuccess {
			var receipt map[string]int64
			must(json.Unmarshal(body.Data, &receipt))
			var persisted int64
			must(f.Read.QueryRowContext(t.Context(), "SELECT update_time FROM t_ai_user_canvases WHERE id=$1 AND user_id=$2", id, owner).Scan(&persisted))
			if len(receipt) != 1 || receipt["update_time"] != persisted || persisted <= 0 {
				t.Fatalf("save receipt %s, persisted %d", body.Data, persisted)
			}
		}
		return body.Data
	}
	verify := func(released bool, versions, publications int) {
		t.Helper()
		var gotRelease bool
		var total, published int
		must(f.Read.QueryRowContext(t.Context(), `SELECT c.release, COUNT(v.id), COUNT(v.id) FILTER (WHERE v.release)
   FROM t_ai_user_canvases c LEFT JOIN t_ai_user_canvas_version v ON v.user_canvas_id=c.id
   WHERE c.id=$1 GROUP BY c.id`, id).Scan(&gotRelease, &total, &published))
		if gotRelease != released || total != versions || published != publications {
			t.Fatalf("release %v (%d of %d published), want %v (%d of %d published)", gotRelease, published, total, released, publications, versions)
		}
	}
	metadata := func(released bool, created, updated string) {
		t.Helper()
		var detail struct {
			Release   bool
			Published json.Number `json:"last_publish_time"`
		}
		must(json.Unmarshal(request(owner, "GET", path, "", common.CodeSuccess), &detail))
		if detail.Release != released || detail.Published.String() != updated {
			t.Fatalf("unexpected detail: %+v", detail)
		}
		var list struct {
			Canvas []struct {
				ID      string
				Created json.Number `json:"release_time"`
			}
		}
		must(json.Unmarshal(request(owner, "GET", agents+"?canvas_category=agent_canvas", "", common.CodeSuccess), &list))
		if len(list.Canvas) != 1 || list.Canvas[0].ID != id || list.Canvas[0].Created.String() != created {
			t.Fatalf("unexpected list: %+v", list)
		}
	}
	const publish = `{"dsl":{"globals":{"exact_id":9007199254740993}},"release":true}`
	request("", "PUT", path, publish, common.CodeUnauthorized)
	request(other, "PUT", path, publish, common.CodeOperatingError)
	request(other, "GET", path, "", common.CodeOperatingError)
	request(owner, "POST", agents, `{"title":"create","dsl":{},"release":true}`, common.CodeArgumentError)
	for _, bad := range []string{`{"release":"yes"}`, `{"release":1}`, `{"release":0}`, `{"release":[]}`, `{"release":{}}`, `{"Release":true}`, `{"release":false,"release":true}`, `{"release":true,"dsl":[]}`} {
		request(owner, "PUT", path, bad, common.CodeArgumentError)
	}
	must(f.DB.Exec("UPDATE t_ai_user_canvases SET update_time=1234 WHERE id=?", id).Error)
	if got := request(owner, "PUT", path, `{}`, common.CodeSuccess); string(got) != `{"update_time":1234}` {
		t.Fatalf("empty update changed timestamp: %s", got)
	}
	verify(false, 0, 0)
	metadata(false, "", "")
	request(owner, "PUT", path, publish, common.CodeSuccess)
	request(owner, "PUT", path, publish, common.CodeSuccess)
	request(owner, "PUT", path, `{"title":"Renamed","release":null}`, common.CodeSuccess)
	request(owner, "PUT", path, `{"description":"retained"}`, common.CodeSuccess)
	verify(true, 1, 1)
	must(f.DB.Exec("UPDATE t_ai_user_canvas_version SET create_time=100,update_time=200 WHERE user_canvas_id=?", id).Error)
	metadata(true, "100", "200")
	for _, flag := range []string{"false", `"  FaLsE "`, `""`, `"0"`} {
		request(owner, "PUT", path, `{"release":`+flag+`}`, common.CodeSuccess)
		verify(false, 2, 1)
	}
	metadata(false, "100", "200")
	request(owner, "PUT", path, `{"release":" 1 "}`, common.CodeSuccess)
	request(owner, "PUT", path, `{"release":"TRUE"}`, common.CodeSuccess)
	verify(true, 2, 2)
	var exact int
	must(f.Read.QueryRowContext(t.Context(), `SELECT COUNT(*) FROM t_ai_user_canvas_version WHERE user_canvas_id=$1 AND release
  AND dsl #> '{globals,exact_id}' = '9007199254740993'::jsonb`, id).Scan(&exact))
	if exact != 2 {
		t.Fatal("version history lost precise numeric IDs")
	}
	must(f.DB.Exec("UPDATE t_ai_user_canvas_version SET create_time=300,update_time=400 WHERE user_canvas_id=? AND create_time>100", id).Error)
	// The history and catalogue use creation time even when an older release
	// was updated later. Only the detail view uses that publication time.
	must(f.DB.Exec("UPDATE t_ai_user_canvas_version SET update_time=500 WHERE user_canvas_id=? AND create_time=100", id).Error)
	history, err := dao.NewUserCanvasVersionDAO().ListByCanvasID(t.Context(), f.DB, id)
	must(err)
	if len(history) != 2 || history[0].CreateTime == nil || *history[0].CreateTime != 300 {
		t.Fatalf("version history did not use creation order: %+v", history)
	}
	metadata(true, "300", "500")
	request(owner, "PUT", path, `{"dsl":{"input":"working"}}`, common.CodeSuccess)
	verify(false, 3, 2)
	metadata(false, "300", "500")
	must(f.DB.Exec(`CREATE TABLE t_ai_compilation_template_groups (
  id varchar(32) PRIMARY KEY, tenant_id varchar(32), name varchar(128), description varchar(1024),
  scope varchar(16),templates jsonb,create_time bigint,update_time bigint)`).Error)
	must(f.DB.Exec("INSERT INTO t_ai_compilation_template_groups VALUES (?,?,'group','text','dataset','[]',10,1)", id, owner).Error)
	const mixed = agents + "?canvas_category=agent_canvas,compilation_template_group&orderby=id&desc=false&page_size=1&page="
	var group struct {
		Canvas []map[string]any
		Total  int
	}
	must(json.Unmarshal(request(owner, "GET", mixed+"2", "", common.CodeSuccess), &group))
	if group.Total != 2 || len(group.Canvas) != 1 || group.Canvas[0]["type"] != dao.CompilationGroupCategory || group.Canvas[0]["release_time"] != nil {
		t.Fatalf("published time leaked to group: %+v", group)
	}
	var hidden struct{ Total int }
	must(json.Unmarshal(request(other, "GET", agents+"?canvas_category=agent_canvas", "", common.CodeSuccess), &hidden))
	if hidden.Total != 0 {
		t.Fatal("private canvas leaked")
	}
	must(f.DB.Exec("ALTER TABLE t_ai_user_canvas_version ADD CONSTRAINT reject_publication CHECK (NOT release) NOT VALID").Error)
	request(owner, "PUT", path, `{"release":true,"title":"rollback","dsl":{"input":"failed"}}`, common.CodeServerError)
	verify(false, 3, 2)
	var savedTitle, savedInput string
	must(f.Read.QueryRowContext(t.Context(), "SELECT title, dsl->>'input' FROM t_ai_user_canvases WHERE id=$1", id).Scan(&savedTitle, &savedInput))
	if savedTitle != "Renamed" || savedInput != "working" {
		t.Fatalf("failed release escaped rollback: %s %s", savedTitle, savedInput)
	}
	must(f.DB.Exec("ALTER TABLE t_ai_user_canvas_version DROP CONSTRAINT reject_publication").Error)
	request(owner, "POST", path+"/publish", publish, common.CodeArgumentError)
	request(owner, "POST", path+"/publish", "", common.CodeSuccess)
	request(owner, "POST", path+"/publish", "", common.CodeSuccess)
	verify(true, 4, 4)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	versions := dao.NewUserCanvasVersionDAO()
	if _, err := versions.GetLatestReleased(ctx, f.DB, id); !errors.Is(err, context.Canceled) {
		t.Fatalf("detail ignored context: %v", err)
	}
	if _, err := versions.GetLatestReleaseTimes(ctx, f.DB, []string{id}); !errors.Is(err, context.Canceled) {
		t.Fatalf("list ignored context: %v", err)
	}
	must(f.DB.Exec("ALTER TABLE t_ai_user_canvas_version RENAME TO unavailable_versions").Error)
	request(owner, "GET", path, "", common.CodeServerError)
	request(owner, "GET", agents+"?canvas_category=agent_canvas", "", common.CodeServerError)
	request(owner, "GET", mixed+"2", "", common.CodeSuccess)
}
