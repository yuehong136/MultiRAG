package harnesstest

import (
	"crypto/rand"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// Record writes to the runner's existing journal before acquiring resources.
func Record(t *testing.T, action, resource, identity string) {
	t.Helper()
	if os.Getenv("MULTIRAG_RUN_ID") == "" {
		return
	}
	f, err := os.OpenFile(os.Getenv("MULTIRAG_RUN_JOURNAL"), os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if err := json.NewEncoder(f).Encode(map[string]string{"case": t.Name(), "action": action, "kind": resource, "identity": identity, "parent_run_id": os.Getenv("MULTIRAG_RUN_ID")}); err != nil {
		t.Fatal(err)
	}
	if err := f.Sync(); err != nil {
		t.Fatal(err)
	}
}

func TempDir(t *testing.T) string {
	t.Helper()
	if os.Getenv("MULTIRAG_RUN_ID") == "" {
		return t.TempDir()
	}
	dir := filepath.Join(os.TempDir(), "harness-"+rand.Text())
	Record(t, "reserve", "temp", dir)
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.RemoveAll(dir); err != nil {
			t.Error(err)
		}
		if _, err := os.Lstat(dir); !os.IsNotExist(err) {
			t.Errorf("directory remains: %s", dir)
			return
		}
		Record(t, "released", "temp", dir)
	})
	return dir
}

func Loopback(t *testing.T) (net.Listener, string) {
	t.Helper()
	for range 10 {
		var token [2]byte
		if _, err := rand.Read(token[:]); err != nil {
			t.Fatal(err)
		}
		addr := fmt.Sprintf("127.0.0.1:%d", 20000+(int(token[0])*256+int(token[1]))%28000)
		Record(t, "reserve", "listener", addr)
		if conn, err := net.DialTimeout("tcp", addr, 100*time.Millisecond); err == nil {
			conn.Close()
			Record(t, "occupied", "listener", addr)
			continue
		}
		ln, err := net.Listen("tcp", addr)
		if err != nil {
			Record(t, "unavailable", "listener", addr)
			continue
		}
		t.Cleanup(func() {
			ln.Close()
			if conn, err := net.DialTimeout("tcp", addr, 100*time.Millisecond); err == nil {
				conn.Close()
				t.Errorf("listener remains: %s", addr)
				return
			}
			Record(t, "released", "listener", addr)
		})
		return ln, addr
	}
	t.Fatal("no free loopback address")
	return nil, ""
}

func Server(t *testing.T, handler http.Handler) *httptest.Server {
	t.Helper()
	ln, _ := Loopback(t)
	srv := &httptest.Server{Listener: ln, Config: &http.Server{Handler: handler}}
	t.Cleanup(srv.Close)
	srv.Start()
	return srv
}
