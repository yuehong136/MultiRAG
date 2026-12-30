//go:build integration

package serenedb

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"

	"github.com/google/uuid"
	"multirag/internal/engine/types"
)

func TestSereneDBTableAnswers(t *testing.T) {
	e := liveEngine(t)
	ctx := t.Context()
	table := "multirag_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	if err := e.exec(ctx, "CREATE TABLE "+table+" (id VARCHAR PRIMARY KEY,kb_id VARCHAR,doc_id VARCHAR,chunk_data JSON,available_int INTEGER,removed_kwd VARCHAR)"); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := e.exec(context.Background(), "DROP TABLE "+table); err != nil {
			t.Error(err)
		}
		if ok, err := e.tableExists(context.Background(), table); ok || err != nil {
			t.Error("owned SQL table remains", err)
		}
	})
	if err := e.exec(ctx, "INSERT INTO "+table+` VALUES
('a','one','d1','{"cost":5}',1,'N'),
('b','one','d2','{"cost":2}',1,'N'),
('c','two','d3','{"cost":8}',1,'N'),
('d','one','d4','{"cost":7}',0,'N'),
('e','one','d5','{"cost":4}',1,'Y')`); err != nil {
		t.Fatal(err)
	}
	rows, err := e.RunSQL(ctx, table, "SELECT doc_id FROM "+table+" WHERE kb_id='two' OR doc_id != 'missing' ORDER BY doc_id", []string{"one"}, "json")
	if err != nil || len(rows) != 2 || rows[0]["doc_id"] != "d1" || rows[1]["doc_id"] != "d2" {
		t.Fatal("scope", rows, err)
	}
	rows, err = e.RunSQL(ctx, table, "SELECT count(*) AS total FROM "+table+" WHERE doc_id != 'd1'", []string{"one", "two"}, "json")
	if err != nil || len(rows) != 1 || fmt.Sprint(rows[0]["total"]) != "2" {
		t.Fatal("aggregate", rows, err)
	}
	rows, err = e.RunSQL(ctx, table, "SELECT json_extract_string(chunk_data, 'cost') AS amount FROM "+table+" WHERE doc_id='d1'", []string{"one"}, "json")
	if err != nil || len(rows) != 1 || fmt.Sprint(rows[0]["amount"]) != "5" {
		t.Fatal("JSON", rows, err)
	}
	scoped, err := types.DialogSelect("SELECT SUM(CAST(json_extract_string(chunk_data, 'cost') AS DECIMAL(18,4))) AS total FROM "+table+" WHERE doc_id = 'd2' OR kb_id = 'one'", table, []string{"one"}, []string{"d1"}, false)
	if err != nil {
		t.Fatal(err)
	}
	rows, err = e.RunSQL(ctx, table, scoped, []string{"one"}, "json")
	if err != nil || len(rows) != 1 || strings.TrimRight(strings.TrimRight(fmt.Sprint(rows[0]["total"]), "0"), ".") != "5" {
		t.Fatal("scoped decimal", rows, err)
	}
	if _, err = e.RunSQL(ctx, table, "SELECT missing FROM "+table, []string{"one"}, "json"); err == nil {
		t.Fatal("query error lost")
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err = e.RunSQL(cancelled, table, "SELECT * FROM "+table, []string{"one"}, "json"); !errors.Is(err, context.Canceled) {
		t.Fatal("lost cancellation", err)
	}
	rows, err = e.queryMaps(ctx, "SELECT count(*) AS total FROM "+table)
	if err != nil || len(rows) != 1 || fmt.Sprint(rows[0]["total"]) != "5" {
		t.Fatal("data changed", rows, err)
	}
}
