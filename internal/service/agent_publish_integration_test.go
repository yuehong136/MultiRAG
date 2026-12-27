//go:build integration

package service

import (
	"strings"
	"testing"

	"multirag/internal/common"
)

func TestAgentPublishRollsBackOnReleaseFailure(t *testing.T) {
	f := newAgentExecutionFixture(t)
	s := f.service()
	row := f.create(t, s, f.owner, agentMessageDSL("ready"), "team")
	// Reject just the final write after saveOrReplaceVersion has already run.
	f.exec(t, "ALTER TABLE usr_ai.t_ai_user_canvases ADD CONSTRAINT reject_release CHECK (NOT release)")
	version, code, err := s.PublishAgent(t.Context(), f.owner, row.ID)
	if err == nil || strings.Contains(err.Error(), "reject_release") || version != nil || code != common.CodeServerError {
		t.Fatalf("publish returned version %v, code %v, error %v", version, code, err)
	}
	if f.canvasRelease(t, row.ID) || f.versionCount(t, row.ID) != 0 {
		t.Fatal("failed publish left a release or orphaned version")
	}
	f.exec(t, "ALTER TABLE usr_ai.t_ai_user_canvases DROP CONSTRAINT reject_release")
	version, code, err = s.PublishAgent(t.Context(), f.owner, row.ID)
	assertAgentSuccess(t, code, err)
	if version == nil || !version.Release || !f.canvasRelease(t, row.ID) || f.versionCount(t, row.ID) != 1 {
		t.Fatal("retry did not publish exactly one version")
	}
}
