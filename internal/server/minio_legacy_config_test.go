package server

import (
	"os"
	"path/filepath"
	"testing"
)

func TestMinioZeroLegacyConfiguration(t *testing.T) {
	preserveConfig(t)
	for _, test := range []struct{ config, host, region string }{
		{"minio_0:\n  host: legacy:9000\n  region: legacy-region\n", "legacy:9000", "legacy-region"},
		{"minio:\n  host: normal:9000\n  region: normal-region\nminio_0:\n  host: legacy:9000\n", "normal:9000", "normal-region"},
		{"storage_engine:\n  type: minio\n  minio:\n    host: explicit:9000\n    region: explicit-region\nminio_0:\n  host: legacy:9000\n", "explicit:9000", "explicit-region"},
	} {
		path := filepath.Join(t.TempDir(), "service.yaml")
		if err := os.WriteFile(path, []byte(test.config), 0600); err != nil {
			t.Fatal(err)
		}
		if err := Init(path); err != nil {
			t.Fatal(err)
		}
		if GetConfig().StorageEngine().Minio == nil || GetConfig().StorageEngine().Minio.Host != test.host || GetConfig().StorageEngine().Minio.Region != test.region {
			t.Fatal("MinIO legacy precedence lost", GetConfig().StorageEngine().Minio)
		}
	}
}

func TestPublishedMinioPortDoesNotReplaceServicePort(t *testing.T) {
	preserveConfig(t)
	path := filepath.Join(t.TempDir(), "service.yaml")
	if err := os.WriteFile(path, []byte("minio:\n  host: minio:9000\nfile_syncer:\n  sync_interval: 7\n"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("MINIO_PORT", "19000")
	t.Setenv("MINIO_HOST", "::1")
	if err := Init(path); err != nil {
		t.Fatal(err)
	}
	if got := GetConfig().StorageEngine().Minio.Host; got != "[::1]:9000" {
		t.Fatal(got)
	}
	t.Setenv("MINIO_HOST", "Service:12345")
	if err := Init(path); err != nil || GetConfig().StorageEngine().Minio.Host != "service:12345" {
		t.Fatalf("explicit host and port: %q, %v", GetConfig().StorageEngine().Minio.Host, err)
	}
	t.Setenv("MINIO_HOST", "broken:port")
	if err := Init(path); err == nil || GetConfig().StorageEngine().Minio.Host != "service:12345" {
		t.Fatal("invalid port replaced storage endpoint")
	}
	if GetConfig().FileSyncer().SyncInterval != 7 || GetConfig().FileSyncer().MaxConcurrentSyncs != 4 {
		t.Fatal(GetConfig().FileSyncer())
	}
}
