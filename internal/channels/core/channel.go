// Package core defines the boundary between a channel transport and its authorized dialog.
package core

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"regexp"
	"strings"
	"time"
)

// Account is the complete server-selected scope. Never use a peer-supplied
// target, account label, URL or credential to choose a dialog.
type Account struct {
	TenantID, ChannelID, DialogID string
	Generation                    int
	PrivateOnly                   bool
}

// Key separates standalone credentials from those owned by the Python supervisor.
func (a Account) Key() string {
	data, _ := json.Marshal(a)
	sum := sha256.Sum256(append([]byte("multirag:standalone:whatsapp:"), data...))
	return hex.EncodeToString(sum[:])
}

type Message struct {
	Seq      int64  `json:"seq"`
	Kind     string `json:"kind"`
	ID       string `json:"message_id"`
	ChatID   string `json:"chat_id"`
	ChatType string `json:"chat_type"`
	SenderID string `json:"sender_id"`
	Text     string `json:"text"`
}

type Handler func(context.Context, Account, Message) (string, error)

// Snapshot is private to the runtime. Pairing material must never appear in
// the status response, error logs, or persisted channel configuration.
type Snapshot struct {
	Status    string `json:"status"`
	QR        string `json:"-"`
	ExpiresAt int64  `json:"-"`
}

func (s Snapshot) Current(now time.Time) Snapshot {
	switch s.Status {
	case "qr":
		if s.QR == "" || s.ExpiresAt <= now.Unix() || s.ExpiresAt > now.Unix()+60 {
			return Snapshot{Status: "expired"}
		}
		return s
	case "waiting", "connecting", "connected", "disconnected", "expired", "error", "stopped":
		return Snapshot{Status: s.Status}
	default:
		return Snapshot{Status: "error"}
	}
}

// AcceptedBy rejects messages that cannot be scoped to an authorized peer.
func (m Message) AcceptedBy(a Account) bool {
	if m.Kind != "message" || m.Seq <= 0 || strings.TrimSpace(m.ID) == "" || len(m.ID) > 256 || strings.TrimSpace(m.Text) == "" || len(m.Text) > 131072 || len(m.ChatID) > 128 || len(m.SenderID) > 128 {
		return false
	}
	switch m.ChatType {
	case "dm":
		return m.SenderID == m.ChatID && direct.MatchString(m.ChatID)
	case "group":
		return !a.PrivateOnly && group.MatchString(m.ChatID) && direct.MatchString(m.SenderID)
	}
	return false
}

var (
	direct = regexp.MustCompile(`^[0-9]+(:[0-9]+)?@(s\.whatsapp\.net|lid)$`)
	group  = regexp.MustCompile(`^[0-9]+(-[0-9]+)?@g\.us$`)
)
