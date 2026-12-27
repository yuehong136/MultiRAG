package parser

import (
	"testing"

	deepdoctype "multirag/internal/deepdoc/parser/pdf/type"
)

func makePDFSection(text, layout string, page int, left, right, top, bottom float64) deepdoctype.Section {
	return deepdoctype.Section{
		Text:       text,
		LayoutType: layout,
		Positions: []deepdoctype.Position{{
			PageNumbers: []int{page},
			Left:        left,
			Right:       right,
			Top:         top,
			Bottom:      bottom,
		}},
	}
}

func TestApplyPDFPostProcess_NormalizesLayoutTypes(t *testing.T) {
	result := &deepdoctype.ParseResult{
		Sections: []deepdoctype.Section{
			{Text: "a", LayoutType: ""},
			{Text: "b", LayoutType: "  "},
			{Text: "c", LayoutType: "table"},
			{Text: "d", LayoutType: "  figure  "},
		},
	}
	applyPDFPostProcess(result, pdfPostProcessOptions{})
	want := []string{"text", "text", "table", "figure"}
	for i, s := range result.Sections {
		if s.LayoutType != want[i] {
			t.Fatalf("Sections[%d].LayoutType = %q, want %q", i, s.LayoutType, want[i])
		}
	}
}

func TestApplyPDFPostProcess_AssignsDocTypeKeywords(t *testing.T) {
	result := &deepdoctype.ParseResult{
		Sections: []deepdoctype.Section{
			{Text: "a", LayoutType: "table"},
			{Text: "b", LayoutType: "figure"},
			{Text: "c", LayoutType: "text"},
			{Text: "d", LayoutType: "", Image: "abc"},
		},
	}
	applyPDFPostProcess(result, pdfPostProcessOptions{})
	// doc_type_kwd is derived from layout type only. A pre-set Image no
	// longer reclassifies a section as "image" — cropping happens lazily
	// at markdown serialization / chunk time (see pdf_parser_common.go).
	want := []string{"table", "image", "text", "text"}
	for i, s := range result.Sections {
		if s.DocTypeKwd != want[i] {
			t.Fatalf("Sections[%d].DocTypeKwd = %q, want %q", i, s.DocTypeKwd, want[i])
		}
	}
}

func TestApplyPDFPostProcess_FlattenMediaKeepsImagesButMarksText(t *testing.T) {
	result := &deepdoctype.ParseResult{
		Sections: []deepdoctype.Section{
			{Text: "a", LayoutType: "figure", Image: "abc"},
			{Text: "b", LayoutType: "table"},
		},
	}
	applyPDFPostProcess(result, pdfPostProcessOptions{flattenMediaToText: true})
	for i, s := range result.Sections {
		if s.DocTypeKwd != "text" {
			t.Fatalf("Sections[%d].DocTypeKwd = %q, want text", i, s.DocTypeKwd)
		}
	}
	if got, want := result.Sections[0].Image, "abc"; got != want {
		t.Fatalf("Sections[0].Image = %q, want %q", got, want)
	}
}

func TestApplyPDFPostProcess_HeaderFooterFilteringIsOptional(t *testing.T) {
	result := &deepdoctype.ParseResult{
		Sections: []deepdoctype.Section{
			{Text: "header", LayoutType: "header"},
			{Text: "body", LayoutType: "text"},
		},
	}
	applyPDFPostProcess(result, pdfPostProcessOptions{})
	if len(result.Sections) != 2 {
		t.Fatalf("len(Sections) = %d, want 2 when removeHeaderFooter is false", len(result.Sections))
	}

	applyPDFPostProcess(result, pdfPostProcessOptions{removeHeaderFooter: true})
	if len(result.Sections) != 1 {
		t.Fatalf("len(Sections) = %d, want 1 when removeHeaderFooter is true", len(result.Sections))
	}
	if got, want := result.Sections[0].Text, "body"; got != want {
		t.Fatalf("remaining section = %q, want %q", got, want)
	}
}

func TestApplyPDFPostProcess_RemoveTOCByOutlines(t *testing.T) {
	result := &deepdoctype.ParseResult{
		Sections: []deepdoctype.Section{
			makePDFSection("目录", "text", 1, 50, 550, 100, 120),
			makePDFSection("章节列表", "text", 2, 50, 550, 120, 140),
			makePDFSection("正文", "text", 3, 50, 550, 100, 120),
		},
		Outlines: []deepdoctype.Outline{
			{Title: "目录", Level: 0, PageNumber: 1},
			{Title: "第一章", Level: 0, PageNumber: 3},
		},
	}
	applyPDFPostProcess(result, pdfPostProcessOptions{removeTOC: true})
	if len(result.Sections) != 1 {
		t.Fatalf("len(Sections) = %d, want 1", len(result.Sections))
	}
	if got, want := result.Sections[0].Text, "正文"; got != want {
		t.Fatalf("remaining section = %q, want %q", got, want)
	}
}

func TestApplyPDFPostProcess_ReordersMultiColumnText(t *testing.T) {
	cases := []struct {
		name      string
		pageWidth float64
		zoom      float64
	}{
		{name: "unit zoom", pageWidth: 600, zoom: 1},
		{name: "pre-normalized width", pageWidth: 200, zoom: 3},
	}
	for _, tc := range cases {
		result := &deepdoctype.ParseResult{
			Sections: []deepdoctype.Section{
				makePDFSection("right", "text", 0, 100, 166, 100, 120),
				makePDFSection("left", "text", 0, 10, 76, 100, 120),
			},
		}
		applyPDFPostProcess(result, pdfPostProcessOptions{pageWidth: tc.pageWidth, zoom: tc.zoom, enableMultiColumn: true})
		if got, want := result.Sections[0].Text, "left"; got != want {
			t.Fatalf("%s: Sections[0].Text = %q, want %q", tc.name, got, want)
		}
	}
}

func TestApplyPDFPostProcessTOCWithoutPageOneOutline(t *testing.T) {
	for _, test := range []struct {
		name     string
		outlines []deepdoctype.Outline
		texts    []string
		pages    []int
		want     []string
	}{
		{"no outlines", nil, []string{"封面", "目录", "", "第一讲 1", "第二讲 2", "第一讲 正文", "内容"}, []int{1, 1, 1, 1, 1, 2, 2}, []string{"封面", "第一讲 正文", "内容"}},
		{"starts later", []deepdoctype.Outline{{Title: "Intro", PageNumber: 3}}, []string{"Cover", "Table of Contents", "Intro 3", "Intro text", "Contents", "Keep me"}, []int{1, 2, 2, 3, 3, 3}, []string{"Cover", "Intro text", "Contents", "Keep me"}},
		{"page one outline", []deepdoctype.Outline{{Title: "Intro", PageNumber: 1}}, []string{"Contents", "Contents are listed here"}, []int{1, 2}, []string{"Contents", "Contents are listed here"}},
		{"trailing blanks", nil, []string{"Body", "目录", "  "}, []int{1, 2, 2}, []string{"Body"}},
	} {
		t.Run(test.name, func(t *testing.T) {
			result := &deepdoctype.ParseResult{Outlines: test.outlines}
			for i, text := range test.texts {
				result.Sections = append(result.Sections, makePDFSection(text, "text", test.pages[i], 1, 2, 3, 4))
			}
			applyPDFPostProcess(result, pdfPostProcessOptions{removeTOC: true})
			if len(result.Sections) != len(test.want) {
				t.Fatalf("got sections %+v", result.Sections)
			}
			for i, text := range test.want {
				if result.Sections[i].Text != text || len(result.Sections[i].Positions) != 1 {
					t.Fatalf("lost page or content: %+v", result.Sections[i])
				}
			}
		})
	}
}

func TestPDFStableReadingOrder(t *testing.T) {
	source := &deepdoctype.ParseResult{Sections: []deepdoctype.Section{
		makePDFSection("four", "text", 4, 0, 5, 0, 1),
		makePDFSection("last", "text", 1, 1, 5, 4, 6),
		makePDFSection("right", "text", 1, 9, 12, 1, 2),
		makePDFSection("left A", "text", 1, 1, 5, 1, 2),
		makePDFSection("left B", "text", 1, 1, 5, 1, 2),
	}}
	applyPDFPostProcess(source, pdfPostProcessOptions{})
	for i, name := range []string{"left A", "left B", "right", "last", "four"} {
		if got := source.Sections[i].Text; got != name {
			t.Fatalf("index %d = %q, want %q", i, got, name)
		}
	}
}
