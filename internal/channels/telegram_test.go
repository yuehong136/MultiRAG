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
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/channels/core"
)

type telegramRoundTripperFunc func(*http.Request) (*http.Response, error)

func (f telegramRoundTripperFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func TestNewTelegramChannelFromConfigRequiresToken(t *testing.T) {
	if _, err := newTelegramChannelFromConfig("account-1", map[string]any{}); err == nil {
		t.Fatal("newTelegramChannelFromConfig accepted a missing token")
	}
}

func TestTelegramChatType(t *testing.T) {
	tests := map[string]string{
		"private":    "p2p",
		"group":      "group",
		"supergroup": "group",
		"channel":    "channel",
		"":           "unknown",
		"custom":     "custom",
	}
	for input, want := range tests {
		if got := telegramChatType(input); got != want {
			t.Fatalf("telegramChatType(%q) = %q, want %q", input, got, want)
		}
	}
}

func TestTelegramHandleUpdateMapsCaptionAndIgnoresBots(t *testing.T) {
	ch := newTelegramChannel(telegramAccount{AccountID: "account-1", Token: "token"})
	messages := make(chan core.IncomingMessage, 1)
	ch.SetMessageHandler(func(_ context.Context, msg core.IncomingMessage) error {
		messages <- msg
		return nil
	})

	ch.handleUpdate(context.Background(), telegramUpdate{
		UpdateID: 1,
		Message: &telegramMessage{
			MessageID: 42,
			From:      &telegramUser{ID: 7},
			Chat:      telegramChat{ID: -10, Type: "supergroup"},
			Caption:   "caption text",
		},
	})
	ch.handleUpdate(context.Background(), telegramUpdate{
		UpdateID: 2,
		Message: &telegramMessage{
			MessageID: 43,
			From:      &telegramUser{ID: 8, IsBot: true},
		},
	})

	select {
	case msg := <-messages:
		if msg.ChatID != "-10" || msg.ChatType != "group" || msg.MessageID != "42" || msg.SenderID != "7" || msg.Text != "caption text" {
			t.Fatalf("unexpected incoming message: %+v", msg)
		}
	case <-time.After(time.Second):
		t.Fatal("timed out waiting for incoming message")
	}

	select {
	case msg := <-messages:
		t.Fatalf("bot message was dispatched: %+v", msg)
	case <-time.After(20 * time.Millisecond):
	}
}

func TestTelegramHandleUpdateMapsChannelPostWithoutSender(t *testing.T) {
	ch := newTelegramChannel(telegramAccount{AccountID: "account-1", Token: "token"})
	messages := make(chan core.IncomingMessage, 1)
	ch.SetMessageHandler(func(_ context.Context, msg core.IncomingMessage) error {
		messages <- msg
		return nil
	})

	ch.handleUpdate(context.Background(), telegramUpdate{
		ChannelPost: &telegramMessage{
			MessageID: 42,
			Chat:      telegramChat{ID: -100123, Type: "channel"},
			Text:      "channel post",
		},
	})

	select {
	case msg := <-messages:
		if msg.ChatID != "-100123" || msg.ChatType != "channel" || msg.MessageID != "42" || msg.SenderID != "-100123" || msg.Text != "channel post" {
			t.Fatalf("unexpected incoming message: %+v", msg)
		}
	case <-time.After(time.Second):
		t.Fatal("timed out waiting for channel post")
	}
}

func TestTelegramCallAPISanitizesTransportError(t *testing.T) {
	const token = "sensitive-bot-token"
	transportErr := &url.Error{
		Op:  "Post",
		URL: "https://api.telegram.org/bot" + token + "/sendMessage",
		Err: errors.New("connection refused"),
	}
	ch := newTelegramChannel(telegramAccount{AccountID: "account-1", Token: token})
	ch.client = &http.Client{Transport: telegramRoundTripperFunc(func(*http.Request) (*http.Response, error) {
		return nil, transportErr
	})}

	err := ch.callAPI(context.Background(), "sendMessage", map[string]any{}, nil)
	if err == nil {
		t.Fatal("callAPI() error = nil")
	}
	if strings.Contains(err.Error(), token) {
		t.Fatalf("callAPI() exposed token in error: %v", err)
	}
	if !strings.Contains(err.Error(), "sendMessage") {
		t.Fatalf("callAPI() error = %q, want method context", err)
	}
	if !errors.Is(err, transportErr) {
		t.Fatalf("callAPI() error does not unwrap transport error: %v", err)
	}
}

func TestTelegramSendUsesReplyParameters(t *testing.T) {
	request := make(chan map[string]any, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/sendMessage") {
			t.Errorf("unexpected Telegram API path: %s", r.URL.Path)
			http.Error(w, "unexpected path", http.StatusNotFound)
			return
		}
		var payload map[string]any
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Errorf("decode request: %v", err)
			http.Error(w, "invalid payload", http.StatusBadRequest)
			return
		}
		request <- payload
		_, _ = w.Write([]byte(`{"ok":true,"result":{"message_id":1}}`))
	}))
	defer server.Close()

	ch := newTelegramChannel(telegramAccount{
		AccountID:  "account-1",
		Token:      "token",
		APIBaseURL: server.URL,
	})
	if err := ch.Send(context.Background(), core.OutgoingMessage{
		ChatID:           "-100",
		Text:             "answer",
		ReplyToMessageID: "12",
	}); err != nil {
		t.Fatalf("Send() error = %v", err)
	}

	payload := <-request
	if payload["chat_id"] != float64(-100) || payload["text"] != "answer" {
		t.Fatalf("unexpected send payload: %+v", payload)
	}
	reply, ok := payload["reply_parameters"].(map[string]any)
	if !ok || reply["message_id"] != float64(12) || reply["allow_sending_without_reply"] != true {
		t.Fatalf("unexpected reply parameters: %+v", payload["reply_parameters"])
	}
}

func TestTelegramSendRejectsInvalidChatID(t *testing.T) {
	ch := newTelegramChannel(telegramAccount{AccountID: "account-1", Token: "token"})
	if err := ch.Send(context.Background(), core.OutgoingMessage{ChatID: "invalid", Text: "answer"}); err == nil {
		t.Fatal("accepted invalid destination")
	}
}

func TestTelegramStartAndStopPollsUpdates(t *testing.T) {
	var polls atomic.Int32
	progressed := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case strings.HasSuffix(r.URL.Path, "/getMe"):
			w.Write([]byte(`{"ok":true,"result":{"id":123,"is_bot":true}}`))
		case strings.HasSuffix(r.URL.Path, "/getWebhookInfo"):
			w.Write([]byte(`{"ok":true,"result":{"url":""}}`))
		case strings.HasSuffix(r.URL.Path, "/getUpdates"):
			var query map[string]any
			if json.NewDecoder(r.Body).Decode(&query) != nil || len(query["allowed_updates"].([]any)) != 4 {
				t.Error("allowed updates")
			}
			if n := polls.Add(1); n < 3 {
				if query["offset"] != float64(0) {
					t.Error("unaccepted offset advanced")
				}
				w.Write([]byte(`{"ok":true,"result":[{"update_id":9,"edited_message":{"message_id":3,"from":{"id":4,"is_bot":false},"chat":{"id":4,"type":"private"},"caption":"hello"}},{"update_id":10,"edited_channel_post":{"message_id":3,"chat":{"id":-1,"type":"channel"},"text":"news"}},{"update_id":11,"message":false}]}`))
			} else {
				if query["offset"] != float64(12) {
					t.Error("offset")
				}
				if n == 3 {
					close(progressed)
				}
				<-r.Context().Done()
			}
		default:
			t.Error("unexpected Telegram method")
		}
	}))
	defer server.Close()
	c := newTelegramChannel(telegramAccount{AccountID: "account", Token: "123:test", APIBaseURL: server.URL})
	var msgs []core.IncomingMessage
	c.SetMessageHandler(func(_ context.Context, msg core.IncomingMessage) error {
		msgs = append(msgs, msg)
		if len(msgs) == 1 {
			return errors.New("not admitted")
		}
		return nil
	})
	if err := c.Start(t.Context()); err != nil {
		t.Fatal(err)
	}
	defer c.Stop(t.Context())
	select {
	case <-progressed:
	case <-time.After(8 * time.Second):
		t.Fatal("did not retry")
	}
	if err := c.Stop(t.Context()); err != nil {
		t.Fatal(err)
	}
	if len(msgs) != 3 || msgs[0].Text != "hello" || msgs[1].MessageID != "3" || msgs[2].SenderID != "-1" {
		t.Fatal("update mapping")
	}
}

func TestTelegramAccountWebhookAndRejection(t *testing.T) {
	var count atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		count.Add(1)
		switch {
		case strings.HasSuffix(r.URL.Path, "/getMe"):
			w.Write([]byte(`{"ok":true,"result":{"id":123,"is_bot":true}}`))
		case strings.HasSuffix(r.URL.Path, "/getWebhookInfo"):
			w.Write([]byte(`{"ok":true,"result":{"url":"https://taken.invalid"}}`))
		case strings.HasSuffix(r.URL.Path, "/sendMessage"):
			w.Write([]byte(`{"ok":false,"description":"private detail"}`))
		default:
			t.Error("claimed existing webhook")
		}
	}))
	defer srv.Close()
	for _, token := range []string{"123:test", "4:test"} {
		c := newTelegramChannel(telegramAccount{Token: token, APIBaseURL: srv.URL})
		c.run(t.Context())
		if err := c.Send(t.Context(), core.OutgoingMessage{ChatID: "12", Text: "text"}); err == nil || strings.Contains(err.Error(), "private detail") {
			t.Fatal("unverified response")
		}
	}
	if count.Load() != 5 {
		t.Fatal("unexpected account checks")
	}
}
