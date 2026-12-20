package parser

import "multirag/internal/utility"

type DOCParser struct {
	officeParser
}

func NewDOCParser(libType string) (*DOCParser, error) {
	p, err := newOfficeParser(utility.FileTypeDOC, libType, nil)
	if err != nil {
		return nil, err
	}
	return &DOCParser{p}, nil
}
