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

package parser

import (
	"context"
	"strings"
	"unicode/utf8"

	"multirag/internal/parser/chunk"
)

const TextParserLibType = "text"

// TextParser is the text&code family parser. It implements the
// structured ParseResultProducer contract directly.
type TextParser struct {
	// maxItemBytes caps each emitted item's text length. The
	// python TxtParser uses similar paragraph-style chunking;
	// 8192 bytes is a conservative ceiling that prevents the
	// downstream chunker from receiving oversized inputs.
	maxItemBytes int
	plainText    bool
}

func NewTextParser() *TextParser { return &TextParser{maxItemBytes: 8192} }

func (p *TextParser) ConfigureFromSetup(setup map[string]any) {
	p.plainText = setup["output_format"] == "text"
}

// ParseWithResult normalizes line endings while preserving separators for downstream processing.
func (p *TextParser) ParseWithResult(ctx context.Context, filename string, data []byte) ParseResult {
	if err := ctx.Err(); err != nil {
		return ParseResult{Err: err}
	}

	if !utf8.Valid(data) {
		return ParseResult{Err: errInvalidUTF8}
	}
	text := chunk.NormalizeTextNewlines(string(data))
	result := ParseResult{
		File: map[string]any{"name": filename, "size": len(data), "encoding": "utf-8"},
	}
	if p.plainText {
		result.OutputFormat, result.Text = "text", text
		return result
	}
	result.OutputFormat = "json"
	result.JSON = textParserItems(text, p.maxItemBytes)
	if result.JSON == nil {
		result.JSON = []map[string]any{{"text": "", "doc_type_kwd": "text"}}
	}
	return result
}

func (p *TextParser) String() string {
	return "TextParser"
}

// errInvalidUTF8 is returned when the input bytes fail UTF-8
// validation. Matches the python TxtParser's behaviour of
// surfacing a clear error rather than emitting replacement bytes.
var errInvalidUTF8 = errInvalidUTF8Sentinel("parser: text input is not valid UTF-8")

type errInvalidUTF8Sentinel string

func (e errInvalidUTF8Sentinel) Error() string { return string(e) }

// Keep all separators for the next chunker, including leading and trailing
// blank lines. A byte cut must not split a UTF-8 code point.
func textParserItems(text string, maxItemBytes int) []map[string]any {
	var items []map[string]any
	for paragraph := range strings.SplitAfterSeq(text, "\n\n") {
		for len(paragraph) > 0 {
			cut := len(paragraph)
			if maxItemBytes > 0 && cut > maxItemBytes {
				cut = strings.LastIndexByte(paragraph[:maxItemBytes], '\n') + 1
				if cut == 0 {
					cut = maxItemBytes
					for cut > 0 && !utf8.RuneStart(paragraph[cut]) {
						cut--
					}
					if cut == 0 {
						_, cut = utf8.DecodeRuneInString(paragraph)
					}
				}
			}
			items = append(items, map[string]any{"text": paragraph[:cut], "doc_type_kwd": "text"})
			paragraph = paragraph[cut:]
		}
	}
	return items
}
