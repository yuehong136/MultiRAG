package common

import (
	"errors"
	"fmt"
	"math"
	"strings"
)

const defaultRaptorPrompt = `Summarize the paragraphs below without inventing facts or changing numbers.
Output exactly two parts in the same language as the source:
1. First line: a concise title only.
2. Following lines: a concise summary of the content.
Do not output labels, Markdown headings, bullet points, or any other commentary.

Paragraphs:
{cluster_content}`

// RaptorSettings contains the normalized options consumed by the tree compiler.
// Defaults apply only when a field is absent. Zero is significant for both ratios.
type RaptorSettings struct {
	Prompt              string
	MaxToken            int
	ClusteringThreshold float64
	ClusteringRatio     float64
	MaxErrors           int
	Rechunk             bool
}

func raptorNumber(value any) (float64, bool) {
	switch n := value.(type) {
	case float64:
		return n, !math.IsInf(n, 0) && !math.IsNaN(n)
	case int:
		return float64(n), true
	default:
		return 0, false
	}
}

func parseRaptorSettings(raw map[string]any, tree bool) (RaptorSettings, error) {
	result := RaptorSettings{Prompt: defaultRaptorPrompt, MaxToken: 512, ClusteringThreshold: 0.3, ClusteringRatio: 0.5, MaxErrors: 3}
	for field, value := range raw {
		ok := false
		switch field {
		case "clustering_threshold", "clustering_ratio":
			n, valid := raptorNumber(value)
			ok = valid && n >= 0 && n <= 1
			if field == "clustering_threshold" {
				result.ClusteringThreshold = n
			} else {
				result.ClusteringRatio = n
			}
		case "max_token", "max_errors":
			n, valid := raptorNumber(value)
			if field == "max_token" {
				ok = valid && n == math.Trunc(n) && n >= 512 && n <= 2048
				result.MaxToken = int(n)
			} else {
				ok = tree && valid && n == math.Trunc(n) && n >= 1 && n < math.MaxInt
				result.MaxErrors = int(n)
			}
		case "rechunk":
			enabled, valid := value.(bool)
			ok = tree && valid
			result.Rechunk = enabled
		case "prompt":
			prompt, valid := value.(string)
			result.Prompt = strings.TrimSpace(prompt)
			ok = valid && result.Prompt != ""
		case "use_raptor", "auto_disable_for_structured_data", "do_raptor":
			_, valid := value.(bool)
			ok = !tree && valid
		case "scope":
			ok = !tree && (value == "file" || value == "dataset")
		case "threshold", "clustering_method", "tree_builder", "cluster_percentile", "tree_order", "max_cluster", "random_seed", "psi_bucket_size", "psi_exact_max_leaves", "ext":
			return RaptorSettings{}, fmt.Errorf("raptor.%s is not supported", field)
		default:
			if !tree {
				continue
			} // Dataset extensions survive partial parser updates.
			return RaptorSettings{}, errors.New("unknown RAPTOR setting")
		}
		if !ok {
			return RaptorSettings{}, fmt.Errorf("invalid raptor.%s", field)
		}
	}
	return result, nil
}

// ValidateParserRaptor checks the submitted fields without filling defaults into
// a partial parser update.
func ValidateParserRaptor(config map[string]any) error {
	raw, present := config["raptor"]
	if !present {
		return nil
	}
	options, ok := raw.(map[string]any)
	if !ok || options == nil {
		return errors.New("parser_config.raptor must be an object")
	}
	_, err := parseRaptorSettings(options, false)
	return err
}

// TreeRaptorSettings validates both saved templates and direct compiler calls.
func TreeRaptorSettings(config map[string]any) (RaptorSettings, error) {
	options, ok := config["raptor"].(map[string]any)
	if _, present := config["raptor"]; present && (!ok || options == nil) {
		return RaptorSettings{}, errors.New("invalid tree settings")
	}
	return ParseTreeRaptor(options)
}

// ParseTreeRaptor validates the fields extracted by the compiler from a tree template.
func ParseTreeRaptor(options map[string]any) (RaptorSettings, error) {
	return parseRaptorSettings(options, true)
}

func (s RaptorSettings) Map() map[string]any {
	return map[string]any{"prompt": s.Prompt, "max_token": s.MaxToken,
		"clustering_threshold": s.ClusteringThreshold, "clustering_ratio": s.ClusteringRatio,
		"rechunk": s.Rechunk, "max_errors": s.MaxErrors}
}
