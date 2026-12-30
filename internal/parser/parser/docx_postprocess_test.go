package parser

import (
	"strings"
	"testing"
)

// Include real section references, a body paragraph identical to the
// header and no drawings. Both the builtin and native paths use this file.
func docxCleanupFixture(t *testing.T) []byte {
	t.Helper()
	const ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
	const rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
	const packageRel = "http://schemas.openxmlformats.org/package/2006/relationships"
	para := func(s string) string { return "<w:p><w:r><w:t>" + s + "</w:t></w:r></w:p>" }
	heading := func(level, text string) string {
		return `<w:p><w:pPr><w:pStyle w:val="Heading` + level + `"/></w:pPr><w:r><w:t>` + text + `</w:t></w:r></w:p>`
	}
	return officeFixture(t, map[string]string{
		"[Content_Types].xml":          `<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/><Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/></Types>`,
		"_rels/.rels":                  `<Relationships xmlns="` + packageRel + `"><Relationship Id="rId1" Type="` + rel + `/officeDocument" Target="word/document.xml"/></Relationships>`,
		"word/_rels/document.xml.rels": `<Relationships xmlns="` + packageRel + `"><Relationship Id="rId1" Type="` + rel + `/header" Target="header1.xml"/><Relationship Id="rId2" Type="` + rel + `/footer" Target="footer1.xml"/></Relationships>`,
		"word/header1.xml":             `<w:hdr xmlns:w="` + ns + `">` + para("top line") + `</w:hdr>`,
		"word/footer1.xml":             `<w:ftr xmlns:w="` + ns + `">` + para("footer-only") + `</w:ftr>`,
		"word/document.xml": `<w:document xmlns:w="` + ns + `" xmlns:r="` + rel + `"><w:body>` +
			para("top line") + heading("1", "Table of Contents") + para("Chapter One .... 1") + para("Chapter Two .... 2") + heading("2", "Chapter One") + para("Body") +
			`<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>List item</w:t></w:r></w:p><w:tbl><w:tr><w:tc>` + para("Cell &amp; more") + `</w:tc></w:tr></w:tbl><w:sectPr><w:headerReference w:type="default" r:id="rId1"/><w:footerReference w:type="default" r:id="rId2"/></w:sectPr></w:body></w:document>`,
	})
}

func checkDOCXCleanup(t *testing.T, p *DOCXParser, backend string) {
	t.Helper()
	data := docxCleanupFixture(t)
	for _, format := range []string{"json", "markdown"} {
		for _, on := range []bool{true, false} {
			p.ConfigureFromSetup(map[string]any{"output_format": format, "remove_header_footer": on, "remove_toc": on})
			r := p.ParseWithResult(t.Context(), "sample.docx", data)
			if r.Err != nil || r.File["backend"] != backend {
				t.Fatalf("%s: %v", format, r.Err)
			}
			text := r.Markdown
			if format == "json" {
				for _, item := range r.JSON {
					text += "\n" + itemText(item)
				}
				if on && (len(r.JSON) < 2 || r.JSON[1]["ck_type"] != "heading" || itemText(r.JSON[1]) != "Chapter One") {
					t.Errorf("heading lost: %#v", r.JSON)
				}
			}
			if (on && (strings.Contains(text, "footer-only") || strings.Count(text, "top line") != 1)) || !strings.Contains(text, "top line") || strings.Contains(text, "Contents") == on || strings.Contains(text, "Chapter Two") == on || !strings.Contains(text, "Chapter One") || !strings.Contains(text, "Body") || !strings.Contains(text, "List item") || !strings.Contains(text, "Cell") {
				t.Errorf("%s %s cleaned=%v: %q", backend, format, on, text)
			}
		}
	}
}

func TestDOCXBuiltinCleanupKeepsRepeatedBody(t *testing.T) {
	p := NewDOCXParser()
	p.libType = Builtin
	checkDOCXCleanup(t, p, Builtin)
}

func TestDOCXMarkdownContentsFallbackKeepsBody(t *testing.T) {
	for source, want := range map[string]string{
		"Intro\n\nContents\nChapter One\nChapter Two\nChapter One\nBody": "Intro\n\nChapter One\nBody",
		"目录\n\n第一章目录\n第二章目录\n第一章正文\n尾声":                                  "第一章正文\n尾声",
		"# Table of Contents\n\n| K | V |\n":                             "| K | V |\n",
		"no list\n\n## Header\n":                                         "no list\n\n## Header\n",
		"Before\n目录":                                                     "Before\n",
	} {
		if got := removeDOCXMarkdownTOC(source); got != want {
			t.Errorf("%q got %q want %q", source, got, want)
		}
	}
}

func TestDOCXTOCSamplesDocumentOutsideMatchingWindow(t *testing.T) {
	const para = "<w:p><w:r><w:t>"
	const end = "</w:t></w:r></w:p>"
	paragraphs := strings.Repeat(para+"Introduction"+end, 20)
	for _, text := range []string{"Contents", "Chapter One", "Chapter Two", "Chapter One", "尾注", "附录"} {
		paragraphs += para + text + end
	}
	file := officeFixture(t, map[string]string{
		"word/document.xml": `<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>` + paragraphs + `</w:body></w:document>`,
	})
	for _, format := range []string{"json", "markdown"} {
		for _, enabled := range []bool{false, true} {
			p := NewDOCXParser()
			p.libType = Builtin
			p.ConfigureFromSetup(map[string]any{"remove_toc": enabled, "output_format": format})
			out := p.ParseWithResult(t.Context(), "report.docx", file)
			if out.Err != nil {
				t.Fatal(out.Err)
			}
			text := out.Markdown
			for _, item := range out.JSON {
				text += itemText(item) + "\n"
			}
			if strings.Contains(text, "Chapter Two") == enabled || strings.Contains(text, "Contents") == enabled || !strings.Contains(text, "Chapter One") || !strings.Contains(text, "附录") {
				t.Errorf("output %s remove_toc=%v: %s", format, enabled, text)
			}
		}
	}
}
