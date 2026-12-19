package dao

import "testing"

func TestUserCanvasOrderClause(t *testing.T) {
	for _, name := range []string{"", "other", "title DESC", "user_id, title"} {
		if got := userCanvasOrderClause(name, true); got != "create_time DESC" {
			t.Fatalf("unexpected order %q", got)
		}
	}
	for col := range userCanvasOrderableColumns {
		if got := userCanvasOrderClause(col, false); got != col+" ASC" {
			t.Fatalf("unexpected order %q", got)
		}
	}
}
