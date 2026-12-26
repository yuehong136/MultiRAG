package service

import "testing"

func TestEncodeModelInstanceExtraDefaultsRegion(t *testing.T) {
	extra, err := encodeProviderInstanceExtra("  ", "")
	if err != nil {
		t.Fatalf("encodeProviderInstanceExtra() error = %v", err)
	}
	if extra != `{"region":"default"}` {
		t.Fatalf("encodeProviderInstanceExtra() = %q", extra)
	}
}

func TestDecodeModelInstanceRegion(t *testing.T) {
	tests := []struct {
		name  string
		extra string
		want  string
	}{
		{name: "legacy empty value", extra: "", want: "default"},
		{name: "legacy empty object", extra: `{}`, want: "default"},
		{name: "configured region", extra: `{"region":"global"}`, want: "global"},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got, err := decodeProviderInstanceExtra(test.extra)
			if err != nil {
				t.Fatalf("decodeProviderInstanceExtra() error = %v", err)
			}
			if got.Region != test.want {
				t.Fatalf("decodeProviderInstanceExtra() = %q, want %q", got.Region, test.want)
			}
		})
	}
}

func TestDecodeModelInstanceRegionRejectsInvalidJSON(t *testing.T) {
	if _, err := decodeProviderInstanceExtra("not-json"); err == nil {
		t.Fatal("decodeProviderInstanceExtra() error = nil")
	}
}
