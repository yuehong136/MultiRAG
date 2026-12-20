package tokenizer

import (
	"sync"
	"testing"
)

func TestRunUsageIsPerTurn(t *testing.T) {
	ctx := WithRunAttrs(WithRunUsage(t.Context()), &RunAttrs{SessionID: "session", UserID: "user"})
	other := WithRunUsage(ctx)
	var wg sync.WaitGroup
	for range 20 {
		wg.Go(func() { RecordRunTokenUsage(ctx, 2, 3, 5) })
	}
	wg.Wait()
	if p, c, n, calls := GetRunUsage(ctx).Snapshot(); p != 40 || c != 60 || n != 100 || calls != 20 {
		t.Fatal(p, c, n, calls)
	}
	if _, _, n, calls := GetRunUsage(other).Snapshot(); n != 0 || calls != 0 || GetRunAttrs(other).UserID != "user" {
		t.Fatal(n, calls)
	}
}
