package channels

import (
	"context"
	"hash/fnv"
	"sync"
	"time"

	"multirag/internal/channels/core"
)

// Keep the gateway reader free to consume receipts while a dialog waits
// for its own response. Scope queues to one live binding. PostgreSQL remains
// authoritative for replays after a restart.
type dispatch struct {
	mu       sync.Mutex
	ctx      context.Context
	cancel   context.CancelFunc
	wg       sync.WaitGroup
	lanes    [16]chan core.IncomingMessage
	accepted map[string]time.Time
}

func (d *dispatch) start(ctx context.Context) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.cancel == nil {
		d.ctx, d.cancel = context.WithCancel(ctx)
		d.accepted = make(map[string]time.Time)
	}
}

func (d *dispatch) stop() {
	d.mu.Lock()
	if d.cancel != nil {
		d.cancel()
		d.cancel = nil
	}
	d.mu.Unlock()
	d.wg.Wait()
	d.mu.Lock()
	clear(d.lanes[:])
	d.accepted = nil
	d.mu.Unlock()
}

func (d *dispatch) enqueue(m core.IncomingMessage, handler core.MessageHandler, failed func()) bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	ctx := d.ctx
	if d.cancel == nil || ctx.Err() != nil || handler == nil || m.ChatID == "" || m.SenderID == "" || m.MessageID == "" {
		return false
	}
	key := m.ChatID + "\x00" + m.MessageID
	now := time.Now()
	if until, present := d.accepted[key]; present && now.Before(until) {
		return true
	}
	if len(d.accepted) >= 4096 {
		for id, until := range d.accepted {
			if !now.Before(until) {
				delete(d.accepted, id)
			}
		}
		if len(d.accepted) >= 4096 {
			return false
		}
	}
	h := fnv.New32a()
	h.Write([]byte(m.ChatID))
	index := h.Sum32() % uint32(len(d.lanes))
	lane := d.lanes[index]
	if lane == nil {
		lane = make(chan core.IncomingMessage, 32)
		d.lanes[index] = lane
		d.wg.Go(func() {
			for {
				select {
				case <-ctx.Done():
					return
				case event := <-lane:
					if ctx.Err() != nil {
						return
					}
					if err := handler(ctx, event); err != nil && ctx.Err() == nil {
						d.mu.Lock()
						delete(d.accepted, event.ChatID+"\x00"+event.MessageID)
						d.mu.Unlock()
						failed()
					}
				}
			}
		})
	}
	select {
	case lane <- m:
		d.accepted[key] = now.Add(5 * time.Minute)
		return true
	default:
		return false
	}
}
