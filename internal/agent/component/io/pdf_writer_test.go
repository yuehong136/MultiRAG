package io

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/ledongthuc/pdf"
	"golang.org/x/image/font/gofont/goregular"
)

func TestWritePDF_RendersVisibleText(t *testing.T) {
	font := filepath.Join(t.TempDir(), "go.ttf")
	if err := os.WriteFile(font, goregular.TTF, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("MULTIRAG_PDF_LATIN_FONT_PATH", font)
	t.Setenv("MULTIRAG_PDF_FONT_PATH", font)
	body := "VisibleBody\n" + strings.Repeat("LongParagraph", 500) + "\nLastLine"
	out, err := WritePDF(body, PDFOptions{HeaderText: "Header", FooterText: "Footer", WatermarkText: "Draft", AddPageNumbers: true})
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.HasPrefix(out, []byte("%PDF-")) {
		t.Fatal("expected PDF")
	}
	reader, err := pdf.NewReader(bytes.NewReader(out), int64(len(out)))
	if err != nil {
		t.Fatal(err)
	}
	if reader.NumPage() < 2 {
		t.Fatal("paragraph was not wrapped across pages")
	}
	var visible string
	for n := 1; n <= reader.NumPage(); n++ {
		text, err := reader.Page(n).GetPlainText(nil)
		if err != nil {
			t.Fatal(err)
		}
		for _, label := range []string{"Header", "Footer", "Draft", fmt.Sprintf("Pages %d", n)} {
			if !strings.Contains(text, label) {
				t.Fatalf("page %d is missing %q in %.150s", n, label, text)
			}
		}
		visible += text
	}
	if !strings.Contains(visible, "VisibleBody") || !strings.Contains(visible, "LastLine") {
		t.Fatal("missing visible body")
	}
}

func TestWritePDF_MissingFontsDoNotProduceBlankPages(t *testing.T) {
	font := filepath.Join(t.TempDir(), "go.ttf")
	t.Setenv("MULTIRAG_PDF_LATIN_FONT_PATH", font)
	t.Setenv("MULTIRAG_PDF_FONT_PATH", font)
	if out, err := WritePDF("test", PDFOptions{}); !errors.Is(err, ErrPDFFontNotConfigured) || out != nil {
		t.Fatalf("missing font: %v", err)
	}
	if err := os.WriteFile(font, goregular.TTF, 0o600); err != nil {
		t.Fatal(err)
	}
	if out, err := WritePDF("Latin 中文", PDFOptions{}); !errors.Is(err, ErrPDFFontNotConfigured) || out != nil {
		t.Fatalf("missing glyphs: %v", err)
	}
}

func TestWritePDF_MixedScripts(t *testing.T) {
	runs := splitByPDFFont("A中文。B")
	if len(runs) != 3 || runs[0].cjk || !runs[1].cjk || runs[2].cjk {
		t.Fatalf("%v", runs)
	}
	if resolvePDFLatinFontPath() != "" && resolvePDFCJKFontPath() != "" {
		t.Run("installed-fonts", func(t *testing.T) {
			out, err := WritePDF("Latin 中文 End", PDFOptions{HeaderText: "文档", FooterText: "尾页", WatermarkText: "草稿", AddPageNumbers: true})
			if err != nil {
				t.Fatal(err)
			}
			reader, err := pdf.NewReader(bytes.NewReader(out), int64(len(out)))
			if err != nil {
				t.Fatal(err)
			}
			text, err := reader.Page(1).GetPlainText(nil)
			if err != nil || !strings.Contains(text, "中文") || !strings.Contains(text, "Latin") || !strings.Contains(text, "End") || !strings.Contains(text, "文档") || !strings.Contains(text, "尾页") || !strings.Contains(text, "草稿") {
				t.Fatalf("text=%q err=%v", text, err)
			}
		})
	}
}
