package handler

import (
	"context"
	"encoding/json"
	"github.com/gin-gonic/gin"
	"multirag/internal/entity"
	"multirag/internal/service"
	"multirag/internal/storage"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

type downloadStore struct {
	storage.Storage
	objects map[string][]byte
	calls   int
}

func (s *downloadStore) GetContext(ctx context.Context, bucket, key string, tenant ...string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return s.Get(bucket, key, tenant...)
}

func (s *downloadStore) Get(bucket, key string, _ ...string) ([]byte, error) {
	s.calls++
	b, ok := s.objects[bucket+"/"+key]
	if !ok {
		return nil, storage.ErrNotFound
	}
	return b, nil
}
func (s *downloadStore) ObjectExistsContext(_ context.Context, bucket, key string) (bool, error) {
	s.calls++
	_, ok := s.objects[bucket+"/"+key]
	return ok, nil
}
func TestAgentDownloadHTTP(t *testing.T) {
	gin.SetMode(gin.TestMode)
	id := strings.Repeat("a", 32)
	raw, _ := json.Marshal(service.AgentUploadDescriptor{ID: id, CreatedBy: "alice", Name: "active.html", MIMEType: "text/html", Extension: "html", Size: 3, CreatedAt: 1})
	store := &downloadStore{objects: map[string][]byte{"alice-downloads/" + id: []byte("abc"), "alice-downloads/" + id + ".upload.json": raw}}
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(previous) })
	for _, test := range []struct {
		name, actor, query string
		status             int
	}{{"owner", "alice", "id=" + id, 200}, {"foreign", "bob", "id=" + id, 404}, {"location", "alice", "id=../file", 404}, {"duplicate", "alice", "id=" + id + "&id=" + id, 200}, {"no-user", "", "id=" + id, 200}} {
		t.Run(test.name, func(t *testing.T) {
			w := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(w)
			c.Request = httptest.NewRequest(http.MethodGet, "/api/v1/agents/download?"+test.query, nil)
			if test.actor != "" {
				c.Set("user", &entity.User{ID: test.actor})
			}
			NewAgentHandler(service.NewAgentService()).DownloadAgentFile(c)
			if w.Code != test.status || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
				t.Fatal(w.Code, w.Header(), w.Body.String())
			}
			if test.name == "owner" {
				if w.Body.String() != "abc" || w.Header().Get("Content-Type") != "application/octet-stream" {
					t.Fatal(w.Header(), w.Body.String())
				}
			} else if w.Body.String() == "abc" {
				t.Fatal("denial leaked bytes")
			}
		})
	}
}

func TestAgentGeneratedAttachmentHTTP(t *testing.T) {
	id := strings.Repeat("a", 32)
	store := &downloadStore{objects: map[string][]byte{"alice/" + id: []byte("report"), "bob-downloads/" + id: []byte("upload")}}
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(previous) })
	for _, tc := range []struct {
		actor, id     string
		status, reads int
	}{
		{"alice", id, 200, 1}, {"bob", id, 404, 1}, {"alice", "../report", 404, 0}, {"alice", id + ".upload.json", 404, 0}, {"", id, 200, 0},
	} {
		before := store.calls
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest("GET", "/download?ext=unknown", nil)
		if tc.actor != "" {
			c.Set("user", &entity.User{ID: tc.actor})
		}
		c.Params = gin.Params{{Key: "attachment_id", Value: tc.id}}
		NewAgentHandler(nil).DownloadAttachment(c)
		if store.calls-before != tc.reads || w.Code != tc.status || w.Header().Get("Cache-Control") != "no-store" {
			t.Fatalf("%+v: status %d, reads %d", tc, w.Code, store.calls-before)
		}
		if tc.actor == "alice" && tc.id == id {
			if w.Body.String() != "report" || w.Header().Get("Content-Type") != "application/octet-stream" || !strings.Contains(w.Header().Get("Content-Disposition"), id) {
				t.Fatal("wrong attachment")
			}
		} else if strings.Contains(w.Body.String(), "report") || strings.Contains(w.Body.String(), "upload") {
			t.Fatal("data disclosed")
		}
	}
}

func TestAgentUploadURLControls(t *testing.T) {
	for _, raw := range []string{"url=", "url=%ZZ", "url=a&url=b", "url=a&name=b", "file=a"} {
		if _, ok := agentUploadURL(&url.URL{RawQuery: raw}); ok {
			t.Fatalf("unexpectedly accepted %q", raw)
		}
	}
	const source = "https://example.org/path?q=1&x=2"
	if got, ok := agentUploadURL(&url.URL{RawQuery: "url=" + url.QueryEscape(source)}); !ok || got != source {
		t.Fatal(got, ok)
	}
}
