package service

import (
	"fmt"
	"sort"
	"strings"

	"multirag/internal/tokenizer"
)

// NumTokensFromString counts prompt and history tokens using the shared chat encoder.
func NumTokensFromString(text string) (int, error) {
	if text == "" {
		return 0, nil
	}
	return tokenizer.NumTokensFromString(text), nil
}

// BuildKnowledgePrompt budgets whole source entries with deterministic metadata
// ordering. It returns exactly the chunks the model was allowed to see.
func BuildKnowledgePrompt(chunks []SourcedChunk, maxTokens int) (string, []SourcedChunk, error) {
	return buildKnowledgePrompt(chunks, maxTokens, NumTokensFromString)
}

func buildKnowledgePrompt(chunks []SourcedChunk, maxTokens int, count func(string) (int, error)) (string, []SourcedChunk, error) {
	selected := []SourcedChunk{}
	if maxTokens <= 0 || len(chunks) == 0 {
		return "", selected, nil
	}
	var prompt strings.Builder
	used := 0
	for _, ck := range chunks {
		entry := formatChunkEntry(ck)
		n, err := count(entry)
		if err != nil {
			return "", nil, err
		}
		if n <= 0 {
			return "", nil, fmt.Errorf("invalid knowledge token count")
		}
		if used+n > int(float64(maxTokens)*0.97) {
			break
		}
		used += n
		prompt.WriteString(entry)
		selected = append(selected, ck)
	}
	return prompt.String(), selected, nil
}

func formatChunkEntry(ck SourcedChunk) string {
	var b strings.Builder
	fmt.Fprintf(&b, "ID: %s\n", ck.ID)
	if ck.DocName != "" {
		fmt.Fprintf(&b, "├── Title: %s\n", ck.DocName)
	}
	if ck.URL != "" {
		fmt.Fprintf(&b, "├── URL: %s\n", ck.URL)
	}
	if meta, ok := ck.DocumentMetadata.(map[string]any); ok {
		keys := make([]string, 0, len(meta))
		for k := range meta {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			v := meta[k]
			fmt.Fprintf(&b, "├── %s: %v\n", k, v)
		}
	}
	b.WriteString("└── Content:\n")
	b.WriteString(ck.Content)
	b.WriteString("\n\n")
	return b.String()
}
