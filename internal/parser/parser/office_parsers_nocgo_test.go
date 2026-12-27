//go:build !cgo || !office_oxide

package parser

import (
	"errors"
	"testing"

	"multirag/internal/utility"
)

func TestOfficeParsers_ParseWithResult_NoCGO(t *testing.T) {
	for _, ft := range []utility.FileType{utility.FileTypeDOCX, utility.FileTypeDOC, utility.FileTypeXLSX, utility.FileTypeXLS, utility.FileTypePPTX, utility.FileTypePPT} {
		t.Run(string(ft), func(t *testing.T) {
			p, err := GetParser(ft)
			if err != nil {
				t.Fatal(err)
			}
			res := p.ParseWithResult(t.Context(), "a."+string(ft), []byte("office"))
			if res.Err == nil || (ft == utility.FileTypeDOC || ft == utility.FileTypePPT || ft == utility.FileTypeXLS) && !errors.Is(res.Err, ErrUnsupported) {
				t.Fatalf("err = %v, want wraps ErrUnsupported", res.Err)
			}
		})
	}
}
