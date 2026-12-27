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

// TitleChunker dispatches to the group and hierarchy strategies. Both
// prefer parser-supplied outlines, then explicit rules and layout hints.
// If no configured rule matches, numbered headings can fill in body rows.
package chunker

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
	"multirag/internal/ingestion/component/globals"
	"multirag/internal/ingestion/component/schema"
)

const ComponentNameTitleChunker = "TitleChunker"

type titleChunkerParam struct {
	schema.TitleChunkerParam
}

func (p *titleChunkerParam) Update(conf map[string]any) {
	if conf == nil {
		return
	}
	if v, ok := conf["method"].(string); ok {
		p.TitleChunkerParam.Method = v
	}
	if v, ok := conf["levels"].([]any); ok {
		p.TitleChunkerParam.Levels = parseLevels(v)
	} else if v, ok := conf["levels"].([][]string); ok {
		p.TitleChunkerParam.Levels = v
	}
	if v, ok := schema.NumericFromAny(conf["hierarchy"]); ok {
		n := int(v)
		p.TitleChunkerParam.Hierarchy = &n
	}
	if v, ok := conf["include_heading_content"].(bool); ok {
		p.TitleChunkerParam.IncludeHeadingContent = v
	}
	if v, ok := conf["root_chunk_as_heading"].(bool); ok {
		p.TitleChunkerParam.RootChunkAsHeading = v
	}
}

// parseLevels accepts a [[string]] representation — the natural
// JSON form — and rebroadcasts the strings verbatim. Stricter
// validation lives in schema.TitleChunkerParam.Validate.
func parseLevels(in []any) [][]string {
	out := make([][]string, 0, len(in))
	for _, lvl := range in {
		group, ok := lvl.([]any)
		if !ok {
			continue
		}
		row := make([]string, 0, len(group))
		for _, pat := range group {
			if s, ok := pat.(string); ok && s != "" {
				row = append(row, s)
			}
		}
		if len(row) > 0 {
			out = append(out, row)
		}
	}
	return out
}

func defaultsTitle() titleChunkerParam {
	return titleChunkerParam{TitleChunkerParam: schema.TitleChunkerParam{}.Defaults()}
}

// selectLevelGroup mirrors common.py:select_level_group. Returns the
// regex-list family with the highest hit count across the input
// lines.
func selectLevelGroup(lines []string, rawLevels [][]string) []string {
	if len(rawLevels) == 0 {
		return nil
	}
	hits := make([]int, len(rawLevels))
	for i, group := range rawLevels {
		for _, line := range lines {
			text := trim(line)
			if text == "" {
				continue
			}
			// Mirror common.py:select_level_group — a bullet-looking
			// line cannot count as a heading hit for any family.
			if notBullet(text) {
				continue
			}
			for _, pattern := range group {
				if re := compileLevelPattern(pattern); re != nil {
					if re.MatchString(text) {
						hits[i]++
						break
					}
				}
			}
		}
	}
	bestIdx := -1
	best := 0
	for i, h := range hits {
		if h > best {
			best = h
			bestIdx = i
		}
	}
	if bestIdx < 0 {
		return nil
	}
	group := make([]string, 0, len(rawLevels[bestIdx]))
	for _, p := range rawLevels[bestIdx] {
		if p != "" {
			group = append(group, p)
		}
	}
	return group
}

// matchRegexLevel mirrors common.py:match_regex_level. Levels are
// 1-indexed; "" or no-match returns 0 (BODY).
func matchRegexLevel(text string, group []string) int {
	stripped := trim(text)
	if stripped == "" {
		return 0
	}
	// Mirror common.py:match_regex_level — a bullet-looking line is not
	// a heading regardless of the regex family.
	if notBullet(stripped) {
		return 0
	}
	for lvl, pattern := range group {
		re := compileLevelPattern(pattern)
		if re != nil && re.MatchString(stripped) {
			return lvl + 1
		}
	}
	return 0
}

// notBulletPatterns mirrors rag/nlp.not_bullet. A line matching any of
// these looks like a numbered/bulleted list item rather than a section
// heading, so it must not be promoted to a title level by the regex
// families.
var notBulletPatterns = []*regexp.Regexp{
	regexp.MustCompile(`^0`),
	regexp.MustCompile(`^[0-9]+ +[0-9~个只-]`),
	regexp.MustCompile(`^[0-9]+\.{2,}`),
	regexp.MustCompile(`^[0-9]+(\.[0-9]+){2,}[的中]`),
}

// notBullet mirrors rag/nlp.not_bullet: true when the line looks like a
// numbered/bulleted list entry rather than a genuine section heading.
func notBullet(s string) bool {
	for _, re := range notBulletPatterns {
		if re.MatchString(s) {
			return true
		}
	}
	return false
}

// notTitlePatterns mirrors rag/nlp.not_title:
//   - notTitleException: `第...条` is always a title (never "not a title").
//   - notTitlePunct: a body line typically carries one of these punctuation
//     marks, so their presence flags the line as body text.
var (
	notTitleException = regexp.MustCompile(`^第[零一二三四五六七八九十百0-9]+条`)
	notTitlePunct     = regexp.MustCompile(`[,;，。；！!]`)
	numericOnly       = regexp.MustCompile(`^[0-9]+$`)
	layoutHeadingRe   = regexp.MustCompile(`(?i)(section|title|head)`)
)

// notTitle mirrors rag/nlp.not_title. Returns true when the line looks
// like body text rather than a section heading, so layout-based heading
// detection must skip it.
func notTitle(s string) bool {
	if notTitleException.MatchString(s) {
		return false
	}
	if len(strings.Fields(s)) > 12 || (!strings.Contains(s, " ") && utf8.RuneCountInString(s) >= 32) {
		return true
	}
	return notTitlePunct.MatchString(s)
}

// beforeAt mirrors python's `text.split("@")[0]` (used by
// match_layout_level / not_title): the part of the line before the first
// "@" separator, whitespace-trimmed.
func beforeAt(s string) string {
	if i := strings.Index(s, "@"); i >= 0 {
		return strings.TrimSpace(s[:i])
	}
	return strings.TrimSpace(s)
}

// matchLayoutLevel mirrors common.py:match_layout_level. When the
// record's layout field flags it as a section/title/head and the text is
// title-like (not not_title), the record is promoted to `fallback_level`
// (common.py:resolve_frequency_levels sets this to len(level_group) + 1).
// Otherwise it stays BODY_LEVEL.
func matchLayoutLevel(text, layout string, fallbackLevel int) int {
	if layoutHeadingRe.MatchString(layout) && !notTitle(beforeAt(text)) {
		return fallbackLevel
	}
	return bodyLevel
}

// isColonTitle checks the length after the final sentence boundary.
// LastIndexAny returns a byte offset, so skip the entire punctuation rune.
func isColonTitle(text string) bool {
	end, width := utf8.DecodeLastRuneInString(text)
	if end != ':' && end != '：' {
		return false
	}
	body := text[:len(text)-width]
	last := strings.LastIndexAny(body, "。？！!?;；.")
	if last < 0 {
		return false
	}
	_, width = utf8.DecodeRuneInString(body[last:])
	return utf8.RuneCountInString(strings.TrimSpace(body[last+width:])) >= 32
}

// resolveTitleLevels mirrors common.py:resolve_frequency_levels over the
// full record stream. It is the "frequency" branch of
// common.py:resolve_title_levels. The outline branch
// (common.py:resolve_outline_levels) is handled by resolveOutlineLevels and
// tried first in newLevelContext.
//
// For each record:
//   - a non-text record is pinned to BODY_LEVEL directly (python skips
//     regex/layout detection for doc_type_kwd != "text");
//   - short and numeric-only lines remain body text;
//   - other lines prefer configured patterns, then structural and layout hints.
//
// fallback_level is len(selected_group) + 1, exactly as in python.
func resolveTitleLevels(records []lineRecord, p *titleChunkerParam) []int {
	lines := make([]string, len(records))
	for i, r := range records {
		lines[i] = r.text
	}
	group := selectLevelGroup(lines, p.Levels)
	fallbackLevel := len(group) + 1
	out := make([]int, len(records))
	for i, rec := range records {
		if !rec.isText() {
			out[i] = bodyLevel
			continue
		}
		text := beforeAt(rec.text)
		if utf8.RuneCountInString(text) <= 1 || numericOnly.MatchString(text) {
			out[i] = bodyLevel
			continue
		}
		if lvl := matchRegexLevel(rec.text, group); lvl != 0 {
			out[i] = lvl
			continue
		}
		if rec.ckType == "heading" || isColonTitle(text) {
			out[i] = fallbackLevel
			continue
		}
		out[i] = matchLayoutLevel(rec.text, rec.layout, fallbackLevel)
	}
	if len(group) == 0 || !slices.ContainsFunc(out, func(level int) bool { return level < bodyLevel }) {
		applyNumberedLevels(records, out)
	}
	return out
}

// Mirrors the first four families of core.nlp.BULLET_PATTERN. Markdown
// levels stay under the user's explicit rules.
var bulletPatterns = [][]*regexp.Regexp{
	// Group 0 — Chinese legal (编/章/节/条)
	{
		regexp.MustCompile(`^第[零一二三四五六七八九十百0-9]+(分?编|部分)`),
		regexp.MustCompile(`^第[零一二三四五六七八九十百0-9]+章`),
		regexp.MustCompile(`^第[零一二三四五六七八九十百0-9]+节`),
		regexp.MustCompile(`^第[零一二三四五六七八九十百0-9]+条`),
		regexp.MustCompile(`^[\(（][零一二三四五六七八九十百]+[\)）]`),
	},
	// Group 1 — Numbering (1., 1.1, 1.1.1)
	{
		regexp.MustCompile(`^第[0-9]+章`),
		regexp.MustCompile(`^第[0-9]+节`),
		regexp.MustCompile(`^[0-9]{0,2}[\. 、]`),
		regexp.MustCompile(`^[0-9]{0,2}\.[0-9]{0,2}[^a-zA-Z/%~-]`),
		regexp.MustCompile(`^[0-9]{0,2}\.[0-9]{0,2}\.[0-9]{0,2}`),
		regexp.MustCompile(`^[0-9]{0,2}\.[0-9]{0,2}\.[0-9]{0,2}\.[0-9]{0,2}`),
	},
	// Group 2 — Chinese numbering (一、, (一))
	{
		regexp.MustCompile(`^第[零一二三四五六七八九十百0-9]+章`),
		regexp.MustCompile(`^第[零一二三四五六七八九十百0-9]+节`),
		regexp.MustCompile(`^[零一二三四五六七八九十百]+[ 、]`),
		regexp.MustCompile(`^[\(（][零一二三四五六七八九十百]+[\)）]`),
		regexp.MustCompile(`^[\(（][0-9]{0,2}[\)）]`),
	},
	// Group 3 — English legal
	{
		regexp.MustCompile(`^PART (ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN)`),
		regexp.MustCompile(`^Chapter (I+V?|VI*|XI|IX|X)`),
		regexp.MustCompile(`^Section [0-9]+`),
		regexp.MustCompile(`^Article [0-9]+`),
	},
}

// applyNumberedLevels chooses the most frequent family. The first family
// wins ties and explicit layout levels are never overwritten.
func applyNumberedLevels(records []lineRecord, levels []int) {
	best := 0
	var selected []*regexp.Regexp
	for _, family := range bulletPatterns {
		hits := 0
		for _, rec := range records {
			if rec.isText() && numberedLevel(rec.text, family) > 0 {
				hits++
			}
		}
		if hits > best {
			selected, best = family, hits
		}
	}
	if best == 0 {
		return
	}
	for i, rec := range records {
		if rec.isText() && levels[i] == bodyLevel {
			if level := numberedLevel(rec.text, selected); level > 0 {
				levels[i] = level
			}
		}
	}
}

func numberedLevel(text string, family []*regexp.Regexp) int {
	text = strings.TrimSpace(text)
	if text == "" || notBullet(text) {
		return 0
	}
	for i, pattern := range family {
		if pattern.MatchString(text) {
			return i + 1
		}
	}
	return 0
}

// outlineEntry is one PDF bookmark/heading from the parser-supplied
// outline, mirroring Python extract_pdf_outlines' (text, level, page)
// tuple. The page is unused by title detection.
type outlineEntry struct {
	title string
	level int
}

// outlineSimilarity mirrors common.py:_outline_similarity: the Jaccard
// overlap of character bigrams between two strings. It is rune-based so it
// matches Python's code-point indexing (str[i] is a Unicode character, not
// a byte). The right-hand bigram set is capped at min(len(left), len(right)-1)
// characters, exactly as the Python range() does.
func outlineSimilarity(left, right string) float64 {
	lr := []rune(left)
	rr := []rune(right)
	leftPairs := make(map[string]struct{}, max(0, len(lr)-1))
	for i := 0; i+1 < len(lr); i++ {
		leftPairs[string(lr[i])+string(lr[i+1])] = struct{}{}
	}
	n := len(lr)
	if m := len(rr) - 1; m < n {
		n = m
	}
	if n < 0 {
		n = 0
	}
	rightPairs := make(map[string]struct{}, n)
	for i := 0; i < n; i++ {
		rightPairs[string(rr[i])+string(rr[i+1])] = struct{}{}
	}
	denom := len(leftPairs)
	if len(rightPairs) > denom {
		denom = len(rightPairs)
	}
	if denom == 0 {
		return 0
	}
	inter := 0
	for k := range leftPairs {
		if _, ok := rightPairs[k]; ok {
			inter++
		}
	}
	return float64(inter) / float64(denom)
}

// resolveOutlineLevels mirrors common.py:resolve_outline_levels. Each text
// record is matched against the outline by character-bigram similarity (>0.8
// assigns level+1); unmatched records stay BODY_LEVEL. It returns ok=false
// when there is no outline, or when the outline is too sparse relative to the
// record count (len(outlines)/len(records) <= 0.03), in which case the
// caller falls back to frequency-based detection. mostLevel mirrors Python's
// max(1, max_outline_level).
func resolveOutlineLevels(records []lineRecord, outline []outlineEntry) (levels []int, mostLevel int, ok bool) {
	if len(outline) == 0 || len(records) == 0 {
		return nil, 0, false
	}
	if float64(len(outline))/float64(len(records)) <= 0.03 {
		return nil, 0, false
	}
	maxLevel := 0
	for _, o := range outline {
		if o.level > maxLevel {
			maxLevel = o.level
		}
	}
	levels = make([]int, len(records))
	for i, rec := range records {
		if !rec.isText() {
			levels[i] = bodyLevel
			continue
		}
		matched := 0
		for _, o := range outline {
			if outlineSimilarity(o.title, rec.text) > 0.8 {
				matched = o.level + 1
				break
			}
		}
		if matched == 0 {
			levels[i] = bodyLevel
		} else {
			levels[i] = matched
		}
	}
	return levels, max(1, maxLevel), true
}

// outlineFromInputs reads the parser-supplied PDF outline from the upstream
// file metadata (file.outline, written by the ingestion PDF parser's
// outlinesToFileMeta) and normalizes it into the chunker's outlineEntry
// shape. Returns nil when no outline is present, so callers fall back to
// frequency-based title detection. Numbers are coerced from int/float64
// because the runtime may hand the chunker a JSON-decoded payload.
func outlineFromInputs(inputs map[string]any) []outlineEntry {
	file, _ := inputs["file"].(map[string]any)
	if file == nil {
		return nil
	}
	raw, _ := file["outline"].([]any)
	if outlines, ok := file["outline"].([]map[string]any); ok {
		raw = make([]any, len(outlines))
		for i := range outlines {
			raw[i] = outlines[i]
		}
	}
	if len(raw) == 0 {
		return nil
	}
	out := make([]outlineEntry, 0, len(raw))
	for _, item := range raw {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		title, _ := m["title"].(string)
		if strings.TrimSpace(title) == "" {
			continue
		}
		out = append(out, outlineEntry{title: title, level: anyToInt(m["level"])})
	}
	return out
}

func anyToInt(v any) int {
	switch t := v.(type) {
	case int:
		return t
	case int64:
		return int(t)
	case float64:
		return int(t)
	case float32:
		return int(t)
	default:
		return 0
	}
}

// bodyLevel is the sentinel python uses for non-heading lines. We use
// the same large int (sys.maxsize - 1) for parity. Practically this
// just needs to be "larger than any realistic heading level"; tests
// only check relative ordering.
const bodyLevel = 1<<31 - 1

// lineRecords mirrors common.py:extract_line_records' markdown/text/html
// branch. Returns one record per non-empty input line.
func lineRecordsFromText(text string) []lineRecord {
	if text == "" {
		return nil
	}
	out := make([]lineRecord, 0)
	for _, ln := range strings.Split(text, "\n") {
		if trim(ln) == "" {
			continue
		}
		out = append(out, lineRecord{
			text:         ln,
			docType:      "text",
			imgID:        nil,
			layout:       "",
			pdfPositions: nil,
			positions:    nil,
		})
	}
	return out
}

// lineRecord is the internal common shape — same fields as
// common.py:extract_line_records yields. Used by Group/Hierarchy
// chunk-builders.
type lineRecord struct {
	text         string
	docType      string
	imgID        *string
	image        string
	layout       string
	ckType       string
	pdfPositions json.RawMessage
	positions    json.RawMessage
	parentMeta   map[string]any
}

func (r lineRecord) textOrEmpty() string { return r.text }
func (r lineRecord) isText() bool        { return r.docType == "text" }

// trim mirrors python's str.strip(): remove leading/trailing Unicode
// whitespace. Used for emptiness checks and regex matching so the Go
// port matches python's `text.strip()` exactly.
func trim(s string) string {
	return strings.TrimSpace(s)
}

// compileLevelPattern returns a compiled regex for `pattern`. Returns
// nil on empty/error to skip the entry — same effect as a regex
// mismatch in python (the row falls through to body).
//
// Python's match_regex_level / select_level_group use `re.match`, which
// anchors at the START of the string (not the end). We mirror that by
// prepending `^` (unless the caller already anchored) so Go's
// MatchString behaves exactly like re.match.
func compileLevelPattern(pattern string) *regexp.Regexp {
	if pattern == "" {
		return nil
	}
	anchored := pattern
	if !strings.HasPrefix(pattern, "^") {
		anchored = "^(?:" + pattern + ")"
	}
	re, err := regexp.Compile(anchored)
	if err != nil {
		return nil
	}
	return re
}

// LevelContext groups the level-detection artefacts (per-line levels
// + the most-common heading level) so the strategy implementations
// don't recompute.
type LevelContext struct {
	levels    []int
	mostLevel int
}

// newLevelContext resolves per-line heading levels, mirroring Python's
// resolve_title_levels: try the PDF outline branch first (when an outline is
// supplied and dense enough), otherwise fall back to frequency detection.
func newLevelContext(records []lineRecord, outline []outlineEntry, p *titleChunkerParam) LevelContext {
	if levels, mostLevel, ok := resolveOutlineLevels(records, outline); ok {
		return LevelContext{levels: levels, mostLevel: mostLevel}
	}
	levels := resolveTitleLevels(records, p)
	// most_level is the most-frequent non-body heading level
	// (common.py:resolve_frequency_levels). Python computes this via
	// Counter(levels).most_common() over the heading levels only. Walk
	// levels in input order so ties resolve to the first-encountered
	// level, matching python's insertion-order tie-break.
	counts := make(map[int]int)
	for _, lvl := range levels {
		if lvl < bodyLevel {
			counts[lvl]++
		}
	}
	most := 0
	best := 0
	for _, lvl := range levels {
		if c := counts[lvl]; c > best {
			best = c
			most = lvl
		}
	}
	return LevelContext{levels: levels, mostLevel: most}
}

func (lc LevelContext) Levels() []int {
	out := make([]int, len(lc.levels))
	copy(out, lc.levels)
	return out
}

// ---------------------------------------------------------------------------
// Component implementations
// ---------------------------------------------------------------------------

// TitleChunkerComponent dispatches based on `param.method`. Heading
// detection is shared (resolveTitleLevels); the actual chunk-build
// logic lives in group.go / hierarchy.go.
type TitleChunkerComponent struct {
	name  string
	param titleChunkerParam
}

// NewTitleChunker constructs a TitleChunker from the DSL param map.
// Errors here surface as canvas compile failures.
func NewTitleChunker(params map[string]any) (runtime.Component, error) {
	p := defaultsTitle()
	p.Method = "group" // default to group
	p.Update(params)
	if err := p.TitleChunkerParam.Validate(); err != nil {
		return nil, fmt.Errorf("TitleChunker: %w", err)
	}
	return &TitleChunkerComponent{
		name:  ComponentNameTitleChunker,
		param: p,
	}, nil
}

// Inputs is exposed so callers can introspect.
func (c *TitleChunkerComponent) Inputs() map[string]string { return ChunkerInputs }

// Outputs is exposed so callers can introspect.
func (c *TitleChunkerComponent) Outputs() map[string]string { return ChunkerOutputs }

// Invoke delegates to the chosen strategy (group or hierarchy).
func (c *TitleChunkerComponent) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	if inputs == nil {
		inputs = map[string]any{}
	}
	// `name` is read from the workflow-wide Globals bag (seeded at
	// pipeline start, published by the File component), not from the
	// upstream output map.
	name := globals.GlobalOrInput(ctx, inputs, "name", "")
	if name == "" {
		return map[string]any{
			"output_format": "chunks",
			"chunks":        []map[string]any{},
			"_ERROR":        "TitleChunker: missing required upstream field \"name\"",
		}, nil
	}
	switch c.param.Method {
	case "hierarchy":
		return invokeHierarchy(ctx, db, inputs, &c.param)
	case "group":
		return invokeGroup(ctx, db, inputs, &c.param)
	default:
		return map[string]any{
			"output_format": "chunks",
			"chunks":        []map[string]any{},
			"_ERROR":        fmt.Sprintf("TitleChunker: unsupported method %q", c.param.Method),
		}, nil
	}
}

// init registers TitleChunker under CategoryIngestion.
func init() {
	MustRegisterChunker(ComponentNameTitleChunker)
}
