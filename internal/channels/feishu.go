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

	"github.com/gorilla/websocket"
	lark "github.com/larksuite/oapi-sdk-go/v3"
	larkcore "github.com/larksuite/oapi-sdk-go/v3/core"
	"github.com/larksuite/oapi-sdk-go/v3/event/dispatcher"
	larkim "github.com/larksuite/oapi-sdk-go/v3/service/im/v1"
	larkws "github.com/larksuite/oapi-sdk-go/v3/ws"

	"multirag/internal/channels/core"
)

const (
	defaultFeishuDomain  = "feishu"
	defaultFeishuTimeout = 30 * time.Second
	feishuMessageTTL     = time.Hour
	feishuQueueSize      = 64
	feishuWorkerIdle     = 5 * time.Minute
)

type feishuAccount struct {
	AccountID string
	AppID     string
	AppSecret string
	Domain    string
	Timeout   time.Duration
	baseURL   string // injected only by controlled HTTP tests
}

type feishuChannel struct {
	providerEvents
	account feishuAccount

	mu      sync.Mutex
	ctx     context.Context
	cancel  context.CancelFunc
	handler core.MessageHandler
	rest    *lark.Client
	client  *http.Client
	done    chan struct{}
	wg      sync.WaitGroup
	tokenMu sync.Mutex
	token   string
	expires time.Time
	seen    map[string]time.Time
	workers map[string]*feishuWorker
}

type feishuWorker struct {
	queue chan core.IncomingMessage
}

// newFeishuChannel creates a Feishu channel backed by the official Lark SDK.
func newFeishuChannel(account feishuAccount) *feishuChannel {
	if account.Domain == "" {
		account.Domain = defaultFeishuDomain
	}
	if account.Timeout <= 0 {
		account.Timeout = defaultFeishuTimeout
	}
	if account.baseURL == "" {
		account.baseURL = feishuBaseURL(account.Domain)
	}
	ch := &feishuChannel{
		client:  &http.Client{Timeout: account.Timeout, CheckRedirect: noRedirect},
		account: account,
		ctx:     context.Background(),
		seen:    map[string]time.Time{},
		workers: map[string]*feishuWorker{},
	}
	ch.rest = lark.NewClient(
		account.AppID,
		account.AppSecret,
		lark.WithOpenBaseUrl(account.baseURL),
		lark.WithHttpClient(ch.client),
		// The SDK's shared cache is keyed by app ID, not the binding generation.
		lark.WithEnableTokenCache(false), lark.WithLogger(feishuLogger{}),
	)
	return ch
}

// newFeishuChannelFromConfig builds a Feishu channel from operator credentials.
func newFeishuChannelFromConfig(accountID string, cfg map[string]any) (*feishuChannel, error) {
	appID := firstString(cfg, "app_id", "appId")
	appSecret := firstString(cfg, "app_secret", "appSecret")
	if appID == "" || appSecret == "" {
		return nil, fmt.Errorf("feishu account %q is missing app_id or app_secret", accountID)
	}

	domain := strings.ToLower(firstString(cfg, "domain"))
	if domain != "" && domain != "lark" && domain != defaultFeishuDomain {
		return nil, errCredentials
	}
	timeout := defaultFeishuTimeout
	if raw, ok := cfg["timeout_secs"]; ok {
		timeout = feishuDurationSeconds(raw)
		if timeout <= 0 || timeout > 10*time.Minute {
			return nil, errCredentials
		}
	}

	return newFeishuChannel(feishuAccount{
		AccountID: accountID,
		AppID:     appID,
		AppSecret: appSecret,
		Domain:    domain,
		Timeout:   timeout,
	}), nil
}

// ChannelID returns the platform identifier used by the chat-channel runtime.
func (c *feishuChannel) ChannelID() string {
	return "feishu"
}

// AccountID returns the chat_channel.id bound to this Feishu runtime instance.
func (c *feishuChannel) AccountID() string {
	return c.account.AccountID
}

// SetMessageHandler installs the MultiRAG bridge invoked for inbound Feishu messages.
func (c *feishuChannel) SetMessageHandler(handler core.MessageHandler) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.handler = handler
}

// Start begins the Feishu WebSocket event client.
func (c *feishuChannel) Start(ctx context.Context) error {
	c.mu.Lock()
	if c.cancel != nil {
		c.mu.Unlock()
		return nil
	}

	runCtx, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	c.ctx, c.cancel, c.done = runCtx, cancel, done
	c.mu.Unlock()
	go func() {
		defer c.finished()
		if err := c.run(runCtx); err != nil && runCtx.Err() == nil {
			c.status("error")
		}
		cancel()
		c.wg.Wait()
		c.mu.Lock()
		clear(c.workers)
		clear(c.seen)
		c.cancel = nil
		close(done)
		c.mu.Unlock()
	}()
	return nil
}

func (c *feishuChannel) Stop(ctx context.Context) error {
	c.mu.Lock()
	cancel, done := c.cancel, c.done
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

// SDK debug output can include the event payload, a token or a callback URL.
// The runtime reports only connection and delivery states.
type feishuLogger struct{}

func (feishuLogger) Debug(context.Context, ...any) {}
func (feishuLogger) Info(context.Context, ...any)  {}
func (feishuLogger) Warn(context.Context, ...any)  {}
func (feishuLogger) Error(context.Context, ...any) {}

var errFeishu = errors.New("Feishu request rejected")

func (c *feishuChannel) post(ctx context.Context, path string, value, out any) error {
	body, err := json.Marshal(value)
	if err != nil {
		return errFeishu
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.account.baseURL+path, bytes.NewReader(body))
	if err != nil {
		return errFeishu
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("locale", "zh")
	resp, err := c.client.Do(req)
	if err != nil {
		return errFeishu
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK || json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(out) != nil {
		return errFeishu
	}
	return nil
}

func (c *feishuChannel) tenantToken(ctx context.Context) (string, error) {
	c.tokenMu.Lock()
	defer c.tokenMu.Unlock()
	if time.Now().Before(c.expires) {
		return c.token, nil
	}
	var result struct {
		Code   *int   `json:"code"`
		Token  string `json:"tenant_access_token"`
		Expire int    `json:"expire"`
	}
	data := map[string]string{"app_id": c.account.AppID, "app_secret": c.account.AppSecret}
	if c.post(ctx, "/open-apis/auth/v3/tenant_access_token/internal", data, &result) != nil || result.Code == nil || *result.Code != 0 || strings.TrimSpace(result.Token) == "" {
		return "", errFeishu
	}
	if result.Expire > 60 && result.Expire <= 86400 {
		c.token = result.Token
		c.expires = time.Now().Add(time.Duration(result.Expire-60) * time.Second)
	}
	return result.Token, nil
}

// Send posts an outgoing MultiRAG answer to Feishu.
func (c *feishuChannel) Send(ctx context.Context, msg core.OutgoingMessage) error {
	if strings.TrimSpace(msg.ChatID) == "" {
		return errors.New("chat_id is required")
	}
	if strings.TrimSpace(msg.Text) == "" {
		return nil
	}

	if strings.ContainsAny(msg.ReplyToMessageID, "/?#") || msg.ReplyToMessageID == "." || msg.ReplyToMessageID == ".." {
		return errFeishu
	}
	token, err := c.tenantToken(ctx)
	if err != nil {
		return err
	}
	content, _ := json.Marshal(map[string]string{"text": msg.Text})
	contentText := string(content)
	msgType := "text"

	if strings.TrimSpace(msg.ReplyToMessageID) != "" {
		resp, err := c.rest.Im.Message.Reply(ctx, larkim.NewReplyMessageReqBuilder().
			MessageId(msg.ReplyToMessageID).
			Body(larkim.NewReplyMessageReqBodyBuilder().
				MsgType(msgType).
				Content(contentText).
				Build()).
			Build(), larkcore.WithTenantAccessToken(token))
		if err != nil || resp == nil || resp.Code != 0 || resp.Data == nil || feishuText(resp.Data.MessageId) == "" {
			return errFeishu
		}
		return nil
	}

	resp, err := c.rest.Im.Message.Create(ctx, larkim.NewCreateMessageReqBuilder().
		ReceiveIdType("chat_id").
		Body(larkim.NewCreateMessageReqBodyBuilder().
			ReceiveId(msg.ChatID).
			MsgType(msgType).
			Content(contentText).
			Build()).
		Build(), larkcore.WithTenantAccessToken(token))
	if err != nil || resp == nil || resp.Code != 0 || resp.Data == nil || feishuText(resp.Data.MessageId) == "" {
		return errFeishu
	}
	return nil
}

// eventDispatcher builds the Feishu event handler used by the WebSocket client.
func (c *feishuChannel) eventDispatcher() *dispatcher.EventDispatcher {
	events := dispatcher.NewEventDispatcher("", "")
	events.Config.Logger = feishuLogger{}
	return events.OnP2MessageReceiveV1(
		func(ctx context.Context, event *larkim.P2MessageReceiveV1) error {
			incoming, ok := c.normalizeMessage(event)
			if !ok {
				return nil
			}
			if !c.enqueueIncoming(incoming) {
				return errors.New("Feishu queue full")
			}
			return nil
		},
	)
}

// normalizeMessage converts a Feishu SDK message event to the chat-channel message model.
func (c *feishuChannel) normalizeMessage(event *larkim.P2MessageReceiveV1) (core.IncomingMessage, bool) {
	if event == nil || event.Event == nil || event.Event.Message == nil {
		return core.IncomingMessage{}, false
	}

	sender, message := event.Event.Sender, event.Event.Message
	if event.EventV2Base == nil || event.EventV2Base.Header == nil || event.EventV2Base.Header.AppID != c.account.AppID || event.EventV2Base.Header.TenantKey == "" ||
		sender == nil || feishuText(sender.TenantKey) != event.EventV2Base.Header.TenantKey || feishuText(sender.SenderType) != "user" || feishuText(message.MessageType) != "text" {
		return core.IncomingMessage{}, false
	}
	in := core.IncomingMessage{
		Channel: c.ChannelID(), AccountID: c.AccountID(), ChatID: feishuText(message.ChatId), ChatType: feishuText(message.ChatType),
		MessageID: feishuText(message.MessageId), SenderID: feishuSenderID(sender), Text: feishuMessageText(message.Content),
	}
	if in.ChatType == "topic_group" {
		in.ChatType = "group"
	}
	valid := in.MessageID != "" && in.SenderID != "" && in.ChatID != "" && (in.ChatType == "p2p" || in.ChatType == "group") && strings.TrimSpace(in.Text) != ""
	return in, valid
}

// enqueueIncoming schedules Feishu message handling and marks it seen after a successful handoff.
func (c *feishuChannel) enqueueIncoming(incoming core.IncomingMessage) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.ctx.Err() != nil {
		return false
	}
	now := time.Now()
	key := incoming.ChatID + "\x00" + incoming.MessageID
	if previous, ok := c.seen[key]; ok && now.Sub(previous) < feishuMessageTTL {
		return true
	}
	if len(c.seen) >= 8192 {
		c.pruneSeenLocked(now)
		if len(c.seen) >= 8192 {
			return false
		}
	}
	worker := c.workers[incoming.ChatID]
	if worker == nil {
		if len(c.workers) >= 128 {
			return false
		}
		worker = &feishuWorker{queue: make(chan core.IncomingMessage, feishuQueueSize)}
		c.workers[incoming.ChatID] = worker
		c.wg.Go(func() { c.runWorker(c.ctx, incoming.ChatID, worker) })
	}
	select {
	case worker.queue <- incoming:
		c.seen[key] = now
		return true
	default:
		return false
	}
}

// runWorker processes one Feishu chat's inbound messages sequentially.
func (c *feishuChannel) runWorker(ctx context.Context, chatID string, worker *feishuWorker) {
	idle := time.NewTimer(feishuWorkerIdle)
	defer idle.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case msg := <-worker.queue:
			if ctx.Err() != nil {
				return
			}
			handlerCtx, cancel := context.WithTimeout(ctx, c.account.Timeout)
			c.handleIncoming(handlerCtx, msg)
			cancel()
			idle.Reset(feishuWorkerIdle)
		case <-idle.C:
			if c.retireWorker(chatID, worker) {
				return
			}
			idle.Reset(feishuWorkerIdle)
		}
	}
}

// retireWorker removes an idle Feishu chat worker only while it is current and empty.
func (c *feishuChannel) retireWorker(chatID string, worker *feishuWorker) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	current := c.workers[chatID]
	if current != worker {
		return true
	}
	if len(worker.queue) > 0 {
		return false
	}
	delete(c.workers, chatID)
	return true
}

// handleIncoming invokes the installed MultiRAG bridge for one queued Feishu message.
func (c *feishuChannel) handleIncoming(ctx context.Context, incoming core.IncomingMessage) {
	c.mu.Lock()
	handler := c.handler
	c.mu.Unlock()
	if handler == nil {
		return
	}
	if err := handler(ctx, incoming); err != nil {
		c.mu.Lock()
		delete(c.seen, incoming.ChatID+"\x00"+incoming.MessageID)
		c.mu.Unlock()
		if ctx.Err() == nil {
			c.status("error")
		}
	}
}

// pruneSeenLocked removes expired duplicate-tracking entries while c.mu is held.
func (c *feishuChannel) pruneSeenLocked(now time.Time) {
	for key, ts := range c.seen {
		if now.Sub(ts) > feishuMessageTTL {
			delete(c.seen, key)
		}
	}
}

// feishuMessageText extracts plain text from Feishu's JSON-encoded message content.
func feishuMessageText(content *string) string {
	raw := feishuText(content)
	if raw == "" {
		return ""
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(raw), &payload); err != nil {
		if strings.HasPrefix(strings.TrimSpace(raw), "{") {
			return ""
		}
		return raw
	}
	if text, ok := payload["text"].(string); ok {
		return text
	}
	return ""
}

// feishuSenderID returns the sender open_id from a Feishu event sender.
func feishuSenderID(sender *larkim.EventSender) string {
	if sender == nil || sender.SenderId == nil {
		return ""
	}
	return feishuText(sender.SenderId.OpenId)
}

// feishuBaseURL maps Feishu/Lark domain config to the SDK base URL.
func feishuBaseURL(domain string) string {
	if strings.EqualFold(strings.TrimSpace(domain), "lark") {
		return lark.LarkBaseUrl
	}
	return lark.FeishuBaseUrl
}

// feishuDurationSeconds converts a config value measured in seconds to a duration.
func feishuDurationSeconds(value any) time.Duration {
	var seconds int
	switch v := value.(type) {
	case int, int64, float64, json.Number, string:
		parsed, err := strconv.Atoi(strings.TrimSpace(fmt.Sprint(v)))
		if err != nil || parsed < 1 || parsed > 600 {
			return 0
		}
		seconds = parsed
	default:
		return 0
	}
	return time.Duration(seconds) * time.Second
}

// feishuText dereferences an optional string.
func feishuText(value *string) string {
	if value == nil {
		return ""
	}
	return *value
}

// The SDK's Client.Start blocks forever after connecting and its ping loop
// outlives Close. Own the socket and use the SDK's protocol and dispatcher so
// revoking a generation closes both the reader and the heartbeat.
func (c *feishuChannel) run(ctx context.Context) error {
	endpoint := larkws.EndpointResp{Code: -1}
	request := larkws.BootstrapRequest{AppID: c.account.AppID, AppSecret: c.account.AppSecret}
	if c.post(ctx, larkws.GenEndpointUri, request, &endpoint) != nil || endpoint.Code != 0 || endpoint.Data == nil {
		return errFeishu
	}
	host := "feishu.cn"
	if c.account.Domain == "lark" {
		host = "larksuite.com"
	}
	address := endpoint.Data.Url
	if !trustedURL(address, "wss", host, c.account.baseURL) {
		return errFeishu
	}
	u, _ := url.Parse(address)
	service, err := strconv.ParseInt(u.Query().Get(larkws.ServiceID), 10, 32)
	if err != nil || service < 1 {
		return errFeishu
	}
	interval := 2 * time.Minute
	if cfg := endpoint.Data.ClientConfig; cfg != nil && cfg.PingInterval > 0 && cfg.PingInterval <= 600 {
		interval = time.Duration(cfg.PingInterval) * time.Second
	}
	dialer := websocket.Dialer{HandshakeTimeout: c.account.Timeout}
	conn, _, err := dialer.DialContext(ctx, address, nil)
	if err != nil {
		return errFeishu
	}
	defer conn.Close()
	conn.SetReadLimit(1 << 20)
	stop := context.AfterFunc(ctx, func() { conn.Close() })
	defer stop()
	var writeMu sync.Mutex
	send := func(f *larkws.Frame) error {
		data, err := f.Marshal()
		if err != nil {
			return err
		}
		writeMu.Lock()
		defer writeMu.Unlock()
		conn.SetWriteDeadline(time.Now().Add(10 * time.Second))
		return conn.WriteMessage(websocket.BinaryMessage, data)
	}
	c.wg.Go(func() {
		ping := time.NewTicker(interval)
		defer ping.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ping.C:
				if send(larkws.NewPingFrame(int32(service))) != nil {
					conn.Close()
					return
				}
			}
		}
	})
	events := c.eventDispatcher()
	parts := map[string]*feishuParts{}
	c.status("connected")
	for ctx.Err() == nil {
		conn.SetReadDeadline(time.Now().Add(3 * interval))
		kind, payload, err := conn.ReadMessage()
		if err != nil || kind != websocket.BinaryMessage {
			return errFeishu
		}
		var frame larkws.Frame
		if frame.Unmarshal(payload) != nil {
			return errFeishu
		}
		headers := larkws.Headers(frame.Headers)
		if frame.Method != int32(larkws.FrameTypeData) || headers.GetString(larkws.HeaderType) != string(larkws.MessageTypeEvent) {
			continue
		}
		body, err := joinFeishuParts(parts, headers, frame.Payload)
		if err != nil {
			return err
		}
		if body == nil {
			continue
		}
		start := time.Now()
		code := http.StatusOK
		if _, err = events.Do(ctx, body); err != nil {
			code = http.StatusInternalServerError
		}
		headers.Add(larkws.HeaderBizRt, strconv.FormatInt(time.Since(start).Milliseconds(), 10))
		frame.Headers = headers
		frame.Payload, _ = json.Marshal(larkws.NewResponseByCode(code))
		if err = send(&frame); err != nil {
			return err
		}
	}
	return ctx.Err()
}

type feishuParts struct {
	chunks      [][]byte
	count, size int
	expires     time.Time
}

// Reassemble out-of-order event frames within one connection only.
func joinFeishuParts(parts map[string]*feishuParts, h larkws.Headers, body []byte) ([]byte, error) {
	sum, seq, id := h.GetInt(larkws.HeaderSum), h.GetInt(larkws.HeaderSeq), h.GetString(larkws.HeaderMessageID)
	if sum == 1 && seq == 0 {
		return body, nil
	}
	if sum < 2 || sum > 64 || seq < 0 || seq >= sum || id == "" || len(body) == 0 {
		return nil, errFeishu
	}
	now := time.Now()
	for key, p := range parts {
		if now.After(p.expires) {
			delete(parts, key)
		}
	}
	part := parts[id]
	if part == nil {
		if len(parts) >= 16 {
			return nil, errFeishu
		}
		part = &feishuParts{chunks: make([][]byte, sum), expires: now.Add(5 * time.Second)}
		parts[id] = part
	}
	if len(part.chunks) != sum {
		return nil, errFeishu
	}
	if len(part.chunks[seq]) != 0 {
		if !bytes.Equal(body, part.chunks[seq]) {
			return nil, errFeishu
		}
		return nil, nil
	}
	part.size += len(body)
	if part.size > 1<<20 {
		return nil, errFeishu
	}
	part.chunks[seq] = body
	part.count++
	if part.count < sum {
		return nil, nil
	}
	delete(parts, id)
	return bytes.Join(part.chunks, nil), nil
}
