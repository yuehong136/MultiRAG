package agenticrag

import (
	"context"
	"testing"
)

func TestClaimVerdictRequiresExactPassage(t *testing.T) {
	mode, _ := ModeFor(3)
	r := run{mode: mode}
	r.Passages = []Passage{{Text: "Atlas 14%"}, {Text: "Case 114%"}}
	for _, d := range []struct {
		question, raw string
		want          Status
	}{
		{"14%", `{"supported":[0],"evidence":[0]}`, Sufficient},
		{"14%", `{"supported":[0],"evidence":[1]}`, Insufficient},
		{"14%", `{"supported":[0],"evidence":[9]}`, Insufficient},
		{"14%", `{"supported":[10],"evidence":[0]}`, Insufficient},
		{"14%", `{"supported":[0],"evidence":[0],"conflicts":[0]}`, Conflict},
		{"14%", `{"supported":[0],"evidence":[0],"missing":["other"]}`, Partial},
		{"“Atlas”", `{"supported":[0],"evidence":[1]}`, Insufficient},
		{"“Atlas”", `{"supported":[0],"evidence":[0]}`, Sufficient},
		{"Atlas", `{}{}`, Insufficient},
	} {
		r.Complete = func(context.Context, string, string) (string, error) { return d.raw, nil }
		if err := r.check(t.Context(), []Claim{{Question: d.question, Query: d.question}}); err != nil || r.Status != d.want {
			t.Fatalf("%+v %v: %+v", d, err, r.Result)
		}
	}
}
