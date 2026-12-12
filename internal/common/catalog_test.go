package common

import "testing"

func TestCatalogBase64Paths(t *testing.T) {
	for text, wire := range map[string]string{
		"":                         "",
		"aa?aa>中文/模型a":             "YWE/YWE+5Lit5paHL+aooeWei2E=",
		"用户aa?aa>@example.invalid": "55So5oi3YWE/YWE+QGV4YW1wbGUuaW52YWxpZA==",
		"WiseDiag-Z1 Think":        "V2lzZURpYWctWjEgVGhpbms=",
	} {
		if got := EncodeToBase64(text); got != wire {
			t.Errorf("encode %q: %q", text, got)
		}
		if got, err := DecodeFromBase64(wire); err != nil || got != text {
			t.Errorf("decode %q: %q, %v", wire, got, err)
		}
	}
	for _, wire := range []string{"!!", "YQ", "YR==", "YQ==\r\n", "/w==", "AA==", "YWE_YWE-"} {
		if got, err := DecodeFromBase64(wire); err == nil || got != "" {
			t.Errorf("accepted malformed path %q", wire)
		}
	}
}
