package parser

import (
	"archive/zip"
	"bytes"
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"
	"unicode/utf8"

	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

func officeFixture(t *testing.T, parts map[string]string) []byte {
	t.Helper()
	var buf bytes.Buffer
	z := zip.NewWriter(&buf)
	for name, content := range parts {
		w, err := z.Create(name)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := w.Write([]byte(content)); err != nil {
			t.Fatal(err)
		}
	}
	if err := z.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}
func extractOfficeFixture(ctx context.Context, filename string, data []byte) (*Result, error) {
	fileParser, err := GetParser(utility.GetFileType(filename))
	if err != nil {
		return nil, err
	}
	result := fileParser.ParseWithResult(ctx, filename, data)
	return result.Office, result.Err
}

func TestBuiltinOfficeExtractionAndConfiguration(t *testing.T) {
	testsupport.NewCase(t)
	cases := []struct {
		file  string
		parts map[string]string
		want  string
	}{
		{"document.DOCX", map[string]string{"word/document.xml": `<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>你好</w:t></w:r><w:r><w:t>世界</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>table cell</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>`}, "你好世界\ntable cell"},
		{"slides.pptx", map[string]string{
			"ppt/presentation.xml":            `<p:presentation xmlns:p="p" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldIdLst><p:sldId id="256" r:id="s2"/><p:sldId id="257" r:id="s1"/></p:sldIdLst></p:presentation>`,
			"ppt/_rels/presentation.xml.rels": `<Relationships><Relationship Id="s1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/><Relationship Id="s2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/></Relationships>`,
			"ppt/slides/slide1.xml":           `<sld><p><t>first file</t></p></sld>`, "ppt/slides/slide2.xml": `<sld><p><t>second file</t></p></sld>`}, "second file\n\nfirst file"},
		{"sheet.xlsx", map[string]string{
			"xl/workbook.xml":            `<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Budget" sheetId="1" r:id="s"/></sheets></workbook>`,
			"xl/_rels/workbook.xml.rels": `<Relationships><Relationship Id="s" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/custom.xml"/></Relationships>`,
			"xl/sharedStrings.xml":       `<sst><si><r><t>Hello </t></r><r><t>world</t></r></si></sst>`,
			"xl/worksheets/custom.xml":   `<worksheet><sheetData><row><c r="B1" t="s"><v>0</v></c><c r="D1" t="inlineStr"><is><t>value</t></is></c><c r="A2"><f>1+1</f><v>2</v></c></row></sheetData></worksheet>`}, "Budget\nB1=Hello world\tD1=value\tA2=2"},
	}
	for _, c := range cases {
		data := officeFixture(t, c.parts)
		result, err := extractOfficeFixture(t.Context(), c.file, data)
		if err != nil || result.Text != c.want || result.Markdown == "" || result.Backend != Builtin {
			t.Fatalf("%s: %#v %v", c.file, result, err)
		}

	}
}
func TestParserFailsClosed(t *testing.T) {
	testsupport.NewCase(t)
	for _, file := range []string{"x.doc", "x.pdf", "x.xls", "x.ppt", "x.unknown"} {
		if result, err := extractOfficeFixture(t.Context(), file, []byte("not office")); err == nil || result != nil {
			t.Fatal(file, result, err)
		}
	}
	if _, err := extractOfficeFixture(t.Context(), "x.pdf", []byte("bytes")); err == nil {
		t.Fatal("invalid PDF accepted")
	}
	for _, data := range [][]byte{nil, []byte("not ZIP"), officeFixture(t, map[string]string{"word/document.xml": "<document>"}), officeFixture(t, map[string]string{"word/document.xml": "<bogus/>"})} {
		if result, err := extractOfficeFixture(t.Context(), "bad.docx", data); err == nil || result != nil {
			t.Fatal("malformed data succeeded", result, err)
		}
	}
	data := officeFixture(t, map[string]string{"word/document.xml": strings.Repeat("x", maxExpandedBytes+1)})
	if _, err := extractOfficeFixture(t.Context(), "bomb.docx", data); err == nil {
		t.Fatal("expanded ZIP limit ignored")
	}
}

func slideFixture(t *testing.T, slide string, count int) []byte {
	t.Helper()
	var ids strings.Builder
	for range count {
		ids.WriteString(`<p:sldId r:id="s"/>`)
	}
	return officeFixture(t, map[string]string{
		"ppt/presentation.xml":            `<p:presentation xmlns:p="p" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldIdLst>` + ids.String() + `</p:sldIdLst></p:presentation>`,
		"ppt/_rels/presentation.xml.rels": `<Relationships><Relationship Id="s" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/shared.xml"/></Relationships>`,
		"ppt/slides/shared.xml":           slide,
	})
}
func TestPPTXRejectsWrongSlideRoot(t *testing.T) {
	testsupport.NewCase(t)
	if result, err := extractOfficeFixture(t.Context(), "bad.pptx", slideFixture(t, `<bogus/>`, 1)); err == nil || result != nil {
		t.Fatal("wrong slide root returned success")
	}
}
func TestOfficeRepeatedPartsHaveCumulativeBudget(t *testing.T) {
	testsupport.NewCase(t)
	cases := []struct {
		name string
		data []byte
	}{
		{"reads.pptx", slideFixture(t, `<sld><!--`+strings.Repeat("x", 1<<20)+`--></sld>`, 65)},
		{"output.pptx", slideFixture(t, `<sld><p><t>`+strings.Repeat("x", 1<<20)+`</t></p></sld>`, 33)},
	}
	var cells strings.Builder
	for range 33 {
		cells.WriteString(`<c t="s"><v>0</v></c>`)
	}
	cases = append(cases, struct {
		name string
		data []byte
	}{"strings.xlsx", officeFixture(t, map[string]string{
		"xl/workbook.xml":            `<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet" r:id="s"/></sheets></workbook>`,
		"xl/_rels/workbook.xml.rels": `<Relationships><Relationship Id="s" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet.xml"/></Relationships>`,
		"xl/worksheets/sheet.xml":    `<worksheet><sheetData><row>` + cells.String() + `</row></sheetData></worksheet>`,
		"xl/sharedStrings.xml":       `<sst><si><t>` + strings.Repeat("x", 1<<20) + `</t></si></sst>`,
	})})
	for _, c := range cases {
		if result, err := extractOfficeFixture(t.Context(), c.name, c.data); err == nil || result != nil {
			t.Errorf("%s amplified output/read returned success", c.name)
		}
	}
	// Repeated references remain legal when their total work is within budget.
	result, err := extractOfficeFixture(t.Context(), "small.pptx", slideFixture(t, `<sld><p><t>hello</t></p></sld>`, 2))
	if err != nil || result.Text != "hello\n\nhello" {
		t.Fatal(result, err)
	}
}

func TestPPTXRejectsTrailingRootAndOutsideText(t *testing.T) {
	testsupport.NewCase(t)
	for _, slide := range []string{`<sld/><bogus><p><t>x</t></p></bogus>`, `<sld/>outside`, `outside<sld/>`} {
		if result, err := extractOfficeFixture(t.Context(), "bad.pptx", slideFixture(t, slide, 1)); err == nil || result != nil {
			t.Errorf("invalid complete slide succeeded: %s", slide)
		}
	}
	result, err := extractOfficeFixture(t.Context(), "valid.pptx", slideFixture(t, " \n<!--before--><p:sld xmlns:p=\"urn:slides\"><p:p><p:t>hello</p:t></p:p></p:sld>\n<!--after-->", 1))
	if err != nil || result.Text != "hello" {
		t.Fatal("valid namespace/comment/whitespace rejected", result, err)
	}
}

func TestOfficePartsRequireSingleRoot(t *testing.T) {
	testsupport.NewCase(t)
	data := officeFixture(t, map[string]string{"word/document.xml": `<document><body/></document><bogus><p><t>x</t></p></bogus>`})
	if result, err := extractOfficeFixture(t.Context(), "bad.docx", data); err == nil || result != nil {
		t.Fatal("second DOCX root accepted")
	}
	data = officeFixture(t, map[string]string{"xl/workbook.xml": " \n" + `<workbook/><bogus/>`})
	if result, err := extractOfficeFixture(t.Context(), "bad.xlsx", data); err == nil || result != nil {
		t.Fatal("second workbook root accepted")
	}
}

func TestOfficeXMLAcceptsLeadingUTF8BOM(t *testing.T) {
	testsupport.NewCase(t)
	bom := "\xef\xbb\xbf"
	cases := []struct {
		name string
		data []byte
		want string
	}{
		{"bom.docx", officeFixture(t, map[string]string{"word/document.xml": bom + `<document><body><p><t>hello</t></p></body></document>`}), "hello"},
		{"bom.pptx", slideFixture(t, bom+`<sld><p><t>hello</t></p></sld>`, 1), "hello"},
		{"bom.xlsx", officeFixture(t, map[string]string{
			"xl/workbook.xml":            bom + `<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet" r:id="s"/></sheets></workbook>`,
			"xl/_rels/workbook.xml.rels": bom + `<Relationships><Relationship Id="s" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet.xml"/></Relationships>`,
			"xl/worksheets/sheet.xml":    bom + `<worksheet><sheetData><row><c r="A1" t="inlineStr"><is><t>hello</t></is></c></row></sheetData></worksheet>`,
		}), "Sheet\nA1=hello"},
	}
	for _, c := range cases {
		result, err := extractOfficeFixture(t.Context(), c.name, c.data)
		if err != nil || result.Text != c.want {
			t.Errorf("%s BOM rejected: %#v %v", c.name, result, err)
		}
	}
	// A BOM after the root is not XML whitespace and remains invalid.
	if result, err := extractOfficeFixture(t.Context(), "outside.pptx", slideFixture(t, `<sld/>`+bom, 1)); err == nil || result != nil {
		t.Fatal("non-leading BOM treated as XML whitespace")
	}
}

func TestTreeParserSelection(t *testing.T) {
	for _, fixture := range []struct {
		path string
		name string
	}{
		{"fixture.MD", "MarkdownParser"},
		{"fixture.html", "HTMLParser"},
		{"fixture.HTM", "HTMLParser"},
	} {
		format := utility.GetFileType(fixture.path)
		fileParser, err := GetParser(format)
		if err != nil || fmt.Sprint(fileParser) != fixture.name {
			t.Fatalf("%s: %v %v", fixture.path, fileParser, err)
		}
	}
}

func TestBoundedUTF8Text(t *testing.T) {
	p := NewTextParser()
	for _, data := range [][]byte{{0xed, 0xa0, 0x80}, {0xf4, 0x90, 0x80, 0x80}, {0xe0, 0x80, 0x80}} {
		if p.ParseWithResult(t.Context(), "file.txt", data).Err == nil {
			t.Errorf("accepted invalid UTF-8 %x", data)
		}
	}
	text := strings.Repeat("测", 10000)
	parsed := p.ParseWithResult(t.Context(), "file.txt", []byte(text))
	var b strings.Builder
	for _, item := range parsed.JSON {
		part := item["text"].(string)
		if len(part) > 8192 || !utf8.ValidString(part) {
			t.Fatal("invalid item length or damaged UTF-8", len(part))
		}
		b.WriteString(part)
	}
	if b.String() != text {
		t.Fatal("text changed during splitting")
	}
}

func TestGetParserReadsContent(t *testing.T) {
	reader, err := GetParser(utility.GetFileType("report.txt"))
	if err != nil {
		t.Fatal(err)
	}
	result := reader.ParseWithResult(t.Context(), "report.txt", []byte("parsed text"))
	if result.Err != nil || len(result.JSON) != 1 || result.JSON[0]["text"] != "parsed text" {
		t.Fatal(result.Err, result.JSON)
	}
	if reader.ParseWithResult(t.Context(), "report.txt", []byte{0xff}).Err == nil {
		t.Fatal("malformed text succeeded")
	}
	if _, err := GetParser(utility.GetFileType("unknown.xyz")); err == nil {
		t.Fatal("unregistered file format succeeded")
	}
}

func TestAllParsersHonorCanceledContextBeforeReading(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	for _, kind := range []utility.FileType{
		utility.FileTypePPTX, utility.FileTypePPT, utility.FileTypeXLSX, utility.FileTypeXLS, utility.FileTypeCSV,
		utility.FileTypeDOCX, utility.FileTypeDOC, utility.FileTypePDF, utility.FileTypeHTML, utility.FileTypeMarkdown,
		utility.FileTypeTXT, utility.FileTypeEPUB, utility.FileTypeJSON, utility.FileTypeEMAIL, utility.FileTypeVISUAL, utility.FileTypeAURAL,
	} {
		t.Run(fmt.Sprint(kind), func(t *testing.T) {
			p, err := GetParser(kind)
			if err != nil {
				t.Fatal(err)
			}
			if r := p.ParseWithResult(ctx, "unreadable", []byte("deliberately invalid")); !errors.Is(r.Err, context.Canceled) || len(r.Markdown) > 0 {
				t.Fatalf("processed input after cancellation: %v", r.Err)
			}
		})
	}
}
