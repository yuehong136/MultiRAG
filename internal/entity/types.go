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

package entity

import "strings"

// ModelType represents the type of model as a bitmask, matching Python's
// ModelTypeBinary enum (common/constants.py).
// Bit flags (LSB->MSB): 1=chat, 2=embedding, 4=asr, 8=vision, 16=rerank, 32=tts, 64=ocr.
// A model can belong to multiple types simultaneously.
type ModelType int

const (
	// ModelTypeChat chat model (1 << 0)
	ModelTypeChat ModelType = 1 << iota
	// ModelTypeEmbedding embedding model (1 << 1)
	ModelTypeEmbedding
	// ModelTypeSpeech2Text speech to text model (1 << 2)
	ModelTypeSpeech2Text
	// ModelTypeImage2Text image to text model (1 << 3)
	ModelTypeImage2Text
	// ModelTypeRerank rerank model (1 << 4)
	ModelTypeRerank
	// ModelTypeTTS text to speech model (1 << 5)
	ModelTypeTTS
	// ModelTypeOCR optical character recognition model (1 << 6)
	ModelTypeOCR
	// Go provider-specific document parsers use a separate capability.
	ModelTypeDocumentParse
	ModelTypeImageGeneration ModelType = 1 << 16
	ModelTypeVideoGeneration ModelType = 1 << 17
)

// Has returns true if the bitmask contains the given model type.
func (mt ModelType) Has(target ModelType) bool {
	return int(mt)&int(target) != 0
}

// String preserves persisted capability names used by numeric bindings.
func (mt ModelType) String() string {
	return strings.Join(mt.StoredNames(), ",")
}

// StoredNames returns the identifiers used by instance metadata and its editor.
func (mt ModelType) StoredNames() []string {
	return mt.names("speech2text", "image2text")
}

// HumanReadable returns provider catalog labels for the public inventory.
func (mt ModelType) HumanReadable() []string {
	return mt.names("asr", "vision")
}

func (mt ModelType) names(asr, vision string) []string {
	if mt == 0 {
		return nil
	}
	parts := make([]string, 0, 4)
	if mt.Has(ModelTypeChat) {
		parts = append(parts, "chat")
	}
	if mt.Has(ModelTypeEmbedding) {
		parts = append(parts, "embedding")
	}
	if mt.Has(ModelTypeSpeech2Text) {
		parts = append(parts, asr)
	}
	if mt.Has(ModelTypeImage2Text) {
		parts = append(parts, vision)
	}
	if mt.Has(ModelTypeRerank) {
		parts = append(parts, "rerank")
	}
	if mt.Has(ModelTypeTTS) {
		parts = append(parts, "tts")
	}
	if mt.Has(ModelTypeOCR) {
		parts = append(parts, "ocr")
	}
	if mt.Has(ModelTypeDocumentParse) {
		parts = append(parts, "doc_parse")
	}
	if mt.Has(ModelTypeImageGeneration) {
		parts = append(parts, "image_generation")
	}
	if mt.Has(ModelTypeVideoGeneration) {
		parts = append(parts, "video_generation")
	}
	return parts
}

// ModelTypeFromString converts a string to a ModelType.
func ModelTypeFromString(s string) ModelType {
	switch s {
	case "chat":
		return ModelTypeChat
	case "embedding":
		return ModelTypeEmbedding
	case "speech2text", "asr":
		return ModelTypeSpeech2Text
	case "image2text", "vision":
		return ModelTypeImage2Text
	case "rerank":
		return ModelTypeRerank
	case "tts":
		return ModelTypeTTS
	case "doc_parse":
		return ModelTypeDocumentParse
	case "image_generation":
		return ModelTypeImageGeneration
	case "video_generation":
		return ModelTypeVideoGeneration
	case "ocr":
		return ModelTypeOCR
	default:
		return 0
	}
}

// ModelTypeFromStrings converts multiple strings to a combined bitmask ModelType.
// This matches Python's calculate_model_type() which ORs together multiple type values.
func ModelTypeFromStrings(types []string) ModelType {
	var result ModelType
	for _, t := range types {
		result |= ModelTypeFromString(t)
	}
	return result
}
