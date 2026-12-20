//go:build !office_oxide

package parser

import "fmt"

// DefaultOfficeBackend selects the parser linked into this build.
const DefaultOfficeBackend = Builtin

func parseOfficeOxide(format string, _ []byte) (*Result, error) {
	return nil, fmt.Errorf("%w: %s requires office_oxide native build", ErrUnsupported, format)
}
