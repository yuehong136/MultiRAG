package router

import (
	serverconfig "multirag/internal/server/config"
	datasetsvc "multirag/internal/service/dataset"
	docsvc "multirag/internal/service/document"

	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/minio/minio-go/v7"
	"github.com/minio/minio-go/v7/pkg/credentials"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"image"
	"image/png"
	"io"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type after53ImageStore struct {
	storage.Storage
	reads atomic.Int64
	fail  bool
}

func (s *after53ImageStore) Get(ctx context.Context, bucket, key string, tenant ...string) ([]byte, error) {
	s.reads.Add(1)
	if s.fail {
		return nil, fmt.Errorf("controlled storage failure")
	}
	return s.Storage.Get(ctx, bucket, key, tenant...)
}

type after53ImageIndex struct {
	engine.DocEngine
	rows  []map[string]interface{}
	calls int
	fail  bool
}

func (s *after53ImageIndex) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	s.calls++
	if len(req.KbIDs) != 1 || len(req.IndexNames) != 1 || !req.IncludeUnavailable || req.Filter["img_id"] == nil || req.Limit != 100 {
		return nil, fmt.Errorf("unscoped index query")
	}
	if s.fail {
		return nil, fmt.Errorf("controlled index failure")
	}
	return &types.SearchResult{Chunks: s.rows}, nil
}

// TestAfter53GHTTPAndSQL runs real JWT+TCP HTTP against scratch SQL and MinIO.
func TestAfter53GHTTPAndSQL(t *testing.T) {
	dsn := os.Getenv("MULTIRAG_AFTER53_G_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned scratch DB required")
		}
		t.Skip("requires owned scratch DB and MinIO")
	}
	u, err := url.Parse(dsn)
	if err != nil || !strings.HasPrefix(strings.TrimPrefix(u.Path, "/"), "multirag_after53_g_") {
		t.Fatal("unowned DB")
	}
	j := testsupport.NewCase(t)
	ctx := context.Background()
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	cfgPath := filepath.Join(os.Getenv("TMPDIR"), "after53-g.yaml")
	j.Event("reserve-config", map[string]any{"path": cfgPath})
	if err := os.WriteFile(cfgPath, []byte("multirag:\n  secret_key: "+strings.Repeat("t", 37)+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := server.Init(cfgPath); err != nil {
		t.Fatal(err)
	}
	if err := server.InitVariables(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("scratch connect")
	}
	pool, _ := db.DB()
	t.Cleanup(func() { pool.Close() })
	reader, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("reader connect")
	}
	t.Cleanup(func() { reader.Close() })
	prev := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = prev })
	oldAdmin := local.GetAdminStatus()
	local.SetAdminStatus(0, "owned test")
	t.Cleanup(func() { local.SetAdminStatus(oldAdmin.Status, oldAdmin.Reason) })
	j.Event("reserve-sql-schema", map[string]any{"database": strings.TrimPrefix(u.Path, "/"), "tables": []string{"t_ai_users", "t_ai_tenants", "t_ai_user_tenants", "t_ai_api_tokens", "t_ai_knowledgebases", "t_ai_documents", "t_pipeline_operation_log"}})
	if err := db.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.APIToken{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.PipelineOperationLog{}); err != nil {
		t.Fatal(err)
	}
	kb := strings.ReplaceAll(uuid.NewString(), "-", "")
	foreignKB := strings.ReplaceAll(uuid.NewString(), "-", "")
	j.Event("reserve-sql-identities", map[string]any{"users": []string{"owner", "member", "foreign", "revoked"}, "datasets": []string{kb, foreignKB}, "documents": []string{"doc", "empty", "nil", "inline", "foreign-doc"}, "logs": []string{"log-0", "log-1", "log-2", "file", "forged-tenant", "foreign-log"}, "tokenNames": []string{"missing", "empty", "preserved", "foreign"}})
	active, inactive, session := "1", "0", "owned-session"
	for _, id := range []string{"owner", "member", "foreign", "revoked"} {
		if err := db.Create(&entity.Tenant{ID: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := db.Create(&entity.User{ID: id, Email: id + "@after53.invalid", Nickname: id, AccessToken: &session, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		tenant, status := "owner", active
		if id == "foreign" {
			tenant = id
		}
		if id == "revoked" {
			status = inactive
		}
		role := "normal"
		if id == "owner" {
			role = "owner"
		}
		if err := db.Create(&entity.UserTenant{ID: id, UserID: id, TenantID: tenant, Role: role, InvitedBy: "owner", Status: &status}).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, id := range []string{kb, foreignKB} {
		tenant := "owner"
		if id == foreignKB {
			tenant = "foreign"
		}
		if err := db.Create(&entity.Knowledgebase{ID: id, Name: id, TenantID: tenant, CreatedBy: tenant, Permission: "team", EmbdID: "none", ParserConfig: entity.JSONMap{}, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	empty, preserved := "", "existing-beta"
	for _, row := range []entity.APIToken{{TenantID: "owner", Token: "missing"}, {TenantID: "owner", Token: "empty", Beta: &empty}, {TenantID: "owner", Token: "preserved", Beta: &preserved}, {TenantID: "foreign", Token: "missing"}} {
		if err := db.Create(&row).Error; err != nil {
			t.Fatal(err)
		}
	}
	key := "folder/a-b image.png"
	inline := "data:image/jpeg;base64,owned"
	for _, id := range []string{"doc", "empty", "nil", "inline", "foreign-doc"} {
		var thumb *string
		scope := kb
		run := "0"
		if id == "doc" {
			thumb = &key
		}
		if id == "empty" {
			thumb = &empty
		}
		if id == "inline" {
			thumb = &inline
		}
		if id == "foreign-doc" {
			scope = foreignKB
		}
		if err := db.Create(&entity.Document{ID: id, KbID: scope, ParserID: "naive", ParserConfig: entity.JSONMap{}, CreatedBy: "owner", Type: "txt", Suffix: "txt", Run: &run, Thumbnail: thumb, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	for i, id := range []string{"log-0", "log-1", "log-2", "file", "forged-tenant", "foreign-log"} {
		scope, tenant, doc := kb, "owner", "graph_raptor_x"
		if id == "file" {
			doc = "doc"
		}
		if id == "forged-tenant" {
			tenant = "foreign"
		}
		if id == "foreign-log" {
			scope = foreignKB
		}
		stamp := int64(17)
		date := time.Date(2026, 1, 2, 0, 0, 0, 0, time.UTC)
		row := entity.PipelineOperationLog{ID: id, TenantID: tenant, KbID: scope, DocumentID: doc, ParserID: "naive", DocumentName: "Report_100%报告", DocumentSuffix: "txt", DocumentType: "txt", SourceFrom: "local", OperationStatus: fmt.Sprint(i % 5), TaskType: "parse", DSL: entity.JSONMap{"components": map[string]any{}, "secret": "[REDACTED]"}, BaseModel: entity.BaseModel{CreateTime: &stamp, CreateDate: &date}}
		if err := db.Create(&row).Error; err != nil {
			t.Fatal(err)
		}
	}
	client, err := minio.New(os.Getenv("MULTIRAG_AFTER53_G_MINIO_HOST"), &minio.Options{Creds: credentials.NewStaticV4(os.Getenv("MULTIRAG_AFTER53_G_MINIO_USER"), os.Getenv("MULTIRAG_AFTER53_G_MINIO_PASSWORD"), ""), Secure: false})
	if err != nil {
		t.Fatal("minio client")
	}
	keys := []string{key, "chunk-image.png", "invalid.svg"}
	j.Event("reserve-objects", map[string]any{"bucket": kb, "keys": keys, "borrowed": "MinIO service"})
	t.Cleanup(func() {
		for _, key := range keys {
			if err := client.RemoveObject(ctx, kb, key, minio.RemoveObjectOptions{}); err != nil {
				t.Error("object removal failed")
			}
		}
		if err := client.RemoveBucket(ctx, kb); err != nil {
			t.Error("bucket removal failed")
		}
		exists, err := client.BucketExists(ctx, kb)
		if err != nil || exists {
			t.Error("bucket cleanup readback failed")
		}
		j.Event("object-cleanup-readback", map[string]any{"bucket": kb, "absent": !exists, "error": err != nil})
	})
	if err := client.MakeBucket(ctx, kb, minio.MakeBucketOptions{}); err != nil {
		t.Fatal("make owned bucket")
	}
	var pngBytes bytes.Buffer
	if err := png.Encode(&pngBytes, image.NewRGBA(image.Rect(0, 0, 2, 2))); err != nil {
		t.Fatal(err)
	}
	for _, k := range keys {
		data := pngBytes.Bytes()
		if k == "invalid.svg" {
			data = []byte("<svg></svg>")
		}
		if _, err := client.PutObject(ctx, kb, k, bytes.NewReader(data), int64(len(data)), minio.PutObjectOptions{}); err != nil {
			t.Fatal("put owned object")
		}
	}
	baseStore, err := storage.NewMinioStorage(serverconfig.MinioConfig{Host: os.Getenv("MULTIRAG_AFTER53_G_MINIO_HOST"), User: os.Getenv("MULTIRAG_AFTER53_G_MINIO_USER"), Password: os.Getenv("MULTIRAG_AFTER53_G_MINIO_PASSWORD")})
	if err != nil {
		t.Fatal("storage init")
	}
	spy := &after53ImageStore{Storage: baseStore}
	factory := storage.GetStorageFactory()
	oldStore := factory.GetStorage()
	factory.SetStorage(spy)
	t.Cleanup(func() { factory.SetStorage(oldStore) })
	index := &after53ImageIndex{}
	gin.SetMode(gin.ReleaseMode)
	app := gin.New()
	(&Router{authHandler: handler.NewAuthHandler(), documentHandler: handler.NewDocumentHandler(docsvc.NewDocumentService(index)), datasetsHandler: handler.NewDatasetsHandler(datasetsvc.NewDatasetService()), systemHandler: handler.NewSystemHandler(service.NewSystemService())}).Setup(app)
	address := fmt.Sprintf("127.0.0.1:%d", 20000+int(time.Now().UnixNano()%40000))
	j.Event("reserve-listener", map[string]any{"address": address})
	listener, err := net.Listen("tcp", address)
	if err != nil {
		t.Fatal(err)
	}
	httpServer := &httptest.Server{Listener: listener, Config: &http.Server{Handler: app}}
	httpServer.Start()
	t.Cleanup(func() {
		httpServer.Close()
		probe, err := net.DialTimeout("tcp", address, time.Second)
		if err == nil {
			probe.Close()
			t.Error("listener remains")
		}
		j.Event("listener-cleanup-readback", map[string]any{"address": address, "absent": err != nil})
	})
	jwt := map[string]string{}
	for _, user := range []string{"owner", "member", "foreign", "revoked"} {
		token, err := utility.SignUserJWT(user, server.GetSecretKey())
		if err != nil {
			t.Fatal(err)
		}
		jwt[user] = token
	}
	doRequest := func(method, path, user string) (int, map[string]any, []byte, http.Header) {
		t.Helper()
		req, _ := http.NewRequest(method, httpServer.URL+path, nil)
		if user != "" {
			req.Header.Set("Authorization", "Bearer "+jwt[user])
		}
		res, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		raw, _ := io.ReadAll(res.Body)
		var out map[string]any
		_ = json.Unmarshal(raw, &out)
		return res.StatusCode, out, raw, res.Header
	}
	request := func(path, user string) (int, map[string]any, []byte, http.Header) {
		return doRequest(http.MethodGet, path, user)
	}
	snapshot := func() string {
		t.Helper()
		var out string
		if err := reader.QueryRow(`SELECT jsonb_build_object('documents',(SELECT jsonb_agg(to_jsonb(d) ORDER BY id) FROM t_ai_documents d),'logs',(SELECT jsonb_agg(to_jsonb(l) ORDER BY id) FROM t_pipeline_operation_log l))::text`).Scan(&out); err != nil {
			t.Fatal(err)
		}
		return out
	}
	var logQueries atomic.Int64
	observer := "after53-g-log-read"
	if err := db.Callback().Query().Before("gorm:query").Register(observer, func(tx *gorm.DB) {
		if tx.Statement.Table == "t_pipeline_operation_log" {
			logQueries.Add(1)
		}
	}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Callback().Query().Remove(observer) })
	before := snapshot()
	_, out, _, _ := request("/api/v1/thumbnails?doc_ids=doc&doc_ids=empty&doc_ids=nil&doc_ids=inline&doc_ids=foreign-doc&doc_ids=doc", "member")
	if out["code"] != float64(0) {
		t.Fatal(out)
	}
	thumbs := out["data"].(map[string]any)
	if len(thumbs) != 4 || thumbs["nil"] != nil || thumbs["empty"] != "" || thumbs["inline"] != inline {
		t.Fatal(thumbs)
	}
	imagePath := "/api/v1/documents/images/" + kb + "-" + url.PathEscape(key)
	for _, user := range []string{"foreign", "revoked", ""} {
		reads := spy.reads.Load()
		_, out, _, _ := request(imagePath, user)
		if out["code"] == float64(0) || spy.reads.Load() != reads {
			t.Fatal("denial read object", user, out)
		}
	}
	status, _, raw, headers := request(imagePath, "member")
	if status != 200 || !bytes.Equal(raw, pngBytes.Bytes()) || headers.Get("Content-Type") != "image/png" || headers.Get("Cache-Control") != "no-store" {
		t.Fatal("image response mismatch", status, string(raw), headers)
	}
	for _, docID := range []string{"missing", "foreign-doc"} {
		index.rows = []map[string]interface{}{{"img_id": kb + "-chunk-image.png", "kb_id": kb, "doc_id": docID}}
		reads := spy.reads.Load()
		_, out, _, _ := request("/api/v1/documents/images/"+kb+"-chunk-image.png", "member")
		if out["code"] == float64(0) || spy.reads.Load() != reads {
			t.Fatal("unowned index registration read object")
		}
	}
	index.rows = []map[string]interface{}{{"img_id": kb + "-chunk-image.png", "kb_id": kb, "doc_id": "doc"}}
	status, _, raw, _ = request("/api/v1/documents/images/"+kb+"-chunk-image.png", "member")
	if status != 200 || !bytes.Equal(raw, pngBytes.Bytes()) {
		t.Fatal("registered chunk missing")
	}
	index.fail = true
	reads := spy.reads.Load()
	_, out, _, _ = request("/api/v1/documents/images/"+kb+"-unknown", "member")
	if out["code"] == float64(0) || spy.reads.Load() != reads {
		t.Fatal("index failure read object")
	}
	if out["code"] != float64(common.CodeServerError) {
		t.Fatal("index uncertainty classified as missing", out)
	}
	index.fail = false
	spy.fail = true
	_, out, _, _ = request(imagePath, "member")
	if out["code"] == float64(0) {
		t.Fatal("storage error succeeded")
	}
	if out["code"] != float64(common.CodeServerError) {
		t.Fatal("storage uncertainty classified as missing", out)
	}
	spy.fail = false
	index.rows = []map[string]interface{}{{"img_id": kb + "-invalid.svg", "kb_id": kb, "doc_id": "doc"}}
	_, out, _, _ = request("/api/v1/documents/images/"+kb+"-invalid.svg", "member")
	if out["code"] == float64(0) {
		t.Fatal("invalid raster succeeded")
	}
	path := "/api/v1/datasets/" + kb + "/ingestions"
	_, out, _, _ = request(path+"/summary", "member")
	if out["code"] != float64(0) || len(out["data"].(map[string]any)["status"].(map[string]any)) != 5 {
		t.Fatal(out)
	}
	seen := map[string]bool{}
	for page := 1; page <= 3; page++ {
		_, out, _, _ = request(path+fmt.Sprintf("?page=%d&page_size=1&desc=false", page), "member")
		if out["code"] != float64(0) {
			t.Fatal(out)
		}
		data := out["data"].(map[string]any)
		if data["total"] != float64(3) {
			t.Fatal("tenant/partition leak", data)
		}
		rows := data["logs"].([]any)
		id := rows[0].(map[string]any)["id"].(string)
		if seen[id] {
			t.Fatal("unstable tied page", id)
		}
		seen[id] = true
	}
	for query, want := range map[string]int{"log_type=file": 1, "keywords=": 3, "log_type=file&types=pdf": 0, "log_type=file&suffix=txt": 1, "operation_status=0": 1, "operation_status=UNSTART": 1, "keywords=REPORT_100%25%E6%8A%A5%E5%91%8A": 3, "keywords=REPORT_100_": 0, "page=0&page_size=1": 1, "create_date_from=2026-01-02T08%3A00%3A00%2B08%3A00&create_date_to=2026-01-02": 3, "create_date_from=2026-01-03": 0} {
		_, out, _, _ = request(path+"?"+query, "owner")
		if out["code"] != float64(0) {
			t.Fatal(query, out)
		}
		rows := out["data"].(map[string]any)["logs"].([]any)
		if len(rows) != want {
			t.Fatal(query, out)
		}
	}
	_, out, _, _ = request(path+"/file", "member")
	if out["code"] != float64(0) {
		t.Fatal(out)
	}
	detail := out["data"].(map[string]any)
	if len(detail) != 24 || detail["document_id"] != "doc" || detail["dsl"] == nil {
		t.Fatal("truncated detail", detail)
	}
	for _, suffix := range []string{"/foreign-log", "/forged-tenant"} {
		_, out, _, _ = request(path+suffix, "owner")
		if out["code"] == float64(0) {
			t.Fatal("foreign detail leaked")
		}
	}
	for _, user := range []string{"foreign", "revoked", ""} {
		_, out, _, _ = request(path, ""+user)
		if out["code"] == float64(0) {
			t.Fatal("foreign logs leaked")
		}
	}
	if logQueries.Load() == 0 {
		t.Fatal("log query observer did not observe successful queries")
	}
	for _, query := range []string{"page=x", "page=1&page=2", "page_size=101", "operation_status=", "create_date_from=bad", "orderby=dsl", "operation_status=%zz", "create_date_from=%zz", "operation_status=%zz&operation_status=0", "operation_status=0;operation_status=1", "create_date_from=2026-01-01;page=1"} {
		queriesBefore := logQueries.Load()
		_, out, _, _ = request(path+"?"+query, "owner")
		if out["code"] != float64(common.CodeArgumentError) {
			t.Fatal("malformed HTTP query accepted", query, out)
		}
		if logQueries.Load() != queriesBefore || snapshot() != before {
			t.Fatal("malformed query read logs or mutated SQL", query)
		}
	}
	if err := db.Exec("ALTER TABLE t_pipeline_operation_log RENAME TO owned_log_failure").Error; err != nil {
		t.Fatal(err)
	}
	_, out, _, _ = request(path, "owner")
	if out["code"] != float64(common.CodeServerError) {
		t.Fatal("SQL list error succeeded", out)
	}
	if err := db.Exec("ALTER TABLE owned_log_failure RENAME TO t_pipeline_operation_log").Error; err != nil {
		t.Fatal(err)
	}
	if snapshot() != before {
		t.Fatal("read or denial mutated state")
	}
	// Execute the checked-out Web API modules, preserving their real HTTP client.
	webRoot := os.Getenv("MULTIRAG_AFTER53_G_WEB_CHECKOUT")
	node := os.Getenv("MULTIRAG_AFTER53_G_NODE")
	if webRoot == "" || node == "" {
		t.Fatal("actual Web checkout and Node required")
	}
	script, err := filepath.Abs("testdata/after53_g_consumer.mts")
	if err != nil {
		t.Fatal(err)
	}
	command := exec.Command(node, "--import", filepath.Join(webRoot, "node_modules/tsx/dist/loader.mjs"), script)
	command.Env = append(os.Environ(), "TSX_DISABLE_CACHE=1", "TSX_TSCONFIG_PATH="+filepath.Join(webRoot, "tsconfig.app.json"), "AFTER53_G_HTTP="+httpServer.URL, "AFTER53_G_KB="+kb, "AFTER53_G_JWT="+jwt["member"])
	output, err := command.CombinedOutput()
	if err != nil {
		t.Fatalf("Web consumer failed: %v %s", err, output)
	}
	j.Event("web-consumer", map[string]any{"success": true, "boundary": "actual API modules and image resolver/fetch; browser native decoding not exercised"})
	t.Log(string(output))
	if err := db.Exec("UPDATE t_ai_api_tokens SET update_time=978307200000, update_date='2001-01-01' WHERE token='missing' AND tenant_id='owner'").Error; err != nil {
		t.Fatal(err)
	}
	// A beta repair updates modification timestamps. Every caller should see
	// the committed pair, even when another request won the repair race.
	matchesStoredDates := func(row map[string]any) bool {
		var created, updated time.Time
		var createTime, updateTime int64
		err := reader.QueryRow("SELECT create_date, update_date, create_time, update_time FROM t_ai_api_tokens WHERE tenant_id='owner' AND token=$1", row["token"]).
			Scan(&created, &updated, &createTime, &updateTime)
		if err != nil || row["tenant_id"] != "owner" || row["create_time"] != float64(createTime) || row["update_time"] != float64(updateTime) {
			return false
		}
		for name, stored := range map[string]time.Time{"create_date": created, "update_date": updated} {
			raw, _ := row[name].(string)
			value, err := time.Parse(time.RFC3339Nano, raw)
			if err != nil || !value.Equal(stored) {
				return false
			}
		}
		return true
	}
	// Concurrent HTTP list calls must return the exact persisted winner.
	var wg sync.WaitGroup
	errs := make(chan string, 12)
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, data, _, _ := request("/api/v1/system/tokens", "owner")
			if data["code"] != float64(0) {
				errs <- "list failed"
				return
			}
			for _, v := range data["data"].([]any) {
				row := v.(map[string]any)
				var beta string
				if err := reader.QueryRow("SELECT beta FROM t_ai_api_tokens WHERE tenant_id='owner' AND token=$1", row["token"]).Scan(&beta); err != nil || row["beta"] != beta || beta == "" {
					errs <- "winner mismatch"
					return
				}
				if !matchesStoredDates(row) {
					errs <- "listed dates differ from SQL after beta repair"
					return
				}
			}
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatal(err)
	}
	var beta string
	if err := reader.QueryRow("SELECT beta FROM t_ai_api_tokens WHERE tenant_id='owner' AND token='preserved'").Scan(&beta); err != nil || beta != preserved {
		t.Fatal("existing beta rotated")
	}
	var other *string
	if err := reader.QueryRow("SELECT beta FROM t_ai_api_tokens WHERE tenant_id='foreign' AND token='missing'").Scan(&other); err != nil || other != nil {
		t.Fatal("foreign beta changed")
	}
	if err := db.Exec("UPDATE t_ai_api_tokens SET create_date=NULL, update_date=NULL WHERE token='preserved' AND tenant_id='owner'").Error; err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"/api/v1/system/keys", "/api/v1/system/tokens"} {
		for _, method := range []string{http.MethodPost, http.MethodGet} {
			_, denied, _, _ := doRequest(method, path, "member")
			if denied["code"] != float64(common.CodeDataError) {
				t.Fatal("non-owner was not denied access to tenant tokens")
			}
		}
		status, created, _, _ := doRequest(http.MethodPost, path, "owner")
		key, ok := created["data"].(map[string]any)
		if status != http.StatusOK || created["code"] != float64(0) || !ok || !matchesStoredDates(key) {
			t.Fatal("created key dates differ from SQL")
		}
		status, listed, _, _ := request(path, "owner")
		if status != http.StatusOK || listed["code"] != float64(0) {
			t.Fatal("owner failed to list keys")
		}
		var found, legacy bool
		for _, entry := range listed["data"].([]any) {
			row := entry.(map[string]any)
			if row["token"] == "preserved" {
				_, hasCreate := row["create_date"]
				_, hasUpdate := row["update_date"]
				legacy = !hasCreate && !hasUpdate && row["create_time"] != nil && row["update_time"] != nil
				continue
			}
			if !matchesStoredDates(row) {
				t.Fatal("listed dates differ from SQL")
			}
			if row["token"] == key["token"] {
				found = row["create_date"] == key["create_date"] && row["update_date"] == key["update_date"]
			}
		}
		if !found || !legacy {
			t.Fatal("missing key dates, or synthetic legacy dates")
		}
	}
	token, err := service.NewSystemService().CreateAPIKey(t.Context(), "owner", &service.CreateAPIKeyRequest{})
	if err != nil || token.Beta == nil || len(*token.Beta) != 32 || strings.HasPrefix(strings.TrimPrefix(token.Token, "multirag-"), *token.Beta) {
		t.Fatal("beta is not independent")
	}
	if err := db.Exec("ALTER TABLE t_ai_api_tokens ADD CONSTRAINT deny_beta CHECK (beta IS NULL OR beta='') NOT VALID").Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Exec("UPDATE t_ai_api_tokens SET beta=NULL WHERE token='missing' AND tenant_id='owner'").Error; err != nil {
		t.Fatal(err)
	}
	_, out, _, _ = request("/api/v1/system/tokens", "owner")
	if out["code"] == float64(0) {
		t.Fatal("SQL failure returned success")
	}
	var nilCount int
	if err := reader.QueryRow("SELECT count(*) FROM t_ai_api_tokens WHERE tenant_id='owner' AND token='missing' AND beta IS NULL").Scan(&nilCount); err != nil || nilCount != 1 {
		t.Fatal("failed SQL mutated beta")
	}
	// A separate MinIO client reads exact owned bytes after all denied requests.
	for _, k := range keys {
		object, err := client.GetObject(ctx, kb, k, minio.GetObjectOptions{})
		if err != nil {
			t.Fatal("independent object read")
		}
		data, err := io.ReadAll(object)
		object.Close()
		want := pngBytes.Bytes()
		if k == "invalid.svg" {
			want = []byte("<svg></svg>")
		}
		if err != nil || !bytes.Equal(data, want) {
			t.Fatal("owned object changed")
		}
	}
	j.Event("acceptance-readback", map[string]any{"jwtHTTP": true, "independentSQL": true, "independentObjects": true, "concurrentBetaRequests": 12, "objectReads": spy.reads.Load(), "indexBoundary": "controlled scoped rows; real SQL ownership; real MinIO bytes", "readDenialsZeroMutation": snapshot() == before})
}

// The history reader has no object-store or worker dependency. Exercise SQL,
// auth middleware and both response projections with an isolated schema.
func TestIngestionLogProjectionHTTPAndSQL(t *testing.T) {
	dsn := os.Getenv("MULTIRAG_GO_TEST_POSTGRES_DSN")
	if dsn == "" && os.Getenv("REQUIRE_SERVICES") != "1" {
		t.Skip("requires owned scratch PostgreSQL")
	}
	u, err := url.Parse(dsn)
	if err != nil || u.Scheme != "postgres" || u.Hostname() != "127.0.0.1" || u.Port() == "" || !strings.HasPrefix(u.Path, "/multirag_test_") || os.Getenv("MULTIRAG_RUN_ID") == "" {
		t.Fatal("registered loopback scratch database required")
	}
	j := testsupport.NewCase(t)
	schema := "history_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	control, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("control connection")
	}
	t.Cleanup(func() { control.Close() })
	j.Event("reserve-sql-schema", map[string]any{"schema": schema, "database": u.Path, "endpoint": u.Host, "tables": []string{"t_ai_users", "t_ai_tenants", "t_ai_user_tenants", "t_ai_knowledgebases", "t_pipeline_operation_log"}})
	if _, err = control.Exec("CREATE SCHEMA " + schema); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if _, err := control.Exec("DROP SCHEMA " + schema + " CASCADE"); err != nil {
			t.Error(err)
		}
		var absent bool
		if err := control.QueryRow("SELECT NOT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=$1)", schema).Scan(&absent); err != nil || !absent {
			t.Error("scratch schema survived")
		}
		j.Event("schema-cleanup-readback", map[string]any{"absent": absent, "schema": schema})
	})
	q := u.Query()
	q.Set("search_path", schema)
	u.RawQuery = q.Encode()
	db, err := gorm.Open(postgres.Open(u.String()), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("scratch connection")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal("pool")
	}
	prev := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = prev; pool.Close() })
	if err := db.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.PipelineOperationLog{}); err != nil {
		t.Fatal(err)
	}
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	cfg := filepath.Join(os.Getenv("TMPDIR"), schema+".yaml")
	j.Event("reserve-config", map[string]any{"path": cfg})
	file, err := os.OpenFile(cfg, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.Remove(cfg); err != nil {
			t.Error(err)
		}
		_, err := os.Lstat(cfg)
		j.Event("file-cleanup-readback", map[string]any{"path": cfg, "absent": os.IsNotExist(err)})
		if !os.IsNotExist(err) {
			t.Error("config survived")
		}
	})
	_, err = file.WriteString("multirag:\n  secret_key: " + uuid.NewString() + "\n")
	if closeErr := file.Close(); err != nil || closeErr != nil {
		t.Fatal("private signing config")
	}
	if server.Init(cfg) != nil || server.InitVariables(t.Context(), nil) != nil {
		t.Fatal("signing config")
	}
	oldAdmin := local.GetAdminStatus()
	local.SetAdminStatus(0, "history test")
	t.Cleanup(func() { local.SetAdminStatus(oldAdmin.Status, oldAdmin.Reason) })
	roles := []string{"owner", "member", "revoked", "foreign"}
	kb := strings.ReplaceAll(uuid.NewString(), "-", "")
	j.Event("reserve-sql-identities", map[string]any{"users": roles, "tenants": []string{"owner", "foreign"}, "dataset": kb, "logs": []string{"legacy", "empty", "dataset", "other-kb", "other-tenant"}})
	active, session := "1", "owned-session"
	tokens := map[string]string{}
	create := func(value any) {
		t.Helper()
		if err := db.Create(value).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, id := range roles {
		create(&entity.User{ID: id, Email: id + "@history.invalid", Nickname: id, Status: &active, AccessToken: &session, IsActive: true, IsAuthenticated: true})
		tenant, role, status := "owner", "normal", active
		if id == "foreign" || id == "owner" {
			tenant, role = id, "owner"
			create(&entity.Tenant{ID: id, Status: &active})
		}
		if id == "revoked" {
			status = "0"
		}
		create(&entity.UserTenant{ID: id, TenantID: tenant, UserID: id, Role: role, InvitedBy: tenant, Status: &status})
		tokens[id], err = utility.SignUserJWT(id, server.GetSecretKey())
		if err != nil {
			t.Fatal(err)
		}
	}
	create(&entity.Knowledgebase{ID: kb, Name: kb, TenantID: "owner", CreatedBy: "owner", Permission: "team", EmbdID: "none", ParserConfig: entity.JSONMap{}, Status: &active})
	const sample = `{
		"components":{
			"File":{"obj":{"component_name":"File","params":{"outputs":{"file":{"value":{"id":"PRIVATE"}}}}},"downstream":["Parser:initial"]},
			"Parser:initial":{
				"obj":{"component_name":"Parser","params":{
					"setups":{"text&code":{"suffix":["txt"],"output_format":"json"}},
					"outputs":{"json":{"type":"array","value":[{"text":"PRIVATE"}]}},"custom_header":"PRIVATE"
				}},
				"upstream":["File"],"downstream":[]
			}
		},
		"graph":{"nodes":[{"id":"Parser:initial","data":{"label":"Parser","name":"Parser_0",
			"form":{"outputs":{"text":{"value":"PRIVATE"}},"setups":[{"fileFormat":"text&code"}]}
		}}],"edges":[]},
		"path":["File","Parser:initial"],"variables":{"mode":"default"},"history":["PRIVATE"],"state":{"File":"PRIVATE"}
	}`
	var legacy entity.JSONMap
	if err := json.Unmarshal([]byte(sample), &legacy); err != nil {
		t.Fatal(err)
	}
	for _, r := range []struct {
		id, tenant, dataset, doc string
		dsl                      entity.JSONMap
	}{
		{"legacy", "owner", kb, "doc", legacy}, {"empty", "owner", kb, "empty", nil}, {"dataset", "owner", kb, "graph_raptor_x", legacy}, {"other-kb", "owner", "unrelated", "doc", legacy}, {"other-tenant", "foreign", kb, "doc", legacy},
	} {
		status := string(entity.TaskStatusDone)
		if r.id == "legacy" || r.id == "dataset" || r.tenant != "owner" {
			status = "done"
		}
		create(&entity.PipelineOperationLog{ID: r.id, TenantID: r.tenant, KbID: r.dataset, DocumentID: r.doc, DSL: r.dsl, ParserID: "pipeline", DocumentName: "owned.txt", DocumentSuffix: "txt", DocumentType: "txt", SourceFrom: "local", OperationStatus: status, TaskType: "parse"})
	}
	snapshot := func() string {
		t.Helper()
		var raw string
		var nulls int
		if err := control.QueryRow("SELECT jsonb_agg(to_jsonb(t) ORDER BY id)::text,count(*) FILTER (WHERE dsl IS NULL) FROM "+schema+".t_pipeline_operation_log t").Scan(&raw, &nulls); err != nil || nulls != 1 || !strings.Contains(raw, "PRIVATE") {
			t.Fatal("history missing or overwritten")
		}
		return raw
	}
	before := snapshot()
	app := gin.New()
	(&Router{authHandler: handler.NewAuthHandler(), datasetsHandler: handler.NewDatasetsHandler(datasetsvc.NewDatasetService())}).Setup(app)
	srv := testsupport.NewHTTP(t, app)
	get := func(user, suffix string, allowed bool) map[string]any {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), http.MethodGet, srv.URL+"/api/v1/datasets/"+kb+"/ingestions"+suffix, nil)
		if err != nil {
			t.Fatal(err)
		}
		if user != "" {
			req.Header.Set("Authorization", "Bearer "+tokens[user])
		}
		resp, err := srv.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		raw, err := io.ReadAll(resp.Body)
		if err != nil || bytes.Contains(raw, []byte("PRIVATE")) || bytes.Contains(raw, []byte("outputs")) {
			t.Fatal("unreadable response or historical payload exposed")
		}
		if user == "" {
			if resp.StatusCode != http.StatusUnauthorized {
				t.Fatal("missing authentication accepted")
			}
			return nil
		}
		var body struct {
			Code *int
			Data map[string]any
		}
		if resp.StatusCode != http.StatusOK || json.Unmarshal(raw, &body) != nil || body.Code == nil {
			t.Fatalf("%s %s status=%d", user, suffix, resp.StatusCode)
		}
		if allowed && (*body.Code != 0 || body.Data == nil) || !allowed && (*body.Code != int(common.CodeDataError) || body.Data != nil) {
			t.Fatalf("%s %s code=%d", user, suffix, *body.Code)
		}
		return body.Data
	}
	for _, role := range []string{"owner", "member"} {
		summary := get(role, "", true)
		if summary["total"] != float64(1) {
			t.Fatal("wrong dataset summary scope")
		}
		if _, ok := summary["logs"].([]any)[0].(map[string]any)["dsl"]; ok {
			t.Fatal("dataset summary exposed a DSL")
		}
		for _, status := range []string{"3", "DONE", "done"} {
			selected := get(role, "?log_type=file&page=1&page_size=1&operation_status="+status, true)
			if selected["total"] != float64(2) || len(selected["logs"].([]any)) != 1 {
				t.Fatalf("status %s: filter must precede pagination: %v", status, selected)
			}
			scoped := get(role, "?log_type=dataset&operation_status="+status, true)
			if !reflect.DeepEqual(scoped, summary) || scoped["logs"].([]any)[0].(map[string]any)["operation_status"] != "3" {
				t.Fatalf("dataset status %s: %v", status, scoped)
			}
		}
		list := get(role, "?log_type=file", true)
		rows := list["logs"].([]any)
		if list["total"] != float64(2) || len(rows) != 2 {
			t.Fatal("wrong tenant, dataset or file scope")
		}
		seen := map[string]bool{}
		for _, item := range rows {
			row := item.(map[string]any)
			id := row["id"].(string)
			seen[id] = true
			dsl, ok := row["dsl"].(map[string]any)
			if !ok || row["operation_status"] != "3" || !reflect.DeepEqual(row, get(role, "/"+id, true)) {
				t.Fatal("list/detail mismatch")
			}
			if id == "empty" && len(dsl) != 0 {
				t.Fatal("empty DSL is not {}")
			}
			if id == "legacy" {
				if role == "owner" {
					j.Event("history-definition", map[string]any{"dsl": dsl})
				}
				component := dsl["components"].(map[string]any)["Parser:initial"].(map[string]any)
				params := component["obj"].(map[string]any)["params"].(map[string]any)
				if params["setups"] == nil || dsl["graph"] == nil || dsl["path"] == nil || dsl["variables"] == nil {
					t.Fatal("lost pipeline definition")
				}
			}
		}
		if !seen["empty"] || !seen["legacy"] {
			t.Fatal("incorrect log ids")
		}
		get(role, "/other-kb", false)
		get(role, "/other-tenant", false)
		get(role, "/missing", false)
	}
	for _, role := range []string{"", "foreign", "revoked"} {
		get(role, "?log_type=file", false)
		get(role, "/legacy", false)
	}
	if snapshot() != before {
		t.Fatal("read projection mutated a stored log")
	}
	j.Event("history-sql-readback", map[string]any{"schema": schema, "unchanged": true, "legacyPayloadRetained": true, "nullRows": 1, "listDetailEqual": true, "authorized": roles[:2], "denied": roles[2:]})
}
