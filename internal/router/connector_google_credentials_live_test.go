package router

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
)

// The scheduler may rotate a Google token while the configuration screen is open.
func TestGoogleConnectorPrivateSettingsHTTP(t *testing.T) {
	for _, source := range []string{"gmail", "google_drive"} {
		t.Run(source, func(t *testing.T) {
			f := newChatRESTFixture(t)
			if err := f.DB.AutoMigrate(&entity.Connector{}); err != nil {
				t.Fatal(err)
			}
			f.router.connectorHandler = handler.NewConnectorHandler(service.NewConnectorService(), service.NewUserService())
			call := f.serve(t)
			request := func(method, path, auth, body string, ok bool) any {
				t.Helper()
				result := call(method, path, auth, body, ok)
				data, err := json.Marshal(result)
				if err != nil || strings.Contains(string(data), "credentials") || strings.Contains(string(data), "private-") {
					t.Fatal("connector exposed private fields")
				}
				return result
			}
			payload := fmt.Sprintf(`{"name":"%s","source":"%s","config":{"credentials":{"google_tokens":"private-first","google_primary_admin":"private-admin"},"sync_deleted_files":false}}`, source, source)
			created := request("POST", "connectors", f.jwt, payload, true).(map[string]any)
			id := created["id"].(string)
			path := "connectors/" + id
			if request("GET", path, f.jwt, "", true).(map[string]any)["source"] != source {
				t.Fatal("unexpected connector type")
			}
			found := false
			for _, v := range request("GET", "connectors", f.jwt, "", true).([]any) {
				if v.(map[string]any)["id"] == id {
					found = true
				}
			}
			if !found {
				t.Fatal("saved connector not listed")
			}
			read := func(token string, deleted bool) {
				t.Helper()
				var raw []byte
				err := f.Read.QueryRowContext(t.Context(), "SELECT config FROM t_ai_connectors WHERE id=$1 AND tenant_id=$2", id, f.owner).Scan(&raw)
				var cfg struct {
					Credentials map[string]string `json:"credentials"`
					Deleted     *bool             `json:"sync_deleted_files"`
				}
				if err != nil || json.Unmarshal(raw, &cfg) != nil || cfg.Deleted == nil || *cfg.Deleted != deleted || cfg.Credentials["google_tokens"] != token || cfg.Credentials["google_primary_admin"] != "private-admin" {
					t.Fatal("unexpected persisted connector credentials or options")
				}
			}
			read("private-first", false)
			request("GET", path, f.foreign, "", false)
			request("PATCH", path, f.foreign, `{"config":{"credentials":{}}}`, false)
			read("private-first", false)

			tx := f.DB.Begin()
			defer tx.Rollback()
			rotated := entity.JSONMap{"credentials": map[string]string{"google_tokens": "private-rotated", "google_primary_admin": "private-admin"}, "sync_deleted_files": false}
			if tx.Model(&entity.Connector{}).Where("id = ?", id).Update("config", rotated).Error != nil {
				t.Fatal("rotate")
			}
			unlocked := make(chan bool, 1)
			go func() {
				deadline := time.Now().Add(5 * time.Second)
				for time.Now().Before(deadline) {
					var waiting bool
					err := f.Read.QueryRowContext(t.Context(), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity
						WHERE datname=current_database() AND wait_event_type='Lock' AND query ILIKE '%t_ai_connectors%FOR UPDATE%')`).Scan(&waiting)
					if err != nil {
						break
					}
					if waiting {
						unlocked <- tx.Commit().Error == nil
						return
					}
					time.Sleep(10 * time.Millisecond)
				}
				tx.Rollback()
				unlocked <- false
			}()
			request("PATCH", path, f.jwt, `{"config":{"sync_deleted_files":true}}`, true)
			if !<-unlocked {
				t.Fatal("update did not wait for the Google credential rotation")
			}
			read("private-rotated", true)

			request("PATCH", path, f.jwt, `{"config":{"sync_deleted_files":false,"credentials":{"google_tokens":"private-replaced","google_primary_admin":"private-admin"}}}`, true)
			read("private-replaced", false)
			request("PATCH", path, f.jwt, `{"config":{"credentials":{}}}`, true)
			request("PATCH", path, f.jwt, `{"config":{"sync_deleted_files":true}}`, true)
			var cleared entity.Connector
			if f.DB.Where("id = ?", id).Take(&cleared).Error != nil {
				t.Fatal("missing connector")
			}
			if credentials, ok := cleared.Config["credentials"].(map[string]any); !ok || len(credentials) != 0 {
				t.Fatal("explicit reset reused credentials")
			}
		})
	}
}
