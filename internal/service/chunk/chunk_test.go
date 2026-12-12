package chunk

import (
	"context"
	"errors"
	"multirag/internal/engine"
)

// Embedding the engine keeps unexpected operations loud on the nil test double.
type parseTestDocEngine struct{ engine.DocEngine }

func (*parseTestDocEngine) RunSQL(context.Context, string, string, []string, string) ([]map[string]interface{}, error) {
	return nil, errors.New("unexpected SQL during chunk management")
}

var _ engine.DocEngine = (*parseTestDocEngine)(nil)
