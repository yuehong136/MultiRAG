//go:build cgo && pdf_native && manual

package pdf

import (
	"context"
	"encoding/base64"
	"os"
	"path/filepath"
	"strings"
	"testing"

	pdf "multirag/internal/deepdoc/parser/pdf/type"
)

// TestIntegration_NoCrash runs Parse on every small fixture PDF and checks it
// does not panic or error. It does NOT require golden files.
//
// Build tag: cgo && pdf_native && manual — skipped in regular integration runs due to
// long runtime (27+ PDFs each requiring DeepDoc DLA+TSR+OCR).
func TestIntegration_NoCrash(t *testing.T) {
	client := mustConnectInferenceClient(t)

	pdfDir := filepath.Join("testdata", "pdfs")
	entries, err := os.ReadDir(pdfDir)
	if err != nil {
		t.Fatal(err)
	}

	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(strings.ToLower(e.Name()), ".pdf") {
			continue
		}
		name := e.Name()
		t.Run(name, func(t *testing.T) {
			t.Parallel()

			pdfPath := filepath.Join(pdfDir, name)
			data, err := os.ReadFile(pdfPath)
			if err != nil {
				t.Fatal(err)
			}

			eng, err := NewEngine(data)
			if err != nil {
				t.Fatalf("engine: %v", err)
			}
			defer eng.Close()

			cfg := pdf.DefaultParserConfig()
			p := NewParser(cfg)
			result, err := p.ParseRaw(context.Background(), eng, client)
			if err != nil {
				t.Fatalf("Parse: %v", err)
			}

			// Structural invariants — these should always hold.
			for i, s := range result.Sections {
				if s.PositionTag == "" {
					t.Errorf("section[%d] has empty PositionTag", i)
				}
				if s.LayoutType != "" && s.Image != "" {
					// pdf.Section with an image should have valid base64.
					if _, err := base64.StdEncoding.DecodeString(s.Image); err != nil {
						t.Errorf("section[%d] Image: not valid base64: %v", i, err)
					}
				}
				if s.TableItem != nil {
					// Cross-reference: pdf.TableItem in section should appear in tables list.
					found := false
					for j := range result.Tables {
						if &result.Tables[j] == s.TableItem {
							found = true
							break
						}
					}
					if !found {
						t.Errorf("section[%d] pdf.TableItem not found in tables list", i)
					}
				}
			}

			for i, tbl := range result.Tables {
				if tbl.ImageB64 == "" {
					t.Errorf("table[%d] ImageB64 is empty", i)
				}
				if len(tbl.Positions) == 0 {
					t.Errorf("table[%d] has no positions", i)
				}
			}

			t.Logf("%s: %d sections, %d tables", name, len(result.Sections), len(result.Tables))
		})
	}
}

// TestFigureInsertion_EndToEnd runs the full Parse pipeline on a PDF with
// a figure DLA region containing TWO text boxes far enough apart that
// NaiveVerticalMerge won't merge them.  Python's _extract_table_figure +
// insert_table_figures pops ALL figure boxes and re-inserts ONE unified
// figure block regardless of text box positions.  Go leaves the individual
// text boxes as separate sections — this test FAILS to expose that.
func TestFigureInsertion_EndToEnd(t *testing.T) {
	eng := &MockEngine{
		NumPages: 1,
		RenderW:  1800, RenderH: 2400,
		Chars: map[int][]pdf.TextChar{0: {
			// Two text boxes in the SAME figure DLA region, but far apart.
			// DLA pixel: X=100-500 Y=80-600 → PDF 33-167 x 27-200.
			// Box 1 near top, box 2 near bottom.
			{X0: 50, X1: 150, Top: 40, Bottom: 55, Text: "架构图"},
			{X0: 50, X1: 150, Top: 170, Bottom: 185, Text: "系统模块"},
		}},
	}
	mock := &MockDocAnalyzer{
		Healthy: true,
		DLARegions: []pdf.DLARegion{
			// Large figure region covering both text boxes.
			{X0: 100, Y0: 80, X1: 500, Y1: 600, Label: "figure", Confidence: 0.9},
		},
	}
	p := NewParser(pdf.DefaultParserConfig())

	result, err := p.ParseRaw(context.Background(), eng, mock)
	if err != nil {
		t.Fatalf("Parse: %v", err)
	}

	// ── Python behavior: _extract_table_figure + insert_table_figures ──
	// Pops ALL figure boxes regardless of position, cropout creates ONE
	// consolidated image covering the entire DLA figure region, and
	// insert_table_figures re-inserts ONE figure block.
	// Expected: 1 figure section with combined text + cropped image.

	// ── Go current behavior ──
	// Figure boxes stay in list.  NaiveVerticalMerge may NOT merge them
	// if the gap is too large (> 1.5 × median_height ≈ 15pt).
	// Each figure text box → separate section in result.Sections.
	// pdf.CollectFigures collects them into result.Figures() but doesn't re-insert.

	var figureSections []pdf.Section
	for _, s := range result.Sections {
		if s.LayoutType == "figure" {
			figureSections = append(figureSections, s)
		}
	}

	// Assert 1: Python expects exactly 1 consolidated figure section.
	// Go currently produces 2 (one per unmerged text box) — this FAILS.
	if len(figureSections) != 1 {
		t.Errorf("FIGURE INSERTION BUG: expected 1 consolidated figure section (Python insert_table_figures), got %d. Go does not consolidate figure text boxes into a single block.", len(figureSections))
	}

	// Assert 2: The single figure section must contain BOTH text fragments.
	if len(figureSections) == 1 {
		combined := figureSections[0].Text
		if !strings.Contains(combined, "架构图") || !strings.Contains(combined, "系统模块") {
			t.Errorf("FIGURE INSERTION BUG: figure section text=%q should contain both fragments. Python merges all figure-region text.", combined)
		}
	}

	t.Logf("figure sections in Sections: %d", len(figureSections))
	t.Logf("result.Figures() count: %d", len(result.Figures()))
	t.Logf("result.Sections total: %d", len(result.Sections))
	for i, s := range result.Sections {
		t.Logf("  section[%d] layout=%q text=%q", i, s.LayoutType, s.Text)
	}
}
