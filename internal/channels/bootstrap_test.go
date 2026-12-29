package channels

import (
	"context"
	"errors"
	"sync"
	"testing"
	"time"

	"multirag/internal/channels/core"
)

func waitUntil(t *testing.T, condition func() bool) {
	t.Helper()
	end := time.Now().Add(8 * time.Second)
	for time.Now().Before(end) {
		if condition() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("channel state transition timed out")
}

func TestReconcileIsolatesAccountsAndRevokesOldPublisher(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	first := core.Account{Provider: "whatsapp", TenantID: "owner", ChannelID: "a", DialogID: "one", Generation: 1, PrivateOnly: true}
	second := first
	second.ChannelID = "b"
	next := first
	next.Generation++
	var mu sync.Mutex
	starts := map[core.Account][]time.Time{}
	ended := map[core.Account]bool{}
	var stale func(core.Snapshot)
	r := newRuntime(func(ctx context.Context, a core.Account, publish func(core.Snapshot)) error {
		mu.Lock()
		starts[a] = append(starts[a], time.Now())
		if a == second && len(starts[a]) < 3 {
			mu.Unlock()
			return errors.New("unavailable")
		}
		if a == first {
			stale = publish
		}
		mu.Unlock()
		publish(core.Snapshot{Status: "connected"})
		<-ctx.Done()
		publish(core.Snapshot{Status: "qr", QR: "stale", ExpiresAt: time.Now().Unix() + 5})
		mu.Lock()
		ended[a] = true
		mu.Unlock()
		return ctx.Err()
	})
	r.retry = 20 * time.Millisecond
	defer r.stop()
	for range 6 {
		r.reconcile(ctx, []core.Account{first, second, first})
	}
	waitUntil(t, func() bool {
		return r.Snapshot(first).Status == "connected" && r.Snapshot(second).Status == "connected"
	})
	r.reconcile(ctx, []core.Account{next})
	waitUntil(t, func() bool {
		mu.Lock()
		defer mu.Unlock()
		return ended[first] && ended[second] && r.Snapshot(next).Status == "connected"
	})
	mu.Lock()
	calls := starts[second]
	if len(calls) != 3 || calls[1].Sub(calls[0]) < r.retry || calls[2].Sub(calls[1]) < r.retry*2 || len(starts[first]) != 1 {
		mu.Unlock()
		t.Fatal("start retry or duplicate account")
	}
	old := stale
	mu.Unlock()
	old(core.Snapshot{Status: "error"})
	if r.Snapshot(first).Status != "waiting" || r.Snapshot(next).Status != "connected" {
		t.Fatal("old callback accepted")
	}
	cancel()
	r.stop()
	mu.Lock()
	defer mu.Unlock()
	if !ended[next] || r.Snapshot(next).Status != "waiting" {
		t.Fatal("shutdown returned before cleanup")
	}
}

func TestGatewayScopeAndMessageValidation(t *testing.T) {
	a := core.Account{Provider: "whatsapp", TenantID: "a", ChannelID: "b", DialogID: "c", Generation: 1, PrivateOnly: true}
	for _, other := range []core.Account{
		{Provider: "whatsapp", TenantID: "a", ChannelID: "b", DialogID: "c", Generation: 2, PrivateOnly: true},
		{Provider: "whatsapp", TenantID: "c", ChannelID: "b", DialogID: "c", Generation: 1, PrivateOnly: true},
		{Provider: "whatsapp", TenantID: "a", ChannelID: "b", DialogID: "d", Generation: 1, PrivateOnly: true},
	} {
		if a.Key() == other.Key() {
			t.Fatal("aliased scope")
		}
	}
	msg := core.Message{Kind: "message", Seq: 2, ID: "event", ChatID: "10@g.us", SenderID: "12@lid", ChatType: "group", Text: "message"}
	if msg.AcceptedBy(a) {
		t.Fatal("group enabled by default")
	}
	a.PrivateOnly = false
	if !msg.AcceptedBy(a) {
		t.Fatal("group opt-in ignored")
	}
	msg.ChatType = "dm"
	if msg.AcceptedBy(a) {
		t.Fatal("forged peer type")
	}
	msg.ChatID = msg.SenderID
	if !msg.AcceptedBy(a) {
		t.Fatal("valid direct event rejected")
	}
	msg.Seq = 0
	if msg.AcceptedBy(a) {
		t.Fatal("missing sequence accepted")
	}
	now := time.Now()
	for _, s := range []core.Snapshot{
		{Status: "qr", QR: "x", ExpiresAt: now.Unix()},
		{Status: "connected", QR: "x", ExpiresAt: now.Unix() + 5},
		{Status: "unknown", QR: "x", ExpiresAt: now.Unix() + 5},
	} {
		if s.Current(now).QR != "" {
			t.Fatal("stale pairing material")
		}
	}
	if (gatewaySnapshot{Status: "qr", QR: "data:image/png;base64,abc", Expires: float64(now.Unix() + 10)}).snapshot().QR != "" {
		t.Fatal("bad PNG")
	}
}
