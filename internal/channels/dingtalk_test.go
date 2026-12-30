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
	"github.com/gorilla/websocket"
	"github.com/open-dingtalk/dingtalk-stream-sdk-go/payload"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/open-dingtalk/dingtalk-stream-sdk-go/chatbot"

	"multirag/internal/channels/core"
)

func TestNewDingTalkChannelFromConfigRequiresCredentials(t *testing.T) {
	if _, err := newDingTalkChannelFromConfig("account-1", map[string]any{"client_id": "client-1"}); err == nil {
		t.Fatal("newDingTalkChannelFromConfig succeeded without client_secret")
	}
}

func TestNewDingTalkChannelFromConfigNormalizesConfig(t *testing.T) {
	ch, err := newDingTalkChannelFromConfig("account-1", map[string]any{
		"clientId":     "client-1",
		"clientSecret": "secret-1",
		"api_base_url": "https://dingtalk.example",
		"timeout_secs": "7",
	})
	if err != nil {
		t.Fatalf("newDingTalkChannelFromConfig returned error: %v", err)
	}
	if ch.account.ClientID != "client-1" {
		t.Fatalf("client id = %q, want client-1", ch.account.ClientID)
	}
	if ch.account.ClientSecret != "secret-1" {
		t.Fatalf("client secret = %q, want secret-1", ch.account.ClientSecret)
	}
	if ch.account.APIBaseURL != "https://dingtalk.example" {
		t.Fatalf("api base url = %q, want https://dingtalk.example", ch.account.APIBaseURL)
	}
	if ch.account.Timeout != 7*time.Second {
		t.Fatalf("timeout = %s, want 7s", ch.account.Timeout)
	}
}

func TestDingTalkExtractText(t *testing.T) {
	tests := []struct {
		name string
		data map[string]any
		want string
	}{
		{name: "text object", data: map[string]any{"text": map[string]any{"content": "hello"}}, want: "hello"},
		{name: "text string", data: map[string]any{"text": "hello"}, want: "hello"},
		{name: "content object text", data: map[string]any{"content": map[string]any{"text": "hello"}}, want: "hello"},
		{name: "content object recognition", data: map[string]any{"content": map[string]any{"recognition": "hello"}}, want: "hello"},
		{name: "content string", data: map[string]any{"content": "hello"}, want: "hello"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := dingTalkExtractText(tt.data); got != tt.want {
				t.Fatalf("dingTalkExtractText() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestDingTalkBotDedupKey(t *testing.T) {
	if got := dingTalkBotDedupKey(&chatbot.BotCallbackDataModel{MsgId: "msg-1"}, "hello"); got != "msg:msg-1" {
		t.Fatalf("dedup key = %q, want msg:msg-1", got)
	}

	got := dingTalkBotDedupKey(&chatbot.BotCallbackDataModel{
		ConversationId: "conv-1",
		SenderId:       "sender-1",
		CreateAt:       1000,
	}, "hello")
	if got != "fallback:conv-1:sender-1:1000:aaf4c61ddcc5e8a2" {
		t.Fatalf("fallback dedup key = %q", got)
	}
}

func TestDingTalkNormalizeBotMessage(t *testing.T) {
	ch := newDingTalkChannel(dingTalkAccount{AccountID: "account-1", ClientID: "client-1", ClientSecret: "secret-1"})

	incoming, dedupKey, ok := ch.normalizeBotMessage(&chatbot.BotCallbackDataModel{
		ConversationId:   "chat-1",
		ConversationType: "2",
		MsgId:            "msg-1",
		SenderId:         "sender-1",
		SessionWebhook:   "https://oapi.dingtalk.com/robot/send", SessionWebhookExpiredTime: time.Now().Add(time.Minute).UnixMilli(),
		Text: chatbot.BotCallbackDataTextModel{Content: "hello"},
	})
	if !ok {
		t.Fatal("normalizeBotMessage failed")
	}
	if incoming.Channel != "dingtalk" || incoming.AccountID != "account-1" || incoming.ChatID != "chat-1" || incoming.MessageID != "msg-1" || incoming.SenderID != "sender-1" || incoming.Text != "hello" {
		t.Fatalf("unexpected incoming message: %+v", incoming)
	}
	if dedupKey != "chat-1\x00msg:msg-1" {
		t.Fatalf("dedup key = %q, want msg:msg-1", dedupKey)
	}
	if len(ch.sessionWebhooks) != 0 {
		t.Fatal("callback before admission changed target")
	}
}
func TestDingTalkSendUsesCachedSessionWebhook(t *testing.T) {
	requestBody := map[string]any{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := json.NewDecoder(r.Body).Decode(&requestBody); err != nil {
			t.Errorf("decode body: %v", err)
			return
		}
		w.Write([]byte(`{"errcode":0}`))
	}))
	defer server.Close()

	ch := newDingTalkChannel(dingTalkAccount{AccountID: "account-1", ClientID: "client-1", ClientSecret: "secret-1"})
	ch.account.APIBaseURL = server.URL
	ch.sessionWebhooks["chat-1"] = server.URL
	ch.expiry["chat-1"] = time.Now().Add(time.Minute).UnixMilli()

	err := ch.Send(context.Background(), core.OutgoingMessage{ChatID: "chat-1", Text: "hello"})
	if err != nil {
		t.Fatalf("Send returned error: %v", err)
	}
	if requestBody["msgtype"] != "markdown" {
		t.Fatalf("msgtype = %v, want markdown", requestBody["msgtype"])
	}
}

func TestDingTalkEnqueueFailureCancelsInflight(t *testing.T) {
	ch := newDingTalkChannel(dingTalkAccount{AccountID: "account-1", ClientID: "client-1", ClientSecret: "secret-1"})
	worker := &dingTalkWorker{queue: make(chan dingTalkQueuedMessage, 1)}
	worker.queue <- dingTalkQueuedMessage{incoming: core.IncomingMessage{MessageID: "queued"}}
	ch.workers["chat-1"] = worker
	ch.inflight["msg:drop"] = time.Now()

	ok := ch.enqueueIncoming(context.Background(), dingTalkQueuedMessage{
		incoming: core.IncomingMessage{ChatID: "chat-1", MessageID: "drop"},
		dedupKey: "msg:drop",
	})
	if ok {
		t.Fatal("enqueueIncoming succeeded for a full queue")
	}
	ch.cancelInflight("msg:drop")
	if _, exists := ch.inflight["msg:drop"]; exists {
		t.Fatal("inflight key remains after enqueue failure")
	}
}

func TestDingTalkStreamAdmissionAndReply(t *testing.T) {
	var replies atomic.Int32
	endpoint := make(chan *websocket.Conn, 1)
	mux := http.NewServeMux()
	srv := httptest.NewServer(mux)
	defer srv.Close()
	mux.HandleFunc("/v1.0/gateway/connections/open", func(w http.ResponseWriter, r *http.Request) {
		var args payload.ConnectionEndpointRequest
		if json.NewDecoder(r.Body).Decode(&args) != nil || args.ClientId != "app" || len(args.Subscriptions) != 1 || args.Subscriptions[0].Topic != payload.BotMessageCallbackTopic {
			t.Error("subscription")
		}
		json.NewEncoder(w).Encode(payload.ConnectionEndpointResponse{Endpoint: "ws" + strings.TrimPrefix(srv.URL, "http") + "/socket?existing=yes", Ticket: "one+two"})
	})
	mux.HandleFunc("/socket", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("ticket") != "one+two" || r.URL.Query().Get("existing") != "yes" {
			t.Error("ticket")
		}
		ws, err := new(websocket.Upgrader).Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		endpoint <- ws
	})
	mux.HandleFunc("/bot", func(w http.ResponseWriter, r *http.Request) {
		var content struct{ Markdown struct{ Text string } }
		if json.NewDecoder(r.Body).Decode(&content) != nil || content.Markdown.Text == "" {
			t.Error("missing reply")
		}
		replies.Add(1)
		json.NewEncoder(w).Encode(map[string]int{"errcode": 0})
	})
	mux.HandleFunc("/deny", func(w http.ResponseWriter, r *http.Request) { json.NewEncoder(w).Encode(map[string]int{"errcode": 1}) })
	mux.HandleFunc("/redirect", func(w http.ResponseWriter, r *http.Request) { http.Redirect(w, r, "/bot", 307) })
	c := newDingTalkChannel(dingTalkAccount{AccountID: "account", ClientID: "app", ClientSecret: "example", APIBaseURL: srv.URL})
	c.SetMessageHandler(func(ctx context.Context, m core.IncomingMessage) error {
		if m.SenderID != "user" || m.ChatType != "2" || m.Text != "question" {
			t.Error("event")
		}
		return c.Send(ctx, core.OutgoingMessage{ChatID: m.ChatID, Text: strings.Repeat("回", 1800)})
	})
	if err := c.Start(t.Context()); err != nil {
		t.Fatal(err)
	}
	defer c.Stop(t.Context())
	var ws *websocket.Conn
	select {
	case ws = <-endpoint:
	case <-time.After(5 * time.Second):
		t.Fatal("no gateway")
	}
	defer ws.Close()
	ws.SetReadDeadline(time.Now().Add(8 * time.Second))
	send := func(kind, topic, data string, want int) {
		t.Helper()
		frame := payload.DataFrame{Type: kind, Headers: payload.DataFrameHeader{"topic": topic, "messageId": "unique"}, Data: data}
		if err := ws.WriteJSON(frame); err != nil {
			t.Fatal(err)
		}
		var ack payload.DataFrameResponse
		if err := ws.ReadJSON(&ack); err != nil || ack.Code != want || ack.GetHeader("messageId") != "unique" || kind == "SYSTEM" && ack.Data != data {
			t.Fatal("acknowledgment", err, ack.Code)
		}
	}
	send("SYSTEM", "ping", "{}", 200)
	msg := chatbot.BotCallbackDataModel{ConversationId: "chat", SenderId: "user", ConversationType: "2", MsgId: "123", Text: chatbot.BotCallbackDataTextModel{Content: "question"}, SessionWebhook: srv.URL + "/bot", SessionWebhookExpiredTime: time.Now().Add(time.Minute).UnixMilli()}
	raw, _ := json.Marshal(msg)
	send("CALLBACK", payload.BotMessageCallbackTopic, string(raw), 200)
	send("CALLBACK", payload.BotMessageCallbackTopic, string(raw), 200)
	send("CALLBACK", payload.BotMessageCallbackTopic, "{", 503)
	waitUntil(t, func() bool { return replies.Load() == 2 })
	for _, path := range []string{"/deny", "/redirect"} {
		if c.postWebhook(t.Context(), srv.URL+path, map[string]any{}) == nil {
			t.Fatal("unverified reply")
		}
	}
	if replies.Load() != 2 {
		t.Fatal("duplicate or redirected message")
	}
	msg.SessionWebhookExpiredTime = 1
	if _, _, ok := c.normalizeBotMessage(&msg); ok {
		t.Fatal("expired webhook")
	}
	if c.Send(t.Context(), core.OutgoingMessage{ChatID: "missing", Text: "x"}) == nil {
		t.Fatal("missing target accepted")
	}
}
