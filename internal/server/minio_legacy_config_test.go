package server

import (
	"os"
	"path/filepath"
	"testing"
)

func TestMinioZeroLegacyConfiguration(t *testing.T) {
	previous, previousViper := globalConfig, globalViper
	t.Cleanup(func() { globalConfig, globalViper = previous, previousViper })
	for _, test := range []struct{ config, host, region string }{
		{"minio_0:\n  host: legacy:9000\n  region: legacy-region\n", "legacy:9000", "legacy-region"},
		{"minio:\n  host: normal:9000\n  region: normal-region\nminio_0:\n  host: legacy:9000\n", "normal:9000", "normal-region"},
		{"storage_engine:\n  type: minio\n  minio:\n    host: explicit:9000\n    region: explicit-region\nminio_0:\n  host: legacy:9000\n", "explicit:9000", "explicit-region"},
	} {
		globalConfig = nil
		path := filepath.Join(t.TempDir(), "service.yaml")
		if err := os.WriteFile(path, []byte(test.config), 0600); err != nil {
			t.Fatal(err)
		}
		if err := FromConfigFile(path); err != nil {
			t.Fatal(err)
		}
		if globalConfig.StorageEngine.Minio == nil || globalConfig.StorageEngine.Minio.Host != test.host || globalConfig.StorageEngine.Minio.Region != test.region {
			t.Fatal("MinIO legacy precedence lost", globalConfig.StorageEngine.Minio)
		}
	}
}

func TestPublishedMinioPortDoesNotReplaceServicePort(t *testing.T) {
	previous, v := globalConfig, globalViper
	t.Cleanup(func() { globalConfig, globalViper = previous, v })
	path := filepath.Join(t.TempDir(), "service.yaml")
	if err := os.WriteFile(path, []byte("minio:\n  host: minio:9000\nfile_syncer:\n  sync_interval: 7\n"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("MINIO_PORT", "19000")
	t.Setenv("MINIO_HOST", "::1")
	if err := FromConfigFile(path); err != nil {
		t.Fatal(err)
	}
	if err := FromEnvironments(); err != nil {
		t.Fatal(err)
	}
	if got := globalConfig.StorageEngine.Minio.Host; got != "[::1]:9000" {
		t.Fatal(got)
	}
	t.Setenv("MINIO_HOST", "Service:12345")
	if err := FromEnvironments(); err != nil || globalConfig.StorageEngine.Minio.Host != "service:12345" {
		t.Fatalf("explicit host and port: %q, %v", globalConfig.StorageEngine.Minio.Host, err)
	}
	t.Setenv("MINIO_HOST", "broken:port")
	if err := FromEnvironments(); err == nil || globalConfig.StorageEngine.Minio.Host != "service:12345" {
		t.Fatal("invalid port replaced storage endpoint")
	}
	if globalConfig.FileSyncer.SyncInterval != 7 || globalConfig.FileSyncer.MaxConcurrentSyncs != 4 {
		t.Fatal(globalConfig.FileSyncer)
	}
}

func TestMinioEndpointDefaults(t *testing.T) {
	for _, tt := range []struct{ host, configured, want string }{
		{"minio", "", "minio:9000"},
		{"minio", "minio:9100", "minio:9100"},
		{"minio:9200", "old:9100", "minio:9200"},
		{"[::1]", "old:9100", "[::1]:9100"},
		{"::1", "", "[::1]:9000"},
		{"[::1]:8123", "old:9100", "[::1]:8123"},
	} {
		if got := minioEndpoint(tt.host, tt.configured); got != tt.want {
			t.Errorf("%q/%q = %q, want %q", tt.host, tt.configured, got, tt.want)
		}
	}
}
