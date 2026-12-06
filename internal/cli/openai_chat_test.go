package cli

import "testing"

func TestOpenAIChatGrammar(t *testing.T) {
	cmd, err := NewParser(`OPENAI_CHAT 'dialog' 'next' history 'user:q|assistant:a' history_delimiter '|' system 'intro' stream true presence_penalty -0.5 extra_body '{"reference":true}';`).Parse(false)
	if err != nil {
		t.Fatal(err)
	}
	body, err := buildOpenaiChatRequestBody(cmd)
	if err != nil {
		t.Fatal(err)
	}
	msgs := body["messages"].([]map[string]interface{})
	if len(msgs) != 4 || msgs[0]["role"] != "system" || msgs[2]["content"] != "a" || msgs[3]["content"] != "next" || body["stream"] != true || body["presence_penalty"] != -0.5 {
		t.Fatalf("unexpected request %#v", body)
	}
	for _, input := range []string{"OPENAI_CHAT -h", "openai_chat --help;"} {
		cmd, err := NewParser(input).Parse(false)
		if err != nil || cmd.Type != "openai_chat_help" {
			t.Fatalf("%s: %#v %v", input, cmd, err)
		}
	}
	if _, err := NewParser("OPENAI_CHAT 'd' 'm' stream true;").Parse(true); err == nil {
		t.Fatal("accepted in admin mode")
	}
}

func TestOpenAIChatSplitThinkTags(t *testing.T) {
	var f chatThinkFilter
	parts := []string{"\nfirst<thi", "nk>inner</thi", "nk> next <"}
	want := []string{"first", "", " next "}
	for i, part := range parts {
		if got := f.consume(part, false); got != want[i] {
			t.Fatalf("delta %d: %q", i, got)
		}
	}
	if got := f.consume("", true); got != "<" {
		t.Fatal(got)
	}
}
