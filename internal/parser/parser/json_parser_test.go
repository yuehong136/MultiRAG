package parser

import (
	"context"
	"errors"
	"slices"
	"testing"
)

func TestJSONUploadKeepsScalarRecordBoundaries(t *testing.T) {
	const big = "18446744073709551631"
	for _, test := range []struct {
		name, body string
		want       []string
	}{
		{"zero", "0", []string{"0"}},
		{"decimal", "0.0", []string{"0.0"}},
		{"false", "false", []string{"false"}},
		{"text", `"hello"`, []string{`"hello"`}},
		{"empty-string", `""`, nil},
		{"null", "null", nil},
		{"empty-object", "{ }", nil},
		{"empty-array", "[ ]", nil},
		{"array", `[0, false, "quote", {"empty":null}, 18446744073709551631]`, []string{"0", "false", "quote", `{"empty":null}`, big}},
		{"scalar-lines", "0\nfalse\n42", []string{"0", "false", "42"}},
		{"mixed", "\"one\u2028two\"\r\nnull\n[]\nfalse\n0\n{}\n{\"empty\": null, \"n\": " + big + "}\n\"尾部\"\ninvalid", []string{"\"one\u2028two\"", "false", "0", `{"empty":null,"n":18446744073709551631}`, `"尾部"`}},
		{"objects-with-invalid", "{\"n\":0}\ninvalid\n{\"n\":false}", []string{`{"n":0}`, `{"n":false}`}},
		{"nested", "{\n \"n\":false,\n \"v\":[" + big + "]\n}", []string{`{"n":false,"v":[18446744073709551631]}`}},
		{"invalid", "{invalid", []string{"{invalid"}},
	} {
		t.Run(test.name, func(t *testing.T) {
			result := NewJSONParser().ParseWithResult(t.Context(), "input.json", []byte(test.body))
			if result.Err != nil || result.OutputFormat != "json" || result.File["name"] != "input.json" || result.JSON == nil {
				t.Fatalf("result: %+v", result)
			}
			var got []string
			for _, item := range result.JSON {
				if item["doc_type_kwd"] != "text" {
					t.Fatalf("invalid item %v", item)
				}
				got = append(got, item["text"].(string))
			}
			if !slices.Equal(got, test.want) {
				t.Fatalf("records = %q, want %q", got, test.want)
			}
		})
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if result := NewJSONParser().ParseWithResult(ctx, "input.json", []byte("0")); !errors.Is(result.Err, context.Canceled) {
		t.Fatalf("cancelled: %+v", result)
	}
}
