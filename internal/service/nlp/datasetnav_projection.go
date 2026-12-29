package nlp

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"

	"multirag/internal/service/nav"
	"multirag/internal/tokenizer"
)

const navMergeThreshold = 0.8

type navProjection struct {
	service        *NavService
	snapshot       navSnapshot
	previous, rows navTree
	dim            int
}

// PrepareNavigation runs no model calls inside the SQL lease fence. Replaying
// after an interrupted write compares stable identities with physical rows.
func (s *NavService) PrepareNavigation(ctx context.Context, tenant, dataset string, revision int64, docs []nav.UpsertDocInput) (func(context.Context) error, error) {
	if revision <= 0 {
		return nil, errNavigationChanged
	}
	b, err := s.snapshot(ctx, tenant, dataset, revision)
	if err != nil {
		return nil, err
	}
	current, err := s.readIndex(ctx, b)
	if err != nil {
		return nil, err
	}
	p := &navProjection{service: s, snapshot: b, previous: current, rows: navTree{}}
	for _, doc := range docs {
		if err := p.UpsertDoc(ctx, doc); err != nil {
			return nil, err
		}
	}
	if err := p.cluster(ctx); err != nil {
		return nil, err
	}
	if len(p.rows) > navReadLimit {
		return nil, errors.New("navigation exceeds the index read window")
	}
	return p.apply, nil
}

func (p *navProjection) UpsertDoc(ctx context.Context, in nav.UpsertDocInput) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	b := p.snapshot
	name, ok := b.names[in.DocID]
	if !ok || in.TenantID != b.tenant.ID || in.DatasetID != b.kb.ID || (in.CompileKind != "tree" && in.CompileKind != "page_index") || strings.TrimSpace(in.Summary) == "" || len(in.TemplateIDs) == 0 {
		return errors.New("invalid navigation source")
	}
	id := navID(navKind, in.TenantID, in.DatasetID, in.DocID)
	if _, exists := p.rows[id]; exists {
		return errors.New("duplicate navigation source")
	}
	encoded, err := json.Marshal(in)
	if err != nil {
		return err
	}
	source := fmt.Sprintf("%x", sha256.Sum256(encoded))
	if strings.TrimSpace(name) == "" {
		name = strings.SplitN(in.Summary, "\n", 2)[0]
	}
	leaf := navRecord{Type: nav.TypeNavDoc, Name: name, DocID: in.DocID, TemplateIDs: in.TemplateIDs, Source: source, Description: in.Summary, Parent: navRoot}
	if old, found := p.previous[id]; found && old.Source == source {
		leaf.Vector = old.Vector
	} else {
		vec := in.Embedding
		if len(vec) == 0 {
			if p.service.models == nil {
				return nav.ErrUnavailable
			}
			vec, err = p.service.models.Embed(ctx, &b.kb, in.Summary, false)
			if err != nil {
				return err
			}
		}
		if leaf.Vector, err = navUnit(vec, p.dim); err != nil {
			return err
		}
	}
	if p.dim > 0 && len(leaf.Vector) != p.dim {
		return errors.New("mixed navigation embeddings")
	}
	p.dim = len(leaf.Vector)
	p.rows[id] = leaf
	return nil
}

type navGroup struct {
	ids      []string
	total    []float32
	centroid []float32
}

// Reuse the previous cluster summary only when its entire set of live inputs
// is unchanged. A removed leaf never participates in a replacement summary.
func (p *navProjection) cluster(ctx context.Context) error {
	b := p.snapshot
	var groups []*navGroup
	for _, id := range slices.Sorted(maps.Keys(p.rows)) {
		if err := ctx.Err(); err != nil {
			return err
		}
		row := p.rows[id]
		var best *navGroup
		score := navMergeThreshold
		for _, group := range groups {
			if similarity := navDot(row.Vector, group.centroid); similarity >= score {
				best = group
				score = similarity
			}
		}
		if best == nil {
			best = &navGroup{total: make([]float32, p.dim)}
			groups = append(groups, best)
		}
		best.ids = append(best.ids, id)
		for i, v := range row.Vector {
			best.total[i] += v
		}
		centroid, err := navUnit(best.total, p.dim)
		if err != nil {
			return err
		}
		best.centroid = centroid
	}
	names := map[string]bool{navRoot: true}
	for _, group := range groups {
		if err := ctx.Err(); err != nil {
			return err
		}
		id := navID(navKind, nav.TypeNavCluster, b.tenant.ID, b.kb.ID, group.ids[0])
		var sources, members, texts []string
		for _, leafID := range group.ids {
			leaf := p.rows[leafID]
			sources = append(sources, leaf.Source)
			members = append(members, leaf.DocID)
			texts = append(texts, leaf.Description)
		}
		source := navID(sources...)
		cluster, found := p.previous[id]
		if !found || cluster.Source != source {
			if p.service.models == nil {
				return nav.ErrUnavailable
			}
			label, summary, err := p.service.models.Summarize(ctx, &b.tenant, texts)
			if err != nil {
				return err
			}
			label = strings.Join(strings.Fields(label), " ")
			if label == "" || strings.TrimSpace(summary) == "" {
				return errors.New("empty cluster summary")
			}
			label = string([]rune(label)[:min(64, len([]rune(label)))])
			vector := group.centroid
			if summary != texts[0] || len(texts) > 1 {
				raw, err := p.service.models.Embed(ctx, &b.kb, summary, false)
				if err != nil {
					return err
				}
				vector, err = navUnit(raw, p.dim)
				if err != nil {
					return err
				}
			}
			cluster = navRecord{Type: nav.TypeNavCluster, Name: label, Description: summary, Parent: navRoot, Members: members, Source: source, Vector: vector}
		}
		if names[cluster.Name] {
			cluster.Name += " " + id[:8]
		}
		if names[cluster.Name] {
			return errors.New("ambiguous navigation title")
		}
		names[cluster.Name] = true
		p.rows[id] = cluster
		for _, leafID := range group.ids {
			leaf := p.rows[leafID]
			leaf.Parent = cluster.Name
			leaf.Depth = 1
			p.rows[leafID] = leaf
		}
	}
	return nil
}

func (r navRecord) chunk(b navSnapshot, id string) (map[string]any, error) {
	raw, err := json.Marshal(r)
	if err != nil {
		return nil, err
	}
	doc, scope := r.DocID, "doc"
	if r.Type == nav.TypeNavCluster {
		doc, scope = b.kb.ID, "dataset"
	}
	coarse, err := tokenizer.Tokenize(r.Name + "\n" + r.Description)
	if err != nil {
		return nil, err
	}
	fine, err := tokenizer.FineGrainedTokenize(coarse)
	if err != nil {
		return nil, err
	}
	out := map[string]any{
		"id": id, "kb_id": b.kb.ID, "doc_id": doc, "tenant_id": b.tenant.ID, "compile_kwd": navKind,
		"scope_kwd": scope, "type_kwd": r.Type, "available_int": 0, "parent_kwd": r.Parent, "depth_int": r.Depth,
		"name_kwd": r.Name, "doc_ids_kwd": r.documents(), "doc_count_int": len(r.documents()),
		"content_with_weight": string(raw), "content_ltks": coarse, "content_sm_ltks": fine,
		fmt.Sprintf("q_%d_vec", len(r.Vector)): slices.Clone(r.Vector),
	}
	if len(r.TemplateIDs) > 0 {
		out["compilation_template_ids"] = slices.Clone(r.TemplateIDs)
	}
	return out, nil
}

// RemoveDoc operates on the scoped projection only. Neither this path nor a
// missing candidate may issue a document-wide or dataset-wide deletion.
func (p *navProjection) RemoveDoc(ctx context.Context, ids []string) error {
	b := p.snapshot
	for batch := range slices.Chunk(ids, 128) {
		if _, err := p.service.store.DeleteChunks(ctx, map[string]any{"id": batch, "compile_kwd": navKind}, b.base, b.kb.ID); err != nil {
			return err
		}
	}
	return ctx.Err()
}

func (p *navProjection) apply(ctx context.Context) error {
	b := p.snapshot
	var remove []string
	var insert []map[string]any
	for id, old := range p.previous {
		if !reflect.DeepEqual(old, p.rows[id]) {
			remove = append(remove, id)
		}
	}
	for id, row := range p.rows {
		if reflect.DeepEqual(row, p.previous[id]) {
			continue
		}
		chunk, err := row.chunk(b, id)
		if err != nil {
			return err
		}
		insert = append(insert, chunk)
	}
	if err := p.RemoveDoc(ctx, remove); err != nil {
		return err
	}
	for batch := range slices.Chunk(insert, 128) {
		failed, err := p.service.store.InsertChunks(ctx, batch, b.base, b.kb.ID)
		if err != nil {
			return err
		}
		if len(failed) > 0 {
			return fmt.Errorf("failed to store %d navigation rows", len(failed))
		}
	}
	committed, err := p.service.readIndex(ctx, b)
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(committed, p.rows) {
		return errors.New("incomplete navigation readback")
	}
	return nil
}
