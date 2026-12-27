package entity

import (
	"testing"
	"time"
)

func TestKnowledgebaseCompletionTimes(t *testing.T) {
	kb := &Knowledgebase{}
	pending := kb.ToMap()
	for _, key := range []string{"raptor_task_finish_at", "mindmap_task_finish_at", "skill_task_finish_at", "artifact_task_finish_at"} {
		if _, present := pending[key]; present {
			t.Fatalf("unexpected %s on an unfinished dataset", key)
		}
	}
	raptor := time.Date(2026, 1, 31, 23, 59, 59, 123456000, time.FixedZone("local", 8*3600))
	mindmap := raptor.Add(2 * time.Second)
	kb.RaptorTaskFinishAt = &raptor
	kb.MindmapTaskFinishAt = &mindmap
	kb.ArtifactTaskFinishAt, kb.SkillTaskFinishAt = &raptor, &mindmap
	fields := kb.ToMap()
	if fields["artifact_task_finish_at"] != fields["raptor_task_finish_at"] || fields["skill_task_finish_at"] != fields["mindmap_task_finish_at"] || fields["raptor_task_finish_at"] != "2026-01-31 23:59:59" || fields["mindmap_task_finish_at"] != "2026-02-01 00:00:01" {
		t.Fatalf("unexpected completion times: %v", fields)
	}
}
