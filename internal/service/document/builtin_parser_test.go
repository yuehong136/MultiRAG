package document

import (
	"reflect"
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/ingestion/component/chunker"
	coresvc "multirag/internal/service"
	"multirag/internal/testsupport/ingestiondb"
	"multirag/internal/tokenizer"
)

func TestBuiltinParserContract(t *testing.T) {
	for _, id := range []string{"general", "naive", "one", "audio", "book", "resume", "qa"} {
		if err := coresvc.ValidateParserID(id); err != nil {
			t.Errorf("reject %s: %v", id, err)
		}
		if got, ok, err := coresvc.DatasetUpdateParserID(coresvc.UpdateDatasetRequest{ParserID: &id}); err != nil || !ok || got != id {
			t.Errorf("dataset parser %s: %v", got, err)
		}
	}
	for _, id := range []string{"", "unknown", "knowledge_graph", "tag", "NAIVE"} {
		if err := coresvc.ValidateParserID(id); err == nil || !strings.Contains(err.Error(), "general") {
			t.Errorf("parser %s: %v", id, err)
		}
		for _, key := range []string{"chunk_method", "parser_id"} {
			_, err := (&DocumentService{}).validateDatasetDocumentUpdate(t.Context(), nil, &entity.Document{}, &UpdateDatasetDocumentRequest{ParseType: new(1), ParserID: &id}, map[string]bool{key: true})
			if err == nil {
				t.Errorf("accepted %s %s", key, id)
			}
		}
	}
	if !reflect.DeepEqual(common.GetParserConfig("naive", nil), common.GetParserConfig("general", nil)) || common.GetParserConfig("general", nil)["chunk_token_num"] != 512 {
		t.Fatal("default parser config mismatch")
	}
	if common.CanonicalParserID("general") != common.CanonicalParserID("naive") {
		t.Fatal("alias must address the same parser")
	}
}

func TestBuiltinDocumentDSLDoesNotLeakOverrides(t *testing.T) {
	for _, size := range []int{128, 256} {
		doc := &entity.Document{ParserID: "naive", ParserConfig: entity.JSONMap{"chunk_token_num": size}}
		dsl, err := BuiltinDocumentDSL(doc)
		if err != nil {
			t.Fatal(err)
		}
		found := false
		for _, component := range dsl["components"].(map[string]any) {
			obj := component.(map[string]any)["obj"].(map[string]any)
			if obj["component_name"] == "TokenChunker" {
				found = true
				if obj["params"].(map[string]any)["chunk_token_size"] != size {
					t.Fatal("missing document override")
				}
			}
		}
		if !found {
			t.Fatal("missing chunker")
		}
	}
	if _, err := BuiltinDocumentDSL(&entity.Document{}); err == nil || !strings.Contains(err.Error(), "parser_id") {
		t.Fatalf("empty parser accepted: %v", err)
	}
	if _, err := BuiltinDocumentDSL(&entity.Document{ParserID: "unregistered"}); err == nil {
		t.Fatal("unknown parser accepted")
	}
}

func TestBuiltinParserContractRejectsConflictsAndHonorsMedia(t *testing.T) {
	basic, flow := "naive", "flow"
	for _, selection := range []coresvc.UpdateDatasetRequest{{ParserID: new("unknown")}, {ParserID: new("tag")}} {
		if _, _, err := coresvc.DatasetUpdateParserID(selection); err == nil {
			t.Fatal("unknown parser")
		}
	}
	if _, _, err := coresvc.SelectDatasetParser(nil, &basic, &flow); err == nil {
		t.Fatal("ambiguous parser selection")
	}
	service := &DocumentService{}
	for _, fields := range []map[string]bool{{"chunk_method": true, "parser_id": true}, {"pipeline_id": true, "chunk_method": true}} {
		if _, err := service.validateDatasetDocumentUpdate(t.Context(), nil, &entity.Document{}, &UpdateDatasetDocumentRequest{ParserID: &basic, PipelineID: &flow}, fields); err == nil {
			t.Fatal("ambiguous document parser")
		}
	}
	for file, id := range map[string]string{"talk.MP3": "audio", "slides.PPTX": "presentation", "image.png": "picture", "scan.aViF": "picture", "scan.HEIC": "picture", "a.apng": "picture", "video.mp4": "picture", "msg.eml": "email"} {
		for _, key := range []string{"chunk_method", "parser_id"} {
			for _, candidate := range []string{id, basic} {
				_, err := service.validateDatasetDocumentUpdate(t.Context(), nil, &entity.Document{Name: &file}, &UpdateDatasetDocumentRequest{ParseType: new(1), ParserID: &candidate}, map[string]bool{key: true})
				if (err == nil) != (key == "parser_id" && candidate == id) {
					t.Fatalf("%s %s %s: %v", file, key, candidate, err)
				}
			}
		}
	}
}

func TestBuiltinParserContractChecksPipelineOwner(t *testing.T) {
	db := ingestiondb.Open(t)
	if err := db.AutoMigrate(&entity.UserCanvas{}); err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.UserCanvas{ID: "selected", UserID: "owner", CanvasCategory: "dataflow_canvas", DSL: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.UserCanvas{ID: "chat", UserID: "owner", CanvasCategory: "agent_canvas", DSL: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	if err := requireOwnedPipeline(db, "owner", "chat"); err != ErrPipelineUnavailable {
		t.Fatal("agent canvas accepted", err)
	}
	if err := requireOwnedPipeline(db, "owner", "selected"); err != nil {
		t.Fatal(err)
	}
	if err := requireOwnedPipeline(db, "other", "selected"); err != ErrPipelineUnavailable {
		t.Fatal("foreign pipeline accepted", err)
	}
	if err := db.Migrator().DropTable(&entity.UserCanvas{}); err != nil {
		t.Fatal(err)
	}
	if err := requireOwnedPipeline(db, "owner", "selected"); err == nil || err == ErrPipelineUnavailable {
		t.Fatal("read failure lost", err)
	}
}

func TestBuiltinParserPageRanges(t *testing.T) {
	selected := []any{[]any{8, 11}, []any{2, 4}}
	for _, tc := range []struct {
		name, id string
		pages    int64
		config   entity.JSONMap
		want     []parsePageRange
	}{
		{"general", "general", 25, nil, []parsePageRange{{0, 12}, {12, 24}, {24, 25}}},
		{"paper", "paper", 25, entity.JSONMap{"layout_recognize": "PaddleOCR"}, []parsePageRange{{0, 22}, {22, 25}}},
		{"single", "one", 25, entity.JSONMap{"task_page_size": 2}, []parsePageRange{{0, 25}}},
		{"legacy", "knowledge_graph", 25, nil, []parsePageRange{{0, 25}}},
		{"toc", "general", 25, entity.JSONMap{"toc_extraction": true}, []parsePageRange{{0, 25}}},
		{"unknown", "naive", -1, nil, []parsePageRange{{0, coresvc.MaximumTaskPageNumber}}},
		{"unknown range", "general", 0, entity.JSONMap{"pages": []any{[]any{4, 55}}}, []parsePageRange{{3, 54}}},
		{"resume", "resume", 25, entity.JSONMap{"pages": selected}, []parsePageRange{{0, 25}}},
		{"mineru", "naive", 25, entity.JSONMap{"layout_recognize": "MinerU", "pages": selected}, []parsePageRange{{1, 10}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := pdfPageRanges(&entity.Document{ParserID: tc.id, ParserConfig: tc.config}, tc.pages)
			if !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("got %+v, want %+v", got, tc.want)
			}
		})
	}
}

func TestBuiltinDocumentDSLProjectsOnlyFlatAutoExtraction(t *testing.T) {
	const id = "Extractor:AutoExtractDefault"
	for _, parser := range []string{"naive", "book"} {
		for _, n := range []int{2, 0} {
			doc := &entity.Document{ParserID: parser, ParserConfig: entity.JSONMap{"auto_keywords": n, "auto_questions": n + 1, id: map[string]any{"auto_keywords": 99, "llm_id": "foreign"}}}
			dsl, err := BuiltinDocumentDSL(doc)
			if err != nil {
				t.Fatal(err)
			}
			defaults := common.ExtractPipelineDefaults(dsl)
			values, ok := defaults[id].(map[string]any)
			if !ok || values["auto_keywords"] != n || values["auto_questions"] != n+1 || values["llm_id"] == "foreign" {
				t.Fatalf("bad extractor for %s: %v", parser, values)
			}
		}
	}
}

func TestBuiltinDocumentChildDelimiters(t *testing.T) {
	const node = "TokenChunker:SixApplesFall"
	const text = "第一条。第二条*第三条@@第四条."
	for _, tc := range []struct {
		config entity.JSONMap
		parts  []string
	}{
		{entity.JSONMap{"enable_children": true, "children_delimiter": "。*`@@`"}, []string{"第一条。", "第二条*", "第三条", "第四条."}},
		{entity.JSONMap{"parent_child": map[string]any{"use_parent_child": true, "children_delimiter": "。"}}, []string{"第一条。", "第二条*第三条@@第四条."}},
		{entity.JSONMap{"enable_children": false, "children_delimiter": "。"}, []string{text}},
		{entity.JSONMap{node: map[string]any{"children_delimiters": []any{"@@"}}}, []string{"第一条。第二条*第三条@@", "第四条."}},
		{entity.JSONMap{}, []string{text}},
	} {
		dsl, err := BuiltinDocumentDSL(&entity.Document{ParserID: "naive", ParserConfig: tc.config})
		if err != nil {
			t.Fatal(err)
		}
		params := dsl["components"].(map[string]any)[node].(map[string]any)["obj"].(map[string]any)["params"].(map[string]any)
		c, err := chunker.NewTokenChunker(params)
		if err != nil {
			t.Fatal(err)
		}
		out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "fixture.txt", "output_format": "text", "text": text})
		if err != nil {
			t.Fatal(err)
		}
		rows := out["chunks"].([]map[string]any)
		var parts []string
		for _, row := range rows {
			parts = append(parts, strings.TrimSpace(row["text"].(string)))
			if len(tc.parts) > 1 && row["mom"] != text {
				t.Errorf("missing parent: %v", row)
			}
			if len(tc.parts) == 1 && row["mom"] != nil {
				t.Errorf("stale parent: %v", row)
			}
		}
		if !reflect.DeepEqual(parts, tc.parts) {
			t.Errorf("%v: got %q want %q", tc.config, parts, tc.parts)
		}
	}
}

func TestBuiltinDocumentChildNewlineAndTemplateIsolation(t *testing.T) {
	const node = "TokenChunker:SixApplesFall"
	const text = "第一条\n第二条"
	for _, delimiter := range []string{"\n", "\\n"} {
		t.Run("newline", func(t *testing.T) {
			t.Parallel()
			for _, enabled := range []bool{true, false} {
				dsl, err := BuiltinDocumentDSL(&entity.Document{ParserID: "general", ParserConfig: entity.JSONMap{"enable_children": enabled, "children_delimiter": delimiter}})
				if err != nil {
					t.Fatal(err)
				}
				params := dsl["components"].(map[string]any)[node].(map[string]any)["obj"].(map[string]any)["params"].(map[string]any)
				c, err := chunker.NewTokenChunker(params)
				if err != nil {
					t.Fatal(err)
				}
				out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "fixture.txt", "output_format": "text", "text": text})
				if err != nil {
					t.Fatal(err)
				}
				rows := out["chunks"].([]map[string]any)
				if enabled && delimiter == "\n" {
					if len(rows) != 2 || strings.TrimSpace(rows[0]["text"].(string)) != "第一条" || rows[1]["text"] != "第二条" || rows[0]["mom"] != text || rows[1]["mom"] != text {
						t.Fatal(rows)
					}
				} else if len(rows) != 1 || rows[0]["text"] != text || (!enabled && rows[0]["mom"] != nil) || (enabled && rows[0]["mom"] != text) {
					t.Fatal(rows)
				}
			}
		})
	}
}

func TestBuiltinDocumentPrimaryDelimiterAndTokenBudget(t *testing.T) {
	const node = "TokenChunker:SixApplesFall"
	for _, delimiter := range []string{"\r\n。", "`END`"} {
		dsl, err := BuiltinDocumentDSL(&entity.Document{ParserID: "naive", ParserConfig: entity.JSONMap{"delimiter": delimiter, "chunk_token_num": 9}})
		if err != nil {
			t.Fatal(err)
		}
		params := dsl["components"].(map[string]any)[node].(map[string]any)["obj"].(map[string]any)["params"].(map[string]any)
		c, err := chunker.NewTokenChunker(params)
		if err != nil {
			t.Fatal(err)
		}
		left := strings.Repeat("text 中", 12)
		body := left + "ENDtail"
		out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "input.txt", "output_format": "text", "text": body})
		if err != nil {
			t.Fatal(err)
		}
		rows := out["chunks"].([]map[string]any)
		if delimiter == "`END`" {
			if len(rows) != 2 || rows[0]["text"] != left || rows[1]["text"] != "tail" {
				t.Fatalf("explicit records: %v", rows)
			}
		} else {
			if len(rows) < 3 {
				t.Fatalf("missing hard limit: %v", rows)
			}
			for _, row := range rows {
				if tokenizer.NumTokensFromString(row["text"].(string)) > 9 {
					t.Errorf("over budget: %v", row)
				}
			}
		}
	}
}
