package parser

import (
	"encoding/base64"
	"slices"
	"strings"
	"testing"
)

func docxBodyFixture(t *testing.T, body string) []byte {
	t.Helper()
	return officeFixture(t, map[string]string{
		"word/document.xml": `<w:document xmlns:w="w" xmlns:a="a" xmlns:r="r"><w:body>` + body + `</w:body></w:document>`,
		"word/_rels/document.xml.rels": `<Relationships>
        <Relationship Id="fig" Type="office/image" Target="media/figure.png"/>
        <Relationship Id="abs" Target="/word/media/other.jpg"/>
        <Relationship Id="ext" Type="office/image" Target="media/figure.png" TargetMode="External"/>
        <Relationship Id="bad" Target="../outside.png"/>
        <Relationship Id="miss" Target="media/missing.jpg"/>
    </Relationships>`,
		"word/media/figure.png": "one", "word/media/other.jpg": "two", "outside.png": "private",
	})
}

func TestDOCXSectionsPreserveOrderAndMetadata(t *testing.T) {
	p := NewDOCXParser()
	p.libType = Builtin
	data := docxBodyFixture(t, `
 <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Intro</w:t></w:r></w:p>
 <w:p><w:r><w:t>  </w:t></w:r></w:p>
 <w:p><w:r><w:t>A</w:t><w:tab/></w:r><w:r><w:t>B</w:t><w:br/><w:t>C</w:t>
   <a:blip r:embed="fig"/><a:blip r:embed="abs"/><w:t>after</w:t></w:r></w:p>
 <w:tbl><w:tr><w:tc><w:p><w:r><w:t>&lt;A&gt;&amp;B</w:t></w:r></w:p><w:p><w:r><w:t>二</w:t></w:r></w:p></w:tc><w:tc><w:p/></w:tc></w:tr>
 <w:tr><w:tc><w:p><w:r><a:blip r:embed="fig"/></w:r></w:p></w:tc></w:tr></w:tbl>
 <w:tbl/><w:p><w:pPr><w:outlineLvl w:val="1"/></w:pPr><w:r><w:t>Next</w:t></w:r></w:p>
 <w:p><w:r><a:blip r:embed="bad"/><a:blip r:embed="ext"/><a:blip r:embed="miss"/><a:blip r:link="fig"/></w:r></w:p>`)
	p.ConfigureFromSetup(map[string]any{"output_format": "json"})
	res := p.ParseWithResult(t.Context(), "report.docx", data)
	if res.Err != nil || res.OutputFormat != "json" || res.Markdown != "" || res.Office == nil || res.File["name"] != "report.docx" || res.File["backend"] != Builtin {
		t.Fatalf("parse result %+v", res)
	}
	want := []struct{ kind, text, media string }{
		{"text", "Intro", ""}, {"text", "A\tB\nC", ""}, {"image", "", "one"}, {"image", "", "two"}, {"text", "after", ""},
		{"table", "<table><tr><td>&lt;A&gt;&amp;B\n二</td><td></td></tr><tr><td></td></tr></table>", ""},
		{"image", "", "one"}, {"text", "Next", ""},
	}
	if len(res.JSON) != len(want) {
		t.Fatalf("ordered sections: %v", res.JSON)
	}
	for i, w := range want {
		item := res.JSON[i]
		image, _ := item["image"].(string)
		if item["doc_type_kwd"] != w.kind || item["text"] != w.text || image != base64.StdEncoding.EncodeToString([]byte(w.media)) {
			t.Errorf("section %d: %v", i, item)
		}
		heading := i == 0 || i == 7
		if (item["ck_type"] == "heading") != heading || (item["layout_type"] == "title") != heading {
			t.Errorf("heading %d: %v", i, item)
		}
	}
	figures := res.File["figures"].([]map[string]any)
	if len(figures) != 3 || !strings.HasSuffix(figures[0]["context_above"].(string), "B\nC") || !strings.HasPrefix(figures[1]["context_below"].(string), "after") {
		t.Fatalf("figures: %v", figures)
	}
	p.ConfigureFromSetup(map[string]any{"output_format": "json", "flatten_media_to_text": true})
	flat := p.ParseWithResult(t.Context(), "report.docx", data)
	if flat.Err != nil || len(flat.JSON) != len(want) {
		t.Fatalf("flattened: %+v", flat)
	}
	for i, item := range flat.JSON {
		if item["doc_type_kwd"] != "text" || item["text"] != res.JSON[i]["text"] || item["image"] != res.JSON[i]["image"] {
			t.Errorf("flattened %d: %v", i, item)
		}
	}
	p.ConfigureFromSetup(map[string]any{"output_format": "markdown"})
	md := p.ParseWithResult(t.Context(), "report.docx", data)
	if md.Err != nil || md.OutputFormat != "markdown" || len(md.JSON) != 0 || !strings.Contains(md.Markdown, "Intro") || len(md.File["figures"].([]map[string]any)) != 3 {
		t.Fatalf("markdown: %+v", md)
	}
}

func TestDOCXSectionsEmptyInvalidAndLimits(t *testing.T) {
	p := NewDOCXParser()
	p.libType = Builtin
	p.ConfigureFromSetup(map[string]any{"output_format": "JSON"})
	blank := p.ParseWithResult(t.Context(), "empty.docx", docxBodyFixture(t, "<w:p/>"))
	if blank.Err != nil || len(blank.JSON) != 1 || blank.JSON[0]["text"] != "" || blank.JSON[0]["doc_type_kwd"] != "text" {
		t.Fatalf("blank: %+v", blank)
	}
	for _, data := range [][]byte{
		docxBodyFixture(t, "<w:p>"),
		officeFixture(t, map[string]string{"word/document.xml": "<document/>"}),
		officeFixture(t, map[string]string{"word/document.xml": "<document><body/></document>", "word/_rels/document.xml.rels": "<bad>"}),
	} {
		got := p.ParseWithResult(t.Context(), "broken.docx", data)
		if got.Err == nil || len(got.JSON) != 0 || got.OutputFormat != "" {
			t.Errorf("partial invalid document: %+v", got)
		}
	}
	for _, body := range []string{`<p><t>long</t></p>`, `<p><blip embed="fig"/></p>`, `<tbl><tr><tc><p/></tc></tr></tbl>`} {
		a, err := openOfficeArchive(docxBodyFixture(t, body))
		if err != nil {
			t.Fatal(err)
		}
		a.outputRemaining = 3
		if out, err := p.readBody(a, map[string]string{"fig": "word/media/figure.png"}); err == nil || out != nil {
			t.Fatalf("exceeded output budget %q: %+v %v", body, out, err)
		}
	}
}

func TestDOCXListParagraphsAndTextBoxInReadingOrder(t *testing.T) {
	p := NewDOCXParser()
	p.libType = Builtin
	p.ConfigureFromSetup(map[string]any{"output_format": "json"})
	run := func(s string) string { return "<w:r><w:t>" + s + "</w:t></w:r>" }
	para := func(s string) string { return "<w:p>" + run(s) + "</w:p>" }
	number := func(s string) string {
		return "<w:p><w:pPr><w:numPr><w:numId w:val=\"1\"/></w:numPr></w:pPr>" + run(s) + run(" item") + "</w:p>"
	}
	box := func(s string) string {
		return "<w:txbxContent>" + para(s) + para("  ") + para("Line 2") + "</w:txbxContent>"
	}
	data := docxBodyFixture(t, para("Before")+number("First")+number("Second")+number("Third")+
		"<w:p>"+run("Before box")+"<mc:AlternateContent><mc:Choice>"+box("Line 1")+"</mc:Choice><mc:Fallback>"+box("Duplicate")+"</mc:Fallback></mc:AlternateContent>"+run("After box")+"</w:p>"+para("End"))
	result := p.ParseWithResult(t.Context(), "list.docx", data)
	if result.Err != nil {
		t.Fatal(result.Err)
	}
	var texts []string
	for _, item := range result.JSON {
		texts = append(texts, item["text"].(string))
	}
	want := []string{"Before", "First item", "Second item", "Third item", "Before box", "Line 1\nLine 2", "After box", "End"}
	if !slices.Equal(texts, want) {
		t.Fatalf("got %q, want %q", texts, want)
	}
}

func TestDOCXFigureContextStopsAtAdjacentImages(t *testing.T) {
	p := NewDOCXParser()
	p.libType = Builtin
	before := strings.Repeat("甲", 600)
	after := strings.Repeat("乙", 600)
	data := docxBodyFixture(t, `<w:p><w:r><w:t>Previous</w:t></w:r></w:p><w:p><w:r><w:t>`+before+`</w:t></w:r></w:p>
 <w:p><w:r><a:blip r:embed="fig"/><a:blip r:embed="abs"/></w:r></w:p>
 <w:p><w:r><w:t>`+after+`</w:t></w:r></w:p>`)
	for _, format := range []string{"json", "markdown"} {
		p.ConfigureFromSetup(map[string]any{"output_format": format})
		r := p.ParseWithResult(t.Context(), "doc.docx", data)
		if r.Err != nil {
			t.Fatal(r.Err)
		}
		figs := r.File["figures"].([]map[string]any)
		if len(figs) != 2 || figs[0]["context_above"] != strings.Repeat("甲", 512) || figs[0]["context_below"] != "" || figs[1]["context_above"] != "" || figs[1]["context_below"] != strings.Repeat("乙", 512) || figs[0]["marker"] != before || figs[1]["marker"] != before {
			t.Errorf("%s: check adjacent boundaries and 512 character captions", format)
		}
	}
}
