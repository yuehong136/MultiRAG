package agenticrag

import (
	"context"
	"errors"
	"slices"
	"testing"
)

func TestSelectIndicesIsBoundedAndStrict(t *testing.T) {
	for _, raw := range []string{"bad", `{"indices":[1,4]}`, `{"indices":[-1]}`, `{"indices":["one"]}`, `{"indices":null}`} {
		if _, err := SelectIndices(t.Context(), func(context.Context, string, string) (string, error) { return raw, nil }, "query", []string{"one", "two"}, 2); err == nil {
			t.Fatal(raw)
		}
	}
	selected, err := SelectIndices(t.Context(), func(context.Context, string, string) (string, error) { return `{"indices":[1,1,0]}`, nil }, "query", []string{"one", "two"}, 1)
	if err != nil || !slices.Equal(selected, []int{1}) {
		t.Fatal(selected, err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := SelectIndices(ctx, nil, "query", []string{"title"}, 2); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
