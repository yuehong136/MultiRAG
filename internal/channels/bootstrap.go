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
	bots     *Runtime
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
	if r.bots != nil && a.Provider != "whatsapp" {
		return r.bots.Snapshot(a)
	}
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
			common.Warn("Standalone channel reconciliation failed")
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

// Start keeps the optional Node gateway independent of the Go bot transports.
// Each group uses its own PostgreSQL session lock; a lost connection or the
// appearance of a managed schema revokes the group before another attempt.
func Start(ctx context.Context, db *gorm.DB, entry, dir, credentials string, handle core.Handler) (*Runtime, func()) {
	r := newRuntime(nil)
	child, cancel := context.WithCancel(ctx)
	var group sync.WaitGroup
	if dir != "" {
		group.Go(func() { r.supervise(child, db, entry, dir, "", handle) })
	}
	if credentials != "" {
		r.bots = newRuntime(nil)
		group.Go(func() { r.bots.supervise(child, db, "", "", credentials, handle) })
	}
	return r, func() { cancel(); group.Wait() }
}

func (r *Runtime) supervise(ctx context.Context, db *gorm.DB, entry, dir, credentials string, handle core.Handler) {
	for ctx.Err() == nil {
		if err := r.runLocked(ctx, db, entry, dir, credentials, handle); err != nil && ctx.Err() == nil {
			common.Warn("Standalone channel supervisor unavailable, retrying")
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(30 * time.Second):
		}
	}
}

func (r *Runtime) runLocked(ctx context.Context, db *gorm.DB, entry, dir, credentials string, handle core.Handler) error {
	managed, err := dao.HasChannelControl(db.WithContext(ctx))
	if err != nil || managed {
		return err
	}
	var configured map[string]binding
	if credentials != "" {
		configured, err = readBindings(credentials)
		if err != nil {
			return err
		}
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
	slot := "hashtext('multirag:standalone:whatsapp'),hashtext(current_schema())"
	if configured != nil {
		slot = "hashtext('multirag:standalone:bots'),hashtext(current_schema())"
	}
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
	child, cancel := context.WithCancel(ctx)
	defer cancel()
	if configured == nil {
		g, stop, err := launchGateway(child, entry, dir)
		if err != nil {
			return err
		}
		defer stop()
		r.serve = g.serve(handle)
		go func() {
			select {
			case <-g.done:
				cancel()
			case <-child.Done():
			}
		}()
	} else {
		r.serve = func(ctx context.Context, a core.Account, publish func(core.Snapshot)) error {
			b := configured[a.ChannelID]
			if !b.matches(a) {
				return errCredentials
			}
			ch, err := buildChannel(b)
			if err != nil {
				return err
			}
			return runBot(ctx, db, a, ch, publish, handle)
		}
	}
	r.run(child, func(q context.Context) ([]core.Account, error) {
		if err := conn.PingContext(q); err != nil {
			cancel()
			return nil, err
		}
		if managed, err := dao.HasChannelControl(db.WithContext(q)); err != nil || managed {
			cancel()
			return nil, err
		}
		rows, err := dao.ChannelAccounts(q, db, "")
		if err != nil {
			return nil, err
		}
		wanted := rows[:0]
		for _, a := range rows {
			if configured == nil && a.Provider == "whatsapp" || configured != nil && configured[a.ChannelID].matches(a) {
				wanted = append(wanted, a)
			}
		}
		return wanted, nil
	})
	if ctx.Err() == nil {
		return errGateway
	}
	return ctx.Err()
}
