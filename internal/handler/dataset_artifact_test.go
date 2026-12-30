package handler

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"multirag/internal/common"

	"multirag/internal/dao"
	"multirag/internal/engine"
	esengine "multirag/internal/engine/elasticsearch"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/service"
	filesvc "multirag/internal/service/file"
	"multirag/internal/service/nav"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/scratch"
)

type artifactFixture struct {
	*scratch.Services
	router *gin.Engine
	client engine.DocEngine
	admin  func(string, string) error
	calls  atomic.Int32
	revoke atomic.Bool
}

func newArtifactFixture(t *testing.T) *artifactFixture {
	t.Helper()
	f := scratch.New(t)
	cfg := f.Config.Elasticsearch
	host, err := url.Parse(cfg.Hosts)
	if err != nil || host.Scheme != "http" || host.Hostname() != "127.0.0.1" || host.Port() == "" || host.Path != "" || host.User != nil || host.RawQuery != "" || host.Fragment != "" {
		t.Fatal("isolated loopback Elasticsearch required")
	}
	ctx := t.Context()
	client, err := esengine.NewEngine(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := client.Close(); err != nil {
			t.Error(err)
		}
	})

	base := "multirag_" + f.Prefix
	if exists, err := client.ChunkStoreExists(ctx, base, "kb"); err != nil || exists {
		t.Fatal("index must be unused", err)
	}
	f.Journal.Event("planned-elasticsearch", map[string]any{"index": base})
	if err := client.CreateChunkStore(ctx, base, "kb", 2, "naive"); err != nil {
		t.Fatal(err)
	}
	admin := func(method, path string) error {
		h := http.Client{Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
		req, err := http.NewRequest(method, cfg.Hosts+"/"+base+path, nil)
		if err != nil {
			return err
		}
		res, err := h.Do(req)
		if err != nil {
			return err
		}
		defer res.Body.Close()
		if res.StatusCode != http.StatusOK {
			return errors.New(res.Status)
		}
		return nil
	}
	t.Cleanup(func() {
		if err := admin("DELETE", ""); err != nil {
			t.Error(err)
			return
		}
		if exists, err := client.ChunkStoreExists(context.Background(), base, "kb"); err != nil || exists {
			t.Error("index remains", err)
			return
		}
		f.Journal.Event("removed-elasticsearch", map[string]any{"index": base})
	})

	a := &artifactFixture{Services: f, client: client, admin: admin}
	previousLog := common.Logger
	common.Logger = zap.NewNop()
	t.Cleanup(func() { common.Logger = previousLog })
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	db := f.DB
	if err := db.AutoMigrate(&entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}, &entity.UserTenant{}, &entity.Tenant{},
		&entity.Knowledgebase{}, &entity.Document{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{},
		&entity.CompilationTemplateGroup{}, &entity.Task{}, &entity.CompilationVersion{}, &entity.File{}, &entity.FileCommit{}, &entity.FileCommitItem{}); err != nil {
		t.Fatal(err)
	}
	endpoint := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/embeddings") || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("unexpected model binding")
		}
		a.calls.Add(1)
		if a.revoke.Load() {
			if err := db.Exec("UPDATE t_ai_documents SET status='0' WHERE id='doc'").Error; err != nil {
				t.Error(err)
			}
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"object":"list","data":[{"object":"embedding","embedding":[0.75,0.25],"index":0}],"usage":{"total_tokens":2}}`)
	}))
	extra, err := service.EncodeProviderInstanceExtra("default", endpoint.URL+"/v1")
	if err != nil {
		t.Fatal(err)
	}
	model := templateModelID
	done := "3"
	for _, row := range []any{
		&entity.Tenant{ID: f.Prefix},
		&entity.UserTenant{ID: "one", UserID: "writer", TenantID: f.Prefix, Role: "owner"},
		&entity.UserTenant{ID: "two", UserID: "reader", TenantID: f.Prefix, Role: "normal"},
		&entity.Knowledgebase{ID: "kb", TenantID: f.Prefix, CreatedBy: "writer", Name: "Book", Permission: "team", TenantEmbdID: &model, ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: "doc", KbID: "kb", ParserConfig: entity.JSONMap{}, Run: &done},
		&entity.Document{ID: "other", KbID: "kb", ParserConfig: entity.JSONMap{}, Run: &done},
		&entity.TenantModelProvider{ID: "p", TenantID: f.Prefix, ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: "i", ProviderID: "p", InstanceName: "east", Extra: extra, APIKey: "fixture", Status: "active"},
		&entity.TenantModel{ID: model, ProviderID: "p", InstanceID: "i", ModelName: "text-embedding-3-small", ModelType: int(entity.ModelTypeEmbedding), Status: "active"},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	a.router = gin.New()
	api := a.router.Group("/api/v1", func(c *gin.Context) {
		if id := c.GetHeader("Test-Principal"); id != "" {
			c.Set("user", &entity.User{ID: id})
		}
	})
	registerDatasetArtifactRoutes(api, func() engine.DocEngine { return a.client })
	RegisterFileCommitRoutes(api, NewFileCommitHandler(filesvc.NewFileCommitService()))
	return a
}

func (a *artifactFixture) request(t *testing.T, user, method, path, body string, status int) any {
	t.Helper()
	return compilationResult(t, a.router, user, method, path, body, status)
}

func (a *artifactFixture) refresh(t *testing.T) {
	t.Helper()
	if err := a.admin("POST", "/_refresh"); err != nil {
		t.Fatal(err)
	}
}

func (a *artifactFixture) insert(t *testing.T, rows []map[string]any) {
	t.Helper()
	if failed, err := a.client.InsertChunks(t.Context(), rows, "multirag_"+a.Prefix, "kb"); err != nil || len(failed) > 0 {
		t.Fatal(err, failed)
	}
	a.refresh(t)
}

func (a *artifactFixture) page(kind, slug, title string) map[string]any {
	return map[string]any{
		"id": kc.StableRowID(a.Prefix, kind, slug), "tenant_id": a.Prefix, "kb_id": "kb", "doc_id": "kb", "source_doc_ids": []string{"doc"}, "source_chunk_ids": []string{"passage"},
		"available_int": 1, "scope_kwd": "dataset", "compile_kwd": "wiki_page", "compilation_template_ids": []string{"guide"}, "compilation_template_kind_kwd": "wiki",
		"q_2_vec": []float64{.1, .9}, "kc_kind": "page", "kc_title": title, "kc_page_type": kind, "kc_slug": slug, "kc_topic": "Planets", "content_with_weight": "# " + title,
	}
}

func (a *artifactFixture) publish(t *testing.T, rows []map[string]any) {
	t.Helper()
	data, err := json.Marshal(rows)
	if err != nil {
		t.Fatal(err)
	}
	a.insert(t, rows)
	if err := a.DB.Create(&entity.KnowledgeCompileJob{TenantID: a.Prefix, DatasetID: "kb", Revision: 1, Applied: 1, NavApplied: 1, Published: string(data), Pending: "[]"}).Error; err != nil {
		t.Fatal(err)
	}
}

func TestArtifactDirectoryScratch(t *testing.T) {
	a := newArtifactFixture(t)
	const base = "/datasets/kb/artifacts"
	get := func(path string, status int) map[string]any {
		t.Helper()
		value := a.request(t, "reader", "GET", base+path, "", status)
		if status != 200 {
			return nil
		}
		return value.(map[string]any)
	}
	a.request(t, "", "HEAD", base, "", 401)
	a.request(t, "stranger", "GET", base, "", 404)
	a.request(t, "reader", "HEAD", base, "", 404)
	if get("", 200)["total"] != float64(0) {
		t.Fatal("not empty")
	}
	main := a.page("concept", "earth", "Earth")
	main["kc_outlinks"] = []string{"entity/earth", "entity/earth", "concept/earth", "concept/revoked"}
	main["kc_entity_names"] = []string{"地球"}
	hidden := a.page("concept", "revoked", "must-remain-private")
	hidden["source_doc_ids"] = []string{"doc", "outside"}
	rows := []map[string]any{main, a.page("entity", "earth", "Earth"), hidden, a.page("topic", "planet-index", "Planet Guide")}
	for i := range 98 {
		rows = append(rows, a.page("concept", fmt.Sprintf("moon-%03d", i), "Moon"))
	}
	a.publish(t, rows)
	a.request(t, "reader", "HEAD", base, "", 200)
	if got := get("", 200); got["total"] != float64(101) || len(got["items"].([]any)) != 30 {
		t.Fatal("default page", got["total"])
	}
	for _, bad := range []string{"?page=0", "?page_size=101", "?page_size=1&page_size=1", "?page=1.1", "?page=9223372036854775807"} {
		get(bad, 422)
		get("/topics"+bad, 422)
	}
	ids := map[string]bool{}
	keys := map[string]bool{}
	for i, expected := range []int{100, 1, 0} {
		result := get(fmt.Sprintf("?page_size=100&page=%d", i+1), 200)
		if len(result["items"].([]any)) != expected || result["total"] != float64(101) {
			t.Fatal(result["total"])
		}
		for _, item := range result["items"].([]any) {
			page := item.(map[string]any)
			id := page["id"].(string)
			keys[page["page_type"].(string)+"/"+page["slug"].(string)] = true
			if ids[id] {
				t.Fatal("duplicate page")
			}
			ids[id] = true
		}
	}
	if get("?page_type=entity&topic=Planets", 200)["total"] != float64(1) {
		t.Fatal("filter")
	}
	topic := get("/topics", 200)["items"].([]any)[0].(map[string]any)
	for _, row := range rows {
		key := row["kc_page_type"].(string) + "/" + row["kc_slug"].(string)
		if keys[key] != (row["id"] != hidden["id"]) {
			t.Fatalf("incorrect visibility of %s: %t", key, keys[key])
		}
	}
	if len(ids) != 101 || topic["page_count"] != float64(len(ids)) || topic["slug"] != "planet-index" || topic["title"] != "Planet Guide" {
		t.Fatal(topic)
	}
	for _, query := range []string{"", "?node=concept%2Fearth", "?keywords=地球&top_n=2"} {
		data := get("/graph"+query, 200)
		if len(data["entities"].([]any)) != 2 || len(data["relations"].([]any)) != 1 {
			t.Fatal(data)
		}
		edge := data["relations"].([]any)[0].(map[string]any)
		if edge["from_type"] != "concept" || edge["to_type"] != "entity" || edge["from"] != "earth" || edge["to"] != "earth" {
			t.Fatal(edge)
		}
	}
	for _, query := range []string{"?node=earth", "?keywords=unknown", "?top_n=-1", "?top_n=0"} {
		if len(get("/graph"+query, 200)["entities"].([]any)) != 0 {
			t.Fatal(query)
		}
	}
	for _, query := range []string{"?topN=1", "?top_n=0.5", "?top_n=2&top_n=3", "?top_n="} {
		get("/graph"+query, 400)
	}
	if get("/entity/earth", 200)["id"] == get("/concept/earth", 200)["id"] {
		t.Fatal("slug collision")
	}
	get("/concept/revoked", 404)
	get("/concept/concept/earth", 404)
	for _, path := range []string{"/concept/..", "/concept/a//b", "/concept/a%5Cb"} {
		get(path, 400)
	}
	if err := a.DB.Exec("UPDATE t_ai_documents SET status='0' WHERE id='doc'").Error; err != nil {
		t.Fatal(err)
	}
	a.request(t, "reader", "HEAD", base, "", 404)
	if get("/topics", 200)["total"] != float64(0) {
		t.Fatal("revoked")
	}
	get("/concept/earth", 404)
	if err := a.DB.Exec("DROP TABLE knowledge_compile_jobs").Error; err != nil {
		t.Fatal(err)
	}
	a.request(t, "reader", "HEAD", base, "", 503)
}

func TestArtifactWikiEditScratch(t *testing.T) {
	a := newArtifactFixture(t)
	const slug = "concept/星 % #"
	const base = "/datasets/kb/artifacts/"
	path := base + "concept/concept/" + url.PathEscape("星 % #")
	page := a.page("concept", slug, "Planet")
	a.publish(t, []map[string]any{page})
	detail := a.request(t, "reader", "GET", path, "", 200).(map[string]any)
	if detail["slug"] != slug || detail["can_edit"] != false || detail["content_md_rendered"] != "# Planet" {
		t.Fatal(detail)
	}
	for _, bad := range []string{`{}`, `{"content_md":"x","content_md":"z"}`, `{"content_md":null}`, `{"content_md":"x","author":"someone"}`, `{"content_md":"x"} true`} {
		a.request(t, "writer", "PUT", path, bad, 422)
	}
	a.request(t, "reader", "PUT", path, `{"content_md":"denied"}`, 404)
	a.request(t, "writer", "PUT", path, `{"content_md":"# Planet"}`, 200)
	if a.calls.Load() != 0 {
		t.Fatal("no-op called model")
	}
	for _, body := range []string{"The first change", strings.Repeat("正文", 180000) + " last."} {
		raw, _ := json.Marshal(map[string]any{"content_md": body, "title": "Article change", "comments": "reviewed"})
		data := a.request(t, "writer", "PUT", path, string(raw), 200).(map[string]any)
		if data["id"] != detail["id"] || data["content_md_rendered"] != body || data["can_edit"] != true {
			t.Fatal("unexpected edit result")
		}
		a.refresh(t)
		var physical string
		if err := a.Read.QueryRow("SELECT published->0->>'id' FROM knowledge_compile_jobs WHERE dataset_id='kb' AND applied=revision AND pending_revision=0 AND claim_token=''").Scan(&physical); err != nil {
			t.Fatal(err)
		}
		stored, err := a.client.GetChunk(t.Context(), "multirag_"+a.Prefix, physical, []string{"kb"})
		if err != nil || stored == nil {
			t.Fatal("index missing", err)
		}
		if previous, err := a.client.GetChunk(t.Context(), "multirag_"+a.Prefix, page["id"].(string), []string{"kb"}); err != nil || previous != nil {
			t.Fatal("removed row", err)
		}
		page["id"] = physical
	}
	if a.calls.Load() != 2 {
		t.Fatal("model calls", a.calls.Load())
	}
	const history = "/datasets/kb/commits"
	versions := a.request(t, "reader", "GET", "/workspace-files/"+detail["id"].(string)+"/versions", "", 200).([]any)
	if len(versions) != 2 {
		t.Fatal(len(versions))
	}
	for i, item := range versions {
		data := a.request(t, "reader", "GET", history+"?slug="+url.QueryEscape("concept/"+slug)+"&page_size=1&page="+strconv.Itoa(i+1), "", 200).(map[string]any)
		rev := item.(map[string]any)["commit_id"].(string)
		if data["total"] != float64(2) || data["commits"].([]any)[0].(map[string]any)["id"] != rev {
			t.Fatal("history mismatch")
		}
		full := a.request(t, "reader", "GET", history+"/"+rev, "", 200).(map[string]any)
		if full["diff"] == "" || full["comments"] != "reviewed" || full["user_id"] != "writer" || full["file_id"] != detail["id"] || full["content_after"] == "" {
			t.Fatal("history detail")
		}
		a.request(t, "stranger", "GET", history+"/"+rev, "", 404)
	}
	a.revoke.Store(true)
	a.request(t, "writer", "PUT", path, `{"content_md":"must not persist"}`, 409)
	summary := a.request(t, "writer", "GET", history+"?slug="+url.QueryEscape("concept/"+slug), "", 200).(map[string]any)
	if summary["total"] != float64(0) {
		t.Fatal("history leak")
	}
	var n int
	if err := a.Read.QueryRow("SELECT COUNT(*) FROM t_ai_compilation_versions").Scan(&n); err != nil || n != 2 {
		t.Fatal(err, n)
	}
}

type artifactNavigation struct {
	nav.NavService
	tenant string
}

func (s artifactNavigation) ListClusters(ctx context.Context, tenant, kb, kw string, page, size int) ([]nav.NavNode, int64, error) {
	if tenant != s.tenant || kb != "kb" || kw != "行星" || page != 0 || size != 10000 {
		return nil, 0, errors.New("navigation binding")
	}
	return []nav.NavNode{{Name: "Earth", Type: "doc", DocID: "doc", Matched: true, MatchKind: "chapter", MatchedChapters: []string{"行星"}}}, 0, nil
}
func (s artifactNavigation) ListChildren(ctx context.Context, tenant, kb, name, kw string, page, size int) ([]nav.NavNode, int64, error) {
	if tenant != s.tenant || kb != "kb" || name != "星球" || kw != "行星" || page != 0 || size != 10000 {
		return nil, 0, errors.New("navigation parent")
	}
	return []nav.NavNode{}, 0, nil
}
func TestArtifactNavigationScratch(t *testing.T) {
	a := newArtifactFixture(t)
	prev := nav.GetNavService()
	t.Cleanup(func() { nav.SetNavService(prev) })
	nav.SetNavService(nil)
	const path = "/datasets/kb/navigation"
	a.request(t, "reader", "GET", path, "", 503)
	nav.SetNavService(artifactNavigation{tenant: a.Prefix})
	a.request(t, "stranger", "GET", path, "", 404)
	a.request(t, "reader", "GET", path+"?keywords=bad", "", 503)
	data := a.request(t, "reader", "GET", path+"?keywords=行星", "", 200).(map[string]any)
	if data["total"] != float64(0) || len(data["items"].([]any)) != 1 || len(data) != 2 {
		t.Fatal(data)
	}
	empty := a.request(t, "reader", "GET", path+"/星球/children?keywords=行星", "", 200).(map[string]any)
	if len(empty["items"].([]any)) != 0 {
		t.Fatal(empty)
	}
}

type artifactFailDelete struct{ engine.DocEngine }

func (s artifactFailDelete) DeleteChunks(ctx context.Context, condition map[string]any, index, dataset string) (int64, error) {
	n, err := s.DocEngine.DeleteChunks(ctx, condition, index, dataset)
	if err != nil {
		return n, err
	}
	return n, errors.New("lost acknowledgement")
}

func TestArtifactSkillsScratch(t *testing.T) {
	a := newArtifactFixture(t)
	const base = "/datasets/kb/skills"
	const first = "play/甲 % #"
	leaf := base + "/play/" + url.PathEscape("甲 % #")
	a.request(t, "reader", "HEAD", base, "", 404)
	skill := func(key, parent string, children ...string) map[string]any {
		parents := []string{}
		if parent != "" {
			parents = append(parents, parent)
		}
		return map[string]any{"id": kc.StableRowID("skill", key), "kwd": key, "title_kwd": key, "tenant_id": a.Prefix,
			"kb_id": "kb", "doc_id": "kb", "compile_kwd": "skill_all", "source_doc_ids": []string{"doc"}, "content_with_weight": "Story of " + key,
			"outlinks_kwd": children, "inlinks_kwd": parents, "outlinks_int": len(children), "inlinks_int": len(parents), "available_int": 1}
	}
	a.insert(t, []map[string]any{skill("root", "", first, first+"-other"), skill(first, "root", "nested"), skill(first+"-other", "root"), skill("nested", first)})
	tree := func(expected int) {
		t.Helper()
		data := a.request(t, "reader", "GET", base, "", 200).(map[string]any)
		if data["total"] != float64(expected) || data["can_delete"] != false {
			t.Fatal(data)
		}
		if expected != 0 {
			root := data["tree"].([]any)[0].(map[string]any)
			if root["kwd"] != "root" || root["page_type"] != "skill" || root["outlinks"] != float64(len(root["children"].([]any))) {
				t.Fatal(root)
			}
		}
	}
	tree(4)
	a.request(t, "reader", "HEAD", base, "", 200)
	a.request(t, "stranger", "GET", base, "", 404)
	a.request(t, "reader", "DELETE", leaf, "", 404)

	for _, target := range []string{base, leaf} {
		for _, query := range []string{"?kwd=" + url.QueryEscape(first), "?skill_kwd=nested", "?bad;key=x", "?kwd=%ZZ", "?", "?x="} {
			a.request(t, "writer", "DELETE", target+query, "", 422)
		}
		a.request(t, "writer", "DELETE", target, `{"kwd":"nested"}`, 422)
	}
	for _, bad := range []string{"/", "/%20", "/%09", "/%00", "/%2e%2e", "/%FF", "/a%5Cb", "/a//b", "/%2F", "/a/%20", "/a/."} {
		a.request(t, "writer", "DELETE", base+bad, "", 422)
	}
	tree(4)
	section := a.request(t, "reader", "GET", base+"?kwd="+url.QueryEscape(first), "", 200).(map[string]any)
	node := section["tree"].([]any)[0].(map[string]any)
	if section["total"] != float64(1) || node["kwd"] != first || len(node["children"].([]any)) != 0 {
		t.Fatal(section)
	}
	page := a.request(t, "reader", "GET", leaf, "", 200).(map[string]any)
	if page["content_md"] != "Story of "+first || page["kwd"] != first || page["outlinks"].([]any)[0] != "nested" || page["inlinks"].([]any)[0] != "root" {
		t.Fatal(page)
	}
	exec := func(query string) {
		t.Helper()
		if err := a.DB.Exec(query).Error; err != nil {
			t.Fatal(err)
		}
	}
	exec("UPDATE t_ai_documents SET status='0' WHERE id='doc'")
	tree(0)
	a.request(t, "writer", "DELETE", leaf, "", 404)
	a.request(t, "reader", "HEAD", base, "", 404)
	exec("UPDATE t_ai_documents SET status='1' WHERE id='doc'")
	exec("INSERT INTO t_ai_tasks(id,doc_id,progress) VALUES('skill','doc',0.5)")
	exec("UPDATE t_ai_knowledgebases SET skill_task_id='skill' WHERE id='kb'")
	a.request(t, "writer", "DELETE", leaf, "", 409)
	exec("UPDATE t_ai_tasks SET progress=1 WHERE id='skill'")
	real := a.client
	a.client = artifactFailDelete{real}
	a.request(t, "writer", "DELETE", leaf, "", 503)
	a.client = real
	a.refresh(t)
	tree(4)
	a.request(t, "reader", "GET", leaf, "", 200)
	if n := a.request(t, "writer", "DELETE", leaf, "", 200).(map[string]any)["deleted"]; n != float64(2) {
		t.Fatal("branch", n)
	}
	tree(2)
	a.request(t, "reader", "GET", leaf, "", 404)
	a.request(t, "reader", "GET", leaf+"-other", "", 200)
	a.request(t, "reader", "GET", base+"/nested", "", 404)
	if n := a.request(t, "writer", "DELETE", leaf, "", 200).(map[string]any)["deleted"]; n != float64(0) {
		t.Fatal(n)
	}
	if n := a.request(t, "writer", "DELETE", base, "", 200).(map[string]any)["deleted"]; n != float64(2) {
		t.Fatal(n)
	}
	tree(0)
	a.request(t, "reader", "HEAD", base, "", 404)
	var cleared bool
	if err := a.Read.QueryRow("SELECT skill_task_id IS NULL FROM t_ai_knowledgebases WHERE id='kb'").Scan(&cleared); err != nil || !cleared {
		t.Fatal(err, cleared)
	}
}

func TestArtifactStructureScratch(t *testing.T) {
	a := newArtifactFixture(t)
	ctx := t.Context()
	const base = "/datasets/kb"
	const doc = base + "/documents/doc/structure/graph"
	const aggregate = base + "/artifacts/structure"
	get := func(path string) map[string]any {
		t.Helper()
		return a.request(t, "reader", "GET", path, "", 200).(map[string]any)
	}
	if n := len(get(doc)["templates"].([]any)); n != 0 {
		t.Fatal("expected empty graph", n)
	}
	a.request(t, "reader", "GET", base+"/documents/wrong/structure/graph", "", 404)
	a.request(t, "reader", "GET", aggregate+"?kind=wiki", "", 400)
	a.request(t, "reader", "GET", base+"/artifacts/alteration?kind=unknown", "", 400)
	a.request(t, "reader", "DELETE", doc+"?template_id=first", "", 404)
	a.request(t, "writer", "DELETE", doc, "", 400)
	a.request(t, "writer", "DELETE", doc+"?template_id=first", `{"template_id":"last"}`, 400)
	if err := a.DB.Exec(`UPDATE t_ai_documents SET parser_config='{"compilation_template_group_id":"catalog"}' WHERE kb_id='kb'`).Error; err != nil {
		t.Fatal(err)
	}
	group := entity.CompilationTemplateGroup{ID: "catalog", TenantID: a.Prefix, Name: "Catalog", Scope: "file", Templates: entity.JSONSlice{
		map[string]any{"id": "first", "kind": "knowledge_graph", "name": "Planets"},
		map[string]any{"id": "last", "kind": "knowledge_graph", "name": "Geology"},
		map[string]any{"id": "pages", "kind": "wiki", "name": "Wiki"},
	}}
	if err := a.DB.Create(&group).Error; err != nil {
		t.Fatal(err)
	}
	create := func(key, kind, content string) map[string]any {
		return map[string]any{
			"id": kc.StableRowID("doc", key, kind, content), "tenant_id": a.Prefix, "doc_id": "doc", "kb_id": "kb", "scope_kwd": "doc", "available_int": 0,
			"compile_kwd": "knowledge_graph", "compilation_template_ids": []string{key}, "compilation_template_kind_kwd": "knowledge_graph",
			"kc_kind": kind, "source_doc_ids": []string{"doc"}, "source_chunk_ids": []string{"passage"}, "q_2_vec": []float64{.5, .5}, "content_with_weight": content,
		}
	}
	items := []map[string]any{
		create("first", "entity", `{"name":"Earth","aliases":["地球"],"description":"shared"}`),
		create("first", "entity", `{"name":"Moon"}`),
		create("first", "relation", `{"source":"Earth","target":"Moon","type":"has satellite"}`),
		create("last", "entity", `{"name":"Earth","description":"geology"}`),
	}
	a.insert(t, items)
	stored, err := json.Marshal(items)
	if err != nil {
		t.Fatal(err)
	}
	if err := a.DB.Create(&entity.KnowledgeCompileDoc{TenantID: a.Prefix, DatasetID: "kb", DocID: "doc", Revision: 1, Products: string(stored), Attempt: "first"}).Error; err != nil {
		t.Fatal(err)
	}
	if n := len(get(doc)["templates"].([]any)); n != 2 {
		t.Fatal(n)
	}
	focused := get(doc + "?keywords=地球")["templates"].([]any)
	if len(focused) != 1 || len(focused[0].(map[string]any)["relations"].([]any)) != 1 {
		t.Fatal(focused)
	}
	if data := get(aggregate + "?kind=graph"); data["stale"] != false || data["can_write"] != false || len(data["templates"].([]any)) != 2 || data["templates"].([]any)[0].(map[string]any)["document_preview"] != true {
		t.Fatal(data)
	}
	merged := create("first", "entity", `{"name":"Earth","description":"published"}`)
	merged["id"], merged["scope_kwd"], merged["doc_id"], merged["available_int"] = kc.StableRowID("published"), "dataset", "kb", 1
	a.publish(t, []map[string]any{merged})
	summary := get(base + "/artifacts/alteration?kind=graph")
	if summary["newly_uploaded"] != float64(1) || summary["newly_uploaded_doc_ids"].([]any)[0] != "other" || summary["removed"] != float64(0) {
		t.Fatal(summary)
	}
	data := get(aggregate + "?kind=graph&keywords=Earth")
	groupData := data["templates"].([]any)[0].(map[string]any)
	if len(data["templates"].([]any)) != 2 || groupData["template_name"] != "Planets" || groupData["document_preview"] != nil {
		t.Fatal(data)
	}
	node := groupData["entities"].([]any)[0].(map[string]any)
	if node["description"] != "published" || node["sources"].([]any)[0].(map[string]any)["document_id"] != "doc" {
		t.Fatal(node)
	}
	real := a.client
	a.client = artifactFailDelete{real}
	a.request(t, "writer", "DELETE", doc+"?template_id=first", "", 503)
	a.client = real
	a.refresh(t)
	if len(get(doc)["templates"].([]any)) != 2 {
		t.Fatal("SQL rollback")
	}
	management := a.client.(engine.ManagementChunkReader)
	check := func(row map[string]any, want bool) {
		t.Helper()
		product, e := management.GetChunkForManagement(ctx, "multirag_"+a.Prefix, row["id"].(string), []string{"kb"})
		if e != nil || (product != nil) != want {
			t.Fatal(want, e)
		}
	}
	for _, row := range items {
		check(row, true)
	}
	if n := a.request(t, "writer", "DELETE", doc+"?template_id=first", "", 200).(map[string]any)["deleted"]; n != float64(3) {
		t.Fatal(n)
	}
	for i, row := range items {
		check(row, i == 3)
	}
	if got := get(aggregate + "?kind=graph"); got["stale"] != true || len(got["templates"].([]any)) != 1 {
		t.Fatal("stale graph", got)
	}
	var revision int64
	var left int
	if e := a.Read.QueryRow("SELECT revision,json_array_length(products) FROM knowledge_compile_docs WHERE doc_id='doc'").Scan(&revision, &left); e != nil || revision != 2 || left != 1 {
		t.Fatal(e, revision, left)
	}
	if len(get(doc)["templates"].([]any)) != 1 {
		t.Fatal("sibling")
	}
	if n := a.request(t, "writer", "DELETE", doc, `{"template_id":"last"}`, 200).(map[string]any)["deleted"]; n != float64(1) {
		t.Fatal(n)
	}
	check(items[3], false)
	if e := a.Read.QueryRow("SELECT COUNT(*) FROM knowledge_compile_docs WHERE doc_id='doc'").Scan(&left); e != nil || left != 0 {
		t.Fatal(e, left)
	}
	if err := a.Read.QueryRow("SELECT revision FROM knowledge_compile_jobs WHERE dataset_id='kb'").Scan(&revision); err != nil || revision != 3 {
		t.Fatal(err, revision)
	}
	if n := a.request(t, "writer", "DELETE", doc+"?template_id=last", "", 200).(map[string]any)["deleted"]; n != float64(0) {
		t.Fatal(n)
	}
}
