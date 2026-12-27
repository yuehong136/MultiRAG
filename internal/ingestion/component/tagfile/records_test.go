package tagfile

import (
	"reflect"
	"testing"
)

func TestCSVRecordsPhysicalPositionsAndRawPrefix(t *testing.T) {
	source := "\ufeff\r\n\"first\r\nitem\",tag\r\n\r\n\"raw\r\nline\",extra,column\r\nnext,a.b\r\n\r\nlast,end"
	want := []Pair{{Content: "first\nitem", Tags: "tag", RowNum: 1}, {Content: "\"raw\nline\",extra,column\nnext", Tags: "a.b", RowNum: 6}, {Content: "last", Tags: "end", RowNum: 8}}
	if got := Records(source); !reflect.DeepEqual(got, want) {
		t.Fatalf("rows=%#v want %#v", got, want)
	}
}
