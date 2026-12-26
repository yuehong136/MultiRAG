package document

import (
	"bytes"
	"compress/zlib"
	"encoding/binary"
	"fmt"
	"testing"
)

// A two-page PDF 1.5 with both page dictionaries inside an object stream.
func TestEstimatePDFPageCount(t *testing.T) {
	var pdf, objects, xref bytes.Buffer
	pdf.WriteString("%PDF-1.5\n")
	offsets := []int{0, pdf.Len()}
	pdf.WriteString("1 0 obj\n<</Type/Catalog/Pages 2 0 R>>\nendobj\n")
	offsets = append(offsets, pdf.Len())
	pdf.WriteString("2 0 obj\n<</Type/Pages/Count 2/Kids[3 0 R 4 0 R]/MediaBox[0 0 100 100]>>\nendobj\n")
	page := "<</Type/Page/Parent 2 0 R/Resources<<>>>>\n"
	header := fmt.Sprintf("3 0 4 %d ", len(page))
	w := zlib.NewWriter(&objects)
	fmt.Fprint(w, header, page, page)
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	offsets = append(offsets, 0, 0, pdf.Len())
	fmt.Fprintf(&pdf, "5 0 obj\n<</Type/ObjStm/N 2/First %d/Length %d/Filter/FlateDecode>>\nstream\n", len(header), objects.Len())
	pdf.Write(objects.Bytes())
	pdf.WriteString("\nendstream\nendobj\n")
	offsets = append(offsets, pdf.Len())
	for i, off := range offsets {
		kind, gen := byte(1), uint16(0)
		switch i {
		case 0:
			kind, gen = 0, 65535
		case 3, 4:
			kind, off, gen = 2, 5, uint16(i-3)
		}
		xref.WriteByte(kind)
		xref.Write(binary.BigEndian.AppendUint32(nil, uint32(off)))
		xref.Write(binary.BigEndian.AppendUint16(nil, gen))
	}
	fmt.Fprintf(&pdf, "6 0 obj\n<</Type/XRef/Size 7/Root 1 0 R/W[1 4 2]/Length %d>>\nstream\n", xref.Len())
	pdf.Write(xref.Bytes())
	fmt.Fprintf(&pdf, "\nendstream\nendobj\nstartxref\n%d\n%%%%EOF\n", offsets[6])
	if pdfPagePattern.Match(pdf.Bytes()) || estimatePDFPageCount(pdf.Bytes()) != 2 {
		t.Fatal("compressed page count")
	}
	if estimatePDFPageCount([]byte(page)) != 1 || estimatePDFPageCount(nil) != 0 || estimatePDFPageCount([]byte("invalid")) != 0 {
		t.Fatal("plain or missing page count")
	}
}
