//go:build !cgo || !office_oxide

package docx

import "errors"

// Extraction requires the native library. The default build still supports the
// separate, built-in OOXML reader in the local ingestion CLI.
func ExtractRawBlocks(_ []byte) ([]RawBlock, error) {
	return nil, errors.New("DOCX extraction requires cgo and the office_oxide build tag")
}
