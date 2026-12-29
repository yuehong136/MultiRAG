package core

import (
	"crypto/sha256"
	"fmt"
	"testing"
)

func TestAccountKeyAndProviderScope(t *testing.T) {
	a := Account{Provider: "whatsapp", TenantID: "t", ChannelID: "c", DialogID: "d", Generation: 3, PrivateOnly: true}
	old := sha256.Sum256([]byte(`multirag:standalone:whatsapp:{"TenantID":"t","ChannelID":"c","DialogID":"d","Generation":3,"PrivateOnly":true}`))
	if a.Key() != fmt.Sprintf("%x", old) {
		t.Fatal("WhatsApp account key migrated")
	}
	seen := map[string]bool{}
	for _, p := range StandaloneProviders() {
		a.Provider = p
		if seen[a.Key()] {
			t.Fatal("provider collision")
		}
		seen[a.Key()] = true
	}
	m := Message{Kind: "message", Seq: 1, ID: "1", ChatID: "12", SenderID: "13", ChatType: "dm", Text: "hi"}
	a.Provider = "discord"
	if !m.AcceptedBy(a) {
		t.Fatal("Discord peers are distinct")
	}
	a.Provider = "telegram"
	if m.AcceptedBy(a) {
		t.Fatal("spoofed Telegram direct sender")
	}
	m.ChatID = "-123"
	m.ChatType = "group"
	if m.AcceptedBy(a) {
		t.Fatal("group accepted")
	}
	a.PrivateOnly = false
	if !m.AcceptedBy(a) {
		t.Fatal("opted-in group rejected")
	}
	a.Provider = "qqbot"
	m.ChatID = "qqbot:group:123"
	m.ChatType = "dm"
	if m.AcceptedBy(a) {
		t.Fatal("disguised group")
	}
	a.Provider = "unknown"
	if m.AcceptedBy(a) {
		t.Fatal("unknown transport accepted")
	}
}
