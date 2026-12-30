package structure

import (
	"context"
	"fmt"
	"maps"
	"regexp"
	"strconv"
	"strings"

	base "multirag/internal/common"
	"multirag/internal/ingestion/component/knowledge_compiler/common"
)

var candidateRange = regexp.MustCompile("(?i)^t([0-9]{1,10})\\s*-\\s*t([0-9]{1,10})$")

func addressList(raw any) []string {
	var result []string
	switch value := raw.(type) {
	case string:
		return []string{value}
	case []string:
		return value
	case []any:
		for _, entry := range value {
			if text, ok := entry.(string); ok {
				result = append(result, text)
			}
		}
	}
	return result
}

func rewriteAddresses(items []map[string]any, aliases map[string][]string) {
	for _, item := range items {
		ids := []string{}
		seen := make(map[string]bool)
		for _, key := range addressList(item["source_chunk_ids"]) {
			for _, id := range aliases[strings.TrimSpace(key)] {
				if !seen[id] {
					ids = append(ids, id)
					seen[id] = true
				}
			}
		}
		item["source_chunk_ids"] = ids
	}
}

// Short ranges are expanded over the bounded source batch, never the model's
// requested size. The caller owns all text and metadata, including literal
// strings that resemble prompt delimiters.
func groupSources(raw any, batch []common.Chunk, docID string) ([]common.Chunk, map[string][]string) {
	claims := make(map[string]int)
	labels := make(map[int]string)
	entries, _ := raw.([]any)
	for i, entry := range entries {
		group, ok := entry.(map[string]any)
		if !ok {
			continue
		}
		if label, ok := group["id"].(string); ok {
			labels[i] = strings.TrimSpace(label)
		}
		for _, value := range addressList(group["source_chunk_ids"]) {
			value = strings.TrimSpace(value)
			if match := candidateRange.FindStringSubmatch(value); len(match) > 0 {
				start, _ := strconv.Atoi(match[1])
				end, _ := strconv.Atoi(match[2])
				for _, source := range batch {
					ordinal := source.Ordinal + 1
					if _, used := claims[source.ID]; !used && ordinal >= min(start, end) && ordinal <= max(start, end) {
						claims[source.ID] = i
					}
				}
			} else if _, used := claims[value]; !used {
				claims[value] = i
			}
		}
	}
	// Non-contiguous results become separate spans in input order. A table,
	// code fence or position-bound passage is always an indivisible span.
	aliases := map[string][]string{}
	seen := map[string]int{}
	groups := make([]common.Chunk, 0, len(batch))
	for i := 0; i < len(batch); {
		source := batch[i]
		owner, claimed := claims[source.ID]
		end := i + 1
		texts := []string{common.FirstNonEmpty(source.Text, source.Content)}
		for end < len(batch) && claimed && !source.Atomic && !batch[end].Atomic && batch[end].Ordinal == batch[end-1].Ordinal+1 {
			if next, ok := claims[batch[end].ID]; !ok || next != owner {
				break
			}
			texts = append(texts, common.FirstNonEmpty(batch[end].Text, batch[end].Content))
			end++
		}
		text := strings.Join(texts, "\n\n")
		metadata := maps.Clone(source.Meta)
		if metadata == nil {
			metadata = map[string]any{}
		}
		identity := text
		if key, ok := metadata["__table_row_key__"].(string); ok && key != "" {
			identity = "\x00table:" + key + "\x00" + text
		}
		id := base.ChunkID(docID, identity)
		for key := range metadata {
			if strings.HasPrefix(key, "q_") && strings.HasSuffix(key, "_vec") {
				delete(metadata, key)
			}
		}
		for _, key := range []string{"vector", "content_with_weight", "content_ltks", "content_sm_ltks", "questions", "summary"} {
			delete(metadata, key)
		}
		metadata["id"], metadata["text"], metadata["doc_id"] = id, text, docID
		groups = append(groups, common.Chunk{ID: id, Text: text, Meta: metadata, Ordinal: source.Ordinal})
		label := labels[owner]
		if prior, exists := seen[label]; claimed && label != "" && (!exists || prior == owner) {
			seen[label] = owner
			aliases[label] = append(aliases[label], id)
		}
		i = end
	}
	return groups, aliases
}

func groupingRules(config map[string]any, language string) string {
	return "## Semantic grouping:\nGroup adjacent input passages in source order. Use each passage exactly once. Use t1-t3 to abbreviate consecutive IDs. Keep tables, figures and code intact. Only return grouping metadata, never rewrite the source.\n" + common.Localize(config["rechunk_rules"], language)
}

// A mind map uses its own hierarchical generator. Request only boundaries
// here, then pass the resulting source rows to the existing generator.
func GroupForMindmap(ctx context.Context, deps common.Deps, param common.Param, inputs common.Inputs) ([]common.Chunk, error) {
	config, _ := inputs.VariantSpecific["parser_config"].(map[string]any)
	prompt := groupingRules(config, param.Language) + "\nReturn a JSON object {\"chunks\":[{\"id\":\"c1\",\"source_chunk_ids\":[\"t1-t3\"]}]}."
	var result []common.Chunk
	for _, batch := range common.PackBatches(inputs.Chunks, structureBatchTokenBudget, deps.Tokenizer) {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		text, _ := PackBatch(batch)
		raw, err := common.GenJSON(ctx, deps.Chat, common.ChatRequest{LLMID: param.LLMID, SystemPrompt: prompt, UserPrompt: text, Temperature: &extractionTemperature})
		if err != nil {
			return nil, err
		}
		if _, ok := raw["chunks"].([]any); !ok {
			return nil, fmt.Errorf("knowledge_compiler: invalid mind map grouping response")
		}
		groups, _ := groupSources(raw["chunks"], batch, inputs.DocID)
		result = append(result, groups...)
	}
	return result, nil
}
