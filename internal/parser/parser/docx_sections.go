package parser

import (
	"encoding/base64"
	"encoding/xml"
	"fmt"
	"html"
	"io"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Both Office backends expose flattened text. Walk the bounded document part
// for the original block boundaries and the positions of inline drawings.
type docxBody struct {
	items, figures                []map[string]any
	offsets                       []int
	text, table                   strings.Builder
	marker                        string
	start, tableDepth, tableIndex int
	heading, cellText             bool
}

func docxAttribute(element xml.StartElement, name string) string {
	for _, attr := range element.Attr {
		if attr.Name.Local == name {
			return attr.Value
		}
	}
	return ""
}

func (p *DOCXParser) readBody(a *officeArchive, targets map[string]string) (*docxBody, error) {
	raw, err := a.read("word/document.xml")
	if err != nil {
		return nil, err
	}
	dec := newOfficeXMLDecoder(raw)
	root := documentRoot{expected: "document"}
	b := &docxBody{}
	inBody, inText, foundBody := false, false, false
	var alternatives []bool
	var boxLines []string
	var outerHeading bool
	boxDepth, skipDepth := 0, 0
	for {
		token, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, fmt.Errorf("decode DOCX: %w", err)
		}
		if err := root.observe(token); err != nil {
			return nil, err
		}
		// Word may repeat a drawing as a VML fallback. Only suppress the
		// alternate branch after a text box was actually found.
		if skipDepth != 0 {
			if root.depth < skipDepth {
				skipDepth = 0
			}
			continue
		}
		switch t := token.(type) {
		case xml.StartElement:
			if t.Name.Local == "body" && root.depth == 2 {
				inBody, foundBody = true, true
			}
			if !inBody {
				continue
			}
			switch t.Name.Local {
			case "AlternateContent":
				alternatives = append(alternatives, false)
			case "Choice", "Fallback":
				if len(alternatives) > 0 && alternatives[len(alternatives)-1] {
					skipDepth = root.depth
				}
			case "txbxContent":
				if len(alternatives) > 0 {
					alternatives[len(alternatives)-1] = true
				}
				if p.structured && boxDepth == 0 {
					if err := b.paragraph(a); err != nil {
						return nil, err
					}
					outerHeading = b.heading
				}
				boxDepth++
			case "t":
				inText = true
			case "tab":
				b.text.WriteByte('\t')
			case "br", "cr":
				b.text.WriteByte('\n')
			case "p":
				b.start = b.text.Len()
				b.heading = false
			case "pStyle":
				style := strings.ToLower(strings.TrimSpace(docxAttribute(t, "val")))
				b.heading = b.heading || strings.HasPrefix(style, "heading") || strings.HasPrefix(style, "标题")
			case "outlineLvl":
				level, err := strconv.Atoi(docxAttribute(t, "val"))
				b.heading = err == nil && level >= 0 && level < 9
			case "tbl", "tr", "tc":
				if p.structured {
					if err := b.tableTag(a, t.Name.Local, true, p.flattenMedia); err != nil {
						return nil, err
					}
				}
			case "blip":
				file := targets[docxAttribute(t, "embed")]
				if file == "" {
					continue
				}
				if err := b.image(a, file, p); err != nil {
					return nil, err
				}
			}
		case xml.CharData:
			if inText {
				b.text.Write(t)
			}
		case xml.EndElement:
			if !inBody {
				continue
			}
			switch t.Name.Local {
			case "AlternateContent":
				alternatives = alternatives[:len(alternatives)-1]
			case "txbxContent":
				boxDepth--
				if p.structured && boxDepth == 0 {
					b.start = b.text.Len()
					b.heading = false
					if err := b.emitParagraph(a, strings.Join(boxLines, "\n")); err != nil {
						return nil, err
					}
					boxLines = nil
					b.heading = outerHeading
				}
			case "body":
				inBody = false
			case "t":
				inText = false
			case "p":
				b.rememberMarker()
				if p.structured && boxDepth > 0 {
					if value := strings.TrimSpace(b.text.String()[b.start:]); value != "" {
						boxLines = append(boxLines, value)
					}
					b.start = b.text.Len()
				} else if p.structured {
					if err := b.paragraph(a); err != nil {
						return nil, err
					}
				}
				b.text.WriteByte('\n')
				b.start = b.text.Len()
			case "tbl", "tr", "tc":
				if p.structured {
					if err := b.tableTag(a, t.Name.Local, false, p.flattenMedia); err != nil {
						return nil, err
					}
				}
			}
		}
	}
	if err := root.complete(); err != nil {
		return nil, err
	}
	if !foundBody {
		return nil, fmt.Errorf("DOCX requires document body")
	}
	text := b.text.String()
	for i, pos := range b.offsets {
		start, end := 0, len(text)
		if i > 0 {
			start = b.offsets[i-1]
		}
		if i+1 < len(b.offsets) {
			end = b.offsets[i+1]
		}
		above := docxFigureContext(text[start:pos], true)
		below := docxFigureContext(text[pos:end], false)
		marker, _ := b.figures[i]["marker"].(string)
		size := len(above) + len(below) + len(marker)
		if size > a.outputRemaining {
			return nil, fmt.Errorf("DOCX figure context exceeds output limit")
		}
		a.outputRemaining -= size
		b.figures[i]["context_above"] = above
		b.figures[i]["context_below"] = below
	}
	return b, nil
}

// Preserve the nearest non-empty block as a literal Markdown anchor, even
// for consecutive pictures that intentionally have no text between them.
func (b *docxBody) rememberMarker() {
	if text := strings.TrimSpace(b.text.String()[b.start:]); text != "" {
		b.marker = text
	}
}

// Read at most 512 complete characters from the side nearest the picture.
func docxFigureContext(raw string, above bool) string {
	s := strings.TrimSpace(raw)
	i := 0
	for count := 0; count < 512 && i < len(s); count++ {
		var size int
		if above {
			_, size = utf8.DecodeLastRuneInString(s[:len(s)-i])
		} else {
			_, size = utf8.DecodeRuneInString(s[i:])
		}
		i += size
	}
	if above {
		return s[len(s)-i:]
	}
	return s[:i]
}

func (b *docxBody) paragraph(a *officeArchive) error {
	value := b.text.String()[b.start:]
	b.start = b.text.Len()
	return b.emitParagraph(a, value)
}

func (b *docxBody) emitParagraph(a *officeArchive, value string) error {
	if strings.TrimSpace(value) == "" {
		return nil
	}
	if b.tableDepth > 0 {
		sep := ""
		if b.cellText {
			sep = "\n"
		}
		b.cellText = true
		return a.emit(&b.table, sep, html.EscapeString(value))
	}
	if len(value) > a.outputRemaining {
		return fmt.Errorf("DOCX text exceeds output limit")
	}
	a.outputRemaining -= len(value)
	item := map[string]any{"text": value, "image": nil, "doc_type_kwd": "text", "layout_type": "text"}
	if b.heading {
		item["ck_type"] = "heading"
		item["layout_type"] = "title"
	}
	b.items = append(b.items, item)
	return nil
}

func (b *docxBody) tableTag(a *officeArchive, name string, open, flatten bool) error {
	if open && name == "tbl" {
		if b.tableDepth == 0 {
			b.tableIndex = len(b.items)
		}
		b.tableDepth++
	}
	if b.tableDepth == 0 {
		return nil
	}
	tag := "tr"
	switch name {
	case "tbl":
		tag = "table"
	case "tc":
		tag = "td"
		b.cellText = false
	}
	if !open {
		tag = "/" + tag
	}
	if err := a.emit(&b.table, "<", tag, ">"); err != nil {
		return err
	}
	if open || name != "tbl" {
		return nil
	}
	b.tableDepth--
	if b.tableDepth == 0 {
		value := b.table.String()
		b.table.Reset()
		if value != "<table></table>" {
			item := map[string]any{"text": value, "image": nil, "doc_type_kwd": "table", "layout_type": "table"}
			if flatten {
				item["doc_type_kwd"] = "text"
			}
			// Images inside cells follow the single enclosing table.
			b.items = slices.Insert(b.items, b.tableIndex, item)
		}
	}
	return nil
}

func (b *docxBody) image(a *officeArchive, file string, p *DOCXParser) error {
	img, err := a.read(file)
	if err != nil {
		return err
	}
	if len(img) == 0 {
		return nil
	}
	size := base64.StdEncoding.EncodedLen(len(img))
	if size > a.outputRemaining {
		return fmt.Errorf("DOCX image exceeds output limit")
	}
	a.outputRemaining -= size
	encoded := base64.StdEncoding.EncodeToString(img)
	b.offsets = append(b.offsets, b.text.Len())
	b.rememberMarker()
	b.figures = append(b.figures, map[string]any{"image": encoded, "marker": b.marker})
	if p.structured {
		if b.tableDepth == 0 {
			if err := b.paragraph(a); err != nil {
				return err
			}
		}
		item := map[string]any{"text": "", "image": encoded, "doc_type_kwd": "image", "layout_type": "figure"}
		if p.flattenMedia {
			item["doc_type_kwd"] = "text"
		}
		b.items = append(b.items, item)
	}
	return nil
}
