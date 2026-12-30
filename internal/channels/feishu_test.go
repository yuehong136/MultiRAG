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
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"

	"testing"
	"time"

	"github.com/gorilla/websocket"
	larkim "github.com/larksuite/oapi-sdk-go/v3/service/im/v1"
	larkws "github.com/larksuite/oapi-sdk-go/v3/ws"

	"multirag/internal/channels/core"
)

func TestNewFeishuChannelFromConfigRequiresCredentials(t *testing.T) {
	if _, err := newFeishuChannelFromConfig("account-1", map[string]any{"app_id": "app-1"}); err == nil {
		t.Fatal("newFeishuChannelFromConfig succeeded without app_secret")
	}
}

func TestNewFeishuChannelFromConfigNormalizesConfig(t *testing.T) {
	ch, err := newFeishuChannelFromConfig("account-1", map[string]any{
		"app_id":       "app-1",
		"app_secret":   "secret-1",
		"domain":       "lark",
		"timeout_secs": "7",
	})
	if err != nil {
		t.Fatalf("newFeishuChannelFromConfig returned error: %v", err)
	}
	if ch.account.AppID != "app-1" {
		t.Fatalf("app id = %q, want app-1", ch.account.AppID)
	}
	if ch.account.AppSecret != "secret-1" {
		t.Fatalf("app secret = %q, want secret-1", ch.account.AppSecret)
	}
	if ch.account.Domain != "lark" {
		t.Fatalf("domain = %q, want lark", ch.account.Domain)
	}
	if ch.account.Timeout != 7*time.Second {
		t.Fatalf("timeout = %s, want 7s", ch.account.Timeout)
	}
}

func TestFeishuMessageText(t *testing.T) {
	raw := `{"text":"hello"}`
	if got := feishuMessageText(&raw); got != "hello" {
		t.Fatalf("feishuMessageText() = %q, want hello", got)
	}

	plain := "hello"
	if got := feishuMessageText(&plain); got != "hello" {
		t.Fatalf("feishuMessageText() = %q, want raw fallback", got)
	}
}

func TestFeishuEnqueueDoesNotMarkDroppedMessageSeen(t *testing.T) {
	ch := newFeishuChannel(feishuAccount{AccountID: "account-1", AppID: "app-1", AppSecret: "secret-1"})
	worker := &feishuWorker{queue: make(chan core.IncomingMessage, 1)}
	worker.queue <- core.IncomingMessage{MessageID: "queued"}
	ch.workers["chat-1"] = worker

	ok := ch.enqueueIncoming(core.IncomingMessage{
		ChatID:    "chat-1",
		MessageID: "dropped",
	})

	if ok {
		t.Fatal("enqueueIncoming succeeded for a full queue")
	}
	if _, seen := ch.seen["dropped"]; seen {
		t.Fatal("dropped message was marked seen")
	}
}

func TestFeishuRESTUsesOneBindingTokenAndValidatesReplies(t *testing.T) {
	var tokens, creates, replies atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		var body map[string]any
		if r.Method != "POST" || json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("bad SDK request")
			return
		}
		if r.URL.Path == "/open-apis/auth/v3/tenant_access_token/internal" {
			if body["app_id"] != "app" || body["app_secret"] != "local-only" {
				t.Error("bad credentials")
			}
			tokens.Add(1)
			w.Write([]byte(`{"code":0,"tenant_access_token":"test-token","expire":7200}`))
			return
		}
		if r.Header.Get("Authorization") != "Bearer test-token" || body["msg_type"] != "text" {
			t.Error("wrong authorization")
		}
		switch r.URL.Path {
		case "/open-apis/im/v1/messages":
			creates.Add(1)
			if body["receive_id"] != "chat" || r.URL.Query().Get("receive_id_type") != "chat_id" {
				t.Error("bad chat")
			}
		case "/open-apis/im/v1/messages/source/reply":
			replies.Add(1)
		case "/open-apis/im/v1/messages/rejected/reply":
			w.Write([]byte(`{"code":99991663,"msg":"test-token"}`))
			return
		case "/open-apis/im/v1/messages/no-receipt/reply":
			w.Write([]byte(`{"code":0,"data":{}}`))
			return
		default:
			t.Errorf("wrong path %s", r.URL.Path)
		}
		var content map[string]string
		if json.Unmarshal([]byte(body["content"].(string)), &content) != nil || content["text"] != "中文\n\"answer\"" {
			t.Error("bad escaped content")
		}
		w.Write([]byte(`{"code":0,"data":{"message_id":"accepted"}}`))
	}))
	defer server.Close()
	c := newFeishuChannel(feishuAccount{AccountID: "account", AppID: "app", AppSecret: "local-only", baseURL: server.URL})
	outgoing := core.OutgoingMessage{ChatID: "chat"}
	if err := c.Send(t.Context(), outgoing); err != nil || tokens.Load() != 0 {
		t.Error("empty reply made a request")
	}
	outgoing.Text = "中文\n\"answer\""
	for _, id := range []string{"", "source", "rejected", "no-receipt", "../bad"} {
		outgoing.ReplyToMessageID = id
		err := c.Send(t.Context(), outgoing)
		if id == "source" || id == "" {
			if err != nil {
				t.Fatalf("valid Send(%q): %v", id, err)
			}
		} else if err == nil || strings.Contains(err.Error(), "test-token") {
			t.Fatalf("invalid Send(%q)", id)
		}
	}
	canceled, cancel := context.WithCancel(t.Context())
	cancel()
	outgoing.ReplyToMessageID = "source"
	if c.Send(canceled, outgoing) == nil {
		t.Fatal("canceled reply succeeded")
	}
	if tokens.Load() != 1 || creates.Load() != 1 || replies.Load() != 1 {
		t.Fatalf("token=%d create=%d reply=%d", tokens.Load(), creates.Load(), replies.Load())
	}
}

const feishuEvent = `{"schema":"2.0","header":{"event_type":"im.message.receive_v1","event_id":"evt","app_id":"app","tenant_key":"tenant","create_time":"1"},"event":{"sender":{"sender_id":{"open_id":"sender"},"sender_type":"user","tenant_key":"tenant"},"message":{"message_id":"source","chat_id":"chat","chat_type":"p2p","message_type":"text","content":"{\"text\":\"中文\\n\\\"ok\\\"\"}"}}}`

func TestFeishuAccountScopeAndQueueRetirement(t *testing.T) {
	c := newFeishuChannel(feishuAccount{AccountID: "account", AppID: "app"})
	for _, change := range [][2]string{{"app_id\":\"app", "app_id\":\"another"}, {"tenant_key\":\"tenant", "tenant_key\":\"other"}, {"\"user\"", "\"bot\""}, {"\"sender\"}", "\"\"}"}, {"\"text\"", "\"image\""}, {"\"p2p\"", "\"unknown\""}, {"\"source\"", "null"}} {
		var event larkim.P2MessageReceiveV1
		raw := strings.Replace(feishuEvent, change[0], change[1], 1)
		if raw == feishuEvent || json.Unmarshal([]byte(raw), &event) != nil {
			t.Fatal("bad fixture", change)
		}
		if _, ok := c.normalizeMessage(&event); ok {
			t.Errorf("accepted malformed event %s", change[0])
		}
	}
	worker := &feishuWorker{queue: make(chan core.IncomingMessage, 1)}
	c.workers["chat"] = worker
	in := core.IncomingMessage{ChatID: "chat", MessageID: "m"}
	if !c.enqueueIncoming(in) || c.retireWorker("chat", worker) {
		t.Fatal("retired busy worker")
	}
	if c.enqueueIncoming(core.IncomingMessage{ChatID: "chat", MessageID: "retry"}) {
		t.Fatal("queue full")
	}
	<-worker.queue
	if !c.enqueueIncoming(core.IncomingMessage{ChatID: "chat", MessageID: "retry"}) {
		t.Fatal("rejected retry")
	}
	<-worker.queue
	if !c.retireWorker("chat", worker) || len(c.workers) != 0 {
		t.Fatal("idle worker not released")
	}
}

func TestFeishuSessionConsumesSDKFramesAndStops(t *testing.T) {
	closed := make(chan struct{})
	consumed := make(chan struct{})
	var n atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == larkws.GenEndpointUri {
			var bootstrap larkws.BootstrapRequest
			if json.NewDecoder(r.Body).Decode(&bootstrap) != nil || bootstrap.AppID != "app" || bootstrap.AppSecret != "local-only" {
				t.Error("invalid bootstrap")
			}
			json.NewEncoder(w).Encode(larkws.EndpointResp{Data: &larkws.Endpoint{Url: "ws://" + r.Host + "/events?service_id=7", ClientConfig: &larkws.ClientConfig{PingInterval: 1}}})
			return
		}
		upgrader := websocket.Upgrader{}
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			t.Error("upgrade failed")
			return
		}
		defer conn.Close()
		defer close(closed)
		send := func(sum, seq string, body string) {
			h := larkws.Headers{}
			h.Add(larkws.HeaderType, "event")
			h.Add(larkws.HeaderMessageID, "frame")
			h.Add(larkws.HeaderSum, sum)
			h.Add(larkws.HeaderSeq, seq)
			frame := larkws.Frame{Headers: h, Method: int32(larkws.FrameTypeData), Service: 7, Payload: []byte(body)}
			raw, err := frame.Marshal()
			if err != nil || conn.WriteMessage(websocket.BinaryMessage, raw) != nil {
				t.Error("write frame failed")
			}
		}
		send("2", "1", feishuEvent[30:])
		send("2", "0", feishuEvent[:30])
		send("1", "0", feishuEvent)
		send("1", "0", strings.Replace(feishuEvent, "source", "next", 1))
		conn.SetReadDeadline(time.Now().Add(5 * time.Second))
		ack := 0
		for {
			_, b, err := conn.ReadMessage()
			if err != nil {
				return
			}
			var f larkws.Frame
			if f.Unmarshal(b) != nil {
				t.Error("invalid ack")
				return
			}
			if f.Method == int32(larkws.FrameTypeControl) {
				if larkws.Headers(f.Headers).GetString(larkws.HeaderType) != "ping" || f.Service != 7 || ack != 3 {
					t.Error("missing heartbeat or acknowledgements")
				}
				if n.Add(1) == 1 {
					close(consumed)
				}
				continue
			}
			var r larkws.Response
			if json.Unmarshal(f.Payload, &r) != nil || r.StatusCode != 200 {
				t.Errorf("bad ack: %s", f.Payload)
			}
			ack++
		}
	}))
	defer server.Close()
	c := newFeishuChannel(feishuAccount{AccountID: "account", AppID: "app", AppSecret: "local-only", baseURL: server.URL})
	got := make(chan core.IncomingMessage, 3)
	c.SetMessageHandler(func(ctx context.Context, m core.IncomingMessage) error { got <- m; return nil })
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	if c.Start(ctx) != nil {
		t.Fatal("start failed")
	}
	for _, want := range []string{"source", "next"} {
		select {
		case m := <-got:
			if m.ChatID != "chat" || m.SenderID != "sender" || m.MessageID != want || m.Text != "中文\n\"ok\"" || m.Channel != "feishu" || m.AccountID != "account" {
				t.Fatalf("wrong input %+v", m)
			}
		case <-ctx.Done():
			t.Fatal("timed out waiting for event")
		}
	}
	select {
	case <-consumed:
	case <-ctx.Done():
		t.Fatal("no heartbeat")
	}
	if c.Stop(ctx) != nil || len(got) != 0 || len(c.workers) != 0 {
		t.Fatal("incomplete stop or duplicate work")
	}
	select {
	case <-closed:
	case <-ctx.Done():
		t.Fatal("socket left open")
	}
}

func TestFeishuInvalidDomainAndUntrustedEndpoint(t *testing.T) {
	for _, cfg := range []map[string]any{
		{"app_id": "app", "app_secret": "secret", "domain": "unknown.local"},
		{"app_id": "app", "app_secret": "secret", "timeout_secs": "0"},
		{"app_id": "app", "app_secret": "secret", "timeout_secs": -1},
	} {
		if _, err := newFeishuChannelFromConfig("account", cfg); err == nil {
			t.Error("accepted invalid config")
		}
	}
	if feishuBaseURL("lark") == feishuBaseURL("feishu") {
		t.Error("wrong base URL")
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Write([]byte(`{"code":0,"data":{"URL":"wss://untrusted.invalid/?service_id=1&token=local-only"}}`))
	}))
	defer server.Close()
	c := newFeishuChannel(feishuAccount{AppID: "app", baseURL: server.URL})
	if err := c.run(t.Context()); err == nil || strings.Contains(err.Error(), "local-only") {
		t.Fatal("invalid gateway or token leaked")
	}
}
