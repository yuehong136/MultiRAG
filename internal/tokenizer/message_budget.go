package tokenizer

import "errors"

const DefaultContextWindow = 8192

// MessageCost excludes image bytes and fixed message framing.
type MessageCost struct {
	System bool
	Tokens int
	Fixed  int // untrimmable reasoning and tool-call payloads
}

// MessageTokenLimits leaves three percent for generation. When history
// overflows, keep every system instruction and the final user turn, marking
// discarded turns with -1. Truncate text only if these still exceed the window.
func MessageTokenLimits(costs []MessageCost, window, overhead int) ([]int, error) {
	if window <= 0 {
		window = DefaultContextWindow
	}
	budget := int(float64(window) * 0.97)
	limits := make([]int, len(costs))
	total := 0
	for i, cost := range costs {
		limits[i] = cost.Tokens
		total += cost.Tokens + cost.Fixed + overhead
	}
	if total <= budget {
		return limits, nil
	}
	last := len(costs) - 1
	if last < 0 || costs[last].System {
		return nil, errors.New("final user turn required")
	}
	system, required := 0, 0
	for i, cost := range costs {
		if i != last && !cost.System {
			limits[i] = -1
			continue
		}
		budget -= overhead + cost.Fixed
		if cost.System {
			system += cost.Tokens
			if cost.Tokens > 0 {
				required++
			}
		}
	}
	user := costs[last].Tokens
	if budget >= system+user {
		return limits, nil
	}
	if budget < required+min(user, 1) {
		return nil, errors.New("model context too small for the prompt")
	}
	// When instructions occupy over 80% of the text, preserve the user turn
	// first. Otherwise prioritize the instructions while retaining the question.
	limits[last] = max(min(1, user), budget-system)
	if system > 4*user {
		limits[last] = min(user, budget-required)
	}
	budget -= limits[last]
	for i, cost := range costs {
		if cost.System && cost.Tokens > 0 {
			required--
			limits[i] = min(cost.Tokens, budget-required)
			budget -= limits[i]
		}
	}
	return limits, nil
}
