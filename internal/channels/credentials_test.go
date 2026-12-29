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
