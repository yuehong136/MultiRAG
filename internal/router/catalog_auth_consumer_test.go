package router_test

import (
	docsvc "multirag/internal/service/document"

	modelModule "multirag/internal/entity/models"

	"bytes"
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"gopkg.in/yaml.v3"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"multirag/internal/admin"
	"multirag/internal/cli"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/router"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

// Real existing user/admin middleware resolves JWTs against scratch PostgreSQL.
// Parser -> ExecuteCommand -> real TCP HTTP -> actual protected routers -> static
// catalog is exercised in both modes; independent SQL snapshots prove no writes.
// This test never calls a real supplier and does not initialize other backends.
func TestCatalogActualAuthHTTPAndSQL(t *testing.T) {
	dsn := os.Getenv("MULTIRAG_AFTER7DD_CATALOG_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned catalog PostgreSQL required")
		}
		t.Skip("requires owned catalog PostgreSQL")
	}
	u, err := url.Parse(dsn)
	if err != nil || u.Scheme != "postgres" || u.Hostname() != "127.0.0.1" || u.Port() == "" || !strings.HasPrefix(strings.TrimPrefix(u.Path, "/"), "multirag_") || strings.TrimPrefix(u.Path, "/") != os.Getenv("MULTIRAG_AFTER7DD_CATALOG_DB") {
		t.Fatal("explicit owned TCP database required")
	}
	if os.Getenv("MULTIRAG_RUN_ID") == "" {
		t.Fatal("registered runner required")
	}
	j := testsupport.NewCase(t)
	reader, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("open independent SQL")
	}
	t.Cleanup(func() { reader.Close() })
	if reader.PingContext(t.Context()) != nil {
		t.Fatal("independent SQL unavailable")
	}
	schema := "catalog_auth_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	var absent bool
	if err := reader.QueryRowContext(t.Context(), "SELECT NOT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=$1)", schema).Scan(&absent); err != nil || !absent {
		t.Fatal("scratch schema precondition")
	}
	j.Event("reserve-sql-schema", map[string]any{"endpoint": u.Host, "database": strings.TrimPrefix(u.Path, "/"), "schema": schema, "tables": []string{"t_ai_users", "t_ai_api_tokens", "t_ai_tenants", "tenant_model", "t_ai_system_settings"}})
	if _, err := reader.ExecContext(t.Context(), `CREATE SCHEMA "`+schema+`"`); err != nil {
		t.Fatal("create owned schema")
	}
	t.Cleanup(func() {
		if _, err := reader.ExecContext(context.Background(), `DROP SCHEMA "`+schema+`" CASCADE`); err != nil {
			t.Error("drop owned schema failed")
			return
		}
		var count int
		err := reader.QueryRowContext(context.Background(), "SELECT count(*) FROM pg_namespace WHERE nspname=$1", schema).Scan(&count)
		j.Event("schema-cleanup-readback", map[string]any{"schema": schema, "absent": err == nil && count == 0})
		if err != nil || count != 0 {
			t.Error("owned schema survived")
		}
	})
	scoped := *u
	query := scoped.Query()
	query.Set("search_path", schema)
	scoped.RawQuery = query.Encode()
	db, err := gorm.Open(postgres.Open(scoped.String()), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("GORM scratch connect")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal("scratch pool")
	}
	t.Cleanup(func() { pool.Close() })
	oldDB := dao.DB
	dao.DB = db
	t.Cleanup(func() { dao.DB = oldDB })
	if err := db.AutoMigrate(&entity.User{}, &entity.APIToken{}, &entity.Tenant{}, &entity.TenantModel{}, &entity.SystemSettings{}); err != nil {
		t.Fatal("minimal scratch schema migration")
	}

	writePrivate := func(name string, body []byte) string {
		t.Helper()
		path := filepath.Join(os.Getenv("TMPDIR"), schema+"-"+name)
		j.Event("reserve-private-file", map[string]any{"path": path, "sha256": fmt.Sprintf("%x", sha256.Sum256(body))})
		f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			t.Fatal("create owned file")
		}
		t.Cleanup(func() {
			if err := os.Remove(path); err != nil {
				t.Error("remove owned file")
			}
			_, err := os.Lstat(path)
			j.Event("file-cleanup-readback", map[string]any{"path": path, "absent": os.IsNotExist(err)})
			if !os.IsNotExist(err) {
				t.Error("owned file survived")
			}
		})
		if _, err = f.Write(body); err != nil {
			f.Close()
			t.Fatal("write owned file")
		}
		if err = f.Sync(); err != nil {
			f.Close()
			t.Fatal("sync owned file")
		}
		if err = f.Close(); err != nil {
			t.Fatal("close owned file")
		}
		stored, err := os.ReadFile(path)
		if err != nil || string(stored) != string(body) {
			t.Fatal("owned file independent readback")
		}
		return path
	}
	// Use the configured explicit signing key and existing server variable setup.
	// Running this case alone keeps the global test configuration isolated.
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal("initialize stdout logger")
	}
	cfg := writePrivate("server.yaml", []byte("multirag:\n  secret_key: catalog-owned-test-signing-key-32-characters\n"))
	if err := server.Init(cfg); err != nil {
		t.Fatal("private config load")
	}
	if err := server.InitVariables(t.Context(), nil); err != nil {
		t.Fatal("signing variables")
	}
	catalogPath := writePrivate("catalog.json", []byte(`[{"name":"canonical","alias":["组织/a+b?","aa?aa>中文/模型a"],"max_tokens":0,"model_types":["embedding"]},{"name":"zzkj-think","alias":["WiseDiag-Z1 Think"],"model_types":["chat"],"max_tokens":32000}]`))
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	if err := manager.LoadAllModels(filepath.Join("..", "..", "configs", "all_models.json")); err != nil {
		t.Fatal("shipped catalog load", err)
	}
	if got := len(manager.ListAllModels()); got != testsupport.ShippedModelCount {
		t.Fatalf("shipped model count = %d, want %d", got, testsupport.ShippedModelCount)
	}
	for _, model := range manager.ListAllModels() {
		for _, name := range append([]string{model.Name}, model.Alias...) {
			resolved, err := manager.GetModelByNameOrAlias(name)
			if err != nil || resolved.Name != model.Name {
				t.Fatal("shipped canonical/alias resolution")
			}
		}
	}

	if err := manager.LoadAllModels(catalogPath); err != nil {
		t.Fatal("static catalog load")
	}
	conflict := writePrivate("collision.json", []byte(`[{"name":"one","alias":["Alias"]},{"name":"alias"}]`))
	if err := manager.LoadAllModels(conflict); err == nil {
		t.Fatal("catalog silently selected a duplicate name")
	}
	modelService := service.NewModelProviderServiceWithCatalog(manager, nil)
	modelHandler := handler.NewModelHandler(modelService)
	active, inactive := "1", "0"
	tokens := map[string]string{}
	ids := map[string]string{}
	j.Event("reserve-sql-identities", map[string]any{"schema": schema, "users": []string{"ordinary", "administrator", "inactive"}, "providerIO": "none"})
	for _, name := range []string{"ordinary", "administrator", "inactive"} {
		id := strings.ReplaceAll(uuid.NewString(), "-", "")
		ids[name] = id
		isAdmin := name == "administrator"
		status := active
		if name == "inactive" {
			status = inactive
		}
		email := id + "@catalog.invalid"
		session := "catalog-owned-session"
		j.Event("reserve-auth-row", map[string]any{"schema": schema, "id": id, "role": name, "email": email})
		if err := db.Create(&entity.User{ID: id, Email: email, Nickname: name, Status: &status, AccessToken: &session, IsActive: true, IsAuthenticated: true, IsSuperuser: &isAdmin}).Error; err != nil {
			t.Fatal("seed auth user")
		}
		token, err := utility.SignUserJWT(id, server.GetSecretKey())
		if err != nil {
			t.Fatal("sign user JWT")
		}
		tokens[name] = token
	}
	apiKey := uuid.NewString()
	j.Event("reserve-inventory", map[string]any{"tenant": ids["ordinary"], "apiKeyCount": 1, "modelIDs": []string{"17", "18"}})
	if err := db.Create(&entity.Tenant{ID: ids["ordinary"], Status: &active}).Error; err != nil {
		t.Fatal("tenant seed")
	}
	if err := db.Create(&entity.APIToken{TenantID: ids["ordinary"], Token: apiKey}).Error; err != nil {
		t.Fatal("api token seed")
	}
	for _, id := range []string{"17", "18"} {
		if err := db.Create(&entity.TenantModel{ID: id, ModelName: "canonical", ProviderID: "provider-" + id, InstanceID: "instance-" + id, ModelType: int(entity.ModelTypeChat)}).Error; err != nil {
			t.Fatal("model seed")
		}
	}
	snapshot := func() string {
		t.Helper()
		parts := []string{}
		for _, table := range []string{"t_ai_users", "t_ai_api_tokens", "t_ai_tenants", "tenant_model", "t_ai_system_settings"} {
			var value string
			if err := reader.QueryRowContext(t.Context(), `SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text),'[]'::jsonb)::text FROM "`+schema+`"."`+table+`" t`).Scan(&value); err != nil {
				t.Fatal("independent SQL snapshot")
			}
			parts = append(parts, value)
		}
		return strings.Join(parts, "\n")
	}
	before := snapshot()
	oldLicense := local.GetAdminStatus()
	local.SetAdminStatus(0, "owned catalog test")
	t.Cleanup(func() { local.SetAdminStatus(oldLicense.Status, oldLicense.Reason) })
	gin.SetMode(gin.ReleaseMode)
	userService := service.NewUserService()
	userRouter := router.NewRouter(handler.NewAuthHandler(), handler.NewUserHandler(userService), nil, handler.NewDocumentHandler(docsvc.NewDocumentService(nil)), nil, handler.NewSystemHandler(service.NewSystemService()), nil, nil, nil, nil, nil, nil, nil, handler.NewConnectorHandler(service.NewConnectorService(nil), userService), nil, nil, nil, handler.NewProviderHandler(userService, modelService), nil, nil, nil, nil)
	userRouter.SetModelHandler(modelHandler)
	userEngine := gin.New()
	userRouter.Setup(userEngine)
	adminRouter := admin.NewRouter(admin.NewHandlerWithCatalog(admin.NewService(), manager))
	adminEngine := gin.New()
	adminRouter.Setup(adminEngine)
	start := func(address string, h http.Handler) *httptest.Server {
		t.Helper()
		host, port, err := net.SplitHostPort(address)
		n, e := strconv.Atoi(port)
		if err != nil || e != nil || host != "127.0.0.1" || n <= 0 {
			t.Fatal("exact registered listener required")
		}
		j.Event("reserve-listener", map[string]any{"address": address})
		l, err := net.Listen("tcp", address)
		if err != nil {
			t.Fatal("bind owned listener")
		}
		observed := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if !strings.Contains(r.URL.Path, "/variables") && r.URL.Path != "/api/v1/admin/login" && r.URL.Path != "/api/v1/auth/login" && r.Header.Get("X-Test-Old-Body") == "" && (r.Method != http.MethodGet || r.Body != http.NoBody || r.ContentLength != 0 || len(r.TransferEncoding) != 0) {
				t.Error("non-empty catalog request")
			}
			if strings.Contains(r.URL.Path, "YWE/YWE+") && r.URL.RawPath != "" && !strings.Contains(r.RequestURI, "YWE%2FYWE") {
				t.Error("incorrect segment escaping")
			}
			h.ServeHTTP(w, r)
		})
		srv := &httptest.Server{Listener: l, Config: &http.Server{Handler: observed}}
		srv.Start()
		t.Cleanup(func() {
			srv.Close()
			conn, err := net.DialTimeout("tcp", address, 100*time.Millisecond)
			if conn != nil {
				conn.Close()
			}
			j.Event("listener-cleanup-readback", map[string]any{"address": address, "absent": err != nil})
			if err == nil {
				t.Error("listener survived")
			}
		})
		return srv
	}
	userHTTP := start(os.Getenv("MULTIRAG_AFTER7DD_CATALOG_USER_ADDR"), userEngine)
	adminHTTP := start(os.Getenv("MULTIRAG_AFTER7DD_CATALOG_ADMIN_ADDR"), adminEngine)
	// Assert the actual existing mode separation, with both success and denial.
	for _, surface := range []struct {
		base, prefix string
		admin        bool
	}{{userHTTP.URL, "/api/v1", false}, {adminHTTP.URL, "/api/v1/admin", true}} {
		for _, identity := range []string{"", "invalid", "ordinary", "administrator", "inactive"} {
			want := http.StatusOK
			if identity == "" || identity == "invalid" || identity == "inactive" {
				want = http.StatusUnauthorized
			} else if (identity == "administrator") != surface.admin {
				want = http.StatusForbidden
			}
			for _, path := range []string{"/all-models", "/all-models/" + url.PathEscape(base64.StdEncoding.EncodeToString([]byte("组织/a+b?")))} {
				req, err := http.NewRequestWithContext(t.Context(), "GET", surface.base+surface.prefix+path, nil)
				if err != nil {
					t.Fatal(err)
				}
				if identity != "" {
					token := tokens[identity]
					if identity == "invalid" {
						token = "invalid-catalog-jwt"
					}
					req.Header.Set("Authorization", token)
				}
				response, err := http.DefaultClient.Do(req)
				if err != nil {
					t.Fatal("actual auth request")
				}
				raw, readErr := io.ReadAll(io.LimitReader(response.Body, 1<<20))
				response.Body.Close()
				if readErr != nil {
					t.Fatal("read auth response")
				}
				var body struct {
					Code int             `json:"code"`
					Data json.RawMessage `json:"data"`
				}
				if json.Unmarshal(raw, &body) != nil || response.StatusCode != want || (want == 200) != (body.Code == 0) {
					t.Fatalf("surface admin=%v identity=%s status=%d code=%d", surface.admin, identity, response.StatusCode, body.Code)
				}
				if want != 200 && string(body.Data) != "" && string(body.Data) != "null" {
					t.Fatal("denied request exposed metadata")
				}
			}
		}
	}
	// These are the production compiled CLI parser, command dispatcher and HTTP
	// client, pointed at the actual auth routers (not synthetic identity fixtures).
	for _, surface := range []struct{ mode, base, identity, prefix string }{
		{"user", userHTTP.URL, "ordinary", "/api/v1"},
		{"admin", adminHTTP.URL, "administrator", "/api/v1/admin"},
	} {
		parsed, _ := url.Parse(surface.base)
		port, _ := strconv.Atoi(parsed.Port())
		isAdmin := surface.mode == "admin"
		newCLI := func(token string) *cli.CLI {
			t.Helper()
			args := &cli.ConnectionArgs{AdminMode: isAdmin, Host: parsed.Hostname(), Port: port}
			if !isAdmin {
				args.APIKey = token
			}
			app, err := cli.NewCLIWithArgs(args)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(app.Cleanup)
			if isAdmin {
				app.AdminServerClient.LoginToken = token
			}
			return app
		}
		// The API listener accepts only an active superuser session for
		// settings. A normal catalog login or SDK credential is insufficient.
		settingsCLI := newCLI(tokens["administrator"])
		executeSetting := func(app *cli.CLI, syntax string) (cli.ResponseIf, error) {
			t.Helper()
			command, err := cli.NewParser(syntax).Parse(isAdmin)
			if err != nil {
				t.Fatal(err)
			}
			return app.ExecuteCommand(command)
		}
		set, show := "SET VAR 'owned.enabled' 'false';", "SHOW VAR 'owned.enabled';"
		if isAdmin {
			set, show = "SET VAR owned.enabled false;", "SHOW VAR owned.enabled;"
		}
		for _, bad := range []string{apiKey, tokens["ordinary"], tokens["inactive"]} {
			unauthorised := newCLI(bad)
			for _, syntax := range []string{set, "LIST VARS;", "LIST ENVS;", "SHOW LOG LEVEL;"} {
				if _, err := executeSetting(unauthorised, syntax); err == nil {
					t.Fatalf("settings accepted wrong role: %s", syntax)
				}
			}
		}
		if before != snapshot() {
			t.Fatal("failed setting request changed SQL")
		}
		if _, err := executeSetting(settingsCLI, set); err != nil {
			t.Fatalf("%s settings write: %v", surface.mode, err)
		}
		var value string
		if err := reader.QueryRowContext(t.Context(), `SELECT value FROM "`+schema+`"."t_ai_system_settings" WHERE name='owned.enabled'`).Scan(&value); err != nil || value != "false" {
			t.Fatal("independent setting readback failed")
		}
		for _, syntax := range []string{show, "LIST VARS;", "LIST ENVS;", "SHOW LOG LEVEL;"} {
			result, err := executeSetting(settingsCLI, syntax)
			if err != nil {
				t.Fatalf("%s %s failed: %v", surface.mode, syntax, err)
			}
			if syntax == show {
				rows := result.(*cli.CommonResponse).Data
				if len(rows) != 1 || rows[0]["value"] != "false" {
					t.Fatal("wrong setting")
				}
			}
		}
		if err := db.Delete(&entity.SystemSettings{}, "name = ?", "owned.enabled").Error; err != nil || before != snapshot() {
			t.Fatal("settings cleanup failed")
		}
		t.Logf("%s settings: admin CLI write, independent SQL, readback, role denial and cleanup verified", surface.mode)
		credential := tokens[surface.identity]
		if !isAdmin {
			credential = apiKey
		}
		app := newCLI(credential)
		denied := newCLI(tokens[map[string]string{"user": "administrator", "admin": "ordinary"}[surface.mode]])
		for _, tc := range []struct{ syntax, want string }{
			{"LIST MODELS;", ""},
			{"SHOW MODEL '组织/a+b?';", "canonical"},
			{"SHOW MODEL 'aa?aa>中文/模型a';", "canonical"},
			{"SHOW MODEL 'WiseDiag-Z1 Think';", "zzkj-think"},
			{"SHOW MODEL 'CANONICAL';", "canonical"},
			{"SHOW PROVIDER 'OpenRouter' MODEL 'google/gemma-4-31b-it';", "google/gemma-4-31b-it"},
		} {
			command, err := cli.NewParser(tc.syntax).Parse(isAdmin)
			if err != nil {
				t.Fatal(err)
			}
			result, err := app.ExecuteCommand(command)
			if err != nil {
				t.Fatalf("%s %s: %v", surface.mode, tc.syntax, err)
			}
			if result.TimeCost() <= 0 {
				t.Fatal("actual request duration missing")
			}
			if tc.want == "" {
				rows := result.(*cli.CommonResponse).Data
				if len(rows) != 2 || rows[0]["name"] != "canonical" || rows[0]["context_length"] != float64(0) || rows[0]["max_tokens"] != nil {
					t.Fatal("list includes installed models or lost metadata")
				}
			} else {
				row := result.(*cli.CommonDataResponse).Data
				if row["name"] != tc.want || row["id"] != nil || row["instance_id"] != nil {
					t.Fatal("incorrect scope or alias", tc.syntax)
				}
			}
			if _, err := denied.ExecuteCommand(command); err == nil {
				t.Fatal("CLI crossed mode boundary", tc.syntax)
			}
		}
		for _, syntax := range []string{"SHOW MODEL '17';", "SHOW MODEL 'unknown';", "SHOW PROVIDER 'OpenAI' MODEL 'google/gemma-4-31b-it';"} {
			command, err := cli.NewParser(syntax).Parse(isAdmin)
			if err != nil {
				t.Fatal(err)
			}
			if result, err := app.ExecuteCommand(command); err == nil || result != nil {
				t.Fatal("invalid lookup resolved", syntax)
			}
		}
		for _, tc := range []struct {
			path, body string
			code       int
			want       string
		}{
			{"/all-models/", "", 400, ""},
			{"/all-models/!!", "", 400, ""},
			{"/all-models/YR==", "", 400, ""},
			{"/all-models/YQ==%0A", "", 400, ""},
			{"/all-models/%2Fw==", "", 400, ""},
			{"/all-models/IA==", "", 400, ""},
			{"/all-models/YWE%252FYWE+5Lit5paHL+aooeWei2E=", "", 400, ""},
			{"/all-models/YWE/YWE+5Lit5paHL+aooeWei2E=", "", 0, "canonical"},
			{"/all-models/YWE%2FYWE%2B5Lit5paHL%2BaooeWei2E%3D", "", 0, "canonical"},
			{"/all-models/MTc=", "", 404, ""},
			{"/all-models?model_name=canonical", "", 400, ""},
			{"/all-models?page=-1", "", 400, ""},
			{"/all-models?page=1&page_size=1", "", 0, ""},
			{"/all-models", `{"model_name":"canonical","page_size":1}`, 400, ""},
			{"/all-models/V2lzZURpYWctWjEgVGhpbms=", `{"model_name":"canonical"}`, 400, ""},
		} {
			req, err := http.NewRequestWithContext(t.Context(), "GET", surface.base+surface.prefix+tc.path, strings.NewReader(tc.body))
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set("Authorization", tokens[surface.identity])
			if tc.body != "" {
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("X-Test-Old-Body", "1")
			}
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			var body struct {
				Code  *int
				Data  any
				Total int
			}
			err = json.NewDecoder(resp.Body).Decode(&body)
			resp.Body.Close()
			status := 200
			if isAdmin && tc.code != 0 {
				status = tc.code
			}
			if err != nil || resp.StatusCode != status || body.Code == nil || *body.Code != tc.code {
				t.Fatalf("%s %s: status %d, expected %d/%d, err %v", surface.mode, tc.path, resp.StatusCode, status, tc.code, err)
			}
			if tc.code != 0 && body.Data != nil {
				t.Fatal("failed lookup leaked a row")
			}
			if tc.want != "" && body.Data.(map[string]any)["name"] != tc.want {
				t.Fatal("body changed lookup")
			}
			if tc.path == "/all-models?page=1&page_size=1" && (body.Total != 2 || len(body.Data.([]any)) != 1) {
				t.Fatal("incorrect catalog page or total")
			}
		}
		t.Logf("%s: verified CLI list/show/provider, mode denial, IDs, duplicate inventory names, invalid encodings, GET body isolation", surface.mode)
	}
	if after := snapshot(); after != before {
		t.Fatal("catalog or auth requests wrote SQL")
	}
	j.Event("independent-sql-readback", map[string]any{"schema": schema, "unchanged": true, "userCount": len(ids), "catalogCount": 2, "duplicateSQLModels": 2, "apiKeyAuth": true, "oldGETBodiesRejected": true, "realVendor": false, "actualAuth": true, "actualCLIHTTP": true})

	// Login intentionally updates last-login/session fields. Exercise the
	// executable separately from the preceding read-only SQL assertions.
	if binary := os.Getenv("MULTIRAG_DISCOVERY_CLI"); binary != "" {
		root := filepath.Join(os.Getenv("TMPDIR"), schema+"-login")
		j.Event("reserve-login", map[string]any{"path": root, "files": []string{"configs/private.pem", "configs/public.pem", "cli.yaml"}, "identities": []string{"ordinary", "administrator"}})
		if err := os.Mkdir(root, 0700); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			if err := os.RemoveAll(root); err != nil {
				t.Error(err)
			}
			_, err := os.Lstat(root)
			j.Event("login-cleanup-readback", map[string]any{"path": root, "absent": os.IsNotExist(err)})
			if !os.IsNotExist(err) {
				t.Error("private login files survived")
			}
		})
		t.Chdir(root)
		if err := os.Mkdir("configs", 0700); err != nil {
			t.Fatal(err)
		}
		key, err := rsa.GenerateKey(rand.Reader, 2048)
		if err != nil {
			t.Fatal(err)
		}
		write := func(name string, body []byte) {
			t.Helper()
			if err := os.WriteFile(name, body, 0600); err != nil {
				t.Fatal(err)
			}
		}
		write("configs/private.pem", pem.EncodeToMemory(&pem.Block{Type: "RSA PRIVATE KEY", Bytes: x509.MarshalPKCS1PrivateKey(key)}))
		write("configs/public.pem", pem.EncodeToMemory(&pem.Block{Type: "RSA PUBLIC KEY", Bytes: x509.MarshalPKCS1PublicKey(&key.PublicKey)}))
		password := uuid.NewString()
		hash, err := common.HashPassword(password)
		if err != nil {
			t.Fatal("fixture password")
		}
		if err := db.Model(&entity.User{}).Where("id IN ?", []string{ids["ordinary"], ids["administrator"]}).Update("password", hash).Error; err != nil {
			t.Fatal("seed login credentials")
		}
		config := cli.ConfigFile{Host: userHTTP.Listener.Addr().String(), UserName: ids["ordinary"] + "@catalog.invalid", Password: password, PublicKeyFile: "configs/public.pem",
			AdminServer: &cli.ServerConfig{Host: adminHTTP.Listener.Addr().String(), UserName: ids["administrator"] + "@catalog.invalid", Password: password, PublicKeyFile: "configs/public.pem"}}
		raw, err := yaml.Marshal(config)
		if err != nil {
			t.Fatal("private CLI config")
		}
		write("cli.yaml", raw)
		for _, mode := range []string{"user", "admin"} {
			for _, tc := range []struct {
				syntax string
				count  int
			}{{"LIST MODELS;", 2}, {"SHOW MODEL 'aa?aa>中文/模型a';", 1}} {
				args := []string{"-f", "cli.yaml", "-o", "json", tc.syntax}
				email := config.UserName
				if mode == "admin" {
					args = append([]string{"--admin"}, args...)
					email = config.AdminServer.UserName
				}
				j.Event("reserve-cli-process", map[string]any{"binary": binary, "mode": mode, "syntax": tc.syntax})
				cmd := exec.CommandContext(t.Context(), binary, args...)
				var stderr bytes.Buffer
				cmd.Stderr = &stderr
				stdout, err := cmd.Output()
				if err != nil {
					t.Fatalf("%s auto-login command: %v", mode, err)
				}
				var rows []map[string]any
				if json.Unmarshal(stdout, &rows) != nil || len(rows) != tc.count || rows[0]["name"] != "canonical" || bytes.Contains(stdout, []byte(password)) {
					t.Fatalf("%s auto-login stdout is not the expected JSON array", mode)
				}
				if stderr.String() != "Login user "+email+" successfully\n" {
					t.Fatalf("%s unexpected auto-login diagnostics", mode)
				}
				j.Event("cli-process-exit", map[string]any{"pid": cmd.Process.Pid, "exit": cmd.ProcessState.ExitCode(), "mode": mode, "stdoutJSONRows": len(rows), "stderrLoginOnly": true})
				t.Logf("%s auto-login %s stdout decoded %d rows, stderr login only", mode, tc.syntax, len(rows))
			}
		}
	}
}
