// Package raptor implements the "raptor" variant of KnowledgeCompiler: a
// recursive abstractive summarization tree (RAPTOR). It builds a clustering of
// chunk embeddings and summarizes each cluster with the LLM, recursing upward
// until a single root summary remains.
//
// Clustering uses a single method, watershed (raptor.go::watershed): a 1D
// watershed over the document-ordered embeddings. The granularity of each
// level's clustering is controlled by the "tree_order" integer parameter
// (raptor.go::resolveTreeOrder) — the branching factor of the RAPTOR tree
// (the B+ tree "order"): the average chunk count per level-0 cluster. It
// defaults to DefaultTreeOrder.
package raptor

import (
	"context"
	"fmt"
	"log"
	"regexp"
	"strings"
	"time"

	"multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/tokenizer"
)

// Run executes the raptor variant.
func Run(ctx context.Context, deps common.Deps, param common.Param, inputs common.Inputs) (common.Outputs, error) {
	if deps.Embed == nil {
		return common.Outputs{}, fmt.Errorf("raptor: embedder required")
	}
	if deps.Chat == nil {
		return common.Outputs{}, fmt.Errorf("raptor: chat model required")
	}
	docID := firstNonEmpty(inputs.DocID, deps.DatasetID)
	if docID == "" {
		docID = "unknown"
	}
	llmID := firstNonEmpty(param.LLMID, inputs.LLMID)
	tenantID := deps.TenantID

	treeOrder := resolveTreeOrder(param)
	taskPrompt := resolveRaptorPrompt(param)

	// Build leaf summary products (one per cluster) and recursively summarize up,
	// collecting every node into a plain slice. The component merges these into
	// the upstream chunk stream (matching Python, which appends summaries onto the
	// chunk list). buildTree reads the texts, ids, and embeddings directly from
	// the source chunks.
	var products []common.Product
	if err := buildTree(ctx, deps, llmID, tenantID, docID, inputs.Chunks, treeOrder, taskPrompt, param, &products); err != nil {
		return common.Outputs{}, err
	}

	out := common.Outputs{
		Products: products,
	}

	return out, nil
}

// resolveTreeOrder reads the watershed "tree_order" parameter (an integer
// branching factor, the B+ tree "order", in [MinTreeOrder, MaxTreeOrder]) from
// the component extra map, defaulting to DefaultTreeOrder when absent or invalid.
func resolveTreeOrder(param common.Param) int {
	raw, ok := param.Extra["tree_order"]
	if !ok {
		return DefaultTreeOrder
	}
	v, ok := toInt(raw)
	if !ok || v < MinTreeOrder || v > MaxTreeOrder {
		return DefaultTreeOrder
	}
	return v
}

// toInt coerces the common param-extra value types to int.
func toInt(v any) (int, bool) {
	switch x := v.(type) {
	case int:
		return x, true
	case int64:
		return int(x), true
	case float64:
		return int(x), x == float64(int(x))
	case float32:
		return int(x), x == float32(int(x))
	default:
		return 0, false
	}
}

const (
	raptorMaxRetries       = 3
	raptorDefaultMaxToken  = 512
	raptorDefaultMaxErrors = 3
)

// raptorTruncationMarkerRE strips model truncation notices that some LLMs emit
// when a response is cut short. Mirrors Python _summarize_texts (raptor.py:405).
var raptorTruncationMarkerRE = regexp.MustCompile(
	strings.Repeat("\u00b7", 6) + "\n由于长度的原因，回答被截断了，要继续吗？|For the content length reason, it stopped, continue\\?",
)

// resolveMaxToken returns the generation cap (max_tokens) for summaries. Python
// uses max(self._max_token, 512) (raptor.py:403, issue #10235); we honour an
// extra["max_token"] override with the same 512 floor.
func resolveMaxToken(param common.Param) int {
	if v, ok := param.Extra["max_token"]; ok {
		if n, ok := toInt(v); ok && n > 0 {
			if n < raptorDefaultMaxToken {
				return raptorDefaultMaxToken
			}
			return n
		}
	}
	return raptorDefaultMaxToken
}

// resolveMaxErrors returns the per-tree error ceiling before RAPTOR aborts.
// Python defaults _max_errors to 3 and skips individual failed clusters below
// that threshold (raptor.py:_summarize_texts).
func resolveMaxErrors(param common.Param) int {
	if v, ok := param.Extra["max_errors"]; ok {
		if n, ok := toInt(v); ok && n > 0 {
			return n
		}
	}
	return raptorDefaultMaxErrors
}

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
// "raptor" product with a stable id. Every node is appended to products (a
// caller-owned slice), and only the direct child summaries are retained for the
// root synthesis. buildTree reads the source texts, ids, and embeddings directly
// from the passed chunks; when the embeddings are missing or incomplete, it
// embeds the texts itself. Every summary node is embedded here too, so the caller
// never calls the embedder directly. treeOrder drives both the top-level
// clustering (performed inside buildTree via watershed) and the recursive
// sub-clustering, so the same method is used at every level of the tree.
func buildTree(ctx context.Context, deps common.Deps, llmID, tenantID, docID string, chunks []common.Chunk, treeOrder int, taskPrompt string, param common.Param, products *[]common.Product) error {
	maxToken := resolveMaxToken(param)
	maxErrors := resolveMaxErrors(param)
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
			return fmt.Errorf("raptor: inconsistent source embedding dimensions")
		}
	}

	if !embeddingsReady(embeddings, len(texts)) {
		vectors, err := common.Encode(ctx, deps.Embed, texts)
		if err != nil {
			return err
		}
		embeddings = toFloat64Matrix(vectors)
	}
	labels, err := watershed(embeddings, treeOrder)
	if err != nil {
		return err
	}
	groups := orderedClusters(labels, nil)
	rootID := common.StableRowID(tenantID, docID, string(common.VariantRaptor), "root")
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

		// Gather the source text for this cluster's points and truncate each
		// text to a per-chunk token budget so the cluster fits the LLM context
		// (Python: len_per_chunk = (max_length - max_token) / len(texts);
		// truncate(t, len_per_chunk), raptor.py:389-390).
		content := buildClusterContent(texts, task.pointIdxs, deps.LLMMaxLength, maxToken)
		system := raptorSystemHelper + strings.ReplaceAll(taskPrompt, "{cluster_content}", content)
		summary, err := summarizeTexts(ctx, deps, llmID, system, raptorTitleInstruction, maxToken)
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			errorCount++
			if errorCount >= maxErrors {
				return fmt.Errorf("raptor: aborted after %d summarization errors: %w", errorCount, err)
			}
			log.Printf("raptor: skipping failed summary (%d/%d)", errorCount, maxErrors)
			continue
		}
		nodeID := common.StableRowID(tenantID, docID, string(common.VariantRaptor),
			fmt.Sprintf("L%d", task.level), common.StableRowID(collectIDs(chunkIDs, task.pointIdxs)...), summary)
		embedding, err := common.Encode(ctx, deps.Embed, []string{summary})
		if err != nil {
			return err
		}
		*products = append(*products, common.Product{
			ID:       nodeID,
			DocID:    docID,
			TenantID: tenantID,
			Variant:  common.VariantRaptor,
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
		subLabels, err := watershed(subEmb, treeOrder)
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

	if len(topLevelTexts) == 0 {
		return fmt.Errorf("raptor: no successful summaries")
	}
	rootContent := buildClusterContent(topLevelTexts, allIndices(len(topLevelTexts)), deps.LLMMaxLength, maxToken)
	rootSummary, err := summarizeTexts(ctx, deps, llmID,
		raptorSystemHelper+strings.ReplaceAll(taskPrompt, "{cluster_content}", rootContent),
		raptorTitleInstruction, maxToken)
	if err != nil {
		return fmt.Errorf("raptor: root summarization failed: %w", err)
	}
	embedding, err := common.Encode(ctx, deps.Embed, []string{rootSummary})
	if err != nil {
		return fmt.Errorf("raptor: root embedding failed: %w", err)
	}
	*products = append(*products, common.Product{
		ID:       rootID,
		DocID:    docID,
		TenantID: tenantID,
		Variant:  common.VariantRaptor,
		Content:  rootSummary,
		Vector:   embedding[0],
		ParentID: "",
		Meta:     map[string]any{"title": titleOf(rootSummary), "kind": "root", "level": -1},
	})
	return nil
}

// summarizeTexts asks the LLM for a summary and normalises the response to match
// Python _summarize_texts / _chat:
//   - retries up to raptorMaxRetries times with linear backoff (Python: 3 attempts);
//   - strips a reasoning-model preamble up to the final </think> / </think:6124c78e> tag;
//   - treats a "**ERROR**" marker as a transient failure (Python raises on it, so
//     it is retried like any other LLM error);
//   - strips model truncation notices (raptor.py:405);
//   - trims surrounding whitespace.
//
// systemText is the fully-built system prompt (helper + filled task template) and
// userText is the user turn; the title instruction is passed as the user turn so
// the model emits a one-line title on the first line of the summary.
func summarizeTexts(ctx context.Context, deps common.Deps, llmID, systemText, userText string, maxToken int) (string, error) {
	mt := maxToken
	for attempt := 0; attempt < raptorMaxRetries; attempt++ {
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
			MaxTokens:    &mt,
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
		content = raptorTruncationMarkerRE.ReplaceAllString(content, "")
		if clean := strings.TrimSpace(content); clean != "" {
			return clean, nil
		}
	}
	return "", fmt.Errorf("raptor: summarization failed after %d attempts", raptorMaxRetries)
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

// defaultRaptorPrompt is the summary task template. It mirrors Python
// rag/advanced_rag/knowlege_compile/raptor.py, whose _summarize_texts uses
// "Please write a concise summary of the following texts:\n{cluster_content}".
// The {cluster_content} placeholder is filled with the joined cluster text. A
// caller may override it via extra["prompt"] (Python: raptor_cfg["prompt"]).
const defaultRaptorPrompt = "Please write a concise summary of the following texts:\n{cluster_content}"

// raptorSystemHelper mirrors the leading "You're a helpful assistant.\n\nHelp me
// with the following task.\n\n" wrapper Python prepends to the task prompt.
const raptorSystemHelper = "You're a helpful assistant.\n\nHelp me with the following task.\n\n"

// raptorTitleInstruction is sent as the user turn so the model also emits a
// one-line title on the first line of the summary (Python: "Beside the
// summarization, give a title at the first line of your summarization. Must be
// in the same language as the paragraphs.").
const raptorTitleInstruction = "Beside the summarization, give a title at the first line of your summarization. Must be in the same language as the paragraphs."

// resolveRaptorPrompt returns the summary task template, honouring an
// extra["prompt"] override; falls back to defaultRaptorPrompt.
func resolveRaptorPrompt(param common.Param) string {
	if raw, ok := param.Extra["prompt"]; ok {
		if s, ok := raw.(string); ok && strings.TrimSpace(s) != "" {
			return s
		}
	}
	return defaultRaptorPrompt
}
