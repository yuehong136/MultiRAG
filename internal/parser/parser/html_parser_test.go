package parser

import (
	"strings"
	"testing"
)

func TestHTMLHeaderFooterRegions(t *testing.T) {
	source := []byte(`<section><header>top</header><div role="navigation banner">mast</div><p>top body</p><header>sub</header><div role="ContentInfo">meta</div><footer>bottom</footer></section>`)
	for _, flag := range []any{false, true, "false"} {
		p := NewHTMLParser()
		p.ConfigureFromSetup(map[string]any{"remove_header_footer": flag})
		result := p.ParseWithResult(t.Context(), "doc.html", source)
		if result.Err != nil || len(result.JSON) != 1 {
			t.Fatalf("flag %v: %#v", flag, result)
		}
		text := strings.Join(strings.Fields(itemText(result.JSON[0])), " ")
		want := "top mast top body sub meta bottom"
		if flag == true {
			want = "top body"
		}
		if text != want {
			t.Errorf("flag %v: got %q, want %q", flag, text, want)
		}
	}
}
