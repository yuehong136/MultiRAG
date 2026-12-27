package parser

import "multirag/internal/utility"

type PPTParser struct {
	slideParser
}

func NewPPTParser() *PPTParser {
	return &PPTParser{slideParser{officeParser: officeParser{format: utility.FileTypePPT, libType: OfficeOxide, builtin: nil}}}
}
