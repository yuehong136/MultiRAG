package engine

import (
	"context"

	"multirag/internal/engine/serenedb"
	"multirag/internal/server/config"
)

// SkillSereneDB owns a dedicated pool, separate from the document engine.
// A staged callback shares this pool and has access only to its new generation.
type SkillSereneDB struct {
	*serenedb.SkillStore
	pool *serenedb.Engine
}

func NewSkillSereneDB(cfg config.SereneDBConfig) (*SkillSereneDB, error) {
	pool, err := serenedb.NewEngine(cfg)
	if err != nil {
		return nil, err
	}
	return &SkillSereneDB{SkillStore: pool.Skills(), pool: pool}, nil
}

func (s *SkillSereneDB) Close() error { return s.pool.Close() }

func (s *SkillSereneDB) ReplaceSkillIndex(ctx context.Context, name string, dim int, build func(SkillDocEngine) error) error {
	return s.SkillStore.Replace(ctx, name, dim, func(staged *serenedb.SkillStore) error { return build(staged) })
}
