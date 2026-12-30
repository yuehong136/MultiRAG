package channels

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode/utf16"

	"multirag/internal/channels/core"
)

const (
	lineAPIBaseURL    = "https://api.line.me/v2/bot/message"
	lineReplyTokenTTL = 2 * time.Minute
)

var lineBindingID = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)

type lineConfig struct {
	ChannelID      string   `json:"channel_id"`
	ChannelSecret  string   `json:"channel_secret"`
	AccessToken    string   `json:"access_token"`
	WebhookPort    int      `json:"webhook_port"`
	TimeoutSeconds int      `json:"timeout_secs"`
	AllowedUserIDs []string `json:"allowed_user_ids"`
}

type lineParent struct {
	chatID, messageID string
}

type lineReply struct {
	token     string
	expiresAt time.Time
}

type lineChannel struct {
	providerEvents
	accountID string
	config    lineConfig
	allowed   map[string]bool
	client    *http.Client
	inbox     dispatch

	mu      sync.Mutex
	handler core.MessageHandler
	server  *lineWebhookServer
	replies map[lineParent]lineReply
}

func newLineChannelFromConfig(accountID string, cfg map[string]any) (*lineChannel, error) {
	if !lineBindingID.MatchString(accountID) {
		return nil, errCredentials
	}
	for k, v := range cfg {
		switch k {
		case "channel_id", "channel_secret", "access_token", "webhook_port", "timeout_secs", "allowed_user_ids":
			if v == nil {
				return nil, errCredentials
			}
		default:
			return nil, errCredentials
		}
	}
	var config = lineConfig{WebhookPort: 3001, TimeoutSeconds: 30}
	data, err := json.Marshal(cfg)
	if err != nil || json.Unmarshal(data, &config) != nil || config.WebhookPort < 1 || config.WebhookPort > 65535 || config.TimeoutSeconds < 1 || config.TimeoutSeconds > 600 || len(config.AllowedUserIDs) > 1000 || len(config.ChannelID) > 128 {
		return nil, errCredentials
	}
	for _, value := range []string{config.ChannelID, config.ChannelSecret, config.AccessToken} {
		if value == "" || strings.ContainsAny(value, " \t\r\n\x00") {
			return nil, errCredentials
		}
	}
	allowed := make(map[string]bool)
	for _, id := range config.AllowedUserIDs {
		if id == "" || len(id) > 128 || strings.ContainsAny(id, " \t\r\n\x00") {
			return nil, errCredentials
		}
		allowed[id] = true
	}
	return &lineChannel{accountID: accountID, config: config, allowed: allowed, replies: make(map[lineParent]lineReply),
		client: &http.Client{Timeout: time.Duration(config.TimeoutSeconds) * time.Second, CheckRedirect: noRedirect}}, nil
}

func (c *lineChannel) ChannelID() string { return "line" }
func (c *lineChannel) AccountID() string { return c.accountID }

func (c *lineChannel) SetMessageHandler(handler core.MessageHandler) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.handler = handler
}

func (c *lineChannel) Start(ctx context.Context) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if c.server != nil || c.handler == nil {
		return errors.New("invalid LINE startup")
	}
	server, err := acquireLineWebhookServer(c)
	if err != nil {
		return err
	}
	c.inbox.start(ctx)
	c.server = server
	c.status("connected")
	return nil
}

func (c *lineChannel) Stop(ctx context.Context) error {
	c.mu.Lock()
	server := c.server
	c.server = nil
	clear(c.replies)
	c.mu.Unlock()
	if server == nil {
		return nil
	}
	err := server.unregister(ctx, c)
	c.inbox.stop()
	c.client.CloseIdleConnections()
	return err
}

// The queue owns the token until its handler starts. A duplicate event must not
// replace the token and an overflow must never consume the right to retry.
func (c *lineChannel) enqueue(server *lineWebhookServer, m core.IncomingMessage, token string) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	handler := c.handler
	if c.server != server || handler == nil {
		return false
	}
	parent := lineParent{m.ChatID, m.MessageID}
	reply := lineReply{token: token, expiresAt: time.Now().Add(lineReplyTokenTTL)}
	return c.inbox.enqueue(m, func(ctx context.Context, in core.IncomingMessage) error {
		c.mu.Lock()
		if c.server != server || ctx.Err() != nil {
			c.mu.Unlock()
			return errors.New("stale LINE binding")
		}
		c.replies[parent] = reply
		c.mu.Unlock()
		defer func() {
			c.mu.Lock()
			delete(c.replies, parent)
			c.mu.Unlock()
		}()
		return handler(ctx, in)
	}, func() { c.status("error") })
}

func (c *lineChannel) Send(ctx context.Context, msg core.OutgoingMessage) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if strings.TrimSpace(msg.Text) == "" {
		return errors.New("empty LINE answer")
	}
	parent := lineParent{msg.ChatID, msg.ReplyToMessageID}
	c.mu.Lock()
	reply, ok := c.replies[parent]
	delete(c.replies, parent)
	c.mu.Unlock()
	if !ok {
		return errors.New("unknown or consumed LINE parent")
	}
	if !time.Now().Before(reply.expiresAt) {
		reply.token = ""
	}

	parts := splitReply(msg.Text, 5000, utf16.RuneLen)
	for len(parts) > 0 {
		messages := make([]map[string]string, 0, 5)
		for len(messages) < 5 && len(parts) > 0 {
			messages = append(messages, map[string]string{"type": "text", "text": parts[0]})
			parts = parts[1:]
		}
		payload := map[string]any{"messages": messages}
		path := "/push"
		if reply.token != "" {
			path = "/reply"
			payload["replyToken"] = reply.token
			reply.token = ""
		} else {
			payload["to"] = msg.ChatID
		}
		if err := c.postLineMessage(ctx, path, payload); err != nil {
			// An HTTP error cannot prove that no message was sent.
			return fmt.Errorf("%w: %w", errDeliveryAttempted, err)
		}
	}
	return nil
}

func (c *lineChannel) postLineMessage(ctx context.Context, path string, payload map[string]any) error {
	data, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, lineAPIBaseURL+path, bytes.NewReader(data))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+c.config.AccessToken)
	res, err := c.client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return errors.New("LINE request failed")
	}
	defer res.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(res.Body, 4096))
	if res.StatusCode < 200 || res.StatusCode >= 300 {
		return fmt.Errorf("LINE returned status %d", res.StatusCode)
	}
	return nil
}
