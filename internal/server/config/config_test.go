package config

import "testing"

func TestS3ServiceAddress(t *testing.T) {
	for _, tc := range []struct {
		endpoint, host string
		port           int
	}{
		{"", "s3.amazonaws.com", 443},
		{"https://store.example/s3", "store.example", 443},
		{"http://storage.local", "storage.local", 80},
		{"http://[::1]:9876", "::1", 9876},
		{"http://127.0.0.1:9000", "127.0.0.1", 9000},
		{"https://[::2]", "::2", 443},
		{"http://[::1", "-", 0},
		{"http://host:bad", "-", 0},
		{"http://host:", "-", 0},
		{"http://host:65536", "-", 0},
		{"https://host:0", "-", 0},
		{"https://user:secret@host", "-", 0},
		{"https://host?token=private", "-", 0},
		{"https://host#token", "-", 0},
		{"file:///private", "-", 0},
	} {
		if host, port := s3ServiceAddress(tc.endpoint); host != tc.host || port != tc.port {
			t.Errorf("got %s:%d, want %s:%d", host, port, tc.host, tc.port)
		}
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
