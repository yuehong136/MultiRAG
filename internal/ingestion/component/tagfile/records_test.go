package tagfile

import (
	"reflect"
	"strings"
	"testing"
)

func TestCSVRecordsPhysicalPositionsAndRawPrefix(t *testing.T) {
	source := "\ufeff\r\n\"first\r\nitem\",tag\r\n\r\n\"raw\r\nline\",extra,column\r\nnext,a.b\r\n\r\nlast,end"
	want := []Pair{{Content: "first\nitem", Tags: "tag", RowNum: 1}, {Content: "\"raw\nline\",extra,column\nnext", Tags: "a.b", RowNum: 6}, {Content: "last", Tags: "end", RowNum: 8}}
	if got := Records(source); !reflect.DeepEqual(got, want) {
		t.Fatalf("rows=%#v want %#v", got, want)
	}
}

func TestTabTagsPreserveQuotedFieldsAndLineStarts(t *testing.T) {
	source := "\ufeff\r\n\"a\tb,\r\n\"\"quoted\"\"\"\t\"news,ops.example\"\r\nprefix\r\nsecond\tplain,tag\r\n"
	want := []Pair{{Content: "a\tb,\n\"quoted\"", Tags: "news,ops.example", RowNum: 1}, {Content: "prefix\nsecond", Tags: "plain,tag", RowNum: 3}}
	if got := Records(source); !reflect.DeepEqual(got, want) {
		t.Fatalf("rows=%#v want %#v", got, want)
	}
	if got := Records("\"comma\tcontent\",one\nsecond,two"); len(got) != 2 || got[0].Content != "comma\tcontent" || got[0].Tags != "one" {
		t.Fatalf("quoted tab changed comma CSV: %#v", got)
	}
}

func TestTabTagsPreferUnquotedTabsAndPreservePlainText(t *testing.T) {
	source := "first, part\nsecond, part\nlast\tone,two"
	if got := Records(source); len(got) != 1 || got[0].Content != "first, part\nsecond, part\nlast" || got[0].Tags != "one,two" {
		t.Fatal(got)
	}
	if got := Records("literal \"\talpha\nnext\tbeta"); len(got) != 2 || strings.TrimSpace(got[0].Content) != "literal \"" || got[1].Tags != "beta" {
		t.Fatal(got)
	}
}
