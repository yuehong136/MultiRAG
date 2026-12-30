package router

import (
	docsvc "multirag/internal/service/document"

	"bytes"
	"context"
	"image"
	"image/png"
	"io"
	"net/http"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

type sharedRetrievalProbe struct {
	owner, dataset string
	calls          atomic.Int32
}

func (p *sharedRetrievalProbe) RetrievalTest(ctx context.Context, r *service.RetrievalTestRequest, owner string) (*service.RetrievalTestResponse, error) {
	if ctx.Err() != nil || owner != p.owner || len(r.DatasetIDs) != 1 || r.DatasetIDs[0] != p.dataset {
		return nil, service.ErrDatasetAccessDenied
	}
	p.calls.Add(1)
	return &service.RetrievalTestResponse{}, nil
}

func TestSharedReaderAndSearchScope(t *testing.T) {
	f := newChatRESTFixture(t)
	if err := f.DB.AutoMigrate(&entity.Document{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	kb, doc, active, name, key := utility.GenerateUUID(), utility.GenerateUUID(), "1", "doc.txt", "preview-part-no-extension"
	empty, base64ID, foreignID := utility.GenerateUUID(), utility.GenerateUUID(), utility.GenerateUUID()
	dataURI := "data:image/png;base64,AAAA"
	bound, source := utility.GenerateUUID(), "agent"
	for _, row := range []any{
		&entity.Knowledgebase{ID: kb, Name: "example", TenantID: f.owner, Permission: "me", CreatedBy: f.owner, EmbdID: "none", ParserConfig: entity.JSONMap{}, Status: &active},
		&entity.Document{ID: doc, KbID: kb, CreatedBy: f.owner, ParserID: "naive", ParserConfig: entity.JSONMap{}, Type: "txt", Name: &name, Location: &name, Thumbnail: &key, Status: &active},
		&entity.Document{ID: empty, KbID: kb, CreatedBy: f.owner, ParserID: "naive", ParserConfig: entity.JSONMap{}, Type: "txt", Status: &active},
		&entity.Document{ID: base64ID, KbID: kb, CreatedBy: f.owner, ParserID: "naive", ParserConfig: entity.JSONMap{}, Type: "txt", Thumbnail: &dataURI, Status: &active},
		&entity.Document{ID: foreignID, KbID: utility.GenerateUUID(), CreatedBy: "foreign", ParserID: "naive", ParserConfig: entity.JSONMap{}, Type: "txt", Thumbnail: &key, Status: &active},
		&entity.APIToken{Token: utility.GenerateUUID(), Beta: &bound, TenantID: f.owner, Source: &source, DialogID: &doc},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	var raster bytes.Buffer
	if err := png.Encode(&raster, image.NewRGBA(image.Rect(0, 0, 2, 1))); err != nil {
		t.Fatal(err)
	}
	raw := []byte("document contents")
	for k, b := range map[string][]byte{key: raster.Bytes(), name: raw} {
		if err := f.Store.Put(t.Context(), kb, k, b); err != nil {
			t.Fatal(err)
		}
	}
	probe := &sharedRetrievalProbe{owner: f.owner, dataset: kb}
	f.router.searchbotHandler = handler.NewSearchbotHandler(nil, probe)
	f.router.documentHandler = handler.NewDocumentHandler(docsvc.NewDocumentService())
	call := f.serve(t)
	for _, auth := range []string{f.beta, f.jwt, f.key, bound, "", "invalid"} {
		searchAllowed := auth == f.beta || auth == f.jwt
		readAllowed := searchAllowed || auth == f.key
		for _, selection := range []string{`"` + kb + `"`, `["` + kb + `"]`} {
			call("POST", "searchbots/retrieval", auth, `{"question":"q","kb_id":`+selection+`}`, searchAllowed)
		}
		data := call("GET", "thumbnails?doc_ids=%20"+doc+"%20&doc_ids=&doc_ids="+empty+"&doc_ids="+base64ID+"&doc_ids="+foreignID+"&doc_ids="+base64ID, auth, "", readAllowed)
		if readAllowed {
			thumbs := data.(map[string]any)
			if len(thumbs) != 3 || thumbs[doc] != "/api/v1/documents/images/"+kb+"-"+key || thumbs[base64ID] != dataURI {
				t.Fatal("incorrect thumbnail scope", thumbs)
			}
			if v, exists := thumbs[empty]; !exists || v != nil {
				t.Fatal("missing empty thumbnail", thumbs)
			}
		}
	}
	call("GET", "thumbnails?doc_ids=%20&doc_ids=", f.key, "", false)
	if probe.calls.Load() != 4 {
		t.Fatal("rejected requests reached retrieval")
	}
	app := gin.New()
	f.router.Setup(app)
	server := testsupport.NewHTTP(t, app)
	check := func(path string, status int, want []byte, credentials ...string) {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), "GET", server.URL+"/api/v1/"+path, nil)
		if err != nil {
			t.Fatal(err)
		}
		for _, auth := range credentials {
			req.Header.Add("Authorization", "Bearer "+auth)
		}
		res, err := server.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		if want != nil && bytes.Equal(want, raster.Bytes()) && res.Header.Get("Content-Type") != "image/png" {
			t.Fatal("expected PNG from decoded bytes")
		}
		data, err := io.ReadAll(res.Body)
		if err != nil || res.StatusCode != status || want != nil && !bytes.Equal(data, want) {
			t.Fatalf("%s status %d, bytes %d", path, res.StatusCode, len(data))
		}
	}
	preview := "documents/" + doc + "/preview"
	for _, auth := range []string{f.beta, f.key, f.jwt} {
		check(preview, 200, raw, auth)
		check("documents/images/"+kb+"-"+key, 200, raster.Bytes(), auth)
	}
	check(preview, 401, nil, bound)
	check(preview, 401, nil, f.beta, f.jwt)
	check("documents/"+doc+"/download", 401, nil, f.beta)
	if err := f.DB.Create(&entity.APIToken{Token: utility.GenerateUUID(), TenantID: f.owner, Beta: &f.beta}).Error; err != nil {
		t.Fatal(err)
	}
	check(preview, 401, nil, f.beta)
}
