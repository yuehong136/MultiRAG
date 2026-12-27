package common

import (
	"context"
	"errors"
	"math"
	"slices"
	"testing"
	"testing/synctest"
	"time"
)

func TestRetrySchedules(t *testing.T) {
	boom := errors.New("unavailable")
	for _, tc := range []struct {
		label    string
		count    int
		delay    time.Duration
		success  int
		expected []int
	}{
		{"first", DefaultRetryMax, DefaultRetryDelay, 1, []int{0}},
		{"later", DefaultRetryMax, DefaultRetryDelay, 3, []int{0, 2, 6}},
		{"exhausted", DefaultRetryMax, DefaultRetryDelay, 0, []int{0, 2, 6, 14}},
		{"zero", 0, time.Second, 0, []int{0}}, {"negative", -1, time.Second, 0, []int{0}},
		{"no-delay", 3, 0, 0, []int{0, 0, 0, 0}}, {"cap", 3, 45 * time.Second, 0, []int{0, 45, 105, 165}},
		{"overflow", 2, math.MaxInt64, 0, []int{0, 60, 120}},
	} {
		t.Run(tc.label, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				start := time.Now()
				var times []int
				err := RetryWithBackoff(t.Context(), tc.count, tc.delay, func() error {
					times = append(times, int(time.Since(start)/time.Second))
					if len(times) == tc.success {
						return nil
					}
					return boom
				}, nil)
				if !slices.Equal(times, tc.expected) || (tc.success == 0 && !errors.Is(err, boom)) || (tc.success > 0 && err != nil) {
					t.Fatalf("%v: %v", times, err)
				}
			})
		})
	}
}
func TestRetryCancellationAndFilter(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		n := 0
		err := errors.New("rejected")
		fn := func() error { n++; return err }
		if got := RetryWithBackoff(t.Context(), 3, time.Minute, fn, func(e error) bool { return e != err }); got != err || n != 1 {
			t.Fatal(got, n)
		}
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		if got := RetryWithBackoff(ctx, 3, time.Minute, fn); !errors.Is(got, context.DeadlineExceeded) || n != 2 {
			t.Fatal(got, n)
		}
		ctx, cancelled := context.WithCancel(t.Context())
		cancelled()
		if got := RetryWithBackoff(ctx, 0, 0, fn); !errors.Is(got, context.Canceled) || n != 2 {
			t.Fatal(got, n)
		}
	})
}
