package utility

import (
	"errors"
	"testing"

	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"

	"multirag/internal/common"
)

func TestBestEffortLogsOnlyFailures(t *testing.T) {
	core, records := observer.New(zap.ErrorLevel)
	original := common.Logger
	common.Logger = zap.New(core)
	t.Cleanup(func() { common.Logger = original })
	calls := 0
	BestEffort("success", func() error { calls++; return nil })
	BestEffort("clear interrupt", func() error { calls++; return errors.New("unavailable") })
	BestEffort("missing", nil)
	logs := records.All()
	if calls != 2 || len(logs) != 2 || logs[0].Message != "clear interrupt" || logs[0].ContextMap()["error"] != "unavailable" || logs[1].Message != "missing" {
		t.Fatalf("attempts=%d logs=%v", calls, logs)
	}
}
