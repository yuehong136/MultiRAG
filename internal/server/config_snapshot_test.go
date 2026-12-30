package server

import (
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"

	serverconfig "multirag/internal/server/config"
)

func preserveConfig(t *testing.T) {
	t.Helper()
	previous := GetConfig()
	t.Cleanup(func() {
		if err := Activate(previous); err != nil {
			t.Error(err)
		}
	})
}

func serviceRows(t *testing.T) []map[string]any {
	t.Helper()
	rows, err := GetAllConfigs()
	if err != nil {
		t.Fatal(err)
	}
	return rows
}

func TestPublishConfigAfterValidation(t *testing.T) {
	preserveConfig(t)
	if err := Activate(nil); err != nil {
		t.Fatal(err)
	}
	if _, err := GetAllConfigs(); err == nil {
		t.Fatal("uninitialized inventory reported success")
	}
	path := filepath.Join(t.TempDir(), "server.yaml")
	if err := os.WriteFile(path, []byte("admin: {http_port: 4910}\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := Init(path, func(v *serverconfig.Settings) { v.Server.Port = 8765 }); err != nil {
		t.Fatal(err)
	}
	view := GetConfig()
	if view.Admin().Port != 4912 || view.Server().Port != 8765 {
		t.Fatal("incorrect resolved ports")
	}
	if err := Init(path, func(v *serverconfig.Settings) { v.Admin.Port = 99999 }); err == nil {
		t.Fatal("accepted invalid admin port")
	}
	if err := os.WriteFile(path, []byte("redis: {host: 'broken:address'}\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := Init(path); err == nil {
		t.Fatal("accepted invalid cache address")
	}
	if err := Init(path + ".missing"); err == nil {
		t.Fatal("accepted missing path")
	}
	if GetConfig().Server() != view.Server() || GetConfig().Admin() != view.Admin() {
		t.Fatal("failed initialization published partial settings")
	}
	*view = serverconfig.Snapshot{}
	if err := Activate(view); err == nil {
		t.Fatal("accepted a zero snapshot")
	}
	if _, err := view.With(func(*serverconfig.Settings) {}); err == nil {
		t.Fatal("overrode a zero snapshot")
	}
	if GetConfig().Server().Port != 8765 {
		t.Fatal("a reader overwrote the global configuration")
	}
}

func TestConfigAndInventoryAreConsistentDuringReload(t *testing.T) {
	preserveConfig(t)
	dir := t.TempDir()
	var paths []string
	for i := 0; i < 2; i++ {
		path := filepath.Join(dir, fmt.Sprintf("cfg%d.yaml", i))
		if err := os.WriteFile(path, []byte(fmt.Sprintf("server: {port: %d}\notel: {enabled: true, port: %d}\n", 8400+i, 4400+i)), 0600); err != nil {
			t.Fatal(err)
		}
		paths = append(paths, path)
	}
	if err := Init(paths[0]); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for range 4 {
		wg.Go(func() {
			for range 200 {
				snapshot := GetConfig()
				rows, err := snapshot.Services()
				if err != nil || len(rows) != 1 || rows[0]["port"] != snapshot.Server().Port-4000 || snapshot.OTel().Port != snapshot.Server().Port-4000 {
					t.Error("mixed configuration revisions")
					return
				}
			}
		})
	}
	for i := range 24 {
		if err := Init(paths[i%2]); err != nil {
			t.Fatal(err)
		}
	}
	wg.Wait()
}
