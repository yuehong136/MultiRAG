package agenticrag

import (
	"slices"
	"strings"
	"testing"
)

func TestSearchTermsAndPreview(t *testing.T) {
	q, terms := SearchTerms("  Data  table ", "data, Data； table，季度、金额\nnext")
	if q != "Data table 季度 金额 next" || !slices.Equal(terms, []string{"data", "table", "季度", "金额", "next"}) {
		t.Fatal(q, terms)
	}
	if v := Preview("intro\n季度 14.99\nend", terms); v != "季度 14.99" {
		t.Fatal(v)
	}
	if v := Preview(strings.Repeat("x", 900)+"。"+strings.Repeat("尾", 600), nil); len([]rune(v)) != 901 {
		t.Fatal(len([]rune(v)))
	}
	if v := Preview(strings.Repeat("x", 900)+"1.55"+strings.Repeat("尾", 600), nil); !strings.HasSuffix(v, "…") || !strings.Contains(v, "1.55") {
		t.Fatal(v)
	}
}
