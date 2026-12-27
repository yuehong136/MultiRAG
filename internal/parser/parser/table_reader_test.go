package parser

import (
	"archive/zip"
	"bytes"
	"fmt"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/utility"
)

func tableWorkbook(t *testing.T, sheets ...string) []byte {
	t.Helper()
	var data bytes.Buffer
	z := zip.NewWriter(&data)
	put := func(name, content string) {
		file, err := z.Create(name)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = file.Write([]byte(content)); err != nil {
			t.Fatal(err)
		}
	}
	var book, rels strings.Builder
	book.WriteString(`<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>`)
	rels.WriteString("<Relationships>")
	for i, rows := range sheets {
		fmt.Fprintf(&book, `<sheet name="sheet%d" r:id="id%d"/>`, i, i)
		fmt.Fprintf(&rels, `<Relationship Id="id%d" Target="worksheets/sheet%d.xml" Type="urn/worksheet"/>`, i, i)
		put(fmt.Sprintf("xl/worksheets/sheet%d.xml", i), "<worksheet><sheetData>"+rows+"</sheetData></worksheet>")
	}
	put("xl/workbook.xml", book.String()+"</sheets></workbook>")
	put("xl/_rels/workbook.xml.rels", rels.String()+"</Relationships>")
	put("xl/sharedStrings.xml", `<sst><si><t>code</t></si><si><r><t>00</t></r><r><t>1</t></r></si></sst>`)
	if err := z.Close(); err != nil {
		t.Fatal(err)
	}
	return data.Bytes()
}

func TestTableReaderXLSXTypedCells(t *testing.T) {
	workbook := tableWorkbook(t, "", `
	<row r="3">
		<c r="A3" t="s"><v>0</v></c><c r="C3" t="str"><v>code</v></c>
		<c r="D3" t="inlineStr"><is><t>code_2</t></is></c>
	</row>
	<row r="5">
		<c r="A5" t="s"><v>1</v></c><c r="B5" t="b"><v>0</v></c>
		<c r="C5" t="n"><v>0</v></c><c r="D5"><f>2+1.25</f><v>3.25</v></c>
	</row>
	<row r="6"><c r="A6" t="e"><v>#N/A</v></c><c r="B6"><f>2+2</f></c></row>
	<row r="7"><c r="C7" t="str"><v>private</v></c></row>`,
		`<row><c t="str"><v>other</v></c></row><row><c t="b"><v>1</v></c></row>`)
	parser, err := GetParser(utility.FileTypeXLSX)
	if err != nil {
		t.Fatal(err)
	}
	parser.(*XLSXParser).ConfigureFromSetup(map[string]any{"output_format": "json", "parse_method": "DeepDOC", "column_mode": "auto", "column_roles": map[string]any{"code": "indexing", "code_3": "metadata"}})
	result := parser.ParseWithResult(t.Context(), "source.xlsx", workbook)
	want := []map[string]any{
		{"text": "- code: 001\n- Column_2: false\n- code_2: 3.25", "doc_type_kwd": "text", "chunk_data": map[string]any{"Column_2": false, "code_3": int64(0), "code_2": 3.25}, "__table_row_key__": "1:4"},
		{"text": "Row 6", "doc_type_kwd": "text", "chunk_data": map[string]any{"code_3": "private"}, "__table_row_key__": "1:6"},
		{"text": "- other: true", "doc_type_kwd": "text", "chunk_data": map[string]any{"other": true}, "__table_row_key__": "2:1"},
	}
	if result.Err != nil || result.OutputFormat != "json" || !reflect.DeepEqual(result.JSON, want) || result.HTML != "" || result.Markdown != "" {
		t.Fatalf("structured XLSX: %#v, %v", result.JSON, result.Err)
	}
}

func TestTableReaderXLSXSparseBounds(t *testing.T) {
	p := NewXLSXParser()
	p.ConfigureFromSetup(map[string]any{"output_format": "json", "column_mode": "manual"})
	ok := p.ParseWithResult(t.Context(), "edge.xlsx", tableWorkbook(t, `<row><c r="XFD1" t="str"><v>edge</v></c></row><row r="1048576"><c r="XFD1048576"><v>2</v></c></row>`))
	if ok.Err != nil || len(ok.JSON) != 1 || ok.JSON[0]["__table_row_key__"] != "0:1048575" || ok.JSON[0]["text"] != "- edge: 2" {
		t.Fatalf("final legal cell = %#v, %v", ok.JSON, ok.Err)
	}
	for _, invalid := range []string{
		`<row r="1048577"/>`,
		`<row><c r="XFE1"/></row>`,
		`<row r="2"><c r="A3"/></row>`,
		`<row r="2"><c r="A2"/><c r="A2"/></row>`,
		`<row r="2"><c r="A2" t="s"><v>12</v></c></row>`,
	} {
		got := p.ParseWithResult(t.Context(), "invalid.xlsx", tableWorkbook(t, `<row><c t="str"><v>header</v></c></row>`+invalid))
		if got.Err == nil || len(got.JSON) != 0 {
			t.Fatalf("unexpected result for %s: %+v", invalid, got)
		}
	}
	remaining := 5
	_, err := xlsxTableRows([]xlsxRow{{Cells: []xlsxCell{{Ref: "C1"}}}, {Cells: []xlsxCell{{Ref: "C2"}}}}, nil, 0, nil, &remaining)
	if err == nil {
		t.Fatal("wide sparse rows escaped their aggregate allocation limit")
	}
}

func TestTableReaderDelimitedPositions(t *testing.T) {
	for _, name := range []string{"sample.csv", "sample.TSV"} {
		p := NewCSVParser()
		p.ConfigureFromSetup(map[string]any{"output_format": "json", "column_mode": "manual", "column_roles": map[string]string{"private": "metadata"}})
		body := "\uFEFF\ncode,private\r\n\r\n001,\"two\nlines\"\r\n001,other\r\n"
		sep := ","
		if strings.HasSuffix(name, ".TSV") {
			sep = "\t"
			body = strings.ReplaceAll(body, ",", sep)
		}
		r := p.ParseWithResult(t.Context(), name, []byte(body))
		if r.Err != nil || r.OutputFormat != "json" || len(r.JSON) != 2 || r.JSON[0]["__table_row_key__"] != "0:3" || r.JSON[1]["__table_row_key__"] != "0:5" || r.JSON[0]["text"] != "- code: 001" || !reflect.DeepEqual(r.JSON[0]["chunk_data"], map[string]any{"code": "001", "private": "two\nlines"}) {
			t.Fatalf("delimited rows: %#v, %v", r.JSON, r.Err)
		}
		if invalid := p.ParseWithResult(t.Context(), name, []byte(strings.Repeat(sep, maxTableColumns))); invalid.Err == nil {
			t.Fatal("accepted excessive column span")
		}
	}
}

func TestTableReaderPreservesOrdinaryAndExternalModes(t *testing.T) {
	p := NewCSVParser()
	p.ConfigureFromSetup(map[string]any{"output_format": "json", "column_mode": "auto"})
	for _, setup := range []map[string]any{{"output_format": "json"}, {"output_format": "html", "column_mode": "manual"}} {
		p.ConfigureFromSetup(setup)
		got := p.ParseWithResult(t.Context(), "source.csv", []byte("a\nb"))
		if got.Err != nil || got.OutputFormat != "html" || len(got.JSON) != 0 || !strings.Contains(got.HTML, "<td>b</td>") {
			t.Fatalf("unexpected generic CSV: %+v", got)
		}
	}
	p.ConfigureFromSetup(map[string]any{"output_format": "json", "column_mode": "auto", "parse_method": "TCADP parser"})
	if got := p.ParseWithResult(t.Context(), "source.csv", []byte("a\nb")); got.Err == nil || len(got.JSON) != 0 {
		t.Fatalf("TCADP unexpectedly used local projection: %+v", got)
	}
}
