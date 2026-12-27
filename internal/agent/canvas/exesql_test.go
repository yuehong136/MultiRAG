package canvas

import (
	"strings"
	"testing"

	"multirag/internal/agent/component"
)

func TestExeSQLNodeErrorStopsWorkflow(t *testing.T) {
	node, err := component.New("ExeSQL", map[string]any{"database": "demo", "username": "reader", "host": "db.example.invalid", "sql": "SELECT 1; DELETE FROM t"})
	if err != nil {
		t.Fatal(err)
	}
	run := realComponentBody("ExeSQL:reader", "ExeSQL", node)
	result, err := run(t.Context(), nil)
	if err == nil || !strings.Contains(err.Error(), "only SELECT") || result != nil {
		t.Fatalf("failed query must stop workflow: result=%v err=%v", result, err)
	}
}
