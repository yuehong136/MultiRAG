package channels

import (
	"context"
	"strconv"
	"testing"
	"time"

	"multirag/internal/channels/core"
)

func TestDispatchBindsQueuesToOneConnection(t *testing.T) {
	d := new(dispatch)
	d.start(t.Context())
	defer d.stop()
	entered := make(chan struct{})
	unblock := make(chan struct{})
	events := make(chan string, 80)
	handler := func(ctx context.Context, m core.IncomingMessage) error {
		if m.ChatID == "one" && m.MessageID == "0" {
			close(entered)
			select {
			case <-unblock:
			case <-ctx.Done():
				return ctx.Err()
			}
		}
		events <- m.ChatID + m.MessageID
		return nil
	}
	push := func(peer string, id int) bool {
		return d.enqueue(core.IncomingMessage{ChatID: peer, MessageID: strconv.Itoa(id), SenderID: "peer"}, handler, func() { t.Error("failed") })
	}
	if !push("one", 0) {
		t.Fatal("initial delivery")
	}
	select {
	case <-entered:
	case <-time.After(time.Second):
		t.Fatal("worker")
	}
	if !push("one", 0) || !push("two", 0) {
		t.Fatal("replay or different peer rejected")
	}
	select {
	case m := <-events:
		if m != "two0" {
			t.Fatal("blocked peer")
		}
	case <-time.After(time.Second):
		t.Fatal("unrelated peer blocked")
	}
	for i := 1; i <= 32; i++ {
		if !push("one", i) {
			t.Fatal("queue", i)
		}
	}
	if push("one", 33) {
		t.Fatal("accepted overflow")
	}
	close(unblock)
	waitUntil(t, func() bool { return len(events) == 33 })
	if !push("one", 33) {
		t.Fatal("rejected retry")
	}
	waitUntil(t, func() bool { return len(events) == 34 })
	for i := range 34 {
		if got := <-events; got != "one"+strconv.Itoa(i) {
			t.Fatal("order", got)
		}
	}
	d.stop()
	if push("one", 34) {
		t.Fatal("accepted after stop")
	}
}
