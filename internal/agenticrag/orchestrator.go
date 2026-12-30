package agenticrag

import (
	"context"
	"fmt"
	"slices"

	"golang.org/x/sync/errgroup"
)

func claimKey(c Claim) string {
	return c.Method + "\x00" + normalize(c.Query) + "\x00" + normalize(c.Keywords)
}

// Launch independent claims in parallel but assign citation indices only in
// plan order. No worker mutates the turn state or writes to the response.
func (r *run) gather(ctx context.Context, claims []Claim) error {
	g, work := errgroup.WithContext(ctx)
	g.SetLimit(r.mode.Parallel)
	results := make([][]Passage, len(claims))
	started := map[string]int{}
	for i, c := range claims {
		if err := work.Err(); err != nil {
			break
		}
		key := claimKey(c)
		if _, ok := started[key]; ok {
			continue
		}
		if _, ok := r.cache[key]; ok {
			continue
		}
		started[key] = i
		g.Go(func() error {
			if err := work.Err(); err != nil {
				return err
			}
			rows, err := r.Lookup(work, c)
			if err != nil {
				return err
			}
			results[i] = rows
			return work.Err()
		})
	}
	if err := g.Wait(); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	for i, c := range claims {
		key := claimKey(c)
		if index, ok := started[key]; ok && index == i {
			r.cache[key] = results[i]
		}
		r.merge(r.cache[key])
	}
	return nil
}

func (r *run) orchestrate(ctx context.Context) error {
	decision, err := r.route(ctx)
	if err != nil {
		return err
	}
	if r.Web != nil {
		if err := r.emit("[Web search] Searching the web."); err != nil {
			return err
		}
		rows, err := r.Web(ctx, r.Question)
		if err != nil {
			return err
		}
		r.merge(rows)
	}
	if decision.Decompose {
		if err := r.emit("[Preliminary search] Finding context."); err != nil {
			return err
		}
		if err := r.gather(ctx, []Claim{{Query: r.Query, Question: r.Question, Method: Hybrid}}); err != nil {
			return err
		}
	}
	plan, err := r.plan(ctx, decision, nil)
	if err != nil {
		return err
	}
	pending := plan
	for round := 1; round <= r.mode.Cycles; round++ {
		r.Rounds = round
		before := len(r.Passages)
		if err := r.emit(fmt.Sprintf("[Source search] Checking %d question(s), round %d.", len(pending), round)); err != nil {
			return err
		}
		if err := r.gather(ctx, pending); err != nil {
			return err
		}
		if len(r.Passages) == 0 {
			return nil
		}
		if !decision.Decompose && r.mode.AgentCycles == 0 {
			r.Status = Sufficient
			return nil
		}
		if round > 1 && before == len(r.Passages) {
			return nil
		}
		if err := r.check(ctx, plan); err != nil {
			return err
		}
		if r.Status == Sufficient || len(r.Missing) == 0 || round == r.mode.Cycles {
			return nil
		}
		pending, err = r.plan(ctx, decision, r.Missing)
		if err != nil {
			return err
		}
		// Ignore a planner that asks for an already resolved claim again,
		// including when the provider suggested changing only the tool.
		candidates := pending[:0]
		for _, candidate := range pending {
			resolved := false
			for _, original := range plan {
				if normalize(original.Query) == normalize(candidate.Query) && !slices.Contains(r.Missing, original.Query) {
					resolved = true
					break
				}
			}
			if !resolved {
				candidates = append(candidates, candidate)
			}
		}
		pending = candidates
		if len(pending) == 0 {
			return nil
		}
	}
	return nil
}
