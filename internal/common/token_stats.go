package common

import (
	"errors"
	"time"
)

// TokenStatsRange normalizes optional UTC bounds. Date-only values include
// the entire selected day, including the last second of the end date.
func TokenStatsRange(from, to string) (string, string, error) {
	normalize := func(value, suffix string) (string, error) {
		if value == "" {
			return "", nil
		}
		if len(value) == len(time.DateOnly) {
			value += suffix
		}
		parsed, err := time.Parse(time.DateTime, value)
		if err != nil || parsed.Year() == 0 || parsed.Format(time.DateTime) != value {
			return "", errors.New("invalid statistics date")
		}
		return value, nil
	}
	start, err := normalize(from, " 00:00:00")
	if err != nil {
		return "", "", err
	}
	end, err := normalize(to, " 23:59:59")
	if err != nil {
		return "", "", err
	}
	if start != "" && end != "" && start > end {
		return "", "", errors.New("invalid statistics range")
	}
	return start, end, nil
}
