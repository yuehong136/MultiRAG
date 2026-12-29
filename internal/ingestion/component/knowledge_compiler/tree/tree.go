// Package tree implements the "tree" variant of KnowledgeCompiler: a
// recursive abstractive summarization tree (RAPTOR). It builds a clustering of
// chunk embeddings and summarizes each cluster with the LLM, recursing upward
// until a single root summary remains.
//
// Grouping uses adjacent cosine similarity, with independent controls for
// the percentile cutoff and maximum fraction of clusters at each level.
package tree

import (
	"context"
	"fmt"
	"log"
	"regexp"
	"strings"
	"time"

	settings "multirag/internal/common"
	"multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/tokenizer"
)

// Run executes the tree variant.
func Run(ctx context.Context, deps common.Deps, param common.Param, inputs common.Inputs) (common.Outputs, error) {
	if deps.Embed == nil {
		return common.Outputs{}, fmt.Errorf("tree: embedder required")
	}
	if deps.Chat == nil {
		return common.Outputs{}, fmt.Errorf("tree: chat model required")
	}
	docID := firstNonEmpty(inputs.DocID, deps.DatasetID)
	if docID == "" {
		docID = "unknown"
	}
	llmID := firstNonEmpty(param.LLMID, inputs.LLMID)
	tenantID := deps.TenantID

	opts, err := settings.ParseTreeRaptor(param.Extra)
	if err != nil {
		return common.Outputs{}, err
	}

	// Build leaf summary products (one per cluster) and recursively summarize up,
	// collecting every node into a plain slice. The component merges these into
	// the upstream chunk stream (matching Python, which appends summaries onto the
	// chunk list). buildTree reads the texts, ids, and embeddings directly from
	// the source chunks.
	var products []common.Product
	if err := buildTree(ctx, deps, llmID, tenantID, docID, inputs.Chunks, opts, &products); err != nil {
		return common.Outputs{}, err
	}

	out := common.Outputs{
		Products: products,
	}

	return out, nil
}

const treeMaxRetries = 3

// treeTruncationMarkerRE strips model truncation notices that some LLMs emit
// when a response is cut short. Mirrors Python _summarize_texts (raptor.py:405).
var treeTruncationMarkerRE = regexp.MustCompile(
	strings.Repeat("\u00b7", 6) + "\n由于长度的原因，回答被截断了，要继续吗？|For the content length reason, it stopped, continue\\?",
)

func orderedClusters(labels, indices []int) [][]int {
	var groups [][]int
	positions := make(map[int]int)
	for i, label := range labels {
		pos, ok := positions[label]
		if !ok {
			pos = len(groups)
			positions[label] = pos
			groups = append(groups, nil)
		}
		index := i
		if indices != nil {
			index = indices[i]
		}
		groups[pos] = append(groups[pos], index)
	}
	return groups
}

// buildTree summarizes each cluster (level 0) and recurses upward: each parent
// node is the LLM summary of its child cluster's texts. The root is a single
// "tree" product with a stable id. Every node is appended to products (a
// caller-owned slice), and only the direct child summaries are retained for the
// root synthesis. buildTree reads the source texts, ids, and embeddings directly
// from the passed chunks; when the embeddings are missing or incomplete, it
// embeds the texts itself. Every summary node is embedded here too, so the caller
// never calls the embedder directly.
func buildTree(ctx context.Context, deps common.Deps, llmID, tenantID, docID string, chunks []common.Chunk, opts settings.RaptorSettings, products *[]common.Product) error {
	maxErrors := opts.MaxErrors
	errorCount := 0
	texts := chunkTexts(chunks)
	if len(texts) == 0 {
		return nil
	}
	chunkIDs := chunkIDsOf(chunks)
	// Reuse the embeddings already carried on the source chunks when they are
	// complete; only re-embed the texts as a fallback (e.g. the caller has not
	// pre-embedded, or some rows lack a vector).
	embeddings := chunkVectors(chunks)
	dimension := 0
	if deps.Embed != nil {
		dimension = deps.Embed.Dimensions()
	}
	for _, vector := range embeddings {
		if len(vector) == 0 {
			continue
		}
		if dimension == 0 {
			dimension = len(vector)
		}
		if len(vector) != dimension {
			return fmt.Errorf("tree: inconsistent source embedding dimensions")
		}
	}

	if !embeddingsReady(embeddings, len(texts)) {
		vectors, err := common.Encode(ctx, deps.Embed, texts)
		if err != nil {
			return err
		}
		embeddings = toFloat64Matrix(vectors)
	}
	labels, err := watershed(embeddings, opts.ClusteringThreshold, opts.ClusteringRatio)
	if err != nil {
		return err
	}
	// Preserve direct leaf references for a two-source document.
	if len(labels) == 2 {
		labels[1] = 1
	}
	groups := orderedClusters(labels, nil)
	rootID := common.StableRowID(tenantID, docID, string(common.VariantTree), "root")
	var topLevelTexts []string
	type nodeTask struct {
		pointIdxs []int
		parentID  string
		level     int
	}
	queue := []nodeTask{}
	for _, idxs := range groups {
		queue = append(queue, nodeTask{pointIdxs: idxs, parentID: rootID, level: 0})
	}

	for len(queue) > 0 {
		task := queue[0]
		queue = queue[1:]

		summary, err := summarizeCluster(ctx, deps, llmID, texts, task.pointIdxs, opts)
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			errorCount++
			if errorCount >= maxErrors {
				return fmt.Errorf("tree: aborted after %d summarization errors: %w", errorCount, err)
			}
			log.Printf("tree: skipping failed summary (%d/%d)", errorCount, maxErrors)
			continue
		}
		nodeID := common.StableRowID(tenantID, docID, string(common.VariantTree),
			fmt.Sprintf("L%d", task.level), common.StableRowID(collectIDs(chunkIDs, task.pointIdxs)...), summary)
		embedding, err := common.Encode(ctx, deps.Embed, []string{summary})
		if err != nil {
			return err
		}
		*products = append(*products, common.Product{
			ID:       nodeID,
			DocID:    docID,
			TenantID: tenantID,
			Variant:  common.VariantTree,
			Content:  summary,
			Vector:   embedding[0],
			ParentID: task.parentID,
			Meta: map[string]any{
				"title":            titleOf(summary),
				"kind":             "summary",
				"level":            task.level,
				"source_chunk_ids": collectIDs(chunkIDs, task.pointIdxs),
			},
		})
		// The root covers all branches even when their depths differ.
		if task.level == 0 {
			topLevelTexts = append(topLevelTexts, summary)
		}
		if len(task.pointIdxs) < 3 {
			continue
		}
		subEmb := make([][]float64, 0, len(task.pointIdxs))
		for _, pi := range task.pointIdxs {
			subEmb = append(subEmb, embeddings[pi])
		}
		subLabels, err := watershed(subEmb, opts.ClusteringThreshold, opts.ClusteringRatio)
		if err != nil {
			return err
		}
		// Split strictly smaller subsets in source order. Identical vectors stop here.
		subGroups := orderedClusters(subLabels, task.pointIdxs)
		if len(subGroups) > 1 {
			for _, idxs := range subGroups {
				if len(idxs) <= 1 {
					continue
				}
				queue = append(queue, nodeTask{pointIdxs: idxs, parentID: nodeID, level: task.level + 1})
			}
		}
	}

	if errorCount > 0 || len(topLevelTexts) == 0 {
		return fmt.Errorf("tree: incomplete summary tree")
	}
	rootSummary, err := summarizeCluster(ctx, deps, llmID, topLevelTexts, allIndices(len(topLevelTexts)), opts)
	if err != nil {
		return fmt.Errorf("tree: root summarization failed: %w", err)
	}
	embedding, err := common.Encode(ctx, deps.Embed, []string{rootSummary})
	if err != nil {
		return fmt.Errorf("tree: root embedding failed: %w", err)
	}
	*products = append(*products, common.Product{
		ID:       rootID,
		DocID:    docID,
		TenantID: tenantID,
		Variant:  common.VariantTree,
		Content:  rootSummary,
		Vector:   embedding[0],
		ParentID: "",
		Meta:     map[string]any{"title": titleOf(rootSummary), "kind": "root", "level": -1, "source_chunk_ids": collectIDs(chunkIDs, allIndices(len(texts)))},
	})
	return nil
}

// The requested summary length belongs in the prompt. A model may require
// a larger output budget for reasoning before it can produce a short answer.
func summarizeCluster(ctx context.Context, deps common.Deps, llmID string, texts []string, ids []int, opts settings.RaptorSettings) (string, error) {
	instruction := fmt.Sprintf("Write a title on the first line, then summarize in the source language in at most %d tokens.", opts.MaxToken)
	window := deps.LLMMaxLength
	if window <= 0 {
		window = common.DefaultLLMContextLength
	}
	window -= tokenizer.NumTokensFromString(instruction+strings.ReplaceAll(opts.Prompt, "{cluster_content}", "")) + 2*len(ids)
	if window-opts.MaxToken < len(ids) {
		return "", fmt.Errorf("tree: model context too small for summary")
	}
	content := buildClusterContent(texts, ids, window, opts.MaxToken)
	prompt := strings.ReplaceAll(opts.Prompt, "{cluster_content}", content)
	if !strings.Contains(opts.Prompt, "{cluster_content}") {
		prompt += "\n" + content
	}
	return summarizeTexts(ctx, deps, llmID, instruction, prompt)
}

func summarizeTexts(ctx context.Context, deps common.Deps, llmID, systemText, userText string) (string, error) {
	var maxOutput *int
	if deps.LLMMaxOutput > 0 {
		maxOutput = &deps.LLMMaxOutput
	}
	for attempt := 0; attempt < treeMaxRetries; attempt++ {
		if attempt > 0 {
			select {
			case <-ctx.Done():
				return "", ctx.Err()
			case <-time.After(time.Duration(1+attempt) * time.Second):
			}
		}
		resp, err := common.Generate(ctx, deps.Chat, common.ChatRequest{
			LLMID:        llmID,
			SystemPrompt: systemText,
			UserPrompt:   userText,
			MaxTokens:    maxOutput,
		})
		if err != nil {
			if ctx.Err() != nil {
				return "", ctx.Err()
			}
			continue
		}
		content := resp.Content
		// Strip reasoning preamble up to the final thinking close tag
		// (Python: re.sub(r"^.*</think>", "", response, DOTALL)).
		if i := strings.LastIndex(content, "</think>"); i >= 0 {
			content = content[i+len("</think>"):]
		} else if i := strings.LastIndex(content, "</think:6124c78e>"); i >= 0 {
			content = content[i+len("</think:6124c78e>"):]
		}
		// Python raises on the "**ERROR**" marker; treat it as a retryable error.
		if strings.Contains(content, "**ERROR**") {
			continue
		}
		// Strip model truncation notices (Python _summarize_texts).
		content = treeTruncationMarkerRE.ReplaceAllString(content, "")
		if clean := strings.TrimSpace(content); clean != "" {
			return clean, nil
		}
	}
	return "", fmt.Errorf("tree: summarization failed after %d attempts", treeMaxRetries)
}

// titleOf returns the first line of a summary completion (Python stores
// summary_ti = cnt.split("\n")[0]).
func titleOf(summary string) string {
	if i := strings.IndexByte(summary, '\n'); i >= 0 {
		return strings.TrimSpace(summary[:i])
	}
	return summary
}

// buildClusterContent joins the selected texts with a single newline (matching
// Python's "\n".join) and truncates each text to a per-chunk token budget so the
// whole cluster fits the LLM context window (Python: len_per_chunk =
// (max_length - max_token) / len(texts); truncate(t, len_per_chunk)). The token
// budget uses the cl100k_base encoder, mirroring Python's truncate (token-level,
// not character-level).
func buildClusterContent(texts []string, idxs []int, llmMaxLength, maxToken int) string {
	if len(idxs) == 0 {
		return ""
	}
	if llmMaxLength <= 0 {
		llmMaxLength = common.DefaultLLMContextLength
	}
	per := (llmMaxLength - maxToken) / len(idxs)
	if per < 1 {
		per = 1
	}
	parts := make([]string, 0, len(idxs))
	for _, i := range idxs {
		parts = append(parts, tokenizer.TrimContentToTokenLimit(texts[i], per))
	}
	return strings.Join(parts, "\n")
}

// allIndices returns [0, 1, ..., n-1] so a whole slice can be fed to
// buildClusterContent without copying.
func allIndices(n int) []int {
	idxs := make([]int, n)
	for i := range idxs {
		idxs[i] = i
	}
	return idxs
}

// chunkTextOf returns the text of a chunk, preferring Text over Content.
func chunkTextOf(c common.Chunk) string {
	return firstNonEmpty(c.Text, c.Content)
}

// chunkHasText reports whether a chunk carries non-blank text. Empty chunks
// contribute nothing to clustering or summarization and are skipped uniformly
// across chunkTexts, chunkIDsOf, and chunkVectors.
func chunkHasText(c common.Chunk) bool {
	return strings.TrimSpace(chunkTextOf(c)) != ""
}

func chunkTexts(chunks []common.Chunk) []string {
	var out []string
	for _, c := range chunks {
		if !chunkHasText(c) {
			continue
		}
		out = append(out, chunkTextOf(c))
	}
	return out
}

// chunkIDsOf returns the id of every non-empty chunk, parallel to chunkTexts.
// When a chunk lacks an id, a synthetic positional id is used so source
// provenance is still recoverable.
func chunkIDsOf(chunks []common.Chunk) []string {
	var out []string
	for i, c := range chunks {
		if !chunkHasText(c) {
			continue
		}
		id := c.ID
		if id == "" {
			id = fmt.Sprintf("chunk-%d", i)
		}
		out = append(out, id)
	}
	return out
}

// chunkVectors returns the pre-computed embedding of every non-empty chunk, in
// document order and parallel to chunkTexts/chunkIDsOf. A chunk without a
// Vector yields a nil entry; buildTree re-embeds the texts when any entry is
// missing so the caller can choose whether to pre-embed.
func chunkVectors(chunks []common.Chunk) [][]float64 {
	out := make([][]float64, 0, len(chunks))
	for _, c := range chunks {
		if !chunkHasText(c) {
			continue
		}
		out = append(out, toFloat64Slice(c.Vector))
	}
	return out
}

// toFloat64Slice converts a float32 vector to float64, returning nil for an
// empty input (so a missing embedding is distinguishable from a zero vector).
func toFloat64Slice(v []float32) []float64 {
	if len(v) == 0 {
		return nil
	}
	out := make([]float64, len(v))
	for i, x := range v {
		out[i] = float64(x)
	}
	return out
}

// embeddingsReady reports whether emb is a complete, usable embedding set for
// n points: exactly n rows, none empty.
func embeddingsReady(emb [][]float64, n int) bool {
	if len(emb) != n {
		return false
	}
	for _, e := range emb {
		if len(e) == 0 {
			return false
		}
	}
	return true
}

// collectIDs returns the chunk ids at the given point indices, de-duplicated
// and in stable order.
func collectIDs(chunkIDs []string, pointIdxs []int) []string {
	seen := map[string]bool{}
	out := make([]string, 0, len(pointIdxs))
	for _, pi := range pointIdxs {
		if pi < 0 || pi >= len(chunkIDs) {
			continue
		}
		id := chunkIDs[pi]
		if seen[id] {
			continue
		}
		seen[id] = true
		out = append(out, id)
	}
	return out
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if v != "" {
			return v
		}
	}
	return ""
}

func toFloat64Matrix(vecs [][]float32) [][]float64 {
	out := make([][]float64, len(vecs))
	for i, v := range vecs {
		row := make([]float64, len(v))
		for j, x := range v {
			row[j] = float64(x)
		}
		out[i] = row
	}
	return out
}
