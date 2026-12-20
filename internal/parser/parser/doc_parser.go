package parser

import "multirag/internal/utility"

type DOCParser struct {
	officeParser
}

func NewDOCParser() *DOCParser {
	return &DOCParser{officeParser{format: utility.FileTypeDOC, libType: OfficeOxide, builtin: nil}}
}
