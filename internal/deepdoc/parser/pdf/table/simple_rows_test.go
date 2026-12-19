package table

import "testing"

func TestSimpleRowsToHTML(t *testing.T) {
	if got := SimpleRowsToHTML([][]string{{"a", "<b>"}, {"&"}}); got != "<table><tr><th >a</th><th >&lt;b&gt;</th></tr><tr><td >&amp;</td><td ></td></tr></table>" {
		t.Fatal(got)
	}
}
