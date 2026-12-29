package serenedb

import (
	"strings"
	"testing"
)

func TestSereneDBScopedQuery(t *testing.T) {
	for _, query := range []string{
		"DELETE FROM multirag_owner",
		"SELECT id FROM multirag_foreign",
		"SELECT id FROM public.multirag_owner",
		"SELECT id FROM multirag_owner; SELECT id FROM other",
		"SELECT id FROM multirag_owner JOIN multirag_other ON 1 = 1",
		"SELECT id FROM multirag_owner UNION SELECT id FROM other",
		"SELECT (SELECT id FROM other) FROM multirag_owner",
		"SELECT other_fn(id) FROM multirag_owner",
		"SELECT id FROM multirag_owner FOR UPDATE",
	} {
		if _, _, err := scopedQuery("multirag_owner", query, []string{"kb"}); err == nil {
			t.Fatalf("accepted %q", query)
		}
	}
	for _, ids := range [][]string{nil, {}, {" "}} {
		if _, _, err := scopedQuery("multirag_owner", "SELECT id FROM multirag_owner", ids); err == nil {
			t.Fatal("missing scope accepted")
		}
	}
	if _, _, err := scopedQuery("multirag_doc_meta_owner", "SELECT id FROM multirag_doc_meta_owner", []string{"kb"}); err == nil {
		t.Fatal("metadata table accepted")
	}
	query, args, err := scopedQuery("multirag_owner", "SELECT count(*) FROM multirag_owner WHERE kb_id='other' OR doc_id='d1' LIMIT 9000", []string{"scope1", "scope2"})
	if err != nil || !strings.HasSuffix(query, "LIMIT 1024") || !strings.Contains(query, "kb_id IN ($1,$2)") || strings.Contains(query, "scope1") || len(args) != 2 || args[0] != "scope1" || args[1] != "scope2" {
		t.Fatalf("scope binding: %v %s", err, query)
	}
}
