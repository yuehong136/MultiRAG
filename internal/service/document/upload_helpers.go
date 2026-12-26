package document

import (
	"encoding/hex"

	"github.com/zeebo/xxh3"

	"multirag/internal/ingestion/pipeline"
	"multirag/internal/utility"
)

func selectUploadParser(docType utility.FileType, filename, defaultParser string) string {
	registry, err := pipeline.DefaultRegistry()
	if err != nil {
		return defaultParser
	}
	return registry.DefaultParserID(string(docType), filename, defaultParser)
}

// contentHashHex mirrors Python xxhash.xxh128(blob).hexdigest().
func contentHashHex(blob []byte) string {
	sum := xxh3.Hash128(blob).Bytes()
	return hex.EncodeToString(sum[:])
}
