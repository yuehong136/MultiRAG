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
	"reflect"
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
			if w.Body.String() != "report" || w.Header().Get("Content-Type") != "application/octet-stream" || w.Header().Get("Content-Disposition") != "attachment; filename*=UTF-8''file" {
				t.Fatal("wrong attachment")
			}
		} else if strings.Contains(w.Body.String(), "report") || strings.Contains(w.Body.String(), "upload") {
			t.Fatal("data disclosed")
		}
	}
}

func TestAgentGeneratedAttachmentNames(t *testing.T) {
	id := strings.Repeat("c", 32)
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(&downloadStore{objects: map[string][]byte{"alice/" + id: []byte("report")}})
	t.Cleanup(func() { factory.SetStorage(previous) })
	for _, tc := range []struct{ query, mime, name string }{
		{"", "application/octet-stream", "file"},
		{"ext=pdf", "application/pdf", "file"},
		{"ext=pdf&filename=%20", "application/pdf", "file"},
		{"ext=pdf&filename=" + url.QueryEscape("../文 档.pdf"), "application/pdf", "%E6%96%87%20%E6%A1%A3.pdf"},
	} {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest("GET", "/download?"+tc.query, nil)
		c.Set("user", &entity.User{ID: "alice"})
		c.Params = gin.Params{{Key: "attachment_id", Value: id}}
		NewAgentHandler(nil).DownloadAttachment(c)
		if w.Code != http.StatusOK || w.Body.String() != "report" || w.Header().Get("Content-Type") != tc.mime || w.Header().Get("Content-Disposition") != "attachment; filename*=UTF-8''"+tc.name {
			t.Errorf("%q: status %d, headers %v", tc.query, w.Code, w.Header())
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

func (s *downloadStore) Put(bucket, key string, data []byte, _ ...string) error {
	s.objects[bucket+"/"+key] = data
	return nil
}
func (s *downloadStore) Remove(bucket, key string, _ ...string) error {
	delete(s.objects, bucket+"/"+key)
	return nil
}

func TestAgentGeneratedPreviewFromDebug(t *testing.T) {
	store := &downloadStore{objects: map[string][]byte{}}
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(previous) })
	cv := beginCanvas()
	obj := cv.DSL["components"].(map[string]any)["begin"].(map[string]any)["obj"].(map[string]any)
	obj["component_name"] = "DocGenerator"
	obj["params"] = map[string]any{"output_format": "markdown", "content": "report", "add_timestamp": false}
	h := NewAgentHandler(nil)
	h.loader = &fakeCanvasLoader{canvas: cv}
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", `{"params":{"sys.user_id":{"value":"foreign"}}}`)
	c.Params = gin.Params{{Key: "agent_id", Value: "c1"}, {Key: "component_id", Value: "begin"}}
	h.DebugComponent(c)
	var result struct {
		Code int
		Data struct {
			ID       string         `json:"doc_id"`
			Preview  string         `json:"preview_url"`
			Download string         `json:"download"`
			Info     map[string]any `json:"download_info"`
			Stored   bool
		}
	}
	if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil || result.Code != 0 {
		t.Fatal(w.Body.String(), err)
	}
	var descriptor map[string]any
	if err := json.Unmarshal([]byte(result.Data.Download), &descriptor); err != nil || !result.Data.Stored || !reflect.DeepEqual(descriptor, result.Data.Info) || descriptor["download"] != descriptor["url"] || descriptor["doc_id"] != result.Data.ID || descriptor["bytes"] != nil {
		t.Fatalf("unexpected attachment metadata %s: %v", w.Body.String(), err)
	}
	id := result.Data.ID
	preview, err := url.Parse(result.Data.Preview)
	if err != nil || len(id) != 32 || preview.Path != "/api/v1/agents/attachments/"+id+"/preview" || preview.Query().Get("ext") != "md" || !strings.Contains(string(store.objects["u-1/"+id]), "report") || len(store.objects) != 1 {
		t.Fatal(w.Body.String(), err)
	}
	obj["component_name"] = "Message"
	obj["params"] = map[string]any{"text": "Ready {generator@download} {generator@name@host}"}
	params, _ := json.Marshal(map[string]any{"params": map[string]any{"generator@download": map[string]any{"value": result.Data.Download}, "generator@name@host": map[string]any{"value": "complete"}}})
	c, w = componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", string(params))
	c.Params = gin.Params{{Key: "agent_id", Value: "c1"}, {Key: "component_id", Value: "begin"}}
	h.DebugComponent(c)
	var message struct {
		Data struct {
			Content   string
			Downloads []map[string]any
		}
	}
	if err := json.Unmarshal(w.Body.Bytes(), &message); err != nil || len(message.Data.Downloads) != 1 || message.Data.Downloads[0]["preview_url"] != result.Data.Preview || !strings.Contains(message.Data.Content, "complete") || strings.Contains(message.Data.Content, "map[") || strings.Contains(message.Data.Content, result.Data.ID) || message.Data.Downloads[0]["size"] != descriptor["size"] {
		t.Fatalf("Message lost generated download: %s", w.Body.String())
	}
	download, err := url.Parse(message.Data.Downloads[0]["url"].(string))
	if err != nil || download.Path != "/api/v1/agents/attachments/"+id+"/download" || download.Query().Get("filename") == "" {
		t.Fatal(download, err)
	}
	for _, tc := range []struct {
		actor, query, mode string
		download           bool
		status             int
	}{
		{"u-1", preview.RawQuery, "inline", false, 200},
		{"u-1", download.RawQuery, "attachment", true, 200},
		{"u-1", "disposition=inline&ext=.pdf", "inline", true, 200},
		{"u-1", "ext=.pdf&filename=report.pdf", "attachment", true, 200},
		{"u-1", "ext=svg&mime_type=image/png", "attachment", false, 200},
		{"u-1", "ext=txt&mime_type=Text/HTML%3Bcharset=utf-8", "attachment", false, 200},
		{"u-1", "ext=txt&filename=report.xml", "attachment", false, 200},
		{"u-1", "mime_type=invalid", "attachment", false, 200},
		{"other", preview.RawQuery, "", false, 404},
	} {
		c, w := componentCtx(t, "GET", preview.Path+"?"+tc.query, "")
		c.Params = gin.Params{{Key: "attachment_id", Value: id}}
		c.Set("user", &entity.User{ID: tc.actor})
		if tc.download {
			h.DownloadAttachment(c)
		} else {
			h.PreviewAttachment(c)
		}
		if w.Code != tc.status || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" || !strings.HasPrefix(w.Header().Get("Content-Disposition"), tc.mode) || (w.Code == 200) != strings.Contains(w.Body.String(), "report") {
			t.Fatalf("%+v %d %v", tc, w.Code, w.Header())
		}
	}
}

type corruptGeneratedStore struct{ *downloadStore }

func (s corruptGeneratedStore) GetContext(context.Context, string, string, ...string) ([]byte, error) {
	return []byte("wrong contents"), nil
}

func TestAgentGeneratedPreviewRejectsCorruptWrite(t *testing.T) {
	store := corruptGeneratedStore{&downloadStore{objects: map[string][]byte{}}}
	factory := storage.GetStorageFactory()
	previous := factory.GetStorage()
	factory.SetStorage(store)
	t.Cleanup(func() { factory.SetStorage(previous) })
	cv := beginCanvas()
	obj := cv.DSL["components"].(map[string]any)["begin"].(map[string]any)["obj"].(map[string]any)
	obj["component_name"] = "DocsGenerator"
	obj["params"] = map[string]any{"output_format": "markdown", "content": "report"}
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := componentCtx(t, "POST", "/api/v1/agents/c1/components/begin/debug", `{"params":{}}`)
	c.Params = gin.Params{{Key: "agent_id", Value: "c1"}, {Key: "component_id", Value: "begin"}}
	h.DebugComponent(c)
	if code, _ := errBody(t, w.Body.Bytes()); code != 500 || strings.Contains(w.Body.String(), "preview_url") || len(store.objects) != 0 {
		t.Fatal(w.Body.String(), len(store.objects))
	}
}
