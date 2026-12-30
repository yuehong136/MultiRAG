package knowledgecompile

import (
	"context"
	"errors"
	"time"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/engine"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
)

// Start returns a join function. The ingestor must call it before closing
// shared database, tokenizer, model or JetStream resources.
func Start(ctx context.Context, db *gorm.DB, queue engine.CompilationQueue, store engine.DocEngine) (func(), error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if db == nil {
		return nil, errors.New("missing ingestion database")
	}
	installed, err := Installed(db.WithContext(ctx))
	if err != nil {
		return nil, err
	}
	if !installed {
		common.Warn("Dataset compilation requires the standalone Go schema migration")
		return func() {}, nil
	}
	if store == nil {
		return nil, errors.New("missing ingestion document engine")
	}
	if queue != nil {
		if err := queue.InitCompilation(ctx); err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			common.Warn("Compilation stream unavailable, using the durable SQL queue")
			queue = nil
		}
	}
	w := consumer{scheduler: scheduler{db: db, ttl: 2 * time.Minute}, writer: writer{store: store, engineType: engine.GetEngineType()}, resolve: kc.ResolveDeps}
	releasePool := holdCompilerPool()
	run, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	go func() {
		defer close(done)
		defer releasePool()
		w.run(run, queue, 3*time.Second)
	}()
	return func() { cancel(); <-done }, nil
}

func (w consumer) run(ctx context.Context, queue engine.CompilationQueue, poll time.Duration) {
	var next time.Time
	for ctx.Err() == nil {
		if !time.Now().Before(next) {
			for range 32 {
				if ctx.Err() != nil {
					return
				}
				c, err := w.acquire(ctx, scope{})
				if err != nil && ctx.Err() == nil {
					common.Warn("Unable to claim pending compilation")
				}
				if c == nil {
					break
				}
				if err := w.execute(ctx, c, nil); err != nil && ctx.Err() == nil {
					common.Warn("Dataset compilation deferred after failed publication")
				}
			}
			if err := ReconcilePendingNavigation(ctx, w.db, 32); err != nil && ctx.Err() == nil {
				common.Warn("Navigation refresh pending")
			}
			next = time.Now().Add(poll)
		}
		if queue != nil {
			msg, err := queue.NextCompilation(ctx)
			if msg != nil {
				if settleErr := w.receive(ctx, msg); settleErr != nil && ctx.Err() == nil {
					common.Warn("Dataset compilation message was not acknowledged")
				}
			}
			if err == nil {
				continue
			}
			if ctx.Err() == nil {
				common.Warn("Compilation stream pull failed")
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Until(next)):
		}
	}
}
