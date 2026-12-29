package channels

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"multirag/internal/channels/core"
)

// Only the operator can supply credentials. A DB edit must never move a
// credential to another tenant, dialog, generation, transport or provider.
type binding struct {
	Provider   string         `json:"provider"`
	TenantID   string         `json:"tenant_id"`
	ChannelID  string         `json:"channel_id"`
	DialogID   string         `json:"dialog_id"`
	Generation int            `json:"generation"`
	Credential map[string]any `json:"credential"`
}

func (b binding) matches(a core.Account) bool {
	return b.Provider == a.Provider && b.TenantID == a.TenantID && b.ChannelID == a.ChannelID && b.DialogID == a.DialogID && b.Generation == a.Generation
}

// Use the public application identity when possible to catch duplicated
// registrations with different secrets. Never log the identity, even hashed.
func (b binding) identity() [32]byte {
	id := ""
	switch b.Provider {
	case "dingtalk":
		id = firstString(b.Credential, "client_id", "clientId")
	case "discord":
		id = discordBotToken(firstString(b.Credential, "token", "bot_token"))
	case "line":
		id = firstString(b.Credential, "channel_id")
	case "telegram":
		id, _, _ = strings.Cut(firstString(b.Credential, "token"), ":")
	case "feishu":
		id = firstString(b.Credential, "app_id", "appId")
	case "qqbot":
		id = firstString(b.Credential, "app_id")
	case "wecom":
		if mode := strings.ToLower(firstString(b.Credential, "connection_type")); mode == "websocket" {
			id = firstString(b.Credential, "bot_id")
		} else if mode == "webhook" && firstString(b.Credential, "corp_id") != "" {
			if agent, err := parseWeComInt(b.Credential["agent_id"], "agent_id"); err == nil && agent > 0 {
				id = fmt.Sprintf("%s:%d", firstString(b.Credential, "corp_id"), agent)
			}
		}
	}
	if id == "" {
		return [32]byte{}
	}
	return sha256.Sum256([]byte(b.Provider + "\x00" + id))
}

var errCredentials = errors.New("invalid standalone channel credentials")

func readBindings(path string) (map[string]binding, error) {
	info, err := os.Lstat(path)
	const limit = 1 << 20
	if err != nil || !filepath.IsAbs(path) || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > limit {
		return nil, errCredentials
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, errCredentials
	}
	defer f.Close()
	current, err := f.Stat()
	if err != nil || !os.SameFile(info, current) || current.Mode().Perm()&0077 != 0 {
		return nil, errCredentials
	}
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	var list []json.RawMessage
	if err != nil || len(data) > limit || json.Unmarshal(data, &list) != nil || list == nil {
		return nil, errCredentials
	}
	// Reject both halves of an ambiguous binding. Isolate unrelated bad rows.
	byID := map[string]int{}
	byIdentity := map[[32]byte]int{}
	var valid []binding
	for _, raw := range list {
		var b binding
		d := json.NewDecoder(bytes.NewReader(raw))
		d.DisallowUnknownFields()
		if d.Decode(&b) != nil || b.ChannelID == "" || b.DialogID == "" || b.TenantID == "" || b.Generation <= 0 || b.identity() == ([32]byte{}) {
			continue
		}
		byID[b.ChannelID]++
		byIdentity[b.identity()]++
		valid = append(valid, b)
	}
	out := map[string]binding{}
	for _, b := range valid {
		if byID[b.ChannelID] == 1 && byIdentity[b.identity()] == 1 {
			out[b.ChannelID] = b
		}
	}
	return out, nil
}

func firstString(cfg map[string]any, keys ...string) string {
	for _, key := range keys {
		if value, ok := cfg[key].(string); ok && strings.TrimSpace(value) != "" {
			return strings.TrimSpace(value)
		}
	}
	return ""
}
