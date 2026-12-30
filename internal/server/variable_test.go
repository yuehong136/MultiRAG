package server

import (
	"testing"
	"testing/synctest"
	"time"
)

func TestVariableWatcherStopWaitsForTicker(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewVariableWatcher(nil)
		if err := w.Start(t.Context(), time.Hour); err != nil {
			t.Fatal(err)
		}
		synctest.Wait()
		w.Stop()
	})
}
