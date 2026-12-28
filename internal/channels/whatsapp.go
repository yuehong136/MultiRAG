package channels

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"hash/fnv"
	"image/png"
	"strings"
	"sync"
	"time"

	"multirag/internal/channels/core"
)

type gatewaySnapshot struct {
	Key     string  `json:"session_key"`
	Status  string  `json:"status"`
	QR      string  `json:"qr_data_url"`
	Expires float64 `json:"qr_expires_at"`
}

func (s gatewaySnapshot) snapshot() core.Snapshot {
	if s.Status != "qr" {
		return core.Snapshot{Status: s.Status}.Current(time.Now())
	}
	raw, ok := strings.CutPrefix(s.QR, "data:image/png;base64,")
	data, err := base64.StdEncoding.DecodeString(raw)
	if !ok || err != nil || len(data) > 256<<10 {
		return core.Snapshot{Status: "error"}
	}
	cfg, err := png.DecodeConfig(bytes.NewReader(data))
	if err != nil || cfg.Width > 2048 || cfg.Height > 2048 {
		return core.Snapshot{Status: "error"}
	}
	return core.Snapshot{Status: "qr", QR: s.QR, ExpiresAt: int64(s.Expires)}.Current(time.Now())
}

func (g *gateway) serve(handle core.Handler) transport {
	return func(ctx context.Context, a core.Account, publish func(core.Snapshot)) error {
		key := a.Key()
		var state gatewaySnapshot
		defer func() {
			shutdown, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
			defer cancel()
			if err := g.post(shutdown, key, "stop", struct{}{}, nil); err != nil && ctx.Err() == nil {
				publish(core.Snapshot{Status: "error"})
			}
		}()
		if g.post(ctx, key, "start", struct{}{}, &state) != nil || state.Key != key {
			return errGateway
		}
		publish(state.snapshot())
		// Event cursors only live for the lifetime of this gateway session. A
		// reconnect can replay its recent events. The dialog deduplicates committed
		// message IDs, including those whose send outcome was uncertain.
		var cursor int64
		for ctx.Err() == nil {
			err := g.readStream(ctx, a, &cursor, publish, handle)
			if ctx.Err() != nil {
				return ctx.Err()
			}
			publish(core.Snapshot{Status: "disconnected"})
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-g.done:
				return errGateway
			case <-time.After(3 * time.Second):
			}
			if err != nil {
				state = gatewaySnapshot{}
				if g.post(ctx, key, "start", struct{}{}, &state) != nil || state.Key != key {
					return errGateway
				}
				publish(state.snapshot())
			}
		}
		return ctx.Err()
	}
}

func (g *gateway) readStream(ctx context.Context, a core.Account, cursor *int64, publish func(core.Snapshot), handle core.Handler) error {
	key := a.Key()
	ws, err := g.connect(ctx, key, *cursor)
	if err != nil {
		return err
	}
	defer ws.Close()
	stop := context.AfterFunc(ctx, func() { ws.Close() })
	defer stop()

	// Bound concurrency and preserve each chat's order. Drain accepted events
	// before resuming the cursor. Never forward a late reply after cancellation.
	var lanes [8]chan core.Message
	var workers sync.WaitGroup
	defer func() {
		for _, lane := range lanes {
			if lane != nil {
				close(lane)
			}
		}
		workers.Wait()
	}()
	for {
		var frame struct {
			Type string          `json:"type"`
			Data json.RawMessage `json:"data"`
		}
		if ws.ReadJSON(&frame) != nil {
			return errGateway
		}
		switch frame.Type {
		case "snapshot":
			var s gatewaySnapshot
			if json.Unmarshal(frame.Data, &s) != nil || s.Key != key {
				return errGateway
			}
			publish(s.snapshot())
			if s.Status == "stopped" || s.Status == "error" {
				return errGateway
			}
		case "event":
			var msg core.Message
			if json.Unmarshal(frame.Data, &msg) != nil || msg.Seq <= *cursor || !msg.AcceptedBy(a) {
				continue
			}
			h := fnv.New32a()
			h.Write([]byte(msg.ChatID))
			n := h.Sum32() % uint32(len(lanes))
			if lanes[n] == nil {
				lane := make(chan core.Message, 16)
				lanes[n] = lane
				workers.Add(1)
				go func() {
					defer workers.Done()
					for msg := range lane {
						if ctx.Err() != nil {
							return
						}
						turn, cancel := context.WithTimeout(ctx, 3*time.Minute)
						answer, err := handle(turn, a, msg)
						if err == nil && strings.TrimSpace(answer) != "" && turn.Err() == nil {
							// No automatic resend: a lost HTTP response is not proof that the
							// message was not delivered. Never log messages or peer identifiers.
							err = g.post(turn, key, "send", map[string]string{"chat_id": msg.ChatID, "text": answer, "reply_to_message_id": msg.ID}, nil)
						}
						cancel()
						if err != nil && ctx.Err() == nil {
							publish(core.Snapshot{Status: "error"})
						}
					}
				}()
			}
			select {
			case <-ctx.Done():
				return ctx.Err()
			case lanes[n] <- msg:
				*cursor = msg.Seq
			}
		}
	}
}
