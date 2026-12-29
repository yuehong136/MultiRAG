package dao

import (
	"math"
	"testing"

	"multirag/internal/common"
)

func TestAgentSessionQueryBounds(t *testing.T) {
	for _, pair := range [][2]int{{1, 0}, {2, 101}, {2, 1000}, {0, 30}, {-1, 30}, {1, -1}, {1, 1001}, {math.MaxInt, 30}} {
		if err := common.ValidatePagination(&pair[0], &pair[1], nil); err == nil {
			t.Fatal(pair)
		}
	}
	for _, pair := range [][2]int{{1, 1}, {1, 30}, {2, 100}} {
		if err := common.ValidatePagination(&pair[0], &pair[1], nil); err != nil {
			t.Fatal(pair, err)
		}
	}
	for _, key := range []string{"id", "name", "create_date", "update_time", "round"} {
		if !ValidAgentSessionOrderBy(key) {
			t.Fatal(key)
		}
	}
	for _, key := range []string{"", "update_time desc; DROP TABLE x", "user_id"} {
		if ValidAgentSessionOrderBy(key) {
			t.Fatal(key)
		}
	}
}

func TestAgentSessionLiteralSearch(t *testing.T) {
	for input, pattern := range map[string]string{"ABC": "%ABC%", "中文😃": "%中文😃%", "50%_OFF!": "%50!%!_OFF!!%"} {
		if got := agentSessionPattern(input); got != pattern {
			t.Errorf("pattern(%q) = %q, want %q", input, got, pattern)
		}
	}
}
