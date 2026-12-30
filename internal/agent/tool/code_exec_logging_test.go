package tool

import (
	"context"
	"os"
	"strings"
	"testing"

	"multirag/internal/common"
)

func TestCodeExecLogOmitsScriptAndResult(t *testing.T) {
	t.Chdir(t.TempDir())
	level := common.GetLogLevel()
	t.Cleanup(func() {
		if err := common.InitLogger(level, common.FileOutput{}, ""); err != nil {
			t.Fatal(err)
		}
	})
	if err := common.InitLogger("debug", common.FileOutput{Path: "tool.log"}, ""); err != nil {
		t.Fatal(err)
	}
	defer SetSandboxClient(GetSandboxClient())
	SetSandboxClient(stubSandbox(func(ctx context.Context, req SandboxRequest) (*SandboxResponse, error) {
		return &SandboxResponse{Stdout: "private-stdout", Stderr: "private-stderr", StructuredResult: map[string]any{"result": "private-result"}}, nil
	}))
	out, err := NewCodeExecTool().InvokableRun(t.Context(), `{"language":"python","script":"private-source","arguments":{"a":"private-args"}}`)
	if err != nil || !strings.Contains(out, "private-stdout") {
		t.Fatal("result must still reach caller", err)
	}
	raw, err := os.ReadFile("logs/tool.log")
	if err != nil || strings.Contains(string(raw), "private-") || !strings.Contains(string(raw), "script_len") || !strings.Contains(string(raw), "stdout_len") {
		t.Fatal("incorrect debug logging", err)
	}
}
