package service

import (
	"errors"
	"strings"
)

// SelectDatasetParser resolves the mode before validating either selector. A
// form may post both fields when it switches between a builtin and a canvas.
func SelectDatasetParser(mode *int, parser, canvas *string) (*string, *string, error) {
	if mode == nil {
		if parser != nil || canvas != nil {
			return nil, nil, errors.New("parse_type is required when selecting a parser")
		}
		return nil, nil, nil
	}
	switch *mode {
	case 1:
		if parser == nil || strings.TrimSpace(*parser) == "" {
			return nil, nil, errors.New("parser_id is required for a builtin parser")
		}
		return parser, nil, nil
	case 2:
		if canvas == nil || strings.TrimSpace(*canvas) == "" {
			return nil, nil, errors.New("pipeline_id is required for a canvas")
		}
		return nil, canvas, nil
	default:
		return nil, nil, errors.New("parse_type must be 1 or 2")
	}
}
