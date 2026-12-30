// Package serenedb implements the Skills core namespace separately from
// tenant document tables. Skills can never be addressed by table answers.
package serenedb

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/google/uuid"
	"github.com/lib/pq"
	"math"
	"multirag/internal/engine/types"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode/utf8"
)

// SkillStore is bound to one dedicated engine pool. The caller owns that pool.
// The core handler holds the tenant/space SQL mutation lock across rebuilds.
type SkillStore struct {
	conn   *Engine
	staged *skillTable
}
type skillTable struct {
	name, manifest, relation string
	dimension                int
}

func (e *Engine) Skills() *SkillStore { return &SkillStore{conn: e} }
func (s *SkillStore) GetType() string { return s.conn.Type() }

var skillNamePattern = regexp.MustCompile("^skill_[[:alnum:]_-]+_[[:alnum:]_-]+$")
var generationTag = regexp.MustCompile("^[a-f0-9]{24}$")
var skillTokens = regexp.MustCompile("[^[:alnum:]\\p{L}\\p{N}]+")

func skillText(value string) string {
	return strings.TrimSpace(skillTokens.ReplaceAllString(strings.ToLower(value), " "))
}

func (s *SkillStore) resolve(ctx context.Context, name string) (skillTable, error) {
	if !skillNamePattern.MatchString(name) || len(name) > 256 {
		return skillTable{}, errors.New("serenedb: invalid skill namespace")
	}
	if s.staged != nil {
		if s.staged.name != name {
			return skillTable{}, errors.New("serenedb: invalid skill staging scope")
		}
		return *s.staged, nil
	}
	digest := sha256.Sum256([]byte(name))
	entry := skillTable{name: name, manifest: fmt.Sprintf("skgo_%x", digest[:12])}
	exists, err := s.conn.tableExists(ctx, entry.manifest)
	if err != nil || !exists {
		return entry, err
	}
	var tag string
	err = s.conn.db.QueryRowContext(ctx, "SELECT tag,dimension FROM "+entry.manifest+" WHERE id='current'").Scan(&tag, &entry.dimension)
	if errors.Is(err, sql.ErrNoRows) {
		return entry, nil
	}
	if err != nil {
		return entry, err
	}
	if !generationTag.MatchString(tag) || entry.dimension < 1 || entry.dimension > 32768 {
		return entry, errors.New("serenedb: invalid skill generation")
	}
	entry.relation = entry.manifest + "_" + tag
	return entry, nil
}

func (s *SkillStore) TableExists(ctx context.Context, name string) (bool, error) {
	entry, err := s.resolve(ctx, name)
	if err != nil || entry.relation == "" {
		return false, err
	}
	exists, err := s.conn.tableExists(ctx, entry.relation)
	if err == nil && !exists {
		return false, errors.New("serenedb: published skill table missing")
	}
	return exists, err
}

func (s *SkillStore) CreateDataset(ctx context.Context, name, dataset string, dim int, parser string) error {
	if dataset != "skill" || parser != "" {
		return errors.New("serenedb: invalid Skills dataset")
	}
	entry, err := s.resolve(ctx, name)
	if err != nil {
		return err
	}
	if entry.relation != "" {
		if dim != entry.dimension {
			return errors.New("serenedb: skill dimension mismatch")
		}
		return nil
	}
	return s.Replace(ctx, name, dim, func(*SkillStore) error { return nil })
}

// Replace creates the entire generation before publishing a single pointer.
// The previous index remains searchable throughout a failed build.
func (s *SkillStore) Replace(ctx context.Context, name string, dim int, build func(*SkillStore) error) (err error) {
	if s.staged != nil || dim < 1 || dim > 32768 || build == nil {
		return errors.New("serenedb: invalid Skills replacement")
	}
	previous, err := s.resolve(ctx, name)
	if err != nil {
		return err
	}
	tag := strings.ReplaceAll(uuid.NewString(), "-", "")[:24]
	table := previous.manifest + "_" + tag
	entry := skillTable{name: name, manifest: previous.manifest, relation: table, dimension: dim}
	if err = s.conn.exec(ctx, dictionaryDDL); err != nil {
		return err
	}
	if err = s.conn.exec(ctx, fmt.Sprintf("CREATE TABLE %s (id VARCHAR PRIMARY KEY, metadata JSON, tokens TEXT, embedding FLOAT[%d])", table, dim)); err != nil {
		return err
	}
	published := false
	defer func() {
		if published {
			return
		}
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
		defer cancel()
		// An uncertain commit must not drop the live generation.
		current, readErr := s.resolve(cleanup, name)
		if readErr != nil {
			err = errors.Join(err, readErr)
			return
		}
		if current.relation != table {
			err = errors.Join(err, s.conn.exec(cleanup, "DROP TABLE IF EXISTS "+table))
		}
	}()
	if err = s.conn.exec(ctx, fmt.Sprintf("CREATE INDEX idx_%s ON %s USING inverted (id,tokens %s,embedding ivf (metric = 'ip', quant = 'sq8')) WITH (optimize_top_k = 'bm25(1.2, 0.75)')", table, table, dictionaryName)); err != nil {
		return err
	}
	if err = build(&SkillStore{conn: s.conn, staged: &entry}); err != nil {
		return err
	}
	if err = ctx.Err(); err != nil {
		return err
	}
	if err = s.conn.exec(ctx, "CREATE TABLE IF NOT EXISTS "+previous.manifest+" (id VARCHAR PRIMARY KEY,tag VARCHAR,dimension INTEGER)"); err != nil {
		return err
	}
	var result sql.Result
	if previous.relation == "" {
		result, err = s.conn.db.ExecContext(ctx, "INSERT INTO "+previous.manifest+" VALUES ('current',$1,$2)", tag, dim)
	} else {
		result, err = s.conn.db.ExecContext(ctx, "UPDATE "+previous.manifest+" SET tag=$1,dimension=$2 WHERE id='current' AND tag=$3", tag, dim, strings.TrimPrefix(previous.relation, previous.manifest+"_"))
	}
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if n != 1 {
		return errors.New("serenedb: stale skill generation")
	}
	published = true
	if previous.relation != "" {
		// Publication is authoritative. Retired generations remain discoverable
		// by this manifest prefix and are reclaimed by DropTable on space deletion.
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
		defer cancel()
		if dropErr := s.conn.exec(cleanup, "DROP TABLE IF EXISTS "+previous.relation); dropErr != nil {
			return fmt.Errorf("serenedb: replacement committed, previous generation cleanup pending: %w", dropErr)
		}
	}
	return nil
}

func (s *SkillStore) DropTable(ctx context.Context, name string) error {
	if s.staged != nil {
		return errors.New("serenedb: staging cannot remove published skills")
	}
	entry, err := s.resolve(ctx, name)
	if err != nil {
		return err
	}
	prefix := entry.manifest + "_"
	rows, err := s.conn.queryMaps(ctx, "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema() AND starts_with(table_name,$1)", prefix)
	if err != nil {
		return err
	}
	for _, row := range rows {
		table, _ := row["table_name"].(string)
		if !strings.HasPrefix(table, prefix) || !generationTag.MatchString(strings.TrimPrefix(table, prefix)) {
			continue
		}
		if err = s.conn.exec(ctx, "DROP TABLE IF EXISTS "+table); err != nil {
			return err
		}
	}
	return s.conn.exec(ctx, "DROP TABLE IF EXISTS "+entry.manifest)
}

func (s *SkillStore) IndexDocument(ctx context.Context, name, id string, doc map[string]any) error {
	entry, err := s.resolve(ctx, name)
	if err != nil {
		return err
	}
	if id == "" || entry.relation == "" {
		return errors.New("serenedb: invalid skill target")
	}
	raw, _ := doc["_search_text"].(string)
	if !utf8.ValidString(raw) || len(raw) > 6<<20 {
		return errors.New("serenedb: invalid Skills text")
	}
	payload := make(map[string]any, len(doc))
	var vec []float64
	for key, value := range doc {
		if vectorColumnPattern.MatchString(key) {
			candidate, ok := toFloatSlice(value)
			if !ok || vec != nil || key != rawVectorColumn(entry.dimension) || !validVector(candidate, entry.dimension) {
				return errors.New("serenedb: invalid skill vector")
			}
			vec = l2Normalize(candidate)
		} else if key != "content" && key != "_search_text" {
			payload[key] = value
		}
	}
	if vec == nil || !hasNonZero(vec) {
		return errors.New("serenedb: missing skill vector")
	}
	rawMeta, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	if len(rawMeta) > 6<<20 {
		return errors.New("serenedb: oversized Skills metadata")
	}
	table := entry.relation
	stmt := "INSERT INTO " + table + " (id,metadata,tokens,embedding) VALUES ($1,$2,$3,$4) ON CONFLICT(id) DO UPDATE SET metadata=excluded.metadata,tokens=excluded.tokens,embedding=excluded.embedding"
	if err = s.conn.exec(ctx, stmt, id, string(rawMeta), skillText(raw), pq.Array(vec)); err != nil {
		return err
	}
	// Point reads alone cannot verify that an asynchronous index is usable.
	wait, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	for {
		var key string
		err = s.conn.db.QueryRowContext(wait, fmt.Sprintf("SELECT id FROM idx_%s WHERE id=$1 ORDER BY embedding <#> $2::FLOAT[%d] LIMIT 1", table, entry.dimension), id, pq.Array(vec)).Scan(&key)
		if err == nil && key == id {
			return nil
		}
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return err
		}
		select {
		case <-wait.Done():
			return wait.Err()
		case <-time.After(40 * time.Millisecond):
		}
	}
}

func hasNonZero(v []float64) bool {
	for _, x := range v {
		if x != 0 {
			return true
		}
	}
	return false
}

func (s *SkillStore) DeleteDocument(ctx context.Context, name, id string) error {
	entry, err := s.resolve(ctx, name)
	if err != nil || entry.relation == "" {
		return err
	}
	if id == "" {
		return errors.New("serenedb: invalid skill ID")
	}
	if err = s.conn.exec(ctx, "DELETE FROM "+entry.relation+" WHERE id=$1", id); err != nil {
		return err
	}
	var count int
	if err = s.conn.db.QueryRowContext(ctx, "SELECT count(*) FROM "+entry.relation+" WHERE id=$1", id).Scan(&count); err != nil {
		return err
	}
	if count != 0 {
		return errors.New("serenedb: incomplete skill deletion")
	}
	return nil
}

func (s *SkillStore) Search(ctx context.Context, req *types.SearchRequest) (*types.SearchResult, error) {
	if req == nil || len(req.IndexNames) != 1 || req.Offset < 0 || req.Limit < 0 || len(req.Filter) != 0 {
		return nil, errors.New("serenedb: invalid Skills request")
	}
	entry, err := s.resolve(ctx, req.IndexNames[0])
	if err != nil {
		return nil, err
	}
	if entry.relation == "" {
		return nil, errors.New("serenedb: missing Skills index")
	}
	table := entry.relation
	limit := min(req.Limit, 16384)
	if limit == 0 {
		limit = 100
	}
	listing := len(req.MatchExprs) == 0
	var rows []map[string]any
	var weight float64
	if listing {
		rows, err = s.conn.queryMaps(ctx, "SELECT metadata FROM "+table)
	} else {
		pm, parseErr := parseMatchExprs(req.MatchExprs, limit)
		if parseErr != nil {
			return nil, parseErr
		}
		if pm.vector != nil {
			if len(pm.vector) != entry.dimension {
				return nil, errors.New("serenedb: mismatched Skills query dimension")
			}
			weight = 1
			for _, raw := range req.MatchExprs {
				if _, ok := raw.(*types.FusionExpr); ok {
					weight = pm.vectorWeight
				}
			}
		}
		idx := "idx_" + table
		var args arguments
		branches := []string{}
		if weight < 1 && pm.textQuery != "" {
			query := skillText(pm.textQuery)
			branches = append(branches, fmt.Sprintf("(SELECT id, BM25(%s.tableoid) AS kw, 0.0 AS vec FROM %s WHERE tokens @@ %s ORDER BY kw DESC LIMIT %d)", idx, idx, args.bind(query), limit))
		}
		if weight > 0 {
			branches = append(branches, fmt.Sprintf("(SELECT id, 0.0 AS kw, -distance AS vec FROM (SELECT id,embedding <#> %s::FLOAT[%d] AS distance FROM %s ORDER BY distance LIMIT %d) a)", args.bind(pq.Array(l2Normalize(pm.vector))), entry.dimension, idx, limit))
		}
		if len(branches) == 0 {
			return nil, errors.New("serenedb: empty Skills query")
		}
		query := "WITH candidates AS (" + strings.Join(branches, " UNION ALL ") + "), ranked AS (SELECT id,MAX(kw)::DOUBLE PRECISION AS lexical,MAX(vec)::DOUBLE PRECISION AS semantic FROM candidates GROUP BY id) SELECT m.metadata,r.lexical,r.semantic FROM " + table + " m JOIN ranked r ON m.id=r.id"
		rows, err = s.conn.queryMaps(ctx, query, args...)
	}
	if err != nil {
		return nil, err
	}
	chunks := make([]map[string]any, 0, len(rows))
	for _, row := range rows {
		doc, ok := row["metadata"].(map[string]any)
		if !ok {
			return nil, errors.New("serenedb: invalid skill document")
		}
		doc["_score"] = 0.0
		if !listing {
			lexical, kwOK := row["lexical"].(float64)
			semantic, vOK := row["semantic"].(float64)
			if !kwOK || !vOK || math.IsNaN(lexical) || math.IsNaN(semantic) {
				return nil, errors.New("serenedb: invalid Skills scores")
			}
			kw := lexical / (1 + lexical)
			vec := max(0.0, min(1.0, semantic))
			doc["SCORE"], doc["SIMILARITY"], doc["_score"] = kw, vec, (1-weight)*kw+weight*vec
		}
		chunks = append(chunks, doc)
	}
	sort.Slice(chunks, func(i, j int) bool {
		if !listing {
			a, b := chunks[i]["_score"].(float64), chunks[j]["_score"].(float64)
			if a != b {
				return a > b
			}
		} else if req.OrderBy != nil {
			for _, order := range req.OrderBy.Fields {
				a, b := chunks[i][order.Field], chunks[j][order.Field]
				if fmt.Sprint(a) == fmt.Sprint(b) {
					continue
				}
				less := fmt.Sprint(a) < fmt.Sprint(b)
				if x, ok := a.(float64); ok {
					if y, ok := b.(float64); ok {
						less = x < y
					}
				}
				if order.Type == types.SortDesc {
					return !less
				}
				return less
			}
		}
		return fmt.Sprint(chunks[i]["skill_id"]) < fmt.Sprint(chunks[j]["skill_id"])
	})
	start := min(len(chunks), req.Offset)
	end := min(len(chunks), start+limit)
	return &types.SearchResult{Chunks: chunks[start:end], Total: int64(len(chunks))}, nil
}
