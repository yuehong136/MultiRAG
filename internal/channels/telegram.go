//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package channels

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf16"

	"multirag/internal/channels/core"
)

const (
	defaultTelegramAPIBaseURL = "https://api.telegram.org"
	telegramPollTimeout       = 30 * time.Second
	telegramHTTPTimeout       = 40 * time.Second
	telegramReconnectDelay    = 3 * time.Second
)

type telegramAccount struct {
	AccountID  string
	Token      string
	APIBaseURL string
}

type telegramChannel struct {
	providerEvents
	account telegramAccount

	mu      sync.Mutex
	cancel  context.CancelFunc
	done    chan struct{}
	handler core.MessageHandler
	client  *http.Client
	offset  int64
	botID   int64
}

type telegramAPIResponse struct {
	OK          bool            `json:"ok"`
	Result      json.RawMessage `json:"result"`
	Description string          `json:"description"`
}

type telegramTransportError struct {
	method string
	err    error
}

func (e *telegramTransportError) Error() string {
	return fmt.Sprintf("Telegram API %s transport request failed", e.method)
}

func (e *telegramTransportError) Unwrap() error {
	return e.err
}

type telegramUpdate struct {
	UpdateID          int64            `json:"update_id"`
	Message           *telegramMessage `json:"message"`
	EditedMessage     *telegramMessage `json:"edited_message"`
	ChannelPost       *telegramMessage `json:"channel_post"`
	EditedChannelPost *telegramMessage `json:"edited_channel_post"`
	Raw               map[string]any
}

type telegramMessage struct {
	MessageID int64         `json:"message_id"`
	From      *telegramUser `json:"from"`
	Chat      telegramChat  `json:"chat"`
	Text      string        `json:"text"`
	Caption   string        `json:"caption"`
}

type telegramUser struct {
	ID    int64 `json:"id"`
	IsBot bool  `json:"is_bot"`
}

type telegramChat struct {
	ID   int64  `json:"id"`
	Type string `json:"type"`
}

// newTelegramChannel creates a Telegram channel with default API settings.
func newTelegramChannel(account telegramAccount) *telegramChannel {
	account.Token = strings.TrimSpace(account.Token)
	account.APIBaseURL = strings.TrimSpace(account.APIBaseURL)
	if account.APIBaseURL == "" {
		account.APIBaseURL = defaultTelegramAPIBaseURL
	}
	return &telegramChannel{
		account: account,
		client:  &http.Client{Timeout: telegramHTTPTimeout, CheckRedirect: noRedirect},
	}
}

// newTelegramChannelFromConfig builds a Telegram channel from operator credentials.
func newTelegramChannelFromConfig(accountID string, cfg map[string]any) (*telegramChannel, error) {
	token := firstString(cfg, "token")
	if prefix, rest, ok := strings.Cut(token, ":"); !ok || prefix == "" || rest == "" {
		return nil, fmt.Errorf("telegram account %q is missing token", accountID)
	}

	// APIBaseURL is intentionally optional and is useful for Bot API-compatible
	// proxies and tests. The Python implementation defaults to api.telegram.org.
	baseURL := firstString(cfg, "api_base_url", "base_url")
	return newTelegramChannel(telegramAccount{
		AccountID:  accountID,
		Token:      token,
		APIBaseURL: baseURL,
	}), nil
}

// ChannelID returns the platform identifier used by the chat-channel runtime.
func (c *telegramChannel) ChannelID() string {
	return "telegram"
}

// AccountID returns the chat_channel.id bound to this Telegram runtime instance.
func (c *telegramChannel) AccountID() string {
	return c.account.AccountID
}

// SetMessageHandler installs the MultiRAG bridge invoked for inbound messages.
func (c *telegramChannel) SetMessageHandler(handler core.MessageHandler) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.handler = handler
}

// Start starts Telegram long polling in the background.
func (c *telegramChannel) Start(ctx context.Context) error {
	c.mu.Lock()
	if c.cancel != nil {
		c.mu.Unlock()
		return nil
	}
	runCtx, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	c.cancel = cancel
	c.done = done
	c.offset = 0
	c.mu.Unlock()

	go func() {
		defer close(done)
		defer c.finished()
		c.run(runCtx)

		c.mu.Lock()
		if c.done == done {
			c.cancel = nil
		}
		c.mu.Unlock()
	}()
	return nil
}

// Stop cancels Telegram long polling and waits for the poll request to finish.
func (c *telegramChannel) Stop(ctx context.Context) error {
	c.mu.Lock()
	cancel := c.cancel
	done := c.done
	c.mu.Unlock()
	if cancel == nil {
		return nil
	}

	cancel()
	select {
	case <-done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Send sends a Telegram message and optionally replies to an existing message.
func (c *telegramChannel) Send(ctx context.Context, msg core.OutgoingMessage) error {
	chatID, e := strconv.ParseInt(msg.ChatID, 10, 64)
	if e != nil || chatID == 0 {
		return errors.New("invalid Telegram destination")
	}
	for _, text := range splitReply(msg.Text, 4000, utf16.RuneLen) {
		body := map[string]any{"chat_id": chatID, "text": text}
		if msg.ReplyToMessageID != "" {
			id, e := strconv.ParseInt(msg.ReplyToMessageID, 10, 64)
			if e != nil || id <= 0 {
				return errors.New("invalid Telegram reference")
			}
			body["reply_parameters"] = map[string]any{"message_id": id, "allow_sending_without_reply": true}
		}
		var receipt telegramMessage
		if err := c.callAPI(ctx, "sendMessage", body, &receipt); err != nil {
			return err
		}
		if receipt.MessageID <= 0 {
			return errors.New("missing Telegram message receipt")
		}
	}
	return nil
}

// Never remove a webhook set by another deployment or discard its backlog.
func (c *telegramChannel) run(ctx context.Context) {
	var me telegramUser
	prefix, _, _ := strings.Cut(c.account.Token, ":")
	if c.callAPI(ctx, "getMe", map[string]any{}, &me) != nil || me.ID <= 0 || !me.IsBot || strconv.FormatInt(me.ID, 10) != prefix {
		return
	}
	c.botID = me.ID
	var hook struct{ URL *string }
	if c.callAPI(ctx, "getWebhookInfo", map[string]any{}, &hook) != nil || hook.URL == nil || *hook.URL != "" {
		return
	}
	c.status("connected")
	for ctx.Err() == nil {
		updates, err := c.getUpdates(ctx)
		if err != nil {
			c.status("error")
			if !waitForTelegramRetry(ctx) {
				return
			}
			continue
		}
		for _, update := range updates {
			if update.UpdateID < c.offset {
				continue
			}
			if err := c.handleUpdate(ctx, update); err != nil {
				c.status("error")
				if !waitForTelegramRetry(ctx) {
					return
				}
				break
			}
			c.status("connected")
			c.offset = update.UpdateID + 1
		}
	}
}

// getUpdates performs one Telegram long-poll request and decodes raw updates.
func (c *telegramChannel) getUpdates(ctx context.Context) ([]telegramUpdate, error) {
	params := map[string]any{
		"offset": c.offset, "limit": 50, "allowed_updates": []string{"message", "edited_message", "channel_post", "edited_channel_post"},
		"timeout": int(telegramPollTimeout / time.Second),
	}
	var rawUpdates []json.RawMessage
	if err := c.callAPI(ctx, "getUpdates", params, &rawUpdates); err != nil {
		return nil, err
	}

	updates := make([]telegramUpdate, 0, len(rawUpdates))
	for _, raw := range rawUpdates {
		var update telegramUpdate
		if err := json.Unmarshal(raw, &update); err != nil {
			var id struct {
				Value *int64 `json:"update_id"`
			}
			if json.Unmarshal(raw, &id) == nil && id.Value != nil {
				updates = append(updates, telegramUpdate{UpdateID: *id.Value})
			}
			continue
		}
		_ = json.Unmarshal(raw, &update.Raw)
		if _, present := update.Raw["update_id"]; !present || update.Raw["update_id"] == nil {
			continue
		}
		updates = append(updates, update)
	}
	return updates, nil
}

// handleUpdate maps Telegram's effective message into the common channel model.
func (c *telegramChannel) handleUpdate(ctx context.Context, update telegramUpdate) error {
	msg := update.effectiveMessage()
	if msg == nil || msg.Chat.ID == 0 || msg.MessageID <= 0 {
		return nil
	}
	post := msg == update.ChannelPost || msg == update.EditedChannelPost
	switch msg.Chat.Type {
	case "channel":
		if !post || msg.Chat.ID >= 0 {
			return nil
		}
	case "group", "supergroup", "private":
		if post || msg.From == nil {
			return nil
		}
	default:
		return nil
	}
	if msg.From != nil && (msg.From.IsBot || msg.From.ID < 1 || msg.From.ID == c.botID) {
		return nil
	}
	text := msg.Text
	if strings.TrimSpace(text) == "" {
		text = msg.Caption
	}
	if strings.TrimSpace(text) == "" {
		return nil
	}

	senderID := strconv.FormatInt(msg.Chat.ID, 10)
	if msg.From != nil {
		senderID = strconv.FormatInt(msg.From.ID, 10)
	}
	incoming := core.IncomingMessage{
		Channel:   c.ChannelID(),
		AccountID: c.account.AccountID,
		ChatID:    strconv.FormatInt(msg.Chat.ID, 10),
		ChatType:  telegramChatType(msg.Chat.Type),
		MessageID: strconv.FormatInt(msg.MessageID, 10),
		SenderID:  senderID,
		Text:      text,
		Raw:       update.Raw,
	}

	c.mu.Lock()
	handler := c.handler
	c.mu.Unlock()
	if handler == nil {
		return errors.New("Telegram handler unavailable")
	}
	return handler(ctx, incoming)
}

func (u telegramUpdate) effectiveMessage() *telegramMessage {
	if u.Message != nil {
		return u.Message
	}
	if u.EditedMessage != nil {
		return u.EditedMessage
	}
	if u.ChannelPost != nil {
		return u.ChannelPost
	}
	return u.EditedChannelPost
}

func telegramChatType(value string) string {
	switch value {
	case "private":
		return "p2p"
	case "group", "supergroup":
		return "group"
	case "channel":
		return "channel"
	default:
		if value == "" {
			return "unknown"
		}
		return value
	}
}

// callAPI invokes a Telegram Bot API method using the configured token.
func (c *telegramChannel) callAPI(ctx context.Context, method string, params map[string]any, out any) error {
	payload, err := json.Marshal(params)
	if err != nil {
		return err
	}
	baseURL := strings.TrimRight(c.account.APIBaseURL, "/")
	endpoint := baseURL + "/bot" + url.PathEscape(c.account.Token) + "/" + method
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(payload))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.client.Do(req)
	if err != nil {
		return &telegramTransportError{method: method, err: err}
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
	if err != nil {
		return err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("Telegram API %s returned status %d", method, resp.StatusCode)
	}

	var response telegramAPIResponse
	if err := json.Unmarshal(body, &response); err != nil {
		return fmt.Errorf("Telegram API %s returned invalid JSON: %w", method, err)
	}
	if !response.OK || len(response.Result) == 0 || string(response.Result) == "null" {
		return fmt.Errorf("Telegram API %s failed", method)
	}
	if out != nil && len(response.Result) > 0 {
		if err := json.Unmarshal(response.Result, out); err != nil {
			return fmt.Errorf("Telegram API %s returned invalid result: %w", method, err)
		}
	}
	return nil
}

func waitForTelegramRetry(ctx context.Context) bool {
	timer := time.NewTimer(telegramReconnectDelay)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}
