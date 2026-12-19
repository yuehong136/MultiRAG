package runtime

import (
	"encoding/json"
	"math"
	"strings"
	"testing"
	"time"
)

func TestSafeJSONMarshalCheckpoint(t *testing.T) {
	state := NewCanvasState("run", "task")
	callback := func() {}
	state.SetVar("node", "value", []any{callback, make(chan int), json.Number("9007199254740993"), []byte("ok"), json.RawMessage(`{"raw":true}`), time.Unix(0, 0).UTC()})
	raw, err := json.Marshal(state)
	if err != nil || !strings.Contains(string(raw), `[null,null,9007199254740993,"b2s=",{"raw":true},"1970-01-01T00:00:00Z"]`) || strings.Contains(string(raw), `"history":`) {
		t.Fatalf("checkpoint=%s err=%v", raw, err)
	}
	got, _ := state.GetVar("node@value")
	if _, ok := got.([]any)[0].(func()); !ok {
		t.Fatal("mutated live value")
	}
	var restored CanvasState
	if err := json.Unmarshal(raw, &restored); err != nil {
		t.Fatal(err)
	}
	type private struct {
		Public string `json:"visible"`
		Secret string `json:"-"`
		Hook   func() `json:"hook"`
	}
	data, err := SafeJSONMarshal(private{Public: "ok", Secret: "secret", Hook: callback})
	if err != nil || string(data) != `{"hook":null,"visible":"ok"}` {
		t.Fatal(string(data), err)
	}
	if _, err := SafeJSONMarshal([]any{callback, math.NaN()}); err == nil {
		t.Fatal("masked non-finite number")
	}
	cycle := map[string]any{"a": callback}
	cycle["z"] = cycle
	if _, err := SafeJSONMarshal(cycle); err == nil {
		t.Fatal("masked cycle")
	}
}
