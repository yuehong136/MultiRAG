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
	"context"
	"encoding/json"
	"errors"
	"github.com/gorilla/websocket"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/channels/core"
)

func TestNewDiscordChannelFromConfigRequiresToken(t *testing.T) {
	if _, err := newDiscordChannelFromConfig("account-1", map[string]any{}); err == nil {
		t.Fatal("newDiscordChannelFromConfig succeeded without token")
	}
}

func TestNewDiscordChannelFromConfigNormalizesConfig(t *testing.T) {
	ch, err := newDiscordChannelFromConfig("account-1", map[string]any{
		"token":           "Bot token-1",
		"api_base_url":    "https://discord.example/api",
		"gateway_url":     "wss://gateway.example",
		"timeout_secs":    "7",
		"gateway_intents": "4096",
	})
	if err != nil {
		t.Fatalf("newDiscordChannelFromConfig returned error: %v", err)
	}
	if ch.account.Token != "token-1" {
		t.Fatalf("token = %q, want %q", ch.account.Token, "token-1")
	}
	if ch.account.APIBaseURL != "https://discord.example/api" {
		t.Fatalf("api base URL = %q", ch.account.APIBaseURL)
	}
	if ch.account.GatewayURL != "wss://gateway.example" {
		t.Fatalf("gateway URL = %q", ch.account.GatewayURL)
	}
	if ch.account.Timeout != 7*time.Second {
		t.Fatalf("timeout = %s, want 7s", ch.account.Timeout)
	}
	if ch.account.Intents != 4096 {
		t.Fatalf("intents = %d, want 4096", ch.account.Intents)
	}
}

func TestDiscordChatType(t *testing.T) {
	dm := 1
	thread := 11
	group := 0

	tests := []struct {
		name        string
		guildID     string
		channelType *int
		want        string
	}{
		{name: "dm channel", channelType: &dm, want: "p2p"},
		{name: "thread channel", guildID: "guild-1", channelType: &thread, want: "thread"},
		{name: "guild text channel", guildID: "guild-1", channelType: &group, want: "group"},
		{name: "guild fallback", guildID: "guild-1", want: "group"},
		{name: "direct fallback", want: "p2p"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := discordChatType(tt.guildID, tt.channelType); got != tt.want {
				t.Fatalf("discordChatType() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestDiscordEnqueueDoesNotMarkDroppedMessageSeen(t *testing.T) {
	ch := newDiscordChannel(discordAccount{AccountID: "account-1", Token: "token-1"})
	worker := &discordChatWorker{queue: make(chan core.IncomingMessage, 1)}
	worker.queue <- core.IncomingMessage{MessageID: "queued"}
	ch.workers["chat-1"] = worker

	ok := ch.enqueueIncoming(context.Background(), core.IncomingMessage{
		ChatID:    "chat-1",
		MessageID: "dropped",
	})

	if ok {
		t.Fatal("enqueueIncoming succeeded for a full queue")
	}
	if _, seen := ch.seen["chat-1\x00dropped"]; seen {
		t.Fatal("dropped message was marked seen")
	}
}

func TestDiscordRequestJSONReturnsRateLimitError(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Retry-After", "0.001")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = w.Write([]byte(`{"message":"rate limited","retry_after":0.001,"global":true}`))
	}))
	defer server.Close()

	ch := newDiscordChannel(discordAccount{
		AccountID:  "account-1",
		Token:      "token-1",
		APIBaseURL: server.URL,
	})

	err := ch.requestJSON(context.Background(), http.MethodGet, "/gateway/bot", nil, nil)
	var rateLimitErr *discordRateLimitError
	if !errors.As(err, &rateLimitErr) {
		t.Fatalf("requestJSON error = %v, want discordRateLimitError", err)
	}
	if rateLimitErr.RetryAfter != time.Millisecond {
		t.Fatalf("retry after = %s, want 1ms", rateLimitErr.RetryAfter)
	}
	if !rateLimitErr.Global {
		t.Fatal("global rate limit flag was not preserved")
	}
}

func TestDiscordSendRetriesRateLimit(t *testing.T) {
	var attempts atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if got := r.URL.Path; got != "/channels/chat-1/messages" {
			t.Fatalf("request path = %q, want /channels/chat-1/messages", got)
		}
		if attempts.Add(1) == 1 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusTooManyRequests)
			_, _ = w.Write([]byte(`{"message":"rate limited","retry_after":0.001}`))
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"id":"message-2"}`))
	}))
	defer server.Close()

	ch := newDiscordChannel(discordAccount{
		AccountID:  "account-1",
		Token:      "token-1",
		APIBaseURL: server.URL,
	})

	err := ch.Send(context.Background(), core.OutgoingMessage{
		ChatID: "chat-1",
		Text:   "hello",
	})
	if err != nil {
		t.Fatalf("Send returned error: %v", err)
	}
	if got := attempts.Load(); got != 2 {
		t.Fatalf("attempts = %d, want 2", got)
	}
}

func TestDiscordGatewayAdmissionAndHeartbeat(t *testing.T) {
	mux := http.NewServeMux()
	srv := httptest.NewServer(mux)
	defer srv.Close()
	transport := make(chan *websocket.Conn, 1)
	mux.HandleFunc("/gateway/bot", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bot demo" {
			t.Error("missing bot identity")
		}
		json.NewEncoder(w).Encode(map[string]any{"url": "ws" + strings.TrimPrefix(srv.URL, "http") + "/ws"})
	})
	mux.HandleFunc("/ws", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("v") != "10" || r.URL.Query().Get("encoding") != "json" {
			t.Error("gateway version")
		}
		ws, err := new(websocket.Upgrader).Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		transport <- ws
	})
	c := newDiscordChannel(discordAccount{APIBaseURL: srv.URL, AccountID: "account", Token: "demo"})
	received := make(chan core.IncomingMessage, 10)
	c.SetMessageHandler(func(_ context.Context, m core.IncomingMessage) error { received <- m; return nil })
	if err := c.Start(t.Context()); err != nil {
		t.Fatal(err)
	}
	defer c.Stop(t.Context())
	var ws *websocket.Conn
	select {
	case ws = <-transport:
	case <-time.After(5 * time.Second):
		t.Fatal("no gateway")
	}
	defer ws.Close()
	ws.SetReadDeadline(time.Now().Add(4 * time.Second))
	ws.WriteJSON(map[string]any{"op": 10, "d": map[string]any{"heartbeat_interval": 150}})
	var identify struct {
		Op int
		D  struct {
			Token   string
			Intents int
		}
	}
	if ws.ReadJSON(&identify) != nil || identify.Op != 2 || identify.D.Token != "demo" || identify.D.Intents == 0 {
		t.Fatal("identify")
	}
	dispatch := func(name string, data any) {
		t.Helper()
		if err := ws.WriteJSON(map[string]any{"op": 0, "t": name, "d": data, "s": 17}); err != nil {
			t.Fatal(err)
		}
	}
	message := func(id string, kind int, bot bool) {
		dispatch("MESSAGE_CREATE", map[string]any{"id": "100", "channel_id": id, "content": "hello", "channel_type": kind, "author": map[string]any{"id": "9", "bot": bot}})
	}
	message("99", 1, false)
	dispatch("READY", map[string]any{"user": map[string]any{"id": "1"}})
	message("10", 1, false)
	message("10", 1, false)
	message("12", 11, false)
	message("13", 1, true)
	message("14", 3, false)
	for i := 0; i < 2; i++ {
		var pulse struct {
			Op int
			D  int
		}
		if ws.ReadJSON(&pulse) != nil || pulse.Op != 1 || pulse.D != 17 {
			t.Fatal("heartbeat sequence", pulse)
		}
		if i == 0 {
			ws.WriteJSON(map[string]any{"op": 11})
		}
	}
	// Suppress the second acknowledgment. The old socket must close.
	if _, _, err := ws.ReadMessage(); err == nil {
		t.Fatal("stale gateway reused")
	}
	waitUntil(t, func() bool { return len(received) >= 3 })
	got := map[string]string{}
	for len(received) > 0 {
		msg := <-received
		got[msg.ChatID] = msg.ChatType
	}
	if len(got) != 3 || got["10"] != "p2p" || got["12"] != "thread" || got["14"] != "group" {
		t.Fatal("wrong event isolation", got)
	}
}

func TestDiscordReplyLimitAndReceipt(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("bad payload")
			return
		}
		if body["message_reference"].(map[string]any)["message_id"] != "42" || body["allowed_mentions"].(map[string]any)["replied_user"] != false {
			t.Error("unsafe mention or reference")
		}
		switch r.URL.Path {
		case "/channels/1/messages":
			json.NewEncoder(w).Encode(map[string]string{"id": "new"})
		case "/channels/2/messages":
			w.WriteHeader(429)
			w.Write([]byte(`{"retry_after":0.001}`))
		default:
			w.Write([]byte("{}"))
		}
	}))
	defer srv.Close()
	c := newDiscordChannel(discordAccount{Token: "x", APIBaseURL: srv.URL, GatewayURL: "wss://discord.gg.evil.invalid/"})
	if _, err := c.gatewayURL(t.Context()); err == nil {
		t.Fatal("untrusted gateway")
	}
	msg := core.OutgoingMessage{ChatID: "1", Text: strings.Repeat("🤖", 1001), ReplyToMessageID: "42"}
	if c.Send(t.Context(), msg) != nil || calls.Load() != 2 {
		t.Fatal("split send")
	}
	msg.ChatID = "2"
	if c.Send(t.Context(), msg) == nil || calls.Load() != 2+discordSendMaxAttempts {
		t.Fatal("unbounded retry")
	}
	msg.ChatID = "3"
	if c.Send(t.Context(), msg) == nil {
		t.Fatal("missing receipt accepted")
	}
}
