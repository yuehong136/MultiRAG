package service

import (
	"strings"
	"testing"

	"multirag/internal/common"
)

func TestAgentSessionTitle(t *testing.T) {
	long := strings.Repeat("问", 249) + "😃"
	for _, tc := range []struct{ input, want string }{
		{"", ""}, {"  hello  ", "  hello  "}, {long, long}, {long + "尾", long},
	} {
		if got := agentSessionTitle(tc.input); got != tc.want {
			t.Fatalf("title %q, want %q", got, tc.want)
		}
	}
}

func TestCreateAgentSessionRejectsOversizedNameBeforeLookup(t *testing.T) {
	req := CreateAgentSessionRequest{Name: strings.Repeat("🐬", 256)}
	if session, code, err := (&AgentService{}).CreateAgentSession(t.Context(), "actor", "agent", req); session != nil || err == nil || code != common.CodeArgumentError {
		t.Fatal("invalid name was accepted", session, code, err)
	}
}
