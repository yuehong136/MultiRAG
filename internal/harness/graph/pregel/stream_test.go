package pregel

import (
	"testing"
	"testing/synctest"

	"multirag/internal/harness/graph/types"
)

func TestStreamFinalWaitsForSpaceOrCancellation(t *testing.T) {
	for _, scenario := range []string{"standalone", "engine", "cancelled"} {
		t.Run(scenario, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				stream := NewStreamManager(types.StreamModeValues, 1)
				defer stream.Close()
				cancel := make(chan struct{})
				if scenario != "standalone" {
					stream.done = cancel
				}
				stream.EmitValues(1, map[string]any{"partial": true})
				delivered := false
				go func() { stream.EmitFinal(2, "complete"); delivered = true }()
				synctest.Wait()
				if delivered {
					t.Fatal("final event dropped on a full channel")
				}
				if scenario == "cancelled" {
					close(cancel)
					synctest.Wait()
					if !delivered {
						t.Fatal("cancelled publisher still blocked")
					}
				}
				if first := <-stream.Events(); first.Type != EventTypeValues {
					t.Fatal("partial state overwritten")
				}
				synctest.Wait()
				if scenario == "cancelled" {
					if len(stream.Events()) != 0 {
						t.Fatal("cancelled state was delivered")
					}
					return
				}
				if !delivered || len(stream.Events()) != 1 {
					t.Fatal("final event missing after drain")
				}
				if event := <-stream.Events(); event.Type != EventTypeFinal || event.Data.(map[string]any)["state"] != "complete" {
					t.Fatalf("final event=%v", event)
				}
			})
		})
	}
}
