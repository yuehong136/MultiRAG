package channels

import (
	"encoding/json"
	"multirag/internal/channels/core"
	"os"
	"path/filepath"
	"testing"
)

func TestChannelBindingsArePrivateAndUnambiguous(t *testing.T) {
	path := filepath.Join(t.TempDir(), "bots.json")
	a := binding{Provider: "telegram", TenantID: "tenant", DialogID: "chat", ChannelID: "a", Generation: 1, Credential: map[string]any{"token": "789:one"}}
	valid := a
	valid.ChannelID = "valid"
	valid.Credential = map[string]any{"token": "123:test"}
	other := a
	other.ChannelID = "other"
	other.Credential = map[string]any{"token": "789:rotated"}
	data, err := json.Marshal([]any{a, other, valid, false, map[string]any{"tenant_id": "bad"}})
	if err != nil || os.WriteFile(path, data, 0600) != nil {
		t.Fatal("fixture")
	}
	got, err := readBindings(path)
	scope := core.Account{Provider: "telegram", TenantID: "tenant", DialogID: "chat", ChannelID: "valid", Generation: 1}
	if err != nil || len(got) != 1 || !got["valid"].matches(scope) {
		t.Fatal("duplicate bot accepted or independent account blocked", err)
	}
	for _, key := range []string{"provider", "tenant", "dialog", "id", "generation"} {
		b := scope
		switch key {
		case "provider":
			b.Provider = "discord"
		case "tenant":
			b.TenantID = "other"
		case "dialog":
			b.DialogID = "other"
		case "id":
			b.ChannelID = "other"
		case "generation":
			b.Generation++
		}
		if got["valid"].matches(b) {
			t.Fatal("scope bypass", key)
		}
	}
	if err := os.Chmod(path, 0644); err != nil {
		t.Fatal(err)
	}
	for _, p := range []string{path, "relative.json"} {
		if _, err := readBindings(p); err != errCredentials {
			t.Fatal("unsafe credential file accepted")
		}
	}
	if err := os.Chmod(path, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(path, path+".link"); err != nil {
		t.Fatal(err)
	}
	if _, err := readBindings(path + ".link"); err != errCredentials {
		t.Fatal("symlink accepted")
	}
}
func TestStandaloneTransportsDisabledByDefault(t *testing.T) {
	r, stop := Start(t.Context(), nil, "unused", "", "", nil)
	stop()
	if r.bots != nil || len(r.workers) != 0 {
		t.Fatal("unexpected startup")
	}
}

func TestBindingsCanonicalizeProviderIdentity(t *testing.T) {
	for _, tc := range []struct {
		p    string
		a, b map[string]any
	}{
		{"dingtalk", map[string]any{"clientId": " id "}, map[string]any{"client_id": "id"}},
		{"discord", map[string]any{"bot_token": "Bot token"}, map[string]any{"token": "token"}},
		{"line", map[string]any{"channel_id": " 42 ", "channel_secret": "first"}, map[string]any{"channel_id": "42", "channel_secret": "rotated"}},
		{"feishu", map[string]any{"appId": "cli"}, map[string]any{"app_id": "cli"}},
		{"wecom", map[string]any{"connection_type": "WEBHOOK", "agent_id": "0007", "corp_id": " corp "}, map[string]any{"connection_type": "webhook", "agent_id": 7, "corp_id": "corp"}},
	} {
		l := (binding{Provider: tc.p, Credential: tc.a}).identity()
		r := (binding{Provider: tc.p, Credential: tc.b}).identity()
		if l == ([32]byte{}) || l != r {
			t.Error("identity drift", tc.p)
		}
	}
}
