package channels

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/channels/core"
)

func lineTestConfig(id string, port int) map[string]any {
	return map[string]any{"channel_id": "app-" + id, "channel_secret": "secret-" + id, "access_token": "token-" + id, "webhook_port": port, "allowed_user_ids": []string{"U1", "U2"}}
}

func TestLineBindingAndPermissions(t *testing.T) {
	valid := lineTestConfig("one", 3005)
	delete(valid, "webhook_port")
	ch, err := buildChannel(binding{Provider: "line", ChannelID: "one", Credential: valid})
	if err != nil || ch.ChannelID() != "line" || ch.AccountID() != "one" || !core.StandaloneProvider("line") || ch.(*lineChannel).config.WebhookPort != 3001 || ch.(*lineChannel).client.Timeout != 30*time.Second {
		t.Fatal("registration", err)
	}
	for k, v := range map[string]any{"channel_id": "", "channel_secret": "", "channelSecret": "secret", "access_token": "bad\nvalue", "allowed_user_ids": []string{""}, "timeout_secs": 0, "webhook_host": "0.0.0.0", "api_url": "https://example.org", "webhook_port": 65536, "channel_access_token": "old"} {
		cfg := lineTestConfig("one", 3005)
		cfg[k] = v
		if _, err := buildChannel(binding{Provider: "line", ChannelID: "one", Credential: cfg}); !errors.Is(err, errCredentials) {
			t.Fatal("invalid config accepted", k)
		}
	}
	if _, err := newLineChannelFromConfig("../bad", valid); err == nil {
		t.Fatal("unsafe path")
	}
	b := binding{Provider: "line", ChannelID: "one", Generation: 1, TenantID: "t", DialogID: "d", Credential: valid}
	other := b
	other.ChannelID = "two"
	other.Credential = lineTestConfig("two", 3011)
	other.Credential["channel_id"] = valid["channel_id"]
	raw, err := json.Marshal([]binding{b, other})
	path := filepath.Join(t.TempDir(), "bindings.json")
	if err != nil || os.WriteFile(path, raw, 0600) != nil {
		t.Fatal("fixture")
	}
	if got, err := readBindings(path); err != nil || len(got) != 0 {
		t.Fatal("rotated credentials claimed twice")
	}
	private := core.Account{Provider: "line", PrivateOnly: true}
	m := core.Message{Kind: "message", Seq: 1, ID: "x", SenderID: "U1", ChatID: "U2", ChatType: "dm", Text: "hello"}
	if m.AcceptedBy(private) {
		t.Fatal("wrong DM target")
	}
	m.ChatType = "group"
	if m.AcceptedBy(private) {
		t.Fatal("private restriction bypassed")
	}
}

func lineTestPort(t *testing.T) int {
	t.Helper()
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	return ln.Addr().(*net.TCPAddr).Port
}

func lineTestChannel(t *testing.T, id string, port int, handler core.MessageHandler) *lineChannel {
	t.Helper()
	c, err := newLineChannelFromConfig(id, lineTestConfig(id, port))
	if err != nil {
		t.Fatal(err)
	}
	c.SetMessageHandler(handler)
	if err := c.Start(t.Context()); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := c.Stop(context.Background()); err != nil {
			t.Error(err)
		}
	})
	return c
}

func lineSigned(secret, body string) string {
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(body))
	return base64.StdEncoding.EncodeToString(mac.Sum(nil))
}

func lineCall(ctx context.Context, method, endpoint, body string, signatures ...string) int {
	req, err := http.NewRequestWithContext(ctx, method, endpoint, strings.NewReader(body))
	if err != nil {
		return -1
	}
	for _, sig := range signatures {
		req.Header.Add("X-Line-Signature", sig)
	}
	client := &http.Client{Timeout: 3 * time.Second, CheckRedirect: noRedirect}
	res, err := client.Do(req)
	if err != nil {
		return -1
	}
	defer res.Body.Close()
	_, _ = io.Copy(io.Discard, res.Body)
	return res.StatusCode
}

func lineMessageBody(user, id, token string) string {
	return fmt.Sprintf(`{"events":[{"type":"message","replyToken":%q,"source":{"type":"user","userId":%q},"message":{"type":"text","id":%q,"text":"hi"}}]}`, token, user, id)
}

func lineDeliver(ctx context.Context, c *lineChannel, body string) int {
	return lineCall(ctx, "POST", fmt.Sprintf("http://127.0.0.1:%d/line/%s/webhook", c.config.WebhookPort, c.AccountID()), body, lineSigned(c.config.ChannelSecret, body))
}

func TestLineSignedWebhookAndSharedLifecycle(t *testing.T) {
	events := make(chan core.IncomingMessage, 20)
	handle := func(_ context.Context, m core.IncomingMessage) error { events <- m; return nil }
	port := lineTestPort(t)
	ctx := t.Context()
	one := lineTestChannel(t, "one", port, handle)
	two := lineTestChannel(t, "two", port, handle)
	if one.server != two.server {
		t.Fatal("listener not shared")
	}
	duplicate, err := newLineChannelFromConfig("one", lineTestConfig("another", port))
	if err != nil {
		t.Fatal(err)
	}
	duplicate.SetMessageHandler(handle)
	if duplicate.Start(ctx) == nil {
		t.Fatal("overwriting live account")
	}
	endpoint := fmt.Sprintf("http://127.0.0.1:%d/line/one/webhook", port)
	empty := `{"events":[]}`
	sig := lineSigned("secret-one", empty)
	if lineCall(ctx, "GET", endpoint, "") != 405 || lineCall(ctx, "POST", endpoint+"/", empty, sig) != 404 || lineCall(ctx, "POST", strings.Replace(endpoint, "/one/", "/other/", 1), empty, sig) != 404 {
		t.Fatal("webhook route")
	}
	if lineCall(ctx, "POST", endpoint, empty) != 403 || lineCall(ctx, "POST", endpoint, empty, sig, sig) != 403 || lineCall(ctx, "POST", endpoint, empty+" ", sig) != 403 || lineCall(ctx, "POST", endpoint, empty, lineSigned("secret-two", empty)) != 403 {
		t.Fatal("signature")
	}
	if lineDeliver(ctx, one, empty) != 200 || lineDeliver(ctx, one, strings.Repeat(" ", lineBodyLimit+1)) != 413 {
		t.Fatal("body limit or empty verification")
	}
	for _, body := range []string{"{", "{}", `{"events":null}`, `{"events":[` + strings.Repeat("{},", 100) + "{}]}"} {
		if lineDeliver(ctx, one, body) != 400 {
			t.Fatal("invalid batch")
		}
	}
	body := `{"events":[
      {"type":"message","source":{"type":"group","userId":"U1","groupId":"C1"},"message":{"id":"1","type":"text","text":"group"}},
      {"type":"message","source":{"type":"room","userId":"U1","roomId":"R1"},"message":{"id":"1","type":"text","text":"room"}},
      {"type":"message","source":{"type":"user","userId":"U1"},"message":{"id":"1","type":"image","text":"image"}},
      {"type":"message","source":{"type":"room","roomId":"R1"},"message":{"id":"2","type":"text","text":"anonymous"}},
      {"type":"message","source":{"type":"user","userId":"U3"},"message":{"id":"1","type":"text","text":"unauthorized"}},
      {"type":"follow"}
    ]}`
	if lineDeliver(ctx, one, body) != 200 || lineDeliver(ctx, two, lineMessageBody("U1", "1", "short-lived")) != 200 {
		t.Fatal("events")
	}
	waitUntil(t, func() bool { return len(events) >= 3 })
	expected := map[string]string{"C1": "one:group:group", "R1": "one:group:room", "U1": "two:dm:hi"}
	for range 3 {
		m := <-events
		if m.Raw != nil || m.Channel != "line" || m.SenderID != "U1" || m.MessageID != "1" || expected[m.ChatID] != m.AccountID+":"+m.ChatType+":"+m.Text {
			t.Fatal("event routing or credential exposure")
		}
		delete(expected, m.ChatID)
	}
	if err := one.Stop(ctx); err != nil || lineDeliver(ctx, one, empty) != 404 || lineDeliver(ctx, two, empty) != 200 {
		t.Fatal("detach", err)
	}
	if err := two.Stop(ctx); err != nil || lineDeliver(ctx, two, empty) != -1 || len(events) != 0 {
		t.Fatal("shutdown", err)
	}
	ln, err := net.Listen("tcp4", fmt.Sprintf("127.0.0.1:%d", port))
	if err != nil {
		t.Fatal("leaked listener", err)
	}
	if err := one.Start(ctx); err == nil {
		t.Fatal("occupied port ignored")
	}
	if err := ln.Close(); err != nil {
		t.Fatal(err)
	}
	if err := one.Start(ctx); err != nil || lineDeliver(ctx, one, empty) != 200 {
		t.Fatal("failed startup poisoned listener", err)
	}
}

func TestLineAdmissionReplayOrderingAndRetry(t *testing.T) {
	gate := make(chan struct{})
	entered := make(chan struct{})
	events := make(chan string, 80)
	var attempts atomic.Int32
	c := lineTestChannel(t, "one", lineTestPort(t), func(ctx context.Context, m core.IncomingMessage) error {
		if m.MessageID == "first" {
			close(entered)
			select {
			case <-gate:
			case <-ctx.Done():
				return ctx.Err()
			}
		}
		if m.MessageID == "retry" && attempts.Add(1) == 1 {
			return errors.New("pre-send failure")
		}
		events <- m.MessageID
		return nil
	})
	deliver := func(user, id string) int { return lineDeliver(t.Context(), c, lineMessageBody(user, id, "reply-"+id)) }
	if deliver("U1", "first") != 200 {
		t.Fatal("initial")
	}
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("worker")
	}
	var wg sync.WaitGroup
	for range 8 {
		wg.Go(func() {
			if deliver("U1", "first") != 200 {
				t.Error("parallel replay")
			}
		})
	}
	wg.Wait()
	if deliver("U2", "other") != 200 {
		t.Fatal("second peer")
	}
	waitUntil(t, func() bool { return len(events) == 1 })
	if <-events != "other" {
		t.Fatal("peer blocked")
	}
	for i := range 32 {
		if deliver("U1", strconv.Itoa(i)) != 200 {
			t.Fatal("queue", i)
		}
	}
	if deliver("U1", "32") != 503 {
		t.Fatal("overflow acknowledged")
	}
	close(gate)
	waitUntil(t, func() bool { return len(events) == 33 })
	if deliver("U1", "32") != 200 || <-events != "first" {
		t.Fatal("retry")
	}
	waitUntil(t, func() bool { return len(events) == 33 })
	for i := range 33 {
		if <-events != strconv.Itoa(i) {
			t.Fatal("out of order", i)
		}
	}
	if deliver("U1", "retry") != 200 {
		t.Fatal("pre-send")
	}
	waitUntil(t, func() bool {
		c.inbox.mu.Lock()
		defer c.inbox.mu.Unlock()
		_, exists := c.inbox.accepted["U1\x00retry"]
		return attempts.Load() == 1 && !exists
	})
	if deliver("U1", "retry") != 200 {
		t.Fatal("handler retry")
	}
	waitUntil(t, func() bool { return len(events) == 1 })
	if <-events != "retry" || attempts.Load() != 2 {
		t.Fatal("retry count")
	}
}

type lineTestTransport func(*http.Request) (*http.Response, error)

func (f lineTestTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestLineReplyParentAndPushOnTLS(t *testing.T) {
	type sent struct {
		ReplyToken string
		To         string
		Messages   []struct{ Type, Text string }
		Path       string
	}
	calls := make(chan sent, 20)
	api := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer r.Body.Close()
		if r.TLS == nil || r.Method != "POST" || r.Header.Get("Authorization") != "Bearer token-one" || r.Header.Get("Content-Type") != "application/json" {
			t.Error("authorization or transport")
		}
		var body sent
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		body.Path = r.URL.Path
		calls <- body
		switch body.ReplyToken {
		case "redirect":
			w.Header().Set("Location", "/do-not-follow")
			w.WriteHeader(307)
		case "fail":
			http.Error(w, "sensitive-token-one", 500)
		case "unknown":
			conn, _, err := w.(http.Hijacker).Hijack()
			if err != nil {
				t.Error(err)
				return
			}
			_ = conn.Close()
		default:
			w.WriteHeader(200)
		}
	}))
	defer api.Close()
	local, err := url.Parse(api.URL)
	if err != nil {
		t.Fatal(err)
	}
	var c *lineChannel
	done := make(chan error, 20)
	message := strings.Repeat("a", 4999) + "🙂" + strings.Repeat("b", 20000)
	c = lineTestChannel(t, "one", lineTestPort(t), func(ctx context.Context, m core.IncomingMessage) error {
		outgoing := core.OutgoingMessage{ChatID: m.ChatID, Text: "answer", ReplyToMessageID: m.MessageID}
		wrong := outgoing
		wrong.ChatID = "other"
		if c.Send(ctx, wrong) == nil {
			t.Error("wrong recipient")
		}
		if m.MessageID == "expired" {
			c.mu.Lock()
			key := lineParent{m.ChatID, m.MessageID}
			old := c.replies[key]
			old.expiresAt = time.Now().Add(-time.Second)
			c.replies[key] = old
			c.mu.Unlock()
		}
		if m.MessageID == "long" {
			outgoing.Text = message
		}
		if m.MessageID == "race" {
			var wg sync.WaitGroup
			var count atomic.Int32
			for range 12 {
				wg.Go(func() {
					if c.Send(ctx, outgoing) == nil {
						count.Add(1)
					}
				})
			}
			wg.Wait()
			if count.Load() != 1 {
				t.Error("token race", count.Load())
			}
			done <- nil
			return nil
		}
		if m.MessageID == "cancel" {
			aborted, cancel := context.WithCancel(ctx)
			cancel()
			if !errors.Is(c.Send(aborted, outgoing), context.Canceled) {
				t.Error("cancelled send")
			}
			done <- nil
			return nil
		}
		err := c.Send(ctx, outgoing)
		if c.Send(ctx, outgoing) == nil {
			t.Error("parent reused")
		}
		done <- err
		return err
	})
	c.client.Transport = lineTestTransport(func(req *http.Request) (*http.Response, error) {
		if req.URL.Scheme != "https" || req.URL.Host != "api.line.me" || (req.URL.Path != "/v2/bot/message/reply" && req.URL.Path != "/v2/bot/message/push") {
			t.Error("untrusted target")
			return nil, errors.New("bad target")
		}
		req = req.Clone(req.Context())
		req.URL.Host = local.Host
		return api.Client().Transport.RoundTrip(req)
	})
	for _, id := range []string{"fresh", "expired", "absent", "race", "long", "cancel", "redirect", "fail", "unknown"} {
		token := id
		if id == "absent" {
			token = ""
		}
		if lineDeliver(t.Context(), c, lineMessageBody("U1", id, token)) != 200 {
			t.Fatal("webhook", id)
		}
		var err error
		select {
		case err = <-done:
		case <-time.After(4 * time.Second):
			t.Fatal("handler", id)
		}
		bad := id == "fail" || id == "redirect" || id == "unknown"
		if bad != errors.Is(err, errDeliveryAttempted) || (!bad && err != nil) || (err != nil && strings.Contains(err.Error(), "token-one")) {
			t.Fatal("unexpected send result", id)
		}
		if id == "cancel" {
			if len(calls) != 0 {
				t.Fatal("canceled call")
			}
			continue
		}
		if len(calls) == 0 {
			t.Fatal("missing send", id)
		}
		got := <-calls
		if id == "absent" || id == "expired" {
			if got.Path != "/v2/bot/message/push" || got.To != "U1" || got.ReplyToken != "" {
				t.Fatal("push", id)
			}
		} else if got.Path != "/v2/bot/message/reply" || got.To != "" || got.ReplyToken != token {
			t.Fatal("reply", id)
		}
		if id == "long" {
			if len(got.Messages) != 5 || len(got.Messages[0].Text) != 4999 || len(calls) != 1 {
				t.Fatal("unicode splitting")
			}
			next := <-calls
			if next.Path != "/v2/bot/message/push" || next.To != "U1" || next.ReplyToken != "" || len(next.Messages) != 1 {
				t.Fatal("long continuation")
			}
			var rebuilt strings.Builder
			for _, part := range append(got.Messages, next.Messages...) {
				rebuilt.WriteString(part.Text)
			}
			if rebuilt.String() != message {
				t.Fatal("message corrupt")
			}
		} else if len(got.Messages) != 1 || got.Messages[0].Type != "text" || got.Messages[0].Text != "answer" {
			t.Fatal("text payload")
		}
		if len(calls) != 0 {
			t.Fatal("second attempt", id)
		}
		if bad && lineDeliver(t.Context(), c, lineMessageBody("U1", id, "second")) != 200 {
			t.Fatal("unknown result replay")
		}
	}
	if err := c.Stop(t.Context()); err != nil || len(calls) != 0 || len(done) != 0 || len(c.replies) != 0 {
		t.Fatal("duplicate or retained delivery", err)
	}
}
