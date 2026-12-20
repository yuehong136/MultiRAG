package canvas

import "testing"

type ownedResource struct {
	calls int
	fail  bool
}

func (r *ownedResource) Close() {
	r.calls++
	if r.fail {
		panic("broken cleanup")
	}
}

func TestCanvasCloseReleasesSharedResourcesOnce(t *testing.T) {
	a, b := &ownedResource{fail: true}, &ownedResource{}
	params := map[string]any{"children": []any{a, a, map[string]any{"resource": b}}}
	graph := &Canvas{Components: map[string]CanvasComponent{"llm": {Obj: CanvasComponentObj{Params: params}}, "tool": {Obj: CanvasComponentObj{Params: params}}}}
	graph.Close()
	if a.calls != 1 || b.calls != 1 {
		t.Fatal(a.calls, b.calls)
	}
}
