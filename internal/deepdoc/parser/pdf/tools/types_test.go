package tools

import (
	"encoding/json"
	"testing"
)

func TestTableCoordinatesSurviveComparison(t *testing.T) {
	const row = `{"x0":1,"y0":2,"x1":3,"y1":4}`
	var cell TSRCell
	if err := json.Unmarshal([]byte(row), &cell); err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(cell)
	if err != nil {
		t.Fatal(err)
	}
	var raw tsrRawCell
	if err := json.Unmarshal(data, &raw); err != nil {
		t.Fatal(err)
	}
	if raw.X0 != 1 || raw.Y0 != 2 || raw.X1 != 3 || raw.Y1 != 4 {
		t.Errorf("lost coordinates: %+v", raw)
	}
}
