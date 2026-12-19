//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package cli

import (
	"encoding/json"
	"fmt"
	"strconv"
	"strings"

	"multirag/internal/engine/types"
)

// The internal data-store commands have their own dispatch namespace.
// Their HTTP paths remain the paths registered by the native server.

// parseDevInsertCommand parses INSERT command and dispatches to specific handler
func (p *Parser) parseDevInsertCommand() (*Command, error) {
	p.nextToken() // consume INSERT

	// Expect CHUNKS or METADATA
	if p.curToken.Type == TokenChunks {
		return p.parseInsertChunksFromFile()
	}
	if p.curToken.Type == TokenMetadata {
		return p.parseInsertMetadataFromFile()
	}
	return nil, fmt.Errorf("expected CHUNKS or METADATA after INSERT, got %s", p.curToken.Value)
}

// parseInsertChunksFromFile parses: INSERT CHUNKS FROM FILE "file_path"
func (p *Parser) parseInsertChunksFromFile() (*Command, error) {
	p.nextToken() // consume CHUNKS

	// Expect FROM
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM, got %s", p.curToken.Value)
	}
	p.nextToken()

	// Expect FILE
	if p.curToken.Type != TokenFile {
		return nil, fmt.Errorf("expected FILE, got %s", p.curToken.Value)
	}
	p.nextToken()

	// Get file path (quoted string)
	filePath, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("dev_insert_chunks_from_file")
	cmd.Params["file_path"] = filePath

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// parseInsertMetadataFromFile parses: INSERT METADATA FROM FILE "file_path"
func (p *Parser) parseInsertMetadataFromFile() (*Command, error) {
	p.nextToken() // consume METADATA

	// Expect FROM
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM, got %s", p.curToken.Value)
	}
	p.nextToken()

	// Expect FILE
	if p.curToken.Type != TokenFile {
		return nil, fmt.Errorf("expected FILE, got %s", p.curToken.Value)
	}
	p.nextToken()

	// Get file path (quoted string)
	filePath, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}

	cmd := NewCommand("dev_insert_metadata_from_file")
	cmd.Params["file_path"] = filePath

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

func (p *Parser) parseDevGetCommand() (*Command, error) {
	p.nextToken()
	if p.curToken.Type == TokenMetadata {
		return p.parseGetMetadata()
	}
	if p.curToken.Type != TokenChunk {
		return nil, fmt.Errorf("expected CHUNK after GET")
	}
	return p.parseGetChunk()
}

func (p *Parser) parseGetChunk() (*Command, error) {
	cmd, err := p.parseChunkIdentity("dev_get_chunk")
	if err != nil {
		return nil, err
	}
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// parseChunkIdentity consumes CHUNK 'id' OF DOCUMENT 'id' IN DATASET 'reference'.
func (p *Parser) parseChunkIdentity(kind string) (*Command, error) {
	p.nextToken()
	cmd := NewCommand(kind)
	for i, field := range []string{"chunk_id", "doc_id", "dataset_name"} {
		value, err := p.parseQuotedString()
		if err != nil || strings.TrimSpace(value) == "" {
			return nil, fmt.Errorf("non-empty %s required", field)
		}
		cmd.Params[field] = value
		p.nextToken()
		expected := [][]int{{TokenOf, TokenDocument}, {TokenIn, TokenDataset}, {}}[i]
		for _, token := range expected {
			if p.curToken.Type != token {
				return nil, fmt.Errorf("unexpected chunk identity token: %s", p.curToken.Value)
			}
			p.nextToken()
		}
	}
	return cmd, nil
}

func (p *Parser) parseGetMetadata() (*Command, error) {
	p.nextToken()
	for _, token := range []int{TokenOf, TokenDataset} {
		if p.curToken.Type != token {
			return nil, fmt.Errorf("expected OF DATASET after METADATA")
		}
		p.nextToken()
	}
	names := []string{}
	seen := map[string]bool{}
	for p.curToken.Type == TokenQuotedString {
		name, err := p.parseQuotedString()
		if err != nil || strings.TrimSpace(name) == "" || seen[name] {
			return nil, fmt.Errorf("distinct non-empty dataset names required")
		}
		seen[name] = true
		names = append(names, name)
		p.nextToken()
	}
	if len(names) == 0 {
		return nil, fmt.Errorf("dataset names required")
	}
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	cmd := NewCommand("dev_get_metadata")
	cmd.Params["dataset_names"] = names
	return cmd, nil
}

// parseDevUpdateCommand shares the dataset/document/chunk identity with GET.
func (p *Parser) parseDevUpdateCommand() (*Command, error) {
	p.nextToken()
	if p.curToken.Type != TokenChunk {
		return nil, fmt.Errorf("expected CHUNK after UPDATE")
	}
	return p.parseUpdateChunk()
}

func (p *Parser) parseUpdateChunk() (*Command, error) {
	cmd, err := p.parseChunkIdentity("dev_update_chunk")
	if err != nil {
		return nil, err
	}
	if p.curToken.Type != TokenSet {
		return nil, fmt.Errorf("expected SET after document ID")
	}
	p.nextToken()
	body, err := p.parseQuotedString()
	if err != nil {
		return nil, err
	}
	cmd.Params["json_body"] = body
	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// parseDevSetMeta parses: SET METADATA OF DOCUMENT 'doc_id' TO '{"key": "value"}'
func (p *Parser) parseDevSetMeta() (*Command, error) {
	p.nextToken() // consume METADATA

	// Expect OF
	if p.curToken.Type != TokenOf {
		return nil, fmt.Errorf("expected OF after SET METADATA")
	}
	p.nextToken()

	// Expect DOCUMENT
	if p.curToken.Type != TokenDocument {
		return nil, fmt.Errorf("expected DOCUMENT after SET METADATA OF")
	}
	p.nextToken()

	// Parse doc_id
	docID, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected doc_id: %w", err)
	}
	cmd := NewCommand("dev_set_meta")
	cmd.Params["doc_id"] = docID

	p.nextToken()
	// Expect TO
	if p.curToken.Type != TokenTo {
		return nil, fmt.Errorf("expected TO after doc_id")
	}
	p.nextToken()

	// Parse meta JSON
	meta, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected meta JSON: %w", err)
	}
	cmd.Params["meta"] = meta

	p.nextToken()
	// Semicolon is optional
	if p.curToken.Type == TokenSemicolon {
		p.nextToken()
	}

	return cmd, nil
}

func (p *Parser) parseDevDeleteMeta() (*Command, error) {
	p.nextToken()
	for _, expected := range []int{TokenOf, TokenDocument} {
		if p.curToken.Type != expected {
			return nil, fmt.Errorf("expected OF DOCUMENT after DELETE METADATA")
		}
		p.nextToken()
	}
	doc, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(doc) == "" {
		return nil, fmt.Errorf("non-empty document required")
	}
	cmd := NewCommand("dev_delete_meta")
	cmd.Params["doc_id"] = doc
	p.nextToken()
	if p.curToken.Type == TokenKeys {
		p.nextToken()
		encoded, err := p.parseQuotedString()
		if err != nil {
			return nil, err
		}
		var keys []string
		if err := json.Unmarshal([]byte(encoded), &keys); err != nil {
			return nil, err
		}
		if err := types.ValidateMetadataKeys(keys); err != nil {
			return nil, err
		}
		cmd.Params["keys"] = encoded
		p.nextToken()
	}
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}

// parseDevRemoveTags parses: REMOVE TAGS 'tag1', 'tag2' FROM DATASET 'dataset_name';
func (p *Parser) parseDevRemoveTags() (*Command, error) {
	p.nextToken() // consume TAGS

	// Parse first tag
	tag, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected tag: %w", err)
	}
	tags := []string{tag}

	// Parse additional tags separated by commas
	for {
		p.nextToken()
		if p.curToken.Type == TokenComma {
			p.nextToken()
			tag, err := p.parseQuotedString()
			if err != nil {
				return nil, fmt.Errorf("expected tag after comma: %w", err)
			}
			tags = append(tags, tag)
		} else {
			break
		}
	}
	cmd := NewCommand("dev_rm_tags")
	cmd.Params["tags"] = tags

	// Expect FROM
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM after tags")
	}
	p.nextToken()

	// Expect DATASET
	if p.curToken.Type != TokenDataset {
		return nil, fmt.Errorf("expected DATASET after FROM")
	}
	p.nextToken()

	// Parse dataset_name
	datasetName, err := p.parseQuotedString()
	if err != nil {
		return nil, fmt.Errorf("expected dataset_name: %w", err)
	}
	cmd.Params["dataset_name"] = datasetName

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	return cmd, nil
}

// parseDevRemoveChunk parses:
//   - REMOVE CHUNKS 'chunk_id1' 'chunk_id2' FROM DOCUMENT 'doc_id';
//   - REMOVE ALL CHUNKS FROM DOCUMENT 'doc_id';
func (p *Parser) parseDevRemoveChunk() (*Command, error) {
	cmd := NewCommand("dev_remove_chunks")

	// Check if ALL CHUNKS - if we came here from TokenAll case, curToken is already ALL
	if p.curToken.Type == TokenAll {
		p.nextToken() // consume ALL
		if p.curToken.Type != TokenChunks {
			return nil, fmt.Errorf("expected CHUNKS after ALL")
		}
		p.nextToken() // consume CHUNKS
		cmd.Params["delete_all"] = true
	} else {
		// curToken is TokenChunks, consume it first
		p.nextToken()
		// Multiple quoted IDs separated by spaces.
		// Parse first chunk ID
		chunkID, err := p.parseQuotedString()
		if err != nil || strings.TrimSpace(chunkID) == "" {
			return nil, fmt.Errorf("non-empty chunk ID required")
		}
		chunkIDs := []string{chunkID}

		p.nextToken()
		for p.curToken.Type == TokenQuotedString {
			id, err := p.parseQuotedString()
			if err != nil || strings.TrimSpace(id) == "" {
				return nil, fmt.Errorf("non-empty chunk ID required")
			}
			for _, existing := range chunkIDs {
				if existing == id {
					return nil, fmt.Errorf("duplicate chunk ID")
				}
			}
			chunkIDs = append(chunkIDs, id)
			p.nextToken()
		}
		cmd.Params["chunk_ids"] = chunkIDs
	}

	// Expect FROM
	if p.curToken.Type != TokenFrom {
		return nil, fmt.Errorf("expected FROM after chunk(s)")
	}
	p.nextToken()

	// Expect DOCUMENT
	if p.curToken.Type != TokenDocument {
		return nil, fmt.Errorf("expected DOCUMENT after FROM")
	}
	p.nextToken()

	// Parse doc_id
	docID, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(docID) == "" {
		return nil, fmt.Errorf("non-empty document ID required")
	}
	cmd.Params["doc_id"] = docID
	p.nextToken()
	for _, expected := range []int{TokenIn, TokenDataset} {
		if p.curToken.Type != expected {
			return nil, fmt.Errorf("expected IN DATASET after document")
		}
		p.nextToken()
	}
	dataset, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(dataset) == "" {
		return nil, fmt.Errorf("non-empty dataset required")
	}
	cmd.Params["dataset_name"] = dataset
	p.nextToken()

	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	return cmd, nil
}

// Internal CLI for GO
// parseDevDropChunkStore parses: DROP CHUNK STORE FOR DATASET 'name';
func (p *Parser) parseDevDropChunkStore() (*Command, error) {
	p.nextToken() // consume CHUNK STORE
	for _, expected := range []int{TokenFor, TokenDataset} {
		if p.curToken.Type != expected {
			return nil, fmt.Errorf("expected FOR DATASET after CHUNK STORE")
		}
		p.nextToken()
	}

	datasetName, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(datasetName) == "" {
		return nil, fmt.Errorf("expected dataset name, got %s", p.curToken.Value)
	}

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	cmd := NewCommand("dev_drop_chunk_store")
	cmd.Params["dataset_name"] = datasetName
	return cmd, nil
}

// Internal CLI for GO
// parseDevDropMetadataStore parses: DROP METADATA STORE;
func (p *Parser) parseDevDropMetadataStore() (*Command, error) {
	p.nextToken() // consume METADATA

	if p.curToken.Type != TokenStore {
		return nil, fmt.Errorf("expected STORE after METADATA, got %s", p.curToken.Value)
	}
	p.nextToken()

	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	return NewCommand("dev_drop_metadata_store"), nil
}

// parseDevCreateChunkStore parses: CREATE CHUNK STORE FOR DATASET 'name' VECTOR SIZE N;
func (p *Parser) parseDevCreateChunkStore() (*Command, error) {
	p.nextToken() // consume CHUNK STORE
	for _, expected := range []int{TokenFor, TokenDataset} {
		if p.curToken.Type != expected {
			return nil, fmt.Errorf("expected FOR DATASET after CHUNK STORE")
		}
		p.nextToken()
	}

	datasetName, err := p.parseQuotedString()
	if err != nil || strings.TrimSpace(datasetName) == "" {
		return nil, fmt.Errorf("expected dataset name, got %s", p.curToken.Value)
	}

	p.nextToken()
	if p.curToken.Type != TokenVector {
		return nil, fmt.Errorf("expected VECTOR after dataset name, got %s", p.curToken.Value)
	}
	p.nextToken()
	if p.curToken.Type != TokenSize {
		return nil, fmt.Errorf("expected SIZE after VECTOR, got %s", p.curToken.Value)
	}
	p.nextToken()

	if p.curToken.Type != TokenNumber {
		return nil, fmt.Errorf("expected vector size number, got %s", p.curToken.Value)
	}
	vectorSize, err := strconv.Atoi(p.curToken.Value)
	if err != nil || vectorSize <= 0 {
		return nil, fmt.Errorf("invalid vector size: %s", p.curToken.Value)
	}

	p.nextToken()
	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	cmd := NewCommand("dev_create_chunk_store")
	cmd.Params["dataset_name"] = datasetName
	cmd.Params["vector_size"] = vectorSize
	return cmd, nil
}

// Internal CLI for GO
// parseDevCreateMetadataStore parses: CREATE METADATA STORE;
func (p *Parser) parseDevCreateMetadataStore() (*Command, error) {
	p.nextToken() // consume METADATA

	if p.curToken.Type != TokenStore {
		return nil, fmt.Errorf("expected STORE after METADATA, got %s", p.curToken.Value)
	}
	p.nextToken()

	if err := p.finishDatasetCommand(); err != nil {
		return nil, err
	}

	return NewCommand("dev_create_metadata_store"), nil
}
