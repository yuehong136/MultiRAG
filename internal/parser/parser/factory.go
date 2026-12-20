//
// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.
//

package parser

import (
	"fmt"
	"multirag/internal/utility"
)

// GetParserByID selects the parser family. A semantic chunking strategy does
// not change the physical file type read by the registered local backend.
func GetParserByID(parserID string) (ParseResultProducer, error) {
	switch parserID {
	case "naive", "general", "paper", "book", "presentation", "manual", "laws", "qa", "table", "resume", "picture", "one", "audio", "email", "tag", "knowledge_graph":
		return documentParser{parserID}, nil
	default:
		return nil, fmt.Errorf("unknown parser_id: %s", parserID)
	}
}

type documentParser struct{ parserID string }

func (p documentParser) ParseWithResult(name string, data []byte) ParseResult {
	reader, err := GetParser(utility.GetFileType(name), map[string]string{"lib_type": Builtin})
	if err != nil {
		return ParseResult{Err: fmt.Errorf("%s: %w", p.parserID, err)}
	}
	return reader.ParseWithResult(name, data)
}
