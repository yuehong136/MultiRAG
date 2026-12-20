package parser

import "multirag/internal/utility"

type XLSParser struct {
	officeParser
}

func NewXLSParser(libType string) (*XLSParser, error) {
	p, err := newOfficeParser(utility.FileTypeXLS, libType, nil)
	if err != nil {
		return nil, err
	}
	return &XLSParser{p}, nil
}
