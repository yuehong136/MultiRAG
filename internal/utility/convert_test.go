package utility

import (
	"reflect"
	"testing"
)

func TestConvertHexToPositionIntArray(t *testing.T) {
	for _, tc := range []struct {
		input string
		want  any
	}{
		{"", nil},
		{"__nope_", nil},
		{"a", [][]int{{10}}},
		{"01_2_3_4_5", [][]int{{1, 2, 3, 4, 5}}},
		{"_1_2_3_nope__4_5_6_7_8_9_a_F_", [][]int{{1, 2, 3, 4, 5}, {6, 7, 8, 9, 10}, {15}}},
	} {
		if got := ConvertHexToPositionIntArray(tc.input); !reflect.DeepEqual(got, tc.want) {
			t.Errorf("ConvertHexToPositionIntArray(%q) = %v, want %v", tc.input, got, tc.want)
		}
	}
}
