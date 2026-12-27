package dataset

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func TestDatasetUpdateAmbiguousParser(t *testing.T) {
	parser, pipeline := "naive", "canvas"
	req := coresvc.UpdateDatasetRequest{ParserID: &parser, PipelineID: &pipeline}
	got, code, err := new(DatasetService).UpdateDataset(t.Context(), "kb", "owner", req, nil)
	if err == nil || err.Error() != "mutually exclusive" || code != common.CodeDataError || got != nil {
		t.Fatalf("ambiguous update: %#v %v %v", got, code, err)
	}
}

func TestDatasetUpdateExtensionPrecedence(t *testing.T) {
	zero := float64(0)
	got, err := coresvc.NormalizeDatasetUpdateExt(coresvc.UpdateDatasetRequest{VectorSimilarityWeight: &zero, Ext: map[string]any{"vector_similarity_weight": 0.7, "similarity_threshold": 0.2}})
	if err != nil || got.VectorSimilarityWeight == nil || *got.VectorSimilarityWeight != 0 || got.SimilarityThreshold == nil || *got.SimilarityThreshold != 0.2 {
		t.Fatal(got, err)
	}
}

func TestDatasetUpdateParentChildConfig(t *testing.T) {
	normalize := func(values map[string]any) map[string]any {
		t.Helper()
		cfg, err := coresvc.BuiltinParserConfig("naive", nil, normalizeDatasetUpdateParserConfig(values))
		if err != nil {
			t.Fatal(err)
		}
		return cfg
	}
	config := normalize(map[string]any{"parent_child": map[string]any{"use_parent_child": true}, "ext": map[string]any{"delimiter": "abc"}})
	if config["children_delimiter"] != "\n" || config["enable_children"] != true || config["delimiter"] != "abc" || config["ext"] != nil {
		t.Fatal(config)
	}
	disabled := normalize(map[string]any{"parent_child": map[string]any{"use_parent_child": false}})
	if disabled["enable_children"] != false || disabled["children_delimiter"] != "" || len(disabled["parent_child"].(map[string]any)) != 0 {
		t.Fatal(disabled)
	}
}

func TestDatasetServiceGetDatasetReturnsEmptyConnectorList(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.Document{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	if got := datasetConnectorsOrEmpty(nil); got == nil || len(got) != 0 {
		t.Fatal("nil connector projection")
	}
	s := NewDatasetService()
	ctx := t.Context()
	check := func(row map[string]any, want int) {
		t.Helper()
		links, ok := row["connectors"].([]*dao.ConnectorDatasetListItem)
		if !ok || links == nil || len(links) != want || want > 0 && (links[0].ID != "source" || links[0].AutoParse != "0") {
			t.Fatal("connector projection", links)
		}
	}
	read := func(want int) {
		t.Helper()
		row, code, err := s.GetDataset(ctx, tagUUID, "owner")
		if err != nil || code != 0 {
			t.Fatal(code, err)
		}
		check(row, want)
	}
	update := func(want int, connectors *[]coresvc.DatasetConnectorRequest) {
		t.Helper()
		description := "saved"
		row, code, err := s.UpdateDataset(ctx, tagKB, "owner", coresvc.UpdateDatasetRequest{Description: &description, Connectors: connectors}, nil)
		if err != nil || code != 0 {
			t.Fatal(code, err)
		}
		check(row, want)
		var n int
		if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_connector2kb WHERE kb_id=$1", tagKB).Scan(&n); err != nil || n != want {
			t.Fatal(n, err)
		}
		read(want)
	}
	read(0)
	update(0, nil)
	if err := f.DB.Create(&entity.Connector{ID: "source", TenantID: "owner", Name: "Source", Source: "s3", InputType: "poll", Config: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	update(1, &[]coresvc.DatasetConnectorRequest{{ID: "source", AutoParse: "0"}})
	update(1, nil)
	update(0, &[]coresvc.DatasetConnectorRequest{})
}

func TestDatasetCompilationTimesAndDocumentDefaults(t *testing.T) {
	f := datasetScratch(t)
	models := []any{&entity.Knowledgebase{}, &entity.Document{}, &entity.UserCanvas{}, &entity.Connector{}, &entity.Connector2Kb{}}
	if err := f.DB.AutoMigrate(models...); err != nil {
		t.Fatal(err)
	}
	artifact, skill := "artifact-1", "skill-1"
	finished := time.Date(2026, 4, 30, 23, 59, 59, 123456000, time.UTC)
	if err := f.DB.Model(&entity.Knowledgebase{}).Where("id=?", tagKB).Updates(map[string]any{
		"artifact_task_id": artifact, "artifact_task_finish_at": finished, "skill_task_id": skill, "skill_task_finish_at": nil,
	}).Error; err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"prior", "idle"} {
		if err := f.DB.Create(&entity.Document{ID: id, KbID: tagKB, ParserID: "naive", CreatedBy: "owner", ParserConfig: entity.JSONMap{}}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.DB.Model(&entity.Document{}).Where("id='prior'").Updates(map[string]any{"content_hash": "prior-hash", "run": "3", "status": "0"}).Error; err != nil {
		t.Fatal(err)
	}
	if err := f.DB.AutoMigrate(&entity.Document{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	for id, want := range map[string][3]string{"prior": {"prior-hash", "3", "0"}, "idle": {"", "0", "1"}} {
		var got [3]string
		if err := f.Read.QueryRow("SELECT content_hash,run,status FROM t_ai_documents WHERE id=$1", id).Scan(&got[0], &got[1], &got[2]); err != nil || got != want {
			t.Fatal(id, got, err)
		}
	}
	var completion string
	if err := f.Read.QueryRow("SELECT artifact_task_finish_at::text FROM t_ai_knowledgebases WHERE id=$1", tagKB).Scan(&completion); err != nil || completion != "2026-04-30 23:59:59.123456" {
		t.Fatal("compilation wall time changed", completion, err)
	}
	row, code, err := NewDatasetService().GetDataset(t.Context(), tagUUID, "owner")
	if err != nil || code != 0 || row["language"] != "English" || row["artifact_task_id"] != artifact || row["skill_task_id"] != skill || row["artifact_task_finish_at"] != "2026-04-30 23:59:59" {
		t.Fatal(code, err, row)
	}
	if _, ok := row["skill_task_finish_at"]; ok {
		t.Fatal("pending skill has a completion time")
	}
	detail, err := (&dao.KnowledgebaseDAO{}).GetDetail(t.Context(), dao.DB, tagKB)
	if err != nil || detail.ArtifactTaskID == nil || *detail.ArtifactTaskID != artifact || detail.SkillTaskID == nil || *detail.SkillTaskID != skill || detail.ArtifactTaskFinishAt == nil || detail.SkillTaskFinishAt != nil {
		t.Fatal("joined task projection", err)
	}
}

func TestDatasetContentLanguageExtension(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}, &entity.UserCanvas{}, &entity.Connector{}, &entity.Connector2Kb{}); err != nil {
		t.Fatal(err)
	}
	svc := NewDatasetService()
	for _, change := range []struct {
		language string
		want     string
		valid    bool
	}{
		{"Chinese", "Chinese", true},
		{strings.Repeat("x", 33), "Chinese", false},
		{"English", "English", true},
	} {
		req := coresvc.UpdateDatasetRequest{Ext: map[string]any{"language": change.language}}
		_, code, err := svc.UpdateDataset(t.Context(), tagKB, "owner", req, nil)
		if change.valid != (code == 0 && err == nil) {
			t.Fatal(code, err)
		}
		var language string
		if err = f.Read.QueryRow("SELECT language FROM t_ai_knowledgebases WHERE id=$1", tagKB).Scan(&language); err != nil || language != change.want {
			t.Fatal(language, err)
		}
		row, code, err := svc.GetDataset(t.Context(), tagUUID, "owner")
		if code != 0 || err != nil || row["language"] != change.want {
			t.Fatal(code, err, row)
		}
	}
}

func TestDatasetPipelineConfigLifecycle(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.UserCanvas{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Model(&entity.Tenant{}).Where("id=?", "owner").Update("llm_id", "owner-default").Error; err != nil {
		t.Fatal(err)
	}
	ids := []string{strings.Repeat("1", 32), strings.Repeat("2", 32), strings.Repeat("3", 32), strings.Repeat("4", 32), strings.Repeat("5", 32), strings.Repeat("6", 32)}
	node := func(name string, p map[string]any, next ...string) any {
		return map[string]any{"obj": map[string]any{"component_name": name, "params": p}, "downstream": next}
	}
	for i, id := range ids {
		graph := map[string]any{"components": map[string]any{
			"File":        node("File", map[string]any{"secret": "never copy"}, "Parser:1"),
			"Parser:1":    node("Parser", map[string]any{"pdf": map[string]any{"output_format": "html", "remove_toc": true}, "outputs": map[string]any{}, "version": i}, "Extractor:1"),
			"Extractor:1": node("Extractor", map[string]any{"llm_id": ""}),
		}}
		c := entity.UserCanvas{ID: id, UserID: "owner", CanvasCategory: "dataflow_canvas", DSL: graph}
		switch i {
		case 1:
			c.DSL = entity.JSONMap{"dsl": graph}
		case 2:
			c.UserID = "foreign"
		case 3:
			c.CanvasCategory = "agent_canvas"
		case 4:
			c.DSL = entity.JSONMap{}
		case 5:
			c.DSL = entity.JSONMap{"components": map[string]any{"File": node("File", map[string]any{}, "Parser:1"), "Parser:1": node("Parser", map[string]any{"x": strings.Repeat("z", 65536)})}}
		}
		if err := f.DB.Create(&c).Error; err != nil {
			t.Fatal(err)
		}
	}
	s := NewDatasetService()
	mode := 2
	create := func(id string) (map[string]any, common.ErrorCode, error) {
		return s.CreateDataset(t.Context(), &coresvc.CreateDatasetRequest{Name: "kb-" + id, ParseType: &mode, PipelineID: &id, ParserConfig: map[string]any{
			"Parser:1":    map[string]any{"pdf": map[string]any{"remove_toc": false}},
			"Extractor:1": map[string]any{"llm_id": "a@b@east@OpenAI"}, "extra": true,
		}}, "owner")
	}
	obj, code, err := create(ids[0])
	if err != nil || code != 0 {
		t.Fatal(code, err)
	}
	kb := obj["id"].(string)
	read := func() map[string]any {
		t.Helper()
		var raw []byte
		if err := f.Read.QueryRow("SELECT parser_config FROM t_ai_knowledgebases WHERE id=$1", kb).Scan(&raw); err != nil {
			t.Fatal(err)
		}
		var cfg map[string]any
		if err := json.Unmarshal(raw, &cfg); err != nil {
			t.Fatal(err)
		}
		return cfg
	}
	cfg := read()
	pdf := cfg["Parser:1"].(map[string]any)["pdf"].(map[string]any)
	if cfg["Extractor:1"].(map[string]any)["llm_id"] != "a@b@east@OpenAI" || cfg["Parser:1"].(map[string]any)["outputs"] != nil || cfg["File"] != nil || cfg["chunk_token_num"] != nil || pdf["remove_toc"] != false || pdf["output_format"] != "html" {
		t.Fatal(cfg)
	}
	update := func(req coresvc.UpdateDatasetRequest, ok bool) {
		t.Helper()
		_, code, err := s.UpdateDataset(t.Context(), kb, "owner", req, nil)
		if ok && (code != 0 || err != nil) || !ok && (code != common.CodeDataError || err == nil) {
			t.Fatal(code, err)
		}
	}
	update(coresvc.UpdateDatasetRequest{ParserConfig: map[string]any{"Parser:1": map[string]any{"pdf": map[string]any{"output_format": "chunks"}}}}, true)
	update(coresvc.UpdateDatasetRequest{PipelineID: &ids[0]}, false)
	update(coresvc.UpdateDatasetRequest{ParseType: &mode, PipelineID: &ids[0]}, true)
	update(coresvc.UpdateDatasetRequest{ParserConfig: map[string]any{"Parser:1": map[string]any{"no_such_param": true}}}, true)
	if read()["Parser:1"].(map[string]any)["no_such_param"] != nil {
		t.Fatal("stored unknown canvas parameter")
	}
	cfg = read()
	pdf = cfg["Parser:1"].(map[string]any)["pdf"].(map[string]any)
	if pdf["remove_toc"] != false || pdf["output_format"] != "chunks" || cfg["extra"] != true || cfg["Extractor:1"].(map[string]any)["llm_id"] != "a@b@east@OpenAI" {
		t.Fatal(cfg)
	}
	for _, bad := range ids[2:] {
		if _, code, err := create(bad); code != common.CodeDataError || err == nil {
			t.Fatal(bad, code, err)
		}
		update(coresvc.UpdateDatasetRequest{ParseType: &mode, PipelineID: &bad}, false)
		var count int
		if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_knowledgebases WHERE name=$1 OR (id=$2 AND pipeline_id<>$3)", "kb-"+bad, kb, ids[0]).Scan(&count); err != nil || count != 0 || !reflect.DeepEqual(read(), cfg) {
			t.Fatal(count, err)
		}
	}
	for _, patch := range []map[string]any{
		{"Parser:1": false},
		{"Extractor:1": map[string]any{"llm_id": 7}},
		{"File": map[string]any{"url": "other"}},
		{"Parser:other": map[string]any{}},
		{"Parser:1": map[string]any{"outputs": nil}},
	} {
		update(coresvc.UpdateDatasetRequest{ParserConfig: patch}, false)
		if !reflect.DeepEqual(read(), cfg) {
			t.Fatal("protected parameter write persisted", patch)
		}
	}
	update(coresvc.UpdateDatasetRequest{ParserConfig: map[string]any{"too_long": strings.Repeat("x", 65480)}}, false)
	if !reflect.DeepEqual(read(), cfg) {
		t.Fatal("oversize write persisted")
	}
	update(coresvc.UpdateDatasetRequest{ParserConfig: map[string]any{"raptor": map[string]any{"scope": "dataset"}}}, true)
	update(coresvc.UpdateDatasetRequest{ParseType: &mode, PipelineID: &ids[1], ParserConfig: map[string]any{"threshold": 0}}, true)
	cfg = read()
	if cfg["extra"] != nil || cfg["threshold"] != float64(0) || cfg["Parser:1"].(map[string]any)["version"] != float64(1) || cfg["Extractor:1"].(map[string]any)["llm_id"] != "owner-default" {
		t.Fatal(cfg)
	}
	empty := ""
	update(coresvc.UpdateDatasetRequest{PipelineID: &empty}, false)
	builtinMode, naive := 1, "naive"
	update(coresvc.UpdateDatasetRequest{ParseType: &builtinMode, ParserID: &naive}, true)
	if cfg := read(); cfg["raptor"].(map[string]any)["scope"] != "dataset" || cfg["Parser:1"] != nil || cfg["chunk_token_num"] != float64(512) || cfg["Extractor:1"] != nil {
		t.Fatal(cfg)
	}
	builtin, canvas, book, bad := 1, 2, "book", "unknown"
	update(coresvc.UpdateDatasetRequest{ParserID: &book, PipelineID: &ids[0]}, false)
	update(coresvc.UpdateDatasetRequest{ParseType: &canvas, ParserID: &bad, PipelineID: &ids[0]}, true)
	update(coresvc.UpdateDatasetRequest{ParseType: &builtin, ParserID: &book, PipelineID: &bad}, true)
	var valid bool
	if err := f.Read.QueryRow("SELECT parser_id='book' AND pipeline_id IS NULL AND parser_config ? 'TitleChunker:GrumpyGarlicsBake' AND NOT parser_config ? 'Parser:1' FROM t_ai_knowledgebases WHERE id=$1", kb).Scan(&valid); err != nil || !valid {
		t.Fatal("switch did not persist builtin defaults", err)
	}
	for _, tc := range []struct {
		name             string
		mode             *int
		parser, pipeline string
		valid            bool
	}{
		{"ambiguous", nil, book, ids[0], false},
		{"builtin", &builtin, book, bad, true},
		{"canvas", &canvas, bad, ids[0], true},
	} {
		got, code, err := s.CreateDataset(t.Context(), &coresvc.CreateDatasetRequest{Name: tc.name, ParseType: tc.mode, ParserID: &tc.parser, PipelineID: &tc.pipeline}, "owner")
		if (err == nil) != tc.valid || (code == 0) != tc.valid {
			t.Fatalf("%s: %d %v", tc.name, code, err)
		}
		if !tc.valid {
			continue
		}
		if _, retired := got["chunk_method"]; retired {
			t.Fatal("retired chunk_method leaked")
		}
		if *tc.mode == 1 && (got["parser_id"] != book || got["pipeline_id"] != nil) || *tc.mode == 2 && got["pipeline_id"] != ids[0] {
			t.Fatal("wrong selection", tc.name)
		}
	}
}

func TestDatasetPipelineSparseUpdates(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.UserCanvas{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	id := strings.Repeat("e", 32)
	var graph entity.JSONMap
	if err := json.Unmarshal([]byte(`{"dsl":{"components":{
		"File":{"obj":{"component_name":"File","params":{}},"downstream":["read"]},
		"read":{"obj":{"component_name":"Parser","params":{"setups":{"pdf":{"parse_method":"plain_text","output_format":"markdown","remove_toc":false},"doc":{"output_format":"json"}},"outputs":{}}},"upstream":["File"]}
	}}}`), &graph); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.Create(&entity.UserCanvas{ID: id, UserID: "owner", CanvasCategory: "dataflow_canvas", DSL: graph}).Error; err != nil {
		t.Fatal(err)
	}
	seed := func(old string) {
		t.Helper()
		if _, err := f.Read.ExecContext(t.Context(), "UPDATE t_ai_knowledgebases SET pipeline_id=$1,parser_config=$2::jsonb WHERE id=$3", id, old, tagKB); err != nil {
			t.Fatal(err)
		}
	}
	check := func(want string) {
		t.Helper()
		var same bool
		if err := f.Read.QueryRowContext(t.Context(), "SELECT pipeline_id=$1 AND parser_config=$2::jsonb FROM t_ai_knowledgebases WHERE id=$3", id, want, tagKB).Scan(&same); err != nil || !same {
			t.Fatalf("unexpected stored configuration, want %s: %v", want, err)
		}
	}
	service := NewDatasetService()
	ctx := t.Context()
	save := func(patch map[string]any) error {
		_, _, err := service.UpdateDataset(ctx, tagKB, "owner", coresvc.UpdateDatasetRequest{ParserConfig: map[string]any{"read": patch}}, nil)
		return err
	}
	edit := map[string]any{"pdf": map[string]any{"remove_toc": true}}
	for _, tc := range []struct{ old, want string }{
		{`{}`, `{"read":{"pdf":{"parse_method":"plain_text","output_format":"markdown","remove_toc":true}}}`},
		{`{"llm_id":"keep","read":{"doc":{"output_format":"markdown"}}}`, `{"llm_id":"keep","read":{"doc":{"output_format":"markdown"},"pdf":{"parse_method":"plain_text","output_format":"markdown","remove_toc":true}}}`},
		{`{"read":{"pdf":{"output_format":"json"}}}`, `{"read":{"pdf":{"output_format":"json","remove_toc":true}}}`},
		{`{"read":{"setups":{"pdf":{"output_format":"json"}}}}`, `{"read":{"pdf":{"output_format":"json","remove_toc":true}}}`},
	} {
		seed(tc.old)
		if err := save(edit); err != nil {
			t.Fatal(err)
		}
		check(tc.want)
	}
	seed(`{"read":{"pdf":{}}}`)
	for _, invalid := range []any{false, nil, map[string]any{"outputs": map[string]any{}}} {
		_, code, err := service.UpdateDataset(ctx, tagKB, "owner", coresvc.UpdateDatasetRequest{ParserConfig: map[string]any{"read": map[string]any{"setups": invalid}}}, nil)
		if err == nil || code != common.CodeDataError {
			t.Fatal("invalid parser settings accepted", code, err)
		}
		check(`{"read":{"pdf":{}}}`)
	}
	// Both requests edit the initially missing family. Whichever obtains the
	// row lock second must retain the field saved by its predecessor.
	seed(`{}`)
	start := make(chan struct{})
	done := make(chan error, 2)
	for _, patch := range []map[string]any{edit, {"setups": map[string]any{"pdf": map[string]any{"output_format": "json"}}}} {
		go func() { <-start; done <- save(patch) }()
	}
	close(start)
	for range 2 {
		if err := <-done; err != nil {
			t.Error(err)
		}
	}
	check(`{"read":{"pdf":{"parse_method":"plain_text","output_format":"json","remove_toc":true}}}`)
}

func TestDatasetFlatChildControlsRoundTrip(t *testing.T) {
	f := datasetScratch(t)
	if err := f.DB.AutoMigrate(&entity.UserCanvas{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	service := NewDatasetService()
	row, code, err := service.CreateDataset(t.Context(), &coresvc.CreateDatasetRequest{Name: "child-controls", ParserConfig: map[string]any{"enable_children": true, "children_delimiter": "。", "chunk_token_num": 320}}, "owner")
	if err != nil || code != 0 {
		t.Fatal(err, code)
	}
	kb := row["id"].(string)
	read := func() map[string]any {
		t.Helper()
		var raw []byte
		if err := f.Read.QueryRow("SELECT parser_config FROM t_ai_knowledgebases WHERE id=$1", kb).Scan(&raw); err != nil {
			t.Fatal(err)
		}
		var cfg map[string]any
		if err := json.Unmarshal(raw, &cfg); err != nil {
			t.Fatal(err)
		}
		return cfg
	}
	check := func(enabled bool, value string) {
		t.Helper()
		cfg := read()
		pc := map[string]any{}
		if enabled {
			pc["use_parent_child"] = true
			pc["children_delimiter"] = value
		}
		if !reflect.DeepEqual(cfg["parent_child"], pc) || cfg["children_delimiter"] != value || cfg["enable_children"] != enabled || cfg["chunk_token_num"] != float64(320) {
			t.Fatalf("unexpected parent/child state: %v %v %v", cfg["parent_child"], cfg["children_delimiter"], cfg["enable_children"])
		}
	}
	check(true, "。")
	for _, tc := range []struct {
		patch     map[string]any
		enabled   bool
		delimiter string
	}{
		{map[string]any{"children_delimiter": "!"}, true, "!"},
		{map[string]any{"parent_child": map[string]any{"children_delimiter": "；"}}, true, "；"},
		{map[string]any{"enable_children": false}, false, ""},
		{map[string]any{"parent_child": map[string]any{"use_parent_child": true, "children_delimiter": "?"}}, true, "?"},
		{map[string]any{"enable_children": true, "children_delimiter": "\n", "parent_child": map[string]any{"use_parent_child": true, "children_delimiter": "\n"}}, true, "\n"},
		{map[string]any{"parent_child": map[string]any{"use_parent_child": false}, "enable_children": false, "children_delimiter": ""}, false, ""},
		{map[string]any{"enable_children": true, "children_delimiter": "；"}, true, "；"},
		{map[string]any{"parent_child": map[string]any{}, "enable_children": false, "children_delimiter": ""}, false, ""},
	} {
		_, code, err := service.UpdateDataset(t.Context(), kb, "owner", coresvc.UpdateDatasetRequest{ParserConfig: tc.patch}, nil)
		if err != nil || code != 0 {
			t.Fatal(code, err)
		}
		check(tc.enabled, tc.delimiter)
	}
	before := read()
	for _, patch := range []map[string]any{
		{"enable_children": false, "parent_child": map[string]any{"use_parent_child": true}},
		{"children_delimiter": "a", "parent_child": map[string]any{"children_delimiter": "b"}},
		{"enable_children": true, "children_delimiter": ""}, {"children_delimiter": 42}, {"enable_children": "false"},
	} {
		_, code, err := service.UpdateDataset(t.Context(), kb, "owner", coresvc.UpdateDatasetRequest{ParserConfig: patch}, nil)
		if err == nil || code != common.CodeDataError || !reflect.DeepEqual(before, read()) {
			t.Fatalf("invalid patch accepted: %v %v %v", patch, code, err)
		}
	}
	if _, code, err := service.UpdateDataset(t.Context(), kb, "foreign", coresvc.UpdateDatasetRequest{ParserConfig: map[string]any{"enable_children": true}}, nil); err == nil || code == 0 || !reflect.DeepEqual(before, read()) {
		t.Fatal("cross-tenant update allowed")
	}
}
