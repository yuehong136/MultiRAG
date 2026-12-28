// Package channels runs explicitly enabled, standalone channel transports.
package channels

import (
	"context"
	"database/sql/driver"
	"sync"
	"time"

	"gorm.io/gorm"

	"multirag/internal/channels/core"
	"multirag/internal/common"
	"multirag/internal/dao"
)

type source func(context.Context) ([]core.Account, error)
type transport func(context.Context, core.Account, func(core.Snapshot)) error

type worker struct {
	cancel context.CancelFunc
	done   chan struct{}
	state  core.Snapshot
}

// Runtime owns a single writer for each account. The control loop never waits
// for one account's network I/O while reconciling the others.
type Runtime struct {
	mu       sync.RWMutex
	wg       sync.WaitGroup
	workers  map[core.Account]*worker
	draining map[core.Account]<-chan struct{}
	serve    transport
	retry    time.Duration
}

func newRuntime(serve transport) *Runtime {
	return &Runtime{workers: make(map[core.Account]*worker), draining: make(map[core.Account]<-chan struct{}), serve: serve, retry: 10 * time.Second}
}

func (r *Runtime) Snapshot(a core.Account) core.Snapshot {
	r.mu.RLock()
	defer r.mu.RUnlock()
	if w := r.workers[a]; w != nil {
		return w.state.Current(time.Now())
	}
	return core.Snapshot{Status: "waiting"}
}

func (r *Runtime) run(ctx context.Context, load source) {
	defer r.stop()
	ticker := time.NewTicker(10 * time.Second)
	defer ticker.Stop()
	for {
		query, cancel := context.WithTimeout(ctx, 8*time.Second)
		rows, err := load(query)
		cancel()
		if err != nil {
			rows = nil
		} // Fail closed on ownership loss or schema drift.
		r.reconcile(ctx, rows)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (r *Runtime) reconcile(ctx context.Context, accounts []core.Account) {
	wanted := make(map[core.Account]bool, len(accounts))
	for _, a := range accounts {
		wanted[a] = true
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	for a, ch := range r.draining {
		select {
		case <-ch:
			delete(r.draining, a)
		default:
		}
	}
	for a, w := range r.workers {
		if !wanted[a] {
			delete(r.workers, a)
			r.draining[a] = w.done
			w.cancel()
		}
	}
	for a := range wanted {
		if r.workers[a] != nil || r.draining[a] != nil || ctx.Err() != nil {
			continue
		}
		child, cancel := context.WithCancel(ctx)
		w := &worker{cancel: cancel, done: make(chan struct{}), state: core.Snapshot{Status: "connecting"}}
		r.workers[a] = w
		r.wg.Add(1)
		go func() { defer r.wg.Done(); r.loop(child, a, w) }()
	}
}

func (r *Runtime) loop(ctx context.Context, a core.Account, w *worker) {
	defer close(w.done)
	publish := func(s core.Snapshot) {
		r.mu.Lock()
		defer r.mu.Unlock()
		if ctx.Err() == nil && r.workers[a] == w {
			w.state = s.Current(time.Now())
		}
	}
	delay := r.retry
	for ctx.Err() == nil {
		publish(core.Snapshot{Status: "connecting"})
		started := time.Now()
		err := r.serve(ctx, a, publish)
		if ctx.Err() != nil {
			return
		}
		status := "disconnected"
		if err != nil {
			status = "error"
		}
		publish(core.Snapshot{Status: status})
		if time.Since(started) >= time.Minute {
			delay = r.retry
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(delay):
		}
		delay = min(2*delay, 5*time.Minute)
	}
}

func (r *Runtime) stop() {
	r.mu.Lock()
	for a, w := range r.workers {
		delete(r.workers, a)
		w.cancel()
	}
	r.mu.Unlock()
	r.wg.Wait()
}

// Start only runs with a dedicated standalone data directory. The database
// session lock prevents another API replica from pairing the same accounts.
// Losing the lock connection closes the gateway before another attempt.
func Start(ctx context.Context, db *gorm.DB, entry, dir string, handle core.Handler) (*Runtime, func()) {
	r := newRuntime(nil)
	if dir == "" {
		return r, func() {}
	}
	child, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for child.Err() == nil {
			if err := r.supervise(child, db, entry, dir, handle); err != nil && child.Err() == nil {
				common.Warn("Standalone WhatsApp gateway unavailable, retrying")
			}
			select {
			case <-child.Done():
				return
			case <-time.After(30 * time.Second):
			}
		}
	}()
	return r, func() { cancel(); <-done }
}

func (r *Runtime) supervise(ctx context.Context, db *gorm.DB, entry, dir string, handle core.Handler) error {
	managed, err := dao.HasChannelControl(db.WithContext(ctx))
	if err != nil || managed {
		return err
	}
	pool, err := db.DB()
	if err != nil {
		return err
	}
	conn, err := pool.Conn(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()
	var locked bool
	const slot = "hashtext('multirag:standalone:whatsapp'),hashtext(current_schema())"
	err = conn.QueryRowContext(ctx, "SELECT pg_try_advisory_lock("+slot+")").Scan(&locked)
	if err != nil || !locked {
		return err
	}
	defer func() {
		release, cancel := context.WithTimeout(context.WithoutCancel(ctx), 3*time.Second)
		defer cancel()
		if _, e := conn.ExecContext(release, "SELECT pg_advisory_unlock("+slot+")"); e != nil {
			_ = conn.Raw(func(any) error { return driver.ErrBadConn })
		}
	}()
	g, stop, err := launchGateway(ctx, entry, dir)
	if err != nil {
		return err
	}
	defer stop()
	r.serve = g.serve(handle)
	child, cancel := context.WithCancel(ctx)
	defer cancel()
	go func() {
		select {
		case <-g.done:
			cancel()
		case <-child.Done():
		}
	}()
	r.run(child, func(q context.Context) ([]core.Account, error) {
		if err := conn.PingContext(q); err != nil {
			cancel()
			return nil, err
		}
		if managed, err := dao.HasChannelControl(db.WithContext(q)); err != nil || managed {
			cancel()
			return nil, err
		}
		return dao.WhatsAppAccounts(q, db, "")
	})
	if ctx.Err() == nil {
		return errGateway
	}
	return ctx.Err()
}
