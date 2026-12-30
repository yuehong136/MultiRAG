package handler

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/gin-gonic/gin"
	"gorm.io/gorm"
	"multirag/internal/common"
	"multirag/internal/engine"
	knowledgecompile "multirag/internal/ingestion/knowledge_compile"
	"multirag/internal/service"
)

type artifactAction func(*gin.Context, *service.DatasetArtifacts) (any, error)

// RegisterDatasetArtifactRoutes serves authorized Wiki, navigation, structure and skill operations.
func RegisterDatasetArtifactRoutes(v1 *gin.RouterGroup) {
	registerDatasetArtifactRoutes(v1, engine.Get)
}

func registerDatasetArtifactRoutes(v1 *gin.RouterGroup, store func() engine.DocEngine) {
	group := v1.Group("/datasets/:dataset_id")
	route := func(action artifactAction) gin.HandlerFunc {
		return compilationRoute(func(c *gin.Context, db *gorm.DB, user string) (any, error) {
			a, err := service.OpenDatasetArtifacts(c.Request.Context(), db, user, c.Param("dataset_id"), store())
			if err != nil {
				return nil, err
			}
			return action(c, a)
		})
	}
	group.HEAD("/artifacts", route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
		return a.WikiList(c.Request.Context(), 1, 1, "", "", true)
	}))
	for _, path := range []string{"/artifacts", "/artifacts/topics"} {
		group.GET(path, route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
			page, size, err := common.ParsePagination(c.Request.URL.Query())
			if err != nil {
				return nil, invalidCompilationRequest(err.Error())
			}
			if path == "/artifacts/topics" {
				return a.WikiTopics(c.Request.Context(), page, size)
			}
			return a.WikiList(c.Request.Context(), page, size, c.Query("page_type"), c.Query("topic"), false)
		}))
	}
	group.GET("/artifacts/graph", route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
		q := c.Request.URL.Query()
		if q.Has("topN") || len(q["top_n"]) > 1 || q.Has("top_n") && !graphLimit.MatchString(q.Get("top_n")) {
			return nil, &service.CompilationError{Status: 400, Message: "Use a single integer top_n"}
		}
		limit := 512
		if q.Has("top_n") {
			n, err := strconv.ParseInt(q.Get("top_n"), 10, 64)
			if err != nil {
				return nil, &service.CompilationError{Status: 400, Message: "Invalid top_n"}
			}
			limit = int(max(1, min(1024, n)))
		}
		return a.WikiGraph(c.Request.Context(), c.Query("node"), c.Query("keywords"), limit)
	}))
	for _, method := range []string{http.MethodGet, http.MethodPut} {
		group.Handle(method, "/artifacts/:page_type/*slug", route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
			var edit *knowledgecompile.WikiEdit
			if method == http.MethodPut {
				var err error
				edit, err = decodeWikiEdit(c)
				if err != nil {
					return nil, err
				}
			}
			return a.WikiPage(c.Request.Context(), c.Param("page_type"), strings.TrimPrefix(c.Param("slug"), "/"), edit)
		}))
	}
	for _, path := range []string{"/navigation", "/navigation/:name/children"} {
		group.GET(path, route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
			return a.Navigation(c.Request.Context(), c.Param("name"), c.Query("keywords"))
		}))
	}
	for _, path := range []string{"/skills", "/skills/*skill_kwd"} {
		group.GET(path, route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
			detail := path != "/skills"
			key := c.Query("kwd")
			if detail {
				key = strings.TrimPrefix(c.Param("skill_kwd"), "/")
				if !validSkillKey(key) {
					return nil, invalidCompilationRequest("Missing skill keyword")
				}
			}
			return a.Skills(c.Request.Context(), key, detail, false)
		}))
		group.DELETE(path, route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
			key := strings.TrimPrefix(c.Param("skill_kwd"), "/")
			// An omitted target clears every skill. Never let rejected or
			// malformed query parameters silently turn into that operation.
			if path != "/skills" && !validSkillKey(key) || c.Request.URL.RawQuery != "" || c.Request.URL.ForceQuery || c.Request.ContentLength != 0 {
				return nil, invalidCompilationRequest("Use an exact skill path")
			}
			return a.DeleteSkills(c.Request.Context(), key)
		}))
	}
	group.HEAD("/skills", route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
		return a.Skills(c.Request.Context(), "", false, true)
	}))

	group.GET("/artifacts/alteration", route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
		return a.Alteration(c.Request.Context(), c.Query("kind"))
	}))
	group.GET("/artifacts/structure", route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
		return a.Structure(c.Request.Context(), "", c.Query("kind"), c.Query("keywords"))
	}))
	const graph = "/documents/:document_id/structure/graph"
	group.GET(graph, route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
		return a.Structure(c.Request.Context(), c.Param("document_id"), "", c.Query("keywords"))
	}))
	group.DELETE(graph, route(func(c *gin.Context, a *service.DatasetArtifacts) (any, error) {
		var request struct {
			TemplateID *string `json:"template_id"`
		}
		if err := bindJSONObject(c, &request, nil, true); err != nil {
			return nil, invalidCompilationRequest("Invalid template selection")
		}
		q := c.Request.URL.Query()
		id := q.Get("template_id")
		if len(q["template_id"]) > 1 || request.TemplateID != nil && q.Has("template_id") && *request.TemplateID != id {
			return nil, &service.CompilationError{Status: 400, Message: "Expected one template ID"}
		}
		if request.TemplateID != nil {
			id = *request.TemplateID
		}
		return a.DeleteStructure(c.Request.Context(), c.Param("document_id"), id)
	}))

}

var graphLimit = regexp.MustCompile(`^-?[0-9]{1,18}$`)

// Markdown can exceed the generic 1 MiB form limit. A supplementary Unicode
// scalar can occupy 12 bytes when represented as a pair of JSON escapes.
func decodeWikiEdit(c *gin.Context) (*knowledgecompile.WikiEdit, error) {
	invalid := invalidCompilationRequest("Invalid Wiki edit")
	raw, err := io.ReadAll(http.MaxBytesReader(c.Writer, c.Request.Body, 25<<20))
	if err != nil || !utf8.Valid(raw) {
		return nil, invalid
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	if token, err := d.Token(); err != nil || token != json.Delim('{') {
		return nil, invalid
	}
	seen := map[string]bool{}
	var edit knowledgecompile.WikiEdit
	for d.More() {
		key, err := d.Token()
		name, ok := key.(string)
		if err != nil || !ok || seen[name] {
			return nil, invalid
		}
		seen[name] = true
		var value *string
		if err := d.Decode(&value); err != nil || value == nil && name == "content_md" {
			return nil, invalid
		}
		switch name {
		case "content_md":
			edit.Content = *value
		case "comments":
			if value != nil {
				edit.Comments = *value
			}
		case "title":
			if value != nil {
				edit.Title = *value
			}
		default:
			return nil, invalid
		}
	}
	if token, err := d.Token(); err != nil || token != json.Delim('}') || !seen["content_md"] {
		return nil, invalid
	}
	if _, err := d.Token(); err != io.EOF {
		return nil, invalid
	}
	return &edit, nil
}

func validSkillKey(key string) bool {
	if !utf8.ValidString(key) {
		return false
	}
	for _, part := range strings.Split(key, "/") {
		if strings.TrimSpace(part) == "" || part == "." || part == ".." || strings.ContainsRune(part, '\\') || strings.IndexFunc(part, unicode.IsControl) >= 0 {
			return false
		}
	}
	return true
}
