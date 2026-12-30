package common

import (
	"encoding/json"
	"errors"
	"io"
	"strings"
)

const MaxDatasetImportBytes = 32 << 20

type DatasetImport struct {
	IndexName       string           `json:"index_name,omitempty"`
	TableNamePrefix string           `json:"table_name,omitempty"`
	KnowledgebaseID string           `json:"knowledgebase_id,omitempty"`
	Chunks          []map[string]any `json:"chunks"`
}

// DecodeDatasetImport accepts the JSON document itself. Paths never reach the server.
func DecodeDatasetImport(reader io.Reader, metadata bool) (DatasetImport, error) {
	var doc DatasetImport
	readerLimit := &io.LimitedReader{R: reader, N: MaxDatasetImportBytes + 1}
	decoder := json.NewDecoder(readerLimit)
	decoder.DisallowUnknownFields()
	if decoder.Decode(&doc) != nil || decoder.Decode(new(any)) != io.EOF || readerLimit.N == 0 || len(doc.Chunks) == 0 {
		return DatasetImport{}, errors.New("invalid or oversized import document")
	}
	if metadata {
		if doc.IndexName != "" || doc.TableNamePrefix != "" || doc.KnowledgebaseID != "" {
			return DatasetImport{}, errors.New("unexpected metadata namespace")
		}
	} else if strings.TrimSpace(doc.KnowledgebaseID) == "" {
		return DatasetImport{}, errors.New("missing dataset")
	}
	seen := make(map[[2]string]bool)
	for _, row := range doc.Chunks {
		kb, _ := row["kb_id"].(string)
		id, _ := row["id"].(string)
		document, _ := row["doc_id"].(string)
		if metadata {
			if fields, ok := row["meta_fields"].(map[string]any); !ok || fields == nil {
				return DatasetImport{}, errors.New("metadata must be an object")
			}
		}
		pair := [2]string{kb, id}
		if strings.TrimSpace(id) == "" || strings.TrimSpace(kb) == "" || seen[pair] || !metadata && (kb != doc.KnowledgebaseID || strings.TrimSpace(document) == "") {
			return DatasetImport{}, errors.New("missing or conflicting row identity")
		}
		seen[pair] = true
	}
	return doc, nil
}
