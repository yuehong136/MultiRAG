package pipeline

import (
	"fmt"
	"strings"

	"multirag/internal/utility"
)

// NormalizeParserConfigPages runs on the merged document or dataset snapshot.
// The graph identifies Parser nodes, including renamed ones. Flat scheduler
// pages and unrelated metadata use different contracts and must stay intact.
func NormalizeParserConfigPages(config map[string]any, parsers map[string]bool) error {
	for id, parser := range parsers {
		if !parser {
			continue
		}
		params, _ := config[id].(map[string]any)
		legacy, _ := params["setups"].(map[string]any)
		for family, raw := range legacy {
			if _, overridden := params[family]; overridden {
				continue
			}
			if err := normalizeSetupPages(family, raw); err != nil {
				return err
			}
		}
		for family, raw := range params {
			if family == "setups" {
				continue
			}
			if err := normalizeSetupPages(family, raw); err != nil {
				return err
			}
		}
	}
	return nil
}

func normalizeSetupPages(family string, raw any) error {
	setup, _ := raw.(map[string]any)
	selected, err := utility.NormalizePDFPages(setup["pages"])
	if err != nil {
		return err
	}
	if len(selected) == 0 {
		return nil
	}
	if family == "pdf" && !(len(selected) == 1 && selected[0][0] == 1 && selected[0][1] == 100000) {
		method, _ := setup["parse_method"].(string)
		if strings.TrimSpace(method) == "" {
			method, _ = setup["layout_recognizer"].(string)
		}
		switch strings.ToLower(strings.TrimSpace(method)) {
		case "mineru", "docling", "opendataloader", "somark", "paddleocr", "tcadp", "tcadp_parser", "tcadp parser":
			return fmt.Errorf("custom PDF pages require a parser that supports page selection")
		}
	}
	setup["pages"] = selected
	return nil
}
