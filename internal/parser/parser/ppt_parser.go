package parser

import "multirag/internal/utility"

type PPTParser struct {
	officeParser
}

func NewPPTParser() *PPTParser {
	return &PPTParser{officeParser{format: utility.FileTypePPT, libType: OfficeOxide, builtin: nil}}
}
