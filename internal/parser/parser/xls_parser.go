package parser

import "multirag/internal/utility"

type XLSParser struct {
	officeParser
}

func NewXLSParser() *XLSParser {
	return &XLSParser{officeParser{format: utility.FileTypeXLS, libType: OfficeOxide, builtin: nil}}
}
