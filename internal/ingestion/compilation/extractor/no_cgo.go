//go:build !cgo

package extractor

import "errors"

// ErrNoCGO distinguishes unavailable neural inference from an empty result.
// Precomputed dependency trees and text relation matching remain usable.
var ErrNoCGO = errors.New("extractor: native spaCy inference requires cgo")

func (e *Extractor) Extract(text string, extractRelations bool) (*ExtractionResult, error) {
	return nil, ErrNoCGO
}
func (e *Extractor) ExtractEntities(text string) ([]Entity, error)   { return nil, ErrNoCGO }
func RunParser(nerDir, parserDir, tokensJSON string) (string, error) { return "", ErrNoCGO }
func RunTagger(nerDir, taggerDir, tokensJSON string) (string, error) { return "", ErrNoCGO }
func ParseTokensWithParser(nerDir, parserDir string, tokens []string) ([]DepTokenC, error) {
	return nil, ErrNoCGO
}
