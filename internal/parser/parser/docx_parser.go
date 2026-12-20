package parser

import (
	"encoding/base64"
	"encoding/xml"
	"fmt"
	"io"
	"path"
	"strings"

	"multirag/internal/utility"
)

type DOCXParser struct {
	officeParser
}

func NewDOCXParser() *DOCXParser {
	return &DOCXParser{officeParser{format: utility.FileTypeDOCX, libType: DefaultOfficeBackend, builtin: parseDOCX}}
}

func parseDOCX(a *officeArchive) (*Result, error) {
	data, err := a.read("word/document.xml")
	if err != nil {
		return nil, err
	}
	d := newOfficeXMLDecoder(data)
	var plain, markdown strings.Builder
	count := 0
	var paragraph strings.Builder
	inText := false
	root := documentRoot{expected: "document"}
	body := false
	for {
		token, err := d.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, fmt.Errorf("decode DOCX: %w", err)
		}
		if err := root.observe(token); err != nil {
			return nil, err
		}
		switch t := token.(type) {
		case xml.StartElement:
			switch t.Name.Local {
			case "body":
				body = true
			case "t":
				inText = true
			case "tab":
				paragraph.WriteString("\t")
			case "br", "cr":
				paragraph.WriteString("\n")
			}
		case xml.CharData:
			if inText {
				paragraph.Write(t)
			}
		case xml.EndElement:
			switch t.Name.Local {
			case "t":
				inText = false
			case "p":
				if count > 0 {
					if err := a.emit(&plain, "\n"); err != nil {
						return nil, err
					}
					if err := a.emit(&markdown, "\n\n"); err != nil {
						return nil, err
					}
				}
				if err := a.emit(&plain, paragraph.String()); err != nil {
					return nil, err
				}
				if err := a.emit(&markdown, paragraph.String()); err != nil {
					return nil, err
				}
				count++
				paragraph.Reset()
			}
		}
	}
	if err := root.complete(); err != nil {
		return nil, err
	}
	if !body {
		return nil, fmt.Errorf("DOCX requires document body")
	}
	return &Result{Text: plain.String(), Markdown: markdown.String()}, nil
}

// ParseWithResult reads embedded (never linked) images from the same bounded
// OPC archive on both the native and pure Go paths. Keep their order and
// surrounding text for the optional vision stage.
func (p *DOCXParser) ParseWithResult(name string, data []byte) ParseResult {
	out := p.officeParser.ParseWithResult(name, data)
	if out.Err != nil {
		return out
	}
	a, err := openOfficeArchive(data)
	if err != nil {
		return ParseResult{Err: err}
	}
	const part = "word/_rels/document.xml.rels"
	if a.files[part] == nil {
		return out
	}
	var relationships struct {
		Entries []struct {
			ID     string `xml:"Id,attr"`
			Target string `xml:"Target,attr"`
			Mode   string `xml:"TargetMode,attr"`
		} `xml:"Relationship"`
	}
	if err := a.decode(part, &relationships); err != nil {
		return ParseResult{Err: err}
	}
	targets := make(map[string]string)
	for _, rel := range relationships.Entries {
		if rel.Mode != "" && rel.Mode != "Internal" {
			continue
		}
		file := path.Join("word", rel.Target)
		if strings.HasPrefix(file, "word/media/") && a.files[file] != nil {
			targets[rel.ID] = file
		}
	}
	if len(targets) == 0 {
		return out
	}
	raw, err := a.read("word/document.xml")
	if err != nil {
		return ParseResult{Err: err}
	}
	dec := newOfficeXMLDecoder(raw)
	var text strings.Builder
	var figures []map[string]any
	var positions []int
	for {
		token, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return ParseResult{Err: err}
		}
		start, ok := token.(xml.StartElement)
		if !ok {
			continue
		}
		switch start.Name.Local {
		case "t":
			var s string
			if err := dec.DecodeElement(&s, &start); err != nil {
				return ParseResult{Err: err}
			}
			text.WriteString(s)
		case "blip":
			for _, attr := range start.Attr {
				file := targets[attr.Value]
				if attr.Name.Local != "embed" || file == "" {
					continue
				}
				img, err := a.read(file)
				if err != nil {
					return ParseResult{Err: err}
				}
				positions = append(positions, text.Len())
				figures = append(figures, map[string]any{"image": base64.StdEncoding.EncodeToString(img)})
			}
		}
	}
	if len(figures) > 0 {
		const window = 512
		body := text.String()
		for i, pos := range positions {
			above := strings.ToValidUTF8(body[max(0, pos-window):pos], "")
			below := strings.ToValidUTF8(body[pos:min(len(body), pos+window)], "")
			figures[i]["context_above"] = above
			figures[i]["context_below"] = below
			figures[i]["marker"] = above
		}
		out.File["figures"] = figures
	}
	return out
}
