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
	Provider                      string `json:",omitempty"`
}

// Key separates standalone credentials from those owned by the Python supervisor.
func (a Account) Key() string {
	// Preserve existing paired gateway keys and conversation history.
	provider := a.Provider
	if provider == "whatsapp" {
		a.Provider = ""
	}
	data, _ := json.Marshal(a)
	sum := sha256.Sum256(append([]byte("multirag:standalone:"+provider+":"), data...))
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
	if a.Provider != "whatsapp" {
		if strings.TrimSpace(m.ChatID) == "" || strings.TrimSpace(m.SenderID) == "" || strings.ContainsAny(m.ID+m.SenderID+m.ChatID, "\r\n\x00") || m.ChatType != "dm" && (m.ChatType != "group" || a.PrivateOnly) {
			return false
		}
		switch a.Provider {
		case "line":
			return m.ChatType == "group" || m.SenderID == m.ChatID
		case "discord":
			return numeric.MatchString(m.ChatID) && numeric.MatchString(m.SenderID)
		case "telegram":
			return telegramPeer.MatchString(m.ChatID) && telegramPeer.MatchString(m.SenderID) && (m.ChatType != "dm" || m.ChatID == m.SenderID && numeric.MatchString(m.SenderID))
		case "qqbot":
			return qqPeer.MatchString(m.ChatID) && (m.ChatType == "dm") == (strings.HasPrefix(m.ChatID, "qqbot:dm:") || strings.HasPrefix(m.ChatID, "qqbot:c2c:"))
		case "dingtalk", "feishu", "wecom":
			return true
		}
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
	numeric      = regexp.MustCompile(`^[1-9][0-9]{0,19}$`)
	telegramPeer = regexp.MustCompile(`^-?[1-9][0-9]{0,19}$`)
	qqPeer       = regexp.MustCompile(`^qqbot:(dm|channel|group|c2c):[a-zA-Z0-9_-]+$`)
	direct       = regexp.MustCompile(`^[0-9]+(:[0-9]+)?@(s\.whatsapp\.net|lid)$`)
	group        = regexp.MustCompile(`^[0-9]+(-[0-9]+)?@g\.us$`)
)

type IncomingMessage struct {
	Channel   string
	AccountID string
	ChatID    string
	ChatType  string
	MessageID string
	SenderID  string
	Text      string
	Raw       map[string]any
}

type OutgoingMessage struct {
	ChatID           string
	Text             string
	ReplyToMessageID string
}

type MessageHandler func(ctx context.Context, msg IncomingMessage) error

type Channel interface {
	ChannelID() string                                   // ChannelID return channel's name
	AccountID() string                                   // AccountID return channel's channelID
	SetMessageHandler(MessageHandler)                    // SetMessageHandler set channel's Message Handler
	Start(ctx context.Context) error                     // Start the channel
	Stop(ctx context.Context) error                      // Stop cancels channel event
	Send(ctx context.Context, msg OutgoingMessage) error // Send posts an outgoing answer to the channel
}

// StandaloneProviders lists transports supported by the Go dialog runtime.
func StandaloneProviders() []string {
	return []string{"whatsapp", "dingtalk", "discord", "telegram", "wecom", "qqbot", "feishu", "line"}
}
func StandaloneProvider(channel string) bool {
	for _, p := range StandaloneProviders() {
		if p == channel {
			return true
		}
	}
	return false
}
