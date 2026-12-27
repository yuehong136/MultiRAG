package service

import (
	"reflect"
	"strings"
	"testing"
	"time"

	"multirag/internal/entity"
)

func TestChatDateParameterDefaults(t *testing.T) {
	req := map[string]any{}
	applyCreatePromptDefaults(req)
	applyCreatePromptDefaults(req)
	cfg := req["prompt_config"].(map[string]any)
	want := []any{map[string]any{"key": "knowledge", "optional": false}, map[string]any{"key": "date", "optional": true}}
	if !reflect.DeepEqual(cfg["parameters"], want) {
		t.Fatalf("defaults: %v", cfg["parameters"])
	}
	existing := []any{map[string]any{"key": "date", "optional": false}, map[string]any{"key": "location", "optional": true}}
	cfg["parameters"] = existing
	applyCreatePromptDefaults(req)
	if !reflect.DeepEqual(cfg["parameters"], existing) {
		t.Fatal("explicit parameters changed")
	}
}

func TestChatDateReservedInOriginalTemplate(t *testing.T) {
	const prompt = "{date}|{date}|{input}|{knowledge}"
	dialog := &entity.Chat{PromptConfig: entity.JSONMap{"system": prompt, "parameters": []any{map[string]any{"key": "input"}, map[string]any{"key": "date"}}}}
	config := map[string]any{"input": "raw {date}", "knowledge": "source {date}", "date": "forged"}
	messages := []map[string]any{{"role": "user", "content": "question {date}"}}
	before := time.Now().UTC().Truncate(time.Second)
	result, err := new(ChatPipelineService).completionKnowledge(t.Context(), "actor", dialog, messages, config, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(result.history) != 2 || result.history[1].Content != "question {date}" {
		t.Fatal("user text was rewritten")
	}
	fields := strings.Split(result.history[0].Content.(string), "|")
	if len(fields) != 4 || fields[0] != fields[1] || fields[2] != "raw {date}" || fields[3] != "source {date}" {
		t.Fatalf("unexpected expansion: %v", fields)
	}
	stamp, err := time.Parse(time.DateTime, fields[0])
	if err != nil || stamp.Before(before) || stamp.After(time.Now().UTC()) {
		t.Fatalf("expected UTC request time: %v %v", stamp, err)
	}
	if dialog.PromptConfig["system"] != prompt || config["date"] != "forged" {
		t.Fatal("request mutated persisted values")
	}
}
