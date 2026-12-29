package parser

import (
	"context"
	"encoding/xml"
	"fmt"
	"io"
	"path"
	"strings"

	"multirag/internal/utility"
)

type DOCXParser struct {
	officeParser
	structured                    bool
	flattenMedia                  bool
	removeTOC, removeHeaderFooter bool
}

func NewDOCXParser() *DOCXParser {
	return &DOCXParser{officeParser: officeParser{format: utility.FileTypeDOCX, libType: DefaultOfficeBackend, builtin: parseDOCX}}
}

// ConfigureFromSetup selects the pipeline payload. Direct callers keep Markdown.
func (p *DOCXParser) ConfigureFromSetup(setup map[string]any) {
	if p == nil {
		return
	}
	format, _ := setup["output_format"].(string)
	p.structured = strings.EqualFold(format, "json")
	p.flattenMedia, _ = setup["flatten_media_to_text"].(bool)
	p.removeTOC, _ = setup["remove_toc"].(bool)
	p.removeHeaderFooter, _ = setup["remove_header_footer"].(bool)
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
func (p *DOCXParser) ParseWithResult(ctx context.Context, name string, data []byte) ParseResult {
	if err := ctx.Err(); err != nil {
		return ParseResult{Err: err}
	}

	// The builtin reader already visits only the main document part.
	if p.removeHeaderFooter && p.libType == OfficeOxide {
		filtered, err := removeDOCXHeaderFooter(data)
		if err != nil {
			return ParseResult{Err: err}
		}
		data = filtered
	}
	out := p.officeParser.ParseWithResult(ctx, name, data)
	if out.Err != nil {
		return out
	}
	a, err := openOfficeArchive(data)
	if err != nil {
		return ParseResult{Err: err}
	}
	targets, err := docxImageTargets(a)
	if err != nil {
		return ParseResult{Err: err}
	}
	if p.removeTOC && !p.structured {
		out.Markdown = removeDOCXMarkdownTOC(out.Markdown)
	}
	if len(targets) == 0 && !p.structured {
		return out
	}
	body, err := p.readBody(a, targets)
	if err != nil {
		return ParseResult{Err: err}
	}
	if len(body.figures) > 0 {
		out.File["figures"] = body.figures
	}
	if p.structured {
		out.OutputFormat, out.Markdown = "json", ""
		out.JSON = body.items
		if p.removeTOC {
			out.JSON = removeDOCXTOC(out.JSON, isEnglishItems(out.JSON))
		}
		if len(out.JSON) == 0 {
			out.JSON = []map[string]any{{"text": "", "doc_type_kwd": "text"}}
		}
	}
	return out
}

func docxImageTargets(a *officeArchive) (map[string]string, error) {
	const part = "word/_rels/document.xml.rels"
	if a.files[part] == nil {
		return nil, nil
	}
	var rels relationships
	if err := a.decode(part, &rels); err != nil {
		return nil, err
	}
	targets := make(map[string]string)
	for _, rel := range rels.Items {
		if rel.ID == "" || rel.Mode != "" && rel.Mode != "Internal" || rel.Type != "" && !strings.HasSuffix(rel.Type, "/image") {
			continue
		}
		file := path.Join("word", rel.Target)
		if path.IsAbs(rel.Target) {
			file = strings.TrimPrefix(path.Clean(rel.Target), "/")
		}
		if strings.HasPrefix(file, "word/media/") && a.files[file] != nil {
			targets[rel.ID] = file
		}
	}
	return targets, nil
}
