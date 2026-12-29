package storage

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	serverconfig "multirag/internal/server/config"
)

// Test the actual cloud storage client and factory against a controlled JSON
// endpoint. The handler keeps physical keys so namespace errors are observable.
func TestGCSFactoryObjectLifecycle(t *testing.T) {
	var mu sync.Mutex
	objects := map[string]string{"stage/tenant2/same": "foreign", "stage/tenant/extra": "nested"}
	const root = "/storage/v1/b/physical"
	endpoint := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		path := r.URL.Path
		if r.Header.Get("Authorization") != "" {
			t.Error("emulator received credentials")
		}
		switch {
		case r.Method == "GET" && path == root:
			fmt.Fprint(w, `{"name":"physical"}`)
		case r.Method == "POST" && path == "/upload"+root+"/o":
			_, params, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
			if err != nil {
				t.Error(err)
				w.WriteHeader(400)
				return
			}
			parts := multipart.NewReader(r.Body, params["boundary"])
			meta, err := parts.NextPart()
			var item struct{ Name string }
			if err != nil || json.NewDecoder(meta).Decode(&item) != nil || item.Name != "stage/tenant/folder/same" {
				t.Error("bad upload metadata", err, item)
				w.WriteHeader(400)
				return
			}
			body, err := parts.NextPart()
			if err != nil {
				t.Error(err)
				w.WriteHeader(400)
				return
			}
			data, err := io.ReadAll(body)
			if err != nil {
				t.Error(err)
				w.WriteHeader(400)
				return
			}
			objects[item.Name] = string(data)
			fmt.Fprintf(w, `{"name":%q,"size":"%d"}`, item.Name, len(data))
		case r.Method == "GET" && path == root+"/o":
			prefix := r.URL.Query().Get("prefix")
			if prefix != "stage/tenant/" {
				t.Error("unscoped list", prefix)
				w.WriteHeader(400)
				return
			}
			items := []map[string]string{}
			for key := range objects {
				if strings.HasPrefix(key, prefix) {
					items = append(items, map[string]string{"name": key})
				}
			}
			json.NewEncoder(w).Encode(map[string]any{"items": items})
		case strings.HasPrefix(path, root+"/o/"):
			key := strings.TrimPrefix(path, root+"/o/")
			src, dst, copying := strings.Cut(key, "/rewriteTo/b/physical/o/")
			if src == "stage/tenant/denied" {
				w.WriteHeader(403)
				fmt.Fprint(w, `{"error":{"code":403}}`)
				return
			}
			value, ok := objects[src]
			if !ok {
				w.WriteHeader(404)
				fmt.Fprint(w, `{"error":{"code":404}}`)
				return
			}
			if copying && r.Method == "POST" {
				objects[dst] = value
				fmt.Fprintf(w, `{"done":true,"resource":{"name":%q}}`, dst)
			} else if r.Method == "DELETE" {
				delete(objects, key)
				w.WriteHeader(204)
			} else if r.URL.Query().Get("alt") == "media" {
				w.Header().Set("Content-Type", "application/octet-stream")
				fmt.Fprint(w, value)
			} else {
				fmt.Fprintf(w, `{"name":%q}`, key)
			}
		default:
			t.Error("unexpected GCS request", r.Method, path)
			w.WriteHeader(400)
		}
	}))
	defer endpoint.Close()
	t.Setenv("STORAGE_IMPL", "gcs")
	t.Setenv("GCS_BUCKET", "physical")
	t.Setenv("GCS_PREFIX_PATH", "/stage/")
	t.Setenv("GCS_ENDPOINT", endpoint.URL)
	cfg := filepath.Join(t.TempDir(), "config.yaml")
	if err := os.WriteFile(cfg, []byte("gcs:\n  bucket: ignored\n"), 0600); err != nil {
		t.Fatal(err)
	}
	snapshot, err := serverconfig.Load(cfg)
	if err != nil {
		t.Fatal(err)
	}
	section := snapshot.StorageEngine()
	isolateStorage(t)
	if err := Init(t.Context(), section); err != nil {
		t.Fatal(err)
	}
	store, ok := GetStorageFactory().GetStorage().(*GCSStorage)
	if !ok || !store.Health(t.Context()) || Readiness(t.Context()) != nil {
		t.Fatal("factory readiness")
	}
	duplicate, err := NewGCSStorage(t.Context(), *section.GCS)
	if err != nil {
		t.Fatal(err)
	}
	defer duplicate.Close()
	if duplicate == store || section.GCS.PrefixPath != "/stage/" || store.config.PrefixPath != "stage/" {
		t.Fatal("GCS initialization must normalize an independent copy")
	}
	if err = store.Put(t.Context(), "tenant", "folder/same", []byte("payload")); err != nil {
		t.Fatal(err)
	}
	data, err := duplicate.Get(t.Context(), "tenant", "folder/same")
	if err != nil || string(data) != "payload" {
		t.Fatal(string(data), err)
	}
	names, err := store.ListObjects(t.Context(), "tenant")
	if err != nil || len(names) != 2 {
		t.Fatal(names, err)
	}
	if store.Move(t.Context(), "tenant", "missing", "tenant", "no") || !store.Move(t.Context(), "tenant", "folder/same", "tenant", "moved") || store.ObjExist(t.Context(), "tenant", "folder/same") || !store.ObjExist(t.Context(), "tenant", "moved") {
		t.Fatal("move failed")
	}
	if err = store.RemoveBucket(t.Context(), ""); err == nil {
		t.Fatal("unscoped removal")
	}
	if err = store.RemoveBucket(t.Context(), "tenant"); err != nil {
		t.Fatal(err)
	}
	if _, err = store.Get(t.Context(), "tenant", "moved"); !errors.Is(err, ErrNotFound) {
		t.Fatal(err)
	}
	if _, err = store.ObjectExists(t.Context(), "tenant", "denied"); err == nil {
		t.Fatal("403 treated as absent")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err = store.Remove(ctx, "tenant2", "same"); err == nil {
		t.Fatal("canceled delete")
	}
	mu.Lock()
	defer mu.Unlock()
	if len(objects) != 1 || objects["stage/tenant2/same"] != "foreign" {
		t.Fatal(objects)
	}
}
