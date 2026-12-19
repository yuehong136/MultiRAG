package server

import (
	"testing"
	"testing/synctest"
	"time"
)

func TestVariableWatcherStopWaitsForTicker(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewVariableWatcher(nil)
		w.Start(time.Hour)
		synctest.Wait()
		w.Stop()
	})
}
