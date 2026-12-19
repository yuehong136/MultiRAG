package common

import (
	"testing"
	"time"
)

func TestISO8601PreservesLocalWallTimeAndExplicitOffsets(t *testing.T) {
	for raw, want := range map[string]string{"2026-04-09": "2026-04-09 00:00:00", "2026-04-09T18:55:46.982Z": "2026-04-09 18:55:46", "2026-04-09T18:55:46+08:00": "2026-04-09 18:55:46", "bad": "bad"} {
		if got := FormatISO8601ToYMDHMS(raw); got != want {
			t.Errorf("%q -> %q, want %q", raw, got, want)
		}
	}
	dt, err := ParseISO8601("2026-04-09T18:55:46.123")
	if err != nil || dt.Location() != time.Local || dt.Nanosecond() != 123000000 {
		t.Fatalf("naive: %v, %v", dt, err)
	}
	if _, err := DeltaSeconds("2026-04-09T18:55:46"); err != nil {
		t.Fatal(err)
	}
	if _, err := DeltaSeconds("2026-04-09 18:55:46"); err != nil {
		t.Fatal(err)
	}
}
