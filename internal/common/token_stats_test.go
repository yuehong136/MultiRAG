package common

import "testing"

func TestTokenStatsRange(t *testing.T) {
	for _, tc := range []struct{ from, to, start, end string }{
		{"", "", "", ""},
		{"2024-02-29", "2024-02-29", "2024-02-29 00:00:00", "2024-02-29 23:59:59"},
		{"", "2024-02-29 01:23:45", "", "2024-02-29 01:23:45"},
		{"2025-03-01", "", "2025-03-01 00:00:00", ""},
	} {
		start, end, err := TokenStatsRange(tc.from, tc.to)
		if err != nil || start != tc.start || end != tc.end {
			t.Fatalf("unexpected range %q %q: %v", start, end, err)
		}
	}
	for _, bounds := range [][2]string{{"bad", ""}, {"", "0000-01-01"}, {"2025-02-29", ""}, {"", "2024-02-29 00:00:00.1"}, {"2024-03-01", "2024-02-29"}} {
		if _, _, err := TokenStatsRange(bounds[0], bounds[1]); err == nil {
			t.Fatal("accepted invalid dates", bounds)
		}
	}
}
