package dao

import (
	"math"
	"slices"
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

func TestAgentSessionEscapedSearchTerms(t *testing.T) {
	if terms := agentSessionSearchTerms("ABC"); !slices.Equal(terms, []string{"abc"}) {
		t.Fatal(terms)
	}
	terms := agentSessionSearchTerms("中文😃")
	expected := []string{"中文😃", `\u4e2d\u6587\ud83d\ude03`, `\\u4e2d\\u6587\\ud83d\\ude03`}
	if !slices.Equal(terms, expected) {
		t.Fatal(terms)
	}
}
