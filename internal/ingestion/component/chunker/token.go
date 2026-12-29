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

// SCOPE (honest) for token.go:
//
//   - WHITELIST mirrors rag/flow/chunker/token_chunker.py:TokenChunkerParam.check
//     exactly: delimiter_mode ∈ {"token_size","delimiter","length","one"},
//     chunk_token_size > 0, overlapped_percent ∈ [0, 90] (or fraction < 1), table_context_size ≥ 0,
//     image_context_size ≥ 0. enum/range checks live in param.Check.
//
//   - Delimiter and token-size modes use explicit backtick literals
//     for standalone sections. Otherwise text and structured input
//     use their respective token-budget merges. Child delimiters
//     split the result separately and preserve the parent in "mom".
//
//   - Structured input (output_format == "chunks" uses upstream chunks,
//     "json" or an unset format uses the parser JSON) is normalized
//     into the same internal chunk shape via a parallel fan-out.
//     Media-context attachment is per-item sequential; merge is
//     index-deterministic.
//
//   - No PDF/outline awareness (Python `restore_pdf_text_previews`).
//     That depends on deepdoc/parser which is out of scope for this
//     phase; the chunker accepts the parser-style structured JSON
//     payload and runs the same logic against it.
package chunker

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"strings"
	"sync"
	"unicode/utf8"

	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
	deepdoctype "multirag/internal/deepdoc/parser/type"
	"multirag/internal/ingestion/component/globals"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/parser/chunk"
	"multirag/internal/tokenizer"
)

const ComponentNameTokenChunker = "TokenChunker"

type tokenChunkerParam struct {
	schema.TokenChunkerParam
}

func (p *tokenChunkerParam) Update(conf map[string]any) {
	if conf == nil {
		return
	}
	if v, ok := conf["delimiter_mode"].(string); ok {
		p.TokenChunkerParam.DelimiterMode = v
	}
	if v, ok := schema.NumericFromAny(conf["chunk_size"]); ok {
		p.ChunkSize = int(v)
	}
	if v, ok := schema.NumericFromAny(conf["overlap"]); ok {
		p.Overlap = int(v)
	}
	p.DropEmpty, _ = conf["drop_empty"].(bool)
	p.DropDuplicates, _ = conf["drop_duplicates"].(bool)
	if v, ok := schema.NumericFromAny(conf["chunk_token_size"]); ok {
		p.TokenChunkerParam.ChunkTokenSize = int(v)
	}
	if v, ok := conf["delimiters"].([]any); ok {
		p.TokenChunkerParam.Delimiters = stringListFromAny(v)
	} else if v, ok := conf["delimiters"].([]string); ok {
		p.TokenChunkerParam.Delimiters = append([]string(nil), v...)
	}
	if v, ok := conf["overlapped_percent"]; ok {
		p.OverlappedPercent = schema.NormalizeOverlappedPercent(v)
	}
	if v, ok := conf["children_delimiters"].([]any); ok {
		p.TokenChunkerParam.ChildrenDelimiters = stringListFromAny(v)
	} else if v, ok := conf["children_delimiters"].([]string); ok {
		p.TokenChunkerParam.ChildrenDelimiters = append([]string(nil), v...)
	}
	if v, ok := schema.NumericFromAny(conf["table_context_size"]); ok {
		p.TokenChunkerParam.TableContextSize = int(v)
	}
	if v, ok := schema.NumericFromAny(conf["image_context_size"]); ok {
		p.TokenChunkerParam.ImageContextSize = int(v)
	}
}

func defaultsToken(p tokenChunkerParam) tokenChunkerParam {
	p.TokenChunkerParam = schema.TokenChunkerParam{}.Defaults()
	return p
}

// TokenChunkerComponent implements the runtime.Component interface for
// the TokenChunker variant.
type TokenChunkerComponent struct {
	name  string
	param tokenChunkerParam
}

// NewTokenChunker constructs a TokenChunker from the DSL param map.
// Errors here surface as canvas compile failures (mirrors the
// python check() phase).
func NewTokenChunker(params map[string]any) (runtime.Component, error) {
	p := defaultsToken(tokenChunkerParam{})
	p.Update(params)
	if err := p.TokenChunkerParam.Validate(); err != nil {
		return nil, fmt.Errorf("TokenChunker: %w", err)
	}
	return &TokenChunkerComponent{
		name:  ComponentNameTokenChunker,
		param: p,
	}, nil
}

// Inputs is exposed so callers can introspect.
func (c *TokenChunkerComponent) Inputs() map[string]string { return ChunkerInputs }

// Outputs is exposed so callers can introspect.
func (c *TokenChunkerComponent) Outputs() map[string]string { return ChunkerOutputs }

// Invoke runs the chunker against the input payload.
//
// Concurrency: text payloads are fanned across 4 goroutines by
// primary-delimiter segment; structured JSON/chunks payloads fan
// across items. Merge is by input index (plan §8 R8): the i-th
// goroutine's output occupies slot i, regardless of completion order.
//
// Timeout: honours ctx cancellation only — there is no inner @timeout
// decorator equivalent (plan §8 R1).
func (c *TokenChunkerComponent) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	return runtime.TrackElapsed(ComponentNameTokenChunker, func() (map[string]any, error) {
		out, err := c.invoke(ctx, db, inputs)
		if err != nil || (!c.param.DropDuplicates && !c.param.DropEmpty) {
			return out, err
		}
		docs, ok := out["chunks"].([]map[string]any)
		if !ok {
			return out, nil
		}
		var seen map[string]bool
		if c.param.DropDuplicates {
			seen = make(map[string]bool)
		}
		kept := docs[:0]
		for _, doc := range docs {
			text, _ := doc["text"].(string)
			if doc["doc_type_kwd"] != "image" && doc["doc_type_kwd"] != "table" {
				if (c.param.DropEmpty && strings.TrimSpace(text) == "") || seen[text] {
					continue
				}
				if seen != nil {
					seen[text] = true
				}
			}
			kept = append(kept, doc)
		}
		out["chunks"] = kept
		return out, nil
	})
}

func (c *TokenChunkerComponent) invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	if inputs == nil {
		return emptyOutputs(), nil
	}
	// `name` lives in the workflow-wide Globals bag (seeded at pipeline
	// start, published by the File component), not in the upstream output
	// map. decodeChunkerFromUpstream validates it, so carry the resolved
	// name into the decode input.
	name := globals.GlobalOrInput(ctx, inputs, "name", "")
	decInputs := inputs
	if name != "" {
		decInputs = cloneInputs(inputs)
		decInputs["name"] = name
	}
	upstream, err := decodeChunkerFromUpstream(decInputs)
	if err != nil {
		return map[string]any{
			"output_format": "chunks",
			"chunks":        []map[string]any{},
			"_ERROR":        fmt.Sprintf("Input error: %v", err),
		}, nil
	}

	delims := chunk.CompileDelimiterPatternList(c.param.Delimiters)
	var delimPattern *chunk.DelimiterPattern
	if c.param.DelimiterMode != "length" && (c.param.DelimiterMode == "delimiter" || delims.HasCustomDelimiter()) {
		delimPattern = delims
	}
	childrenPattern := chunk.CompileDelimiterPatternList(c.param.ChildrenDelimiters)

	switch upstream.OutputFormat {
	case schema.PayloadFormatMarkdown:
		if upstream.MarkdownResult == nil {
			return emptyOutputs(), nil
		}
		return c.invokeTextPayload(ctx, *upstream.MarkdownResult, delimPattern, childrenPattern), nil
	case schema.PayloadFormatText:
		if upstream.TextResult == nil {
			return emptyOutputs(), nil
		}
		return c.invokeTextPayload(ctx, *upstream.TextResult, delimPattern, childrenPattern), nil
	case schema.PayloadFormatHTML:
		if upstream.HTMLResult == nil {
			return emptyOutputs(), nil
		}
		return c.invokeTextPayload(ctx, *upstream.HTMLResult, delimPattern, childrenPattern), nil
	default:
		// A TitleChunker may forward the raw parser JSON as well. An empty
		// chapter list is authoritative, too.
		items := upstream.JSONResult
		if upstream.OutputFormat == schema.PayloadFormatChunks {
			items = upstream.Chunks
		}

		// Re-acquire the source PDF (if the Parser forwarded storage
		// refs) so image/table sections are cropped on demand rather
		// than carried through the wire. Best-effort: a nil engine
		// simply skips cropping.
		engine, engErr := newPDFEngineFromUpstream(ctx, db, upstream)
		if engErr != nil {
			slog.Warn("TokenChunker: could not open PDF for on-demand cropping", "err", engErr)
		}
		if engine != nil {
			defer engine.Close()
		}
		return c.invokeJSONPayload(ctx, items, delimPattern, childrenPattern, engine, upstream.OutputFormat == schema.PayloadFormatJSON), nil
	}
}

func decodeChunkerFromUpstream(inputs map[string]any) (schema.ChunkerFromUpstream, error) {
	var out schema.ChunkerFromUpstream
	data, err := json.Marshal(stripChunkerRuntimeTimestamps(inputs))
	if err != nil {
		return out, err
	}
	if err := json.Unmarshal(data, &out); err != nil {
		return out, err
	}
	if err := out.Validate(); err != nil {
		return out, err
	}
	return out, nil
}

func stripChunkerRuntimeTimestamps(inputs map[string]any) map[string]any {
	out := make(map[string]any, len(inputs))
	for k, v := range inputs {
		if k == "_created_time" || k == "_elapsed_time" {
			continue
		}
		out[k] = v
	}
	return out
}

// invokeTextPayload handles plain-text input (output_format in
// {markdown,text,html} on the python side).
func (c *TokenChunkerComponent) invokeTextPayload(_ context.Context, text string, delimPattern, childrenPattern *chunk.DelimiterPattern) map[string]any {
	if text == "" {
		return emptyOutputs()
	}

	mode := c.param.DelimiterMode
	if mode == "one" {
		return chunkOutputs([]schema.ChunkDoc{{Text: text}})
	}

	if mode == "length" {
		parts, err := c.lengthWindows(text)
		if err != nil {
			return map[string]any{"_ERROR": err.Error()}
		}
		return chunkOutputs(applyChildrenDelim(parts, childrenPattern))
	}

	rows := chunkFromItem(schema.ChunkDoc{Text: text}, delimPattern)
	if delimPattern == nil {
		rows = mergeByTokenSizeFromJSON([][]schema.ChunkDoc{rows}, c.param.ChunkTokenSize, c.param.OverlappedPercent, chunk.CompileDelimiterPatternList(c.param.Delimiters))[0]
	}
	return chunkOutputs(splitByChildren(rows, childrenPattern))
}

func (c *TokenChunkerComponent) lengthWindows(text string) ([]string, error) {
	result, err := chunk.Run(text, chunk.ChunkOptions{SplitStrategy: "length", ChunkSize: c.param.ChunkSize, Overlap: c.param.Overlap})
	if err != nil {
		return nil, err
	}
	windows := make([]string, len(result.ResultChunks))
	for i, ck := range result.ResultChunks {
		windows[i] = ck.Content
	}
	return windows, nil
}

// invokeJSONPayload handles structured upstream input. Items fan
// across 4 goroutines; merge is by input index.
func (c *TokenChunkerComponent) invokeJSONPayload(ctx context.Context, items []schema.ChunkDoc, delimPattern, childrenPattern *chunk.DelimiterPattern, engine deepdoctype.PDFEngine, rawJSON bool) map[string]any {
	if len(items) == 0 {
		return emptyOutputs()
	}
	mode := c.param.DelimiterMode
	if mode == "one" {
		var sections []string
		for _, item := range items {
			if err := ctx.Err(); err != nil {
				return map[string]any{"_ERROR": fmt.Sprintf("TokenChunker: %v", err)}
			}
			if text := itemTextOrFallback(item); strings.TrimSpace(text) != "" {
				sections = append(sections, text)
			}
		}
		if len(sections) == 0 {
			return emptyOutputs()
		}
		if rawJSON {
			body, _ := chunk.JoinParagraphs(sections, nil)
			return chunkOutputs([]schema.ChunkDoc{{Text: body}})
		}
		return chunkOutputs([]schema.ChunkDoc{{Text: strings.Join(sections, "\n")}})
	}
	workers := 4
	if workers < 1 {
		workers = 1
	}
	if workers > len(items) {
		workers = len(items)
	}
	lanes := partition(len(items), workers)
	perItem := make([][]schema.ChunkDoc, len(items))
	var splitErrors []error
	if mode == "length" {
		splitErrors = make([]error, len(items))
	}

	var wg sync.WaitGroup
	for w := 0; w < workers; w++ {
		lane := lanes[w]
		wg.Add(1)
		go func(start, end int) {
			defer wg.Done()
			for i := start; i < end; i++ {
				if err := ctx.Err(); err != nil {
					perItem[i] = nil
					continue
				}
				it := items[i]
				if rawJSON && delimPattern != nil && itemDocType(it) == "text" && it.ImgID == "" && it.Image == "" {
					// Keep delimiter-only rows for the ordered, cross-lane pass.
					text := chunk.NormalizeTextNewlines(removeTag(itemTextOrFallback(it)))
					if text != "" {
						perItem[i] = []schema.ChunkDoc{buildChunkDoc(it, "text", text, "", "")}
					}
					continue
				}
				if mode != "length" || itemDocType(it) != "text" {
					perItem[i] = chunkFromItem(it, delimPattern)
					continue
				}
				windows, err := c.lengthWindows(itemTextOrFallback(it))
				splitErrors[i] = err
				for _, text := range windows {
					perItem[i] = append(perItem[i], buildChunkDoc(it, "text", text, "", ""))
				}
			}
		}(lane.start, lane.end)
	}
	wg.Wait()
	if err := ctx.Err(); err != nil {
		return map[string]any{
			"output_format": "chunks",
			"chunks":        []map[string]any{},
			"_ERROR":        fmt.Sprintf("TokenChunker: %v", err),
		}
	}

	for _, err := range splitErrors {
		if err != nil {
			return map[string]any{"_ERROR": err.Error()}
		}
	}
	// The parallel fan-out has one item per parser row. Media context and
	// paragraph merging share those rows, but preserve explicit chapter borders.
	if rawJSON {
		rows := flatten(perItem)
		if delimPattern != nil {
			rows = splitRecords(rows, delimPattern)
		}
		perItem = [][]schema.ChunkDoc{rows}
	}
	attached := attachMediaContext(perItem, c.param.TableContextSize, c.param.ImageContextSize)

	// Explicit delimiters and length windows already define the boundaries.
	if mode != "length" && delimPattern == nil {
		attached = mergeByTokenSizeFromJSON(attached, c.param.ChunkTokenSize, c.param.OverlappedPercent, chunk.CompileDelimiterPatternList(c.param.Delimiters))
	}

	flat := flatten(attached)
	if childrenPattern != nil {
		flat = splitByChildren(flat, childrenPattern)
	}

	// Crop image/table chunks on demand when a PDF engine is available.
	flat = cropImageChunks(ctx, engine, flat)

	out := make([]schema.ChunkDoc, 0, len(flat))
	for _, m := range flat {
		if mode != "length" && strings.TrimSpace(m.Text) == "" {
			continue
		}
		out = append(out, m)
	}
	if len(out) == 0 {
		return emptyOutputs()
	}
	return chunkOutputs(out)
}

// ---------------------------------------------------------------------------
// JSON-payload internals
// ---------------------------------------------------------------------------

// splitRecords runs after the workers have restored source order. Tables and
// image-backed rows retain their own metadata and fence off adjacent text.
func splitRecords(rows []schema.ChunkDoc, pattern *chunk.DelimiterPattern) []schema.ChunkDoc {
	var out []schema.ChunkDoc
	for len(rows) > 0 {
		var texts []string
		for _, row := range rows {
			if row.CKType != "text" || row.ImgID != "" || row.Image != "" {
				break
			}
			texts = append(texts, row.Text)
		}
		if len(texts) == 0 {
			out = append(out, rows[0])
			rows = rows[1:]
			continue
		}
		text, starts := chunk.JoinParagraphs(texts, pattern)
		// Spans are ordered. Advance the UTF-8 cursor once per source even
		// when a single long page yields many small records.
		first, byteOffset, runeOffset, total := 0, 0, 0, 0
		for _, span := range pattern.Split(text) {
			for first < len(texts) && starts[first]+len(texts[first]) <= span[0] {
				first++
				byteOffset, runeOffset, total = 0, 0, 0
			}
			if first == len(texts) || starts[first] >= span[1] {
				continue
			}
			record := cloneChunkDoc(rows[first])
			record.Text = text[span[0]:span[1]]
			record.TKNums = intPtr(tokenizeStr(record.Text))
			record.Positions, record.PDFPositions = nil, nil
			for i := first; i < len(texts) && starts[i] < span[1]; i++ {
				row := rows[i]
				left, right := max(0, span[0]-starts[i]), min(len(texts[i]), span[1]-starts[i])
				if len(row.Positions)+len(row.PDFPositions) == 0 {
					continue
				}
				if i != first || total == 0 {
					byteOffset, runeOffset, total = 0, 0, utf8.RuneCountInString(texts[i])
				}
				start := runeOffset + utf8.RuneCountInString(texts[i][byteOffset:left])
				end := start + utf8.RuneCountInString(texts[i][left:right])
				byteOffset, runeOffset = right, end
				record.Positions = extendRawJSONArray(record.Positions, positionSlice(row.Positions, start, end, total))
				record.PDFPositions = extendRawJSONArray(record.PDFPositions, positionSlice(row.PDFPositions, start, end, total))
			}
			out = append(out, record)
		}
		rows = rows[len(texts):]
	}
	return out
}

func chunkFromItem(it schema.ChunkDoc, delimPattern *chunk.DelimiterPattern) []schema.ChunkDoc {
	ckType := itemDocType(it)
	txt := chunk.NormalizeTextNewlines(removeTag(itemTextOrFallback(it)))
	if ckType != "text" {
		return []schema.ChunkDoc{buildChunkDoc(it, ckType, txt, "", "")}
	}
	if strings.TrimSpace(txt) == "" && it.Image == "" && it.ImgID == "" {
		return nil
	}
	if delimPattern == nil {
		return []schema.ChunkDoc{buildChunkDoc(it, "text", txt, "", "")}
	}
	return splitByDelim(buildChunkDoc(it, "text", txt, "", ""), delimPattern, false)
}

func positionSlice(raw json.RawMessage, start, end, total int) json.RawMessage {
	if len(raw) == 0 || total == 0 || (start == 0 && end == total) {
		return raw
	}
	var points []json.RawMessage
	if json.Unmarshal(raw, &points) != nil || len(points) < 2 {
		return raw
	}
	left := start * len(points) / total
	right := (end*len(points) + total - 1) / total
	out, err := json.Marshal(points[left:right])
	if err != nil {
		return raw
	}
	return out
}

func textSlice(source schema.ChunkDoc, body string, start, total int) schema.ChunkDoc {
	out := cloneChunkDoc(source)
	out.Text = body
	out.TKNums = intPtr(tokenizeStr(body))
	end := start + utf8.RuneCountInString(body)
	out.PDFPositions = positionSlice(out.PDFPositions, start, end, total)
	out.Positions = positionSlice(out.Positions, start, end, total)
	return out
}

func splitByDelim(source schema.ChunkDoc, pattern *chunk.DelimiterPattern, child bool) []schema.ChunkDoc {
	text := source.Text
	var docs []schema.ChunkDoc
	total := utf8.RuneCountInString(text)
	cursor, start := 0, 0
	for _, loc := range pattern.Split(text) {
		start += utf8.RuneCountInString(text[cursor:loc[0]])
		current := textSlice(source, text[loc[0]:loc[1]], start, total)
		if child {
			current.Mom = text
		}
		docs = append(docs, current)
		cursor = loc[0]
	}
	return docs
}

// buildChunkMap constructs the python-compatible chunk payload.
//
// The chunker output carries the basic text+doc_type_kwd+ck_type
// fields plus the per-chunk meta fields the python
// rag/flow/chunker/token_chunker.py emits:
//
//   - tk_nums       — tokenized list (used downstream by Tokenizer)
//   - mom           — parent-section identifier (title / hierarchy
//     chunkers populate; TokenChunker pass-through)
//   - img_id        — image attachment identifier
//   - layout        — layout classification (text / table / image / figure)
//   - _pdf_positions — PDF bbox coordinates when the parser path
//     emitted them on the upstream item
//   - context_above / context_below — surrounding media context
//     when attachMediaContext was invoked
//
// Pass-through fields are sourced from the input item map. Missing
// fields are simply absent from the output (the python side does
// the same — see python `_build_json_chunks`).
func buildChunkDoc(it schema.ChunkDoc, ckType, text, ctxAbove, ctxBelow string) schema.ChunkDoc {
	out := schema.ChunkDoc{
		Text:         text,
		DocType:      ckType,
		CKType:       ckType,
		TKNums:       intPtr(tokenizeStr(text)),
		Mom:          it.Mom,
		ImgID:        it.ImgID,
		Layout:       it.Layout,
		PDFPositions: it.PDFPositions,
		Positions:    it.Positions,
		Image:        it.Image,
		PageNumber:   it.PageNumber,
	}
	if ctxAbove != "" {
		out.ContextAbove = ctxAbove
	}
	if ctxBelow != "" {
		out.ContextBelow = ctxBelow
	}
	return out
}

type lane struct{ start, end int }

func partition(n, parts int) []lane {
	if parts < 1 {
		parts = 1
	}
	if n < parts {
		parts = n
	}
	out := make([]lane, 0, parts)
	size := n / parts
	rem := n % parts
	cursor := 0
	for i := 0; i < parts; i++ {
		end := cursor + size
		if i < rem {
			end++
		}
		if end > n {
			end = n
		}
		if cursor < end {
			out = append(out, lane{start: cursor, end: end})
		}
		cursor = end
	}
	return out
}

func attachMediaContext(perItem [][]schema.ChunkDoc, tableCtx, imageCtx int) [][]schema.ChunkDoc {
	if tableCtx <= 0 && imageCtx <= 0 {
		return perItem
	}
	for idx := range perItem {
		chunks := perItem[idx]
		if len(chunks) == 0 {
			continue
		}
		for i, ck := range chunks {
			ckType := ck.CKType
			if ckType != "table" && ckType != "image" {
				continue
			}
			ctx := imageCtx
			if ckType == "table" {
				ctx = tableCtx
			}
			if ctx <= 0 {
				continue
			}
			chunks[i].ContextAbove = collectContext(chunks, i, ctx, true)
			chunks[i].ContextBelow = collectContext(chunks, i, ctx, false)
		}
	}
	return perItem
}

// collectContext walks chunks around `i` (above when direction==true,
// below when false), pulling text chunks while remaining token budget
// stays positive. Matches token_chunker.py:_attach_context_to_media_chunks.
func collectContext(chunks []schema.ChunkDoc, i, ctxTokens int, above bool) string {
	var parts []string
	remain := ctxTokens
	var pos int
	if above {
		pos = i - 1
		for pos >= 0 && remain > 0 {
			if chunks[pos].CKType == "text" {
				tk := intValue(chunks[pos].TKNums)
				txt := chunks[pos].Text
				if tk >= remain {
					parts = append([]string{takeFromEnd(txt, remain)}, parts...)
					remain = 0
					break
				}
				parts = append([]string{txt}, parts...)
				remain -= tk
			}
			pos--
		}
	} else {
		pos = i + 1
		for pos < len(chunks) && remain > 0 {
			if chunks[pos].CKType == "text" {
				tk := intValue(chunks[pos].TKNums)
				txt := chunks[pos].Text
				if tk >= remain {
					parts = append(parts, takeFromStart(txt, remain))
					remain = 0
					break
				}
				parts = append(parts, txt)
				remain -= tk
			}
			pos++
		}
	}
	return strings.Join(parts, "")
}

// Walk complete Unicode characters until the same tokenizer used by the
// merger has counted the requested context, without slicing a UTF-8 sequence.
func takeFromEnd(text string, tokens int) string {
	if tokens <= 0 {
		return ""
	}
	for i := len(text); i > 0; {
		_, n := utf8.DecodeLastRuneInString(text[:i])
		i -= n
		if tokenizeStr(text[i:]) >= tokens {
			return text[i:]
		}
	}
	return text
}

func takeFromStart(text string, tokens int) string {
	if tokens <= 0 {
		return ""
	}
	for i := 0; i < len(text); {
		_, n := utf8.DecodeRuneInString(text[i:])
		i += n
		if tokenizeStr(text[:i]) >= tokens {
			return text[:i]
		}
	}
	return text
}

// Each outer group represents independent chapters. Only visible text counts toward the limit.
func mergeByTokenSizeFromJSON(perItem [][]schema.ChunkDoc, chunkTokens int, overlappedPct float64, pattern *chunk.DelimiterPattern) [][]schema.ChunkDoc {
	overlappedPct = min(90, max(0, overlappedPct))
	if pattern == nil {
		pattern = chunk.CompileDelimiterPatternList(chunk.ParseDelimiterField("\n!?。；！？"))
	}
	target := max(1, int(float64(chunkTokens)*(100-overlappedPct)/100))
	result := make([][]schema.ChunkDoc, len(perItem))
	for i, rows := range perItem {
		var merged []schema.ChunkDoc
		var current schema.ChunkDoc
		prefix, running := 0, 0
		flush := func() {
			if current.Text != "" {
				merged = append(merged, current)
			}
			current = schema.ChunkDoc{}
			prefix, running = 0, 0
		}
		for _, row := range rows {
			if row.CKType != "text" {
				flush()
				merged = append(merged, cloneChunkDoc(row))
				continue
			}
			row.Text = chunk.NormalizeTextNewlines(removeTag(row.Text))
			if row.Text == "" {
				continue
			}
			isolated := row.ImgID != "" || row.Image != ""
			if isolated || chunkTokens <= 0 {
				flush()
			}
			if chunkTokens <= 0 {
				merged = append(merged, cloneChunkDoc(row))
				continue
			}
			total := utf8.RuneCountInString(row.Text)
			start := 0
			for _, piece := range tokenPieces(row.Text, target, pattern) {
				part := textSlice(row, piece, start, total)
				join := ""
				if start == 0 && !strings.HasSuffix(current.Text, "\n") && !strings.HasPrefix(piece, "\n") {
					join = "\n"
				}
				start += utf8.RuneCountInString(piece)
				cost := intValue(part.TKNums)
				if current.Text == "" {
					current, running = part, cost
					continue
				}
				// Tokenization may fuse adjacent atoms or charge extra tokens
				// for a separator. Enforce both bounds, storing the true size.
				body := ""
				if running+cost <= chunkTokens {
					body = current.Text + join + piece
				}
				if size := tokenizeStr(body); body != "" && size <= chunkTokens {
					running += cost
					current.Text, current.TKNums = body, intPtr(size)
					current.PDFPositions = extendRawJSONArray(current.PDFPositions, part.PDFPositions)
					current.Positions = extendRawJSONArray(current.Positions, part.Positions)
					continue
				}
				previous, oldPrefix := current, prefix
				flush()
				current, running = part, cost
				if overlappedPct <= 0 {
					continue
				}
				// Do not propagate a previous overlap through successive chunks.
				runes := []rune(previous.Text)
				keep := int(math.Ceil(float64(len(runes)-oldPrefix) * overlappedPct / 100))
				for ; keep > 0; keep /= 2 {
					body = string(runes[len(runes)-keep:]) + join + piece
					size := tokenizeStr(body)
					if size > chunkTokens {
						continue
					}
					current.Text, current.TKNums = body, intPtr(size)
					current.PDFPositions = extendRawJSONArray(positionSlice(previous.PDFPositions, len(runes)-keep, len(runes), len(runes)), part.PDFPositions)
					current.Positions = extendRawJSONArray(positionSlice(previous.Positions, len(runes)-keep, len(runes), len(runes)), part.Positions)
					prefix, running = keep+len(join), size
					break
				}
			}
			if isolated {
				flush()
			}
		}
		flush()
		result[i] = merged
	}
	return result
}

func tokenPieces(text string, budget int, pattern *chunk.DelimiterPattern) []string {
	if tokenizeStr(text) <= budget {
		return []string{text}
	}
	spans := pattern.Split(text)
	if len(spans) == 0 {
		return tokenizer.SplitByTokenLimit(text, budget)
	}
	var pieces []string
	for _, span := range spans {
		pieces = append(pieces, tokenizer.SplitByTokenLimit(text[span[0]:span[1]], budget)...)
	}
	return pieces
}

func cloneChunkDoc(in schema.ChunkDoc) schema.ChunkDoc {
	out := in
	out.PDFPositions = append(json.RawMessage(nil), in.PDFPositions...)
	out.Positions = append(json.RawMessage(nil), in.Positions...)
	out.TopInt = append([]int(nil), in.TopInt...)
	if in.TKNums != nil {
		v := *in.TKNums
		out.TKNums = &v
	}
	if in.ChunkOrderInt != nil {
		v := *in.ChunkOrderInt
		out.ChunkOrderInt = &v
	}
	if in.PageNumber != nil {
		v := *in.PageNumber
		out.PageNumber = &v
	}
	if in.Extra != nil {
		out.Extra = make(map[string]json.RawMessage, len(in.Extra))
		for k, v := range in.Extra {
			out.Extra[k] = append(json.RawMessage(nil), v...)
		}
	}
	return out
}

func extendRawJSONArray(a, b json.RawMessage) json.RawMessage {
	if len(a) == 0 {
		return append(json.RawMessage(nil), b...)
	}
	if len(b) == 0 {
		return a
	}
	var arrA, arrB []json.RawMessage
	if err := json.Unmarshal(a, &arrA); err != nil {
		return append(json.RawMessage(nil), b...)
	}
	if err := json.Unmarshal(b, &arrB); err != nil {
		return a
	}
	for _, point := range arrB {
		if len(arrA) == 0 || !bytes.Equal(arrA[len(arrA)-1], point) {
			arrA = append(arrA, point)
		}
	}
	out, err := json.Marshal(arrA)
	if err != nil {
		return a
	}
	return out
}

func flatten(perItem [][]schema.ChunkDoc) []schema.ChunkDoc {
	var out []schema.ChunkDoc
	for _, cs := range perItem {
		out = append(out, cs...)
	}
	return out
}

func splitByChildren(chunks []schema.ChunkDoc, pattern *chunk.DelimiterPattern) []schema.ChunkDoc {
	if pattern == nil {
		return chunks
	}
	var out []schema.ChunkDoc
	for _, ck := range chunks {
		if ck.DocType != "text" {
			out = append(out, ck)
			continue
		}
		out = append(out, splitByDelim(ck, pattern, true)...)
	}
	return out
}

func applyChildrenDelim(segs []string, pattern *chunk.DelimiterPattern) []schema.ChunkDoc {
	out := make([]schema.ChunkDoc, 0, len(segs))
	for _, s := range segs {
		out = append(out, schema.ChunkDoc{Text: s, DocType: "text", CKType: "text", TKNums: intPtr(tokenizeStr(s))})
	}
	return splitByChildren(out, pattern)
}

// stringFromInputs returns the string value at the first matching key
// in `keys`, or ("", false) when none is set.
func stringFromInputs(inputs map[string]any, keys ...string) (string, bool) {
	for _, k := range keys {
		if v, ok := inputs[k].(string); ok {
			return v, true
		}
	}
	return "", false
}

// chunksFromInputs returns the chunk list from inputs as a uniform
// []map[string]any, or nil when absent. Both []map[string]any (the
// JSON-decoded form) and []any (the slice-of-mixed form) are handled.
//
// Two upstream keys are accepted, in priority order:
//
//   - "chunks" — canonical post-chunker shape (chunker → chunker
//     re-entry, test fixtures, downstream stages).
//   - "json"   — the parser-structured-output key (Parser
//     component emits under "json"; we accept it
//     so a token-chunker can run directly after
//     a parser without an intermediate reshape).
func chunksFromInputs(inputs map[string]any) []schema.ChunkDoc {
	for _, key := range []string{"chunks", "json"} {
		v, ok := inputs[key]
		if !ok {
			continue
		}
		chunks, found, err := schema.ChunkDocsFromAny(v)
		if err == nil && found {
			return chunks
		}
	}
	return nil
}

func intValue(v *int) int {
	if v == nil {
		return 0
	}
	return *v
}

func intPtr(v int) *int { return &v }

// init registers TokenChunker under CategoryIngestion.
func init() {
	MustRegisterChunker(ComponentNameTokenChunker)
}
