package tool

import (
	"context"
	"errors"
	"slices"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
	"multirag/internal/agenticrag"
)

type canvasReader struct {
	state         *runtime.CanvasState
	db            *gorm.DB
	actor, tenant string
}

func authenticatedReader(ctx context.Context) (canvasReader, error) {
	if err := ctx.Err(); err != nil {
		return canvasReader{}, err
	}
	state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	db := runtime.ComponentDB(ctx)
	if err != nil || state == nil || db == nil {
		return canvasReader{}, agenticrag.ErrAccess
	}
	actor, _ := state.GetSys("user_id").(string)
	tenant, _ := state.GetSys("tenant_id").(string)
	if strings.TrimSpace(actor) == "" || strings.TrimSpace(tenant) == "" {
		return canvasReader{}, agenticrag.ErrAccess
	}
	return canvasReader{state, db, actor, tenant}, nil
}

func configuredIDs(config map[string]any, key string) ([]string, error) {
	value, ok := config[key]
	if !ok {
		return nil, nil
	}
	if value == nil {
		return nil, errors.New("invalid search scope")
	}
	ids, _, err := stringSliceParam(config, key)
	if err != nil {
		return nil, err
	}
	if len(ids) == 0 {
		return []string{}, nil
	}
	if slices.ContainsFunc(ids, func(id string) bool { return id == "" || strings.TrimSpace(id) != id }) {
		return nil, errors.New("invalid search scope")
	}
	return ids, nil
}

func (r canvasReader) narrow(scope []string, key string) ([]string, error) {
	v := r.state.GetSys(key)
	if v == nil {
		return slices.Clone(scope), nil
	}
	mask, err := configuredIDs(map[string]any{key: v}, key)
	if err != nil {
		return nil, err
	}
	return agenticrag.Intersect(scope, mask), nil
}
