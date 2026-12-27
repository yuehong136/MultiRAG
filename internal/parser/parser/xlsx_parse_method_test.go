package parser

import (
	"archive/zip"
	"bytes"
	"strings"
	"testing"
)

func TestSpreadsheetLocalMethodAliases(t *testing.T) {
	var workbook bytes.Buffer
	archive := zip.NewWriter(&workbook)
	for path, body := range map[string]string{
		"xl/workbook.xml":            `<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="First" r:id="a"/><sheet name="Second" r:id="b"/></sheets></workbook>`,
		"xl/_rels/workbook.xml.rels": `<Relationships><Relationship Id="a" Target="worksheets/a.xml" Type="urn/worksheet"/><Relationship Id="b" Target="worksheets/b.xml" Type="urn/worksheet"/></Relationships>`,
		"xl/worksheets/a.xml":        `<worksheet><sheetData><row><c r="A1" t="inlineStr"><is><t>First title</t></is></c></row><row><c r="A2"><v>11</v></c></row></sheetData></worksheet>`,
		"xl/worksheets/b.xml":        `<worksheet><sheetData><row><c r="A1" t="inlineStr"><is><t>Second title</t></is></c></row><row><c r="A2"><v>22</v></c></row></sheetData></worksheet>`,
	} {
		file, err := archive.Create(path)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = file.Write([]byte(body)); err != nil {
			t.Fatal(err)
		}
	}
	if err := archive.Close(); err != nil {
		t.Fatal(err)
	}
	for _, method := range []string{"DeepDOC", " DeePDoC PaRSer ", "PaddleOCR", "MinerU", "Plain Text", "some-model@somark"} {
		setup := map[string]any{"parse_method": method, "output_format": "html"}
		xlsx := NewXLSXParser()
		xlsx.ConfigureFromSetup(setup)
		sheets := xlsx.ParseWithResult(t.Context(), "two.xlsx", workbook.Bytes())
		if sheets.Err != nil || strings.Count(sheets.HTML, "<table") != 2 || !strings.Contains(sheets.HTML, "First title") || !strings.Contains(sheets.HTML, "Second title") || !strings.Contains(sheets.HTML, ">11<") || !strings.Contains(sheets.HTML, ">22<") {
			t.Fatalf("spreadsheet %q: %s %v", method, sheets.HTML, sheets.Err)
		}
		csv := NewCSVParser()
		csv.ConfigureFromSetup(setup)
		if rows := csv.ParseWithResult(t.Context(), "one.csv", []byte("city,code\nBeijing,10\n")); rows.Err != nil || !strings.Contains(rows.HTML, "Beijing") {
			t.Fatalf("CSV %q: %+v", method, rows)
		}
		xls := NewXLSParser()
		xls.ConfigureFromSetup(setup)
		if row := xls.ParseWithResult(t.Context(), "bad.xls", []byte("invalid")); row.Err == nil || strings.Contains(row.Err.Error(), "unsupported spreadsheet parse method") {
			t.Fatalf("invalid legacy workbook must reach local decoder: %+v", row)
		}
	}
	if normalizeXLSXParseMethod("TCADP Parser") != "tcadp" || normalizeXLSXParseMethod("unknown") != "unknown" {
		t.Fatal("unrelated parse method changed")
	}
}

func TestCSVVariableRowWidthsPreserveCells(t *testing.T) {
	p := NewCSVParser()
	p.ConfigureFromSetup(map[string]any{"parse_method": "PaddleOCR"})
	got := p.ParseWithResult(t.Context(), "data.csv", []byte("a,b\nonly\n1,2,3\n4,\"a,b\"\n"))
	if got.Err != nil {
		t.Fatal(got.Err)
	}
	for _, part := range []string{"<th>a</th><th>b</th>", "<td>only</td>", "<td>1</td><td>2</td><td>3</td>", "<td>4</td><td>a,b</td>"} {
		if !strings.Contains(got.HTML, part) {
			t.Fatalf("lost %q in %s", part, got.HTML)
		}
	}
}
