package canvas

import (
	"context"
	"reflect"
	"testing"
)

func TestNodeEventsKeepSafeInputsBeforeInvocation(t *testing.T) {
	emitted := map[string]map[string]any{}
	ctx := WithRunMeta(t.Context(), func(name string, data map[string]any) { emitted[name] = data })
	input := map[string]any{"query": "original", "limit": 0, "enabled": false,
		"state": map[string]any{"nested": "private"}, "__cpn_id__": "x", "__legacy_noop__": true,
		"download": "private", "writer@download": "private", "download_info": "private", "writer@download_info": "private",
		"api_key": "sensitive", "webhook_payload": "private", "files": "private", "env.name": "private", "Authorization": "private"}
	_, err := withNodeEvents("x", "Begin", func(_ context.Context, in map[string]any) (map[string]any, error) {
		in["query"] = "changed"
		return nil, nil
	})(ctx, input)
	if err != nil {
		t.Fatal(err)
	}
	for _, kind := range []string{"node_started", "node_finished"} {
		if !reflect.DeepEqual(emitted[kind]["inputs"], map[string]any{"query": "original", "limit": 0, "enabled": false}) {
			t.Fatalf("wrong event inputs for %s: %v", kind, emitted[kind])
		}
	}
}
