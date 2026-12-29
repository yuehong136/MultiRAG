//go:build whatsapp

package channels

import (
	"context"
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/channels/core"
)

// Uses the same Baileys storage, PNG, loopback HTTP and WS as production.
// Only the upstream socket is replaced. The fixture rejects external network.
func TestWhatsAppGatewayPairingDeliveryAndShutdown(t *testing.T) {
	dir := t.TempDir()
	entry, err := filepath.Abs("../../api/channels/whatsapp/gateway-node/test/controlled.js")
	if err != nil {
		t.Fatal(err)
	}
	g, stop, err := launchGateway(t.Context(), entry, dir)
	if err != nil {
		t.Fatal(err)
	}
	defer stop()
	a := core.Account{Provider: "whatsapp", TenantID: "owner", ChannelID: "chan", DialogID: "chat", Generation: 3, PrivateOnly: true}
	var count atomic.Int32
	r := newRuntime(g.serve(func(ctx context.Context, observed core.Account, m core.Message) (string, error) {
		if a != observed || m.Text != "ping" || m.ID != "once" {
			t.Error("wrong message scope")
		}
		count.Add(1)
		return "pong", nil
	}))
	defer r.stop()
	r.reconcile(t.Context(), []core.Account{a})
	waitUntil(t, func() bool { return strings.HasPrefix(r.Snapshot(a).QR, "data:image/png;base64,") })
	if r.Snapshot(a).ExpiresAt <= time.Now().Unix() {
		t.Fatal("expired QR")
	}
	wrong := &gateway{addr: g.addr, client: g.client, token: "invalid"}
	if _, err := wrong.connect(t.Context(), a.Key(), 0); err == nil || wrong.post(t.Context(), a.Key(), "stop", struct{}{}, nil) == nil {
		t.Fatal("invalid bearer accepted")
	}
	command := func(cmd string) {
		f, e := os.OpenFile(filepath.Join(dir, "peer-in.jsonl"), os.O_APPEND|os.O_WRONLY, 0600)
		if e != nil {
			t.Fatal(e)
		}
		_, e = fmt.Fprintln(f, cmd)
		if err := f.Close(); err != nil || e != nil {
			t.Fatal("peer command failed")
		}
	}
	command(`{"op":"open"}`)
	waitUntil(t, func() bool { return r.Snapshot(a).Status == "connected" })
	if r.Snapshot(a).QR != "" {
		t.Fatal("retained QR after login")
	}
	command(`{"op":"message","chat":"10@g.us","participant":"123@lid","id":"group","text":"ignored"}`)
	for range 2 {
		command(`{"op":"message","chat":"10001@s.whatsapp.net","id":"once","text":"ping"}`)
	}
	waitUntil(t, func() bool {
		raw, _ := os.ReadFile(filepath.Join(dir, "peer-out.jsonl"))
		return strings.Contains(string(raw), fmt.Sprintf("%x", sha256.Sum256([]byte("pong")))) && strings.Contains(string(raw), fmt.Sprintf("%x", sha256.Sum256([]byte("once"))))
	})
	command(`{"op":"disconnect"}`)
	waitUntil(t, func() bool { return r.Snapshot(a).Status == "disconnected" })
	if count.Load() != 1 {
		t.Fatal("unexpected deliveries", count.Load())
	}
	r.reconcile(t.Context(), nil)
	r.stop()
	if r.Snapshot(a).Status != "waiting" {
		t.Fatal("retained session")
	}
	stop()
	select {
	case <-g.done:
	default:
		t.Fatal("child still running")
	}
}
