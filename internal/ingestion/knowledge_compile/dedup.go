//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.

package knowledgecompile

import (
	"context"
	"encoding/json"
	"errors"
	"slices"

	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/ingestion/component/knowledge_compiler/structure"
)

func union(a, b any) []string {
	out := append(list(a), list(b)...)
	slices.Sort(out)
	return slices.Compact(out)
}

// Carry both levels of provenance through the component's local merge. In a
// dataset, the two source chunks need not have been written by the same doc.
type provenanceDecider struct {
	resolve   func() (kc.Deps, error)
	model     string
	threshold float64
	judge     *structure.LLMMergeDecider
	aliases   map[string]string
}

func (d *provenanceDecider) Decide(ctx context.Context, a, b kc.Product, score float64) (structure.MergeDecision, kc.Product, error) {
	results, err := d.DecideBatch(ctx, []structure.MergePair{{Existing: a, Incoming: b, Score: score}})
	if err != nil {
		return structure.DecisionKeepBoth, kc.Product{}, err
	}
	return results[0].Decision, results[0].Replacement, nil
}

func (d *provenanceDecider) DecideBatch(ctx context.Context, pairs []structure.MergePair) ([]structure.MergeResult, error) {
	out := make([]structure.MergeResult, len(pairs))
	var eligible []structure.MergePair
	var positions []int
	for i, pair := range pairs {
		a, b := pair.Existing, pair.Incoming
		if pair.Score < d.threshold || a.ID == "" || text(a.Meta, "kind") != text(b.Meta, "kind") || a.DocID == b.DocID || partition(a) != partition(b) {
			continue
		}
		eligible = append(eligible, pair)
		positions = append(positions, i)
	}
	if len(eligible) == 0 {
		return out, nil
	}
	if d.judge == nil {
		deps, err := d.resolve()
		if err != nil {
			return nil, err
		}
		d.judge = structure.NewLLMMergeDecider(deps.Chat, d.model, deps.Embed, d.threshold)
		d.judge.SetMaxBatchTokens(deps.LLMMaxLength, deps.LLMMaxOutput)
		d.judge.Tokenizer = deps.Tokenizer
	}
	results, err := d.judge.DecideBatch(ctx, eligible)
	if err != nil {
		return nil, err
	}
	for i, result := range results {
		if result.Decision == structure.DecisionMerge {
			a, b := eligible[i].Existing, eligible[i].Incoming
			p := result.Replacement
			p.Meta["source_doc_ids"] = union(a.Meta["source_doc_ids"], b.Meta["source_doc_ids"])
			p.Meta["source_chunk_ids"] = union(a.Meta["source_chunk_ids"], b.Meta["source_chunk_ids"])
			d.aliases[b.ID] = p.ID
		}
		out[positions[i]] = result
	}
	return out, nil
}

// Partition by persisted template identity, never by its display name.
// Relation endpoints are bucketed separately by GroupedDeduper.
func partition(p kc.Product) string {
	ids := list(p.Meta["compilation_template_ids"])
	slices.Sort(ids)
	return kc.StableRowID(string(p.Variant), text(p.Meta, "compile_kwd"), kc.StableRowID(ids...))
}

func mergeIdentity(p kc.Product) (string, bool) {
	key := partition(p)
	kind := text(p.Meta, "kind")
	identity := kc.StableRowID(key, kind, p.Content, p.ParentID, text(p.Meta, "slug"), text(p.Meta, "from"), text(p.Meta, "to"), text(p.Meta, "name"))
	wiki := p.Variant == kc.VariantWiki && kind == "page" && text(p.Meta, "slug") != ""
	if wiki {
		// The wiki reconciler already produced a complete updated page.
		// Read in successful contribution order, not lexical UUID order.
		identity = kc.StableRowID(key, kind, text(p.Meta, "slug"))
	}
	return identity, wiki
}

func deduplicate(ctx context.Context, items []kc.Product, resolve func() (kc.Deps, error), model string) ([]kc.Product, error) {
	order := make([]string, 0)
	groups := make(map[string][]kc.Product)
	aliases := map[string]string{}
	exact := map[string]int{}
	for _, p := range items {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		key := partition(p)
		if _, ok := groups[key]; !ok {
			order = append(order, key)
		}
		identity, wiki := mergeIdentity(p)
		if index, ok := exact[identity]; ok {
			prev := groups[key][index]
			if wiki {
				prev, p = p, prev
			}
			prev.Meta["source_doc_ids"] = union(prev.Meta["source_doc_ids"], p.Meta["source_doc_ids"])
			prev.Meta["source_chunk_ids"] = union(prev.Meta["source_chunk_ids"], p.Meta["source_chunk_ids"])
			aliases[p.ID] = prev.ID
			groups[key][index] = prev
			continue
		}
		exact[identity] = len(groups[key])
		groups[key] = append(groups[key], p)
	}

	var out []kc.Product
	for _, key := range order {
		rows := groups[key]
		if len(rows) > 1 && rows[0].Variant == kc.VariantStructure {
			decider := &provenanceDecider{resolve: resolve, model: model, threshold: kc.Param{}.Defaults().SimilarityThreshold, aliases: aliases}
			g := structure.NewGroupedDeduper(decider)
			if err := g.AddBatch(ctx, rows, decider.threshold); err != nil {
				return nil, err
			}
			if judge := decider.judge; judge != nil {
				if err := g.RewriteRelations(ctx, judge.Aliases(), judge.Embed); err != nil {
					return nil, err
				}
			}
			rows = g.Rows()
		}
		out = append(out, rows...)
	}

	// Sections from superseded wiki pages must not survive a body update.
	out = slices.DeleteFunc(out, func(p kc.Product) bool { return p.Variant == kc.VariantWiki && aliases[p.ParentID] != "" })
	for i, p := range out {
		for next := aliases[p.ParentID]; next != ""; next = aliases[next] {
			out[i].ParentID = next
		}
	}
	return out, ctx.Err()
}

// Rewrite parent links at the same time as IDs. A parent edit gives its
// children new physical IDs, so a failed attempt cannot overwrite a live row.
func datasetIDs(key scope, rows []kc.Product) error {
	byID := make(map[string]int, len(rows))
	for i, p := range rows {
		if _, present := byID[p.ID]; p.ID == "" || present {
			return errInvalidProduct
		}
		byID[p.ID] = i
	}
	state := make([]byte, len(rows))
	var assign func(int) error
	assign = func(i int) error {
		switch state[i] {
		case 1:
			return errors.New("cyclic compiled parent reference")
		case 2:
			return nil
		}
		state[i] = 1
		p := &rows[i]
		if j, ok := byID[p.ParentID]; ok {
			if err := assign(j); err != nil {
				return err
			}
			p.ParentID = rows[j].ID
		}
		p.DocID = key.DatasetID
		data, err := json.Marshal(p)
		if err != nil {
			return err
		}
		p.ID = kc.StableRowID("dataset", key.TenantID, key.DatasetID, string(data))
		state[i] = 2
		return nil
	}
	for i := range rows {
		if err := assign(i); err != nil {
			return err
		}
	}
	return nil
}
