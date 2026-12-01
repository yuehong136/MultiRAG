package parser

import "multirag/internal/utility"

type PPTParser struct {
	officeParser
}

func NewPPTParser(libType string) (*PPTParser, error) {
	p, err := newOfficeParser(utility.FileTypePPT, libType, nil)
	if err != nil {
		return nil, err
	}
	return &PPTParser{p}, nil
}
