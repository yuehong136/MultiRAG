package common

import (
	"math"
	"testing"
	"time"
)

func TestUsageFormat(t *testing.T) {
	for n, want := range map[int64]string{0: "0", 999: "999", -123: "-123", 1234567: "1,234,567", math.MinInt64: "-9,223,372,036,854,775,808"} {
		if s := FormatNumber(n); s != want {
			t.Errorf("FormatNumber(%d)=%s", n, s)
		}
	}
	for n, want := range map[int64]string{0: "0 B", 1023: "1023 B", 1536: "1.5 KB", 1 << 20: "1.0 MB", 1 << 30: "1.0 GB", 1 << 40: "1.0 TB"} {
		if s := FormatBytes(n); s != want || ParseBytesString(s) != n {
			t.Errorf("round trip %d via %s", n, s)
		}
	}
	for s, want := range map[string]int64{"-": 0, " 1.5 mb ": 1572864, "bad": 0, "-1": 0, "9223372036854775807B": math.MaxInt64, "9007199254740993": 9007199254740993, "9999999999TB": 0, "NaN": 0, "Inf": 0} {
		if v := ParseBytesString(s); v != want {
			t.Errorf("ParseBytesString(%q)=%d", s, v)
		}
	}
	now := time.Date(2026, 1, 2, 3, 4, 5, 0, time.Local).UnixMilli()
	if FormatTime(nil) != "N/A" || FormatTime(&now) != "2026-01-02 03:04:05" {
		t.Error("timestamp must use milliseconds")
	}
}
