package parser

import (
	"archive/zip"
	"bytes"
	"encoding/xml"
	"fmt"
	"path"
	"regexp"
	"strings"
)

// The native converter includes running matter in the rendered Markdown.
// Empty only referenced header/footer parts, never remove matching body text.
func removeDOCXHeaderFooter(data []byte) ([]byte, error) {
	if len(data) > MaxDocumentBytes {
		return nil, fmt.Errorf("DOCX exceeds document limit")
	}
	a, err := openOfficeArchive(data)
	if err != nil {
		return nil, err
	}
	const rels = "word/_rels/document.xml.rels"
	if a.files[rels] == nil {
		return data, nil
	}
	var refs relationships
	if err = a.decode(rels, &refs); err != nil {
		return nil, err
	}
	replacements := make(map[string]string)
	for _, ref := range refs.Items {
		if ref.Mode != "" && ref.Mode != "Internal" {
			continue
		}
		var tag string
		switch path.Base(ref.Type) {
		case "header":
			tag = "hdr"
		case "footer":
			tag = "ftr"
		default:
			continue
		}
		target := strings.TrimPrefix(path.Join("/word", ref.Target), "/")
		if path.IsAbs(ref.Target) {
			target = strings.TrimPrefix(path.Clean(ref.Target), "/")
		}
		if a.files[target] == nil || replacements[target] != "" {
			continue
		}
		var root struct{ XMLName xml.Name }
		if err := a.decode(target, &root); err != nil {
			return nil, err
		}
		if root.XMLName.Local != tag {
			return nil, fmt.Errorf("invalid DOCX %s reference", tag)
		}
		replacements[target] = `<w:` + tag + ` xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p/></w:` + tag + `>`
	}
	if len(replacements) == 0 {
		return data, nil
	}
	var buf bytes.Buffer
	dst := zip.NewWriter(&buf)
	for name, file := range a.files {
		if body := replacements[name]; body != "" {
			out, err := dst.Create(name)
			if err != nil {
				return nil, err
			}
			if _, err = out.Write([]byte(body)); err != nil {
				return nil, err
			}
		} else if err := dst.Copy(file); err != nil {
			return nil, err
		}
	}
	if err := dst.Close(); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

var docxPageLeader = regexp.MustCompile(`(?:\.{2,}|…{2,}|·{2,}| {2,}|\t)\s*[0-9]+\s*$`)

func isDOCXBodyBlock(item map[string]any) bool {
	return item["ck_type"] == "heading" || item["layout_type"] == "table" || item["image"] != nil
}

func removeDOCXTOC(items []map[string]any, english bool) []map[string]any {
	var titles []string
	for _, item := range items {
		if text := itemText(item); item["ck_type"] == "heading" && text != "" && !isTOCHeading(text) {
			titles = append(titles, strings.ToLower(text))
		}
	}
	out := items[:0]
	for i := 0; i < len(items); {
		if !isTOCHeading(itemText(items[i])) {
			out = append(out, items[i])
			i++
			continue
		}
		i++
		start := i
		for i < len(items) {
			item := items[i]
			if isDOCXBodyBlock(item) {
				break
			}
			text := strings.ToLower(itemText(item))
			if text == "" || docxPageLeader.MatchString(text) {
				i++
				continue
			}
			matches := false
			for _, title := range titles {
				if strings.HasPrefix(text, title) || strings.HasPrefix(title, text) {
					matches = true
					break
				}
			}
			if !matches {
				break
			}
			i++
		}
		if i == start && i < len(items) && !isDOCXBodyBlock(items[i]) {
			// No outline match. Fall back to the first repeated title.
			prefix := tocPrefix(itemText(items[i]), english)
			i++
			for j := i; j < min(i+128, len(items)); j++ {
				if isDOCXBodyBlock(items[j]) {
					break
				}
				if strings.HasPrefix(itemText(items[j]), prefix) {
					i = j
					break
				}
			}
		}
	}
	return out
}

// Reuse the Word rules for Markdown, inspecting at most the first entry
// plus 128 non-empty lines past a contents heading. Copy retained lines
// verbatim so fenced blocks, table syntax and heading levels survive.
func removeDOCXMarkdownTOC(markdown string) string {
	// Classify the document once. A short, multilingual contents window
	// can give a different answer for each occurrence of the same heading.
	sample := make([]string, 0, tocLanguageSampleSize)
	for line := range strings.SplitSeq(markdown, "\n") {
		if text := strings.TrimSpace(line); text != "" {
			sample = append(sample, text)
			if len(sample) == tocLanguageSampleSize {
				break
			}
		}
	}
	english := isEnglishTexts(sample)
	var out strings.Builder
	for len(markdown) > 0 {
		line, after, found := strings.Cut(markdown, "\n")
		title := strings.TrimSpace(strings.TrimLeft(strings.TrimSpace(line), "#"))
		if !isTOCHeading(title) {
			out.WriteString(line)
			if found {
				out.WriteByte('\n')
			}
			markdown = after
			continue
		}
		window := []map[string]any{{"text": title}}
		remaining := after
		for len(window) < 130 && remaining != "" {
			start := len(remaining)
			next, rest, _ := strings.Cut(remaining, "\n")
			remaining = rest
			next = strings.TrimSpace(next)
			if next == "" {
				continue
			}
			item := map[string]any{"text": next, "offset": start}
			if strings.HasPrefix(next, "#") {
				item["ck_type"] = "heading"
				item["text"] = strings.TrimSpace(strings.TrimLeft(next, "#"))
			} else if strings.HasPrefix(next, "|") || strings.HasPrefix(next, "![") {
				item["layout_type"] = "table"
			}
			window = append(window, item)
			if item["ck_type"] != nil || item["layout_type"] != nil {
				break
			}
		}
		kept := removeDOCXTOC(window, english)
		if len(kept) > 0 {
			remaining = after[len(after)-kept[0]["offset"].(int):]
		}
		markdown = remaining
	}
	return out.String()
}
