package chunker

import (
	"slices"
	"strings"
	"testing"

	"multirag/internal/ingestion/component/schema"
)

func TestTokenBudgetChecksBothRunningAndJoinedCosts(t *testing.T) {
	for _, tc := range []struct {
		name                string
		parts               []string
		budget, sum, joined int
		want                []string
	}{
		{"fused newlines", []string{"a\n", "\nb"}, 3, 4, 3, []string{"a\n", "\nb"}},
		{"new separator", []string{"foo", "bar"}, 2, 2, 3, []string{"foo", "bar"}},
		{"at budget", []string{"foo", "bar"}, 3, 2, 3, []string{"foo\nbar"}},
		{"sum survives a cheaper merge", []string{"a\n", "\nb\n", "\nc"}, 6, 7, 5, []string{"a\n\n\nb\n", "\nc"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			sum := 0
			var rows []schema.ChunkDoc
			for _, part := range tc.parts {
				sum += tokenizeStr(part)
				rows = append(rows, schema.ChunkDoc{CKType: "text", DocType: "text", Text: part})
			}
			if joined := tokenizeStr(strings.Join(tc.parts, "\n")); sum != tc.sum || joined != tc.joined {
				t.Fatalf("local cl100k count differs: sum %d, joined %d", sum, joined)
			}
			got := mergeByTokenSizeFromJSON([][]schema.ChunkDoc{rows}, tc.budget, 0, nil)[0]
			var texts []string
			for _, row := range got {
				texts = append(texts, row.Text)
				if count := tokenizeStr(row.Text); count > tc.budget || count != intValue(row.TKNums) {
					t.Fatalf("bad size %d, metadata %v", count, row.TKNums)
				}
			}
			if !slices.Equal(texts, tc.want) {
				t.Fatalf("got %q, want %q", texts, tc.want)
			}
		})
	}
}
