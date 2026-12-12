package common

import (
	"encoding/base64"
	"fmt"
	"math"
	"net/url"
	"strconv"
	"strings"
)

func catalogQuery(rawQuery string, allowed ...string) (url.Values, error) {
	query, err := url.ParseQuery(rawQuery)
	if err != nil {
		return nil, fmt.Errorf("invalid query encoding")
	}
	for key, values := range query {
		valid := false
		for _, name := range allowed {
			valid = valid || key == name
		}
		if !valid || len(values) != 1 || values[0] == "" {
			return nil, fmt.Errorf("invalid catalog query")
		}
	}
	return query, nil
}

func CatalogPagination(rawQuery string) (int, int, error) {
	query, err := catalogQuery(rawQuery, "page", "page_size")
	page, size := 0, 0
	if err == nil {
		for _, field := range []struct {
			name   string
			target *int
		}{{"page", &page}, {"page_size", &size}} {
			if raw, ok := query[field.name]; ok {
				value, e := strconv.Atoi(raw[0])
				if e != nil || value < 0 {
					err = fmt.Errorf("invalid pagination")
					break
				}
				*field.target = value
			}
		}
	}
	if err != nil || (size == 0 && page != 0) || (size > 0 && page > math.MaxInt/size) {
		return 0, 0, fmt.Errorf("invalid catalog pagination")
	}
	return page, size, nil
}

// CatalogModelName decodes the entire wildcard, including any slash in standard base64.
func CatalogModelName(path, rawQuery string) (string, error) {
	name, err := base64.StdEncoding.Strict().DecodeString(strings.TrimPrefix(path, "/"))
	if err != nil || strings.TrimSpace(string(name)) == "" || rawQuery != "" {
		return "", fmt.Errorf("invalid catalog model name")
	}
	return string(name), nil
}
