//go:build !cgo || !pdf_native

package document

import (
	"bytes"
	"compress/zlib"
	"io"
	"regexp"
)

var (
	objectStream = regexp.MustCompile(`/Type\s*/ObjStm\b`)
	flateFilter  = regexp.MustCompile(`/Filter\s*/FlateDecode\b`)
)

// Without the native PDF reader, inspect common Flate-encoded object streams.
// Give up on unknown filters or malformed streams instead of scheduling a
// partial page range. The caller sends a single full-range task on failure.
func compressedPDFPageCount(data []byte) int64 {
	if !bytes.HasPrefix(data, []byte("%PDF-")) {
		return 0
	}
	var pages int64
	const maxStreams = 4096
	remaining := int64(32 << 20)
	for i := 0; ; i++ {
		match := objectStream.FindIndex(data)
		if match == nil {
			return pages
		}
		start := bytes.LastIndex(data[:match[0]], []byte("<<"))
		end := bytes.Index(data[match[1]:], []byte(">>"))
		if i >= maxStreams || start < 0 || end < 0 {
			return 0
		}
		end += match[1]
		if !flateFilter.Match(data[start:end]) {
			return 0
		}
		stream := bytes.TrimLeft(data[end+2:], " \t\r\n")
		payload, ok := bytes.CutPrefix(stream, []byte("stream"))
		if !ok {
			return 0
		}
		reader := bytes.NewReader(bytes.TrimLeft(payload, "\r\n"))
		z, err := zlib.NewReader(reader)
		if err != nil {
			return 0
		}
		raw, err := io.ReadAll(io.LimitReader(z, remaining+1))
		z.Close()
		remaining -= int64(len(raw))
		if err != nil || remaining < 0 {
			return 0
		}
		pages += int64(len(pdfPagePattern.FindAll(raw, -1)))
		data = data[len(data)-reader.Len():]
	}
}
