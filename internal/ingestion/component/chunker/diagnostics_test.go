package chunker

import (
	"fmt"
	"strings"
	"testing"

	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"

	"multirag/internal/common"
)

func TestStageDiagnosticsTitleBoundaries(t *testing.T) {
	core, logs := observer.New(zap.DebugLevel)
	prior := common.Logger
	common.Logger = zap.New(core)
	t.Cleanup(func() { common.Logger = prior })
	for _, variant := range []string{"group", "hierarchy"} {
		c, err := NewTitleChunker(map[string]any{"method": variant, "levels": [][]string{{"^# "}}, "hierarchy": 1})
		if err != nil {
			t.Fatal(err)
		}
		for size, text := range []string{"", "# First\nprivate-content"} {
			out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "private-document.md", "output_format": "markdown", "markdown": text})
			if err != nil || out["_ERROR"] != nil {
				t.Fatalf("title: %v %v", out, err)
			}
			entries := logs.FilterMessage("chunker stage").All()
			if len(entries) != 1 || entries[0].Level != zap.DebugLevel {
				t.Fatalf("logs: %v", entries)
			}
			fields := entries[0].ContextMap()
			numChunks := int64(len(out["chunks"].([]map[string]any)))
			if fields["variant"] != variant || fields["records"] != int64(size*2) || fields["body_level"] != int64(size) || fields["plain_text"] != true || fields["chunks"] != numChunks || fields["groups"] != numChunks || fields["heading_levels"].(map[int]int)[1] != size || strings.Contains(fmt.Sprint(fields), "private-") {
				t.Fatalf("unexpected counts: %v", fields)
			}
			logs.TakeAll()
		}
	}
}
