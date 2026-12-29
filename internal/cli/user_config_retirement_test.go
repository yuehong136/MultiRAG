package cli

import "testing"

func TestConfigInventoryIsAdminOnly(t *testing.T) {
	for _, input := range []string{"LIST CONFIGS;", "list configs", "LIST CONFIGS; LIST DATASETS;"} {
		if cmd, err := NewParser(input).Parse(false); err == nil || cmd != nil {
			t.Fatalf("user mode accepted %s", input)
		}
	}
	if _, err := (&MultiRAGClient{}).ExecuteUserCommand(NewCommand("api_list_configs")); err == nil {
		t.Fatal("retired command reached HTTP dispatch")
	}
	cmd, err := NewParser("LIST CONFIGS;").Parse(true)
	if err != nil || cmd.Type != "admin_list_configs" {
		t.Fatalf("admin inventory unavailable: %v", err)
	}
}
