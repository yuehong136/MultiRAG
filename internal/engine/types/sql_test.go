package types

import (
	"strings"
	"testing"
)

func TestDialogSelectScope(t *testing.T) {
	const table = "multirag_owner"
	q, err := DialogSelect("SELECT COUNT(*) FROM multirag_owner AS t WHERE t.doc_id = 'limit 1' OR t.kb_id='other' GROUP BY t.doc_id LIMIT 2", table, []string{"k1", "k2"}, []string{"d1", "d2"}, false)
	if err != nil {
		t.Fatal(err)
	}
	const predicate = `where ("t"."doc_id" = 'limit 1' or "t"."kb_id" = 'other') and "kb_id" in ('k1', 'k2') and "doc_id" in ('d1', 'd2')`
	if !strings.Contains(q, predicate) {
		t.Fatal(q)
	}
	cited, err := CitationSelect(q, table, "docnm_kwd", true)
	if err != nil || cited != `select "doc_id", "docnm_kwd", "kb_id" from "multirag_owner" as "t" `+predicate+" limit 20" {
		t.Fatal(cited, err)
	}
	q, err = DialogSelect("SELECT * FROM multirag_owner_k1", "multirag_owner_k1", []string{"k1"}, []string{"d1"}, true)
	if err != nil || strings.Contains(q, "kb_id") || !strings.Contains(q, `where "doc_id" = 'd1'`) {
		t.Fatal(q, err)
	}
	for _, stmt := range []string{"SELECT 'foreign' AS doc_id FROM multirag_owner", "SELECT * FROM multirag_other", "SELECT * FROM multirag_owner JOIN x", "SELECT (SELECT 1) FROM multirag_owner", "SELECT * FROM multirag_owner; DELETE FROM multirag_owner"} {
		if _, err := DialogSelect(stmt, table, []string{"k"}, []string{"d"}, false); err == nil {
			t.Fatal(stmt)
		}
	}
	if _, err := DialogSelect("SELECT * FROM multirag_owner", table, []string{"k"}, []string{}, false); err == nil {
		t.Fatal("empty scope")
	}
}
