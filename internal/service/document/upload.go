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
//

package document

import (
	"context"
	"errors"
	"fmt"
	"io"
	"math/big"
	"mime/multipart"
	"net/http"
	"net/url"
	"path/filepath"
	"regexp"
	"strings"
	"time"
	"unicode"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

func (s *DocumentService) UploadDocumentInfos(ctx context.Context, userID string, files []*multipart.FileHeader) ([]coresvc.AgentUploadDescriptor, common.ErrorCode, error) {
	data, err := coresvc.NewAttachmentService().UploadInfos(ctx, userID, files)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	return data, common.CodeSuccess, nil
}

func (s *DocumentService) UploadDocumentInfoByURL(ctx context.Context, userID, rawURL string) (*coresvc.AgentUploadDescriptor, common.ErrorCode, error) {
	data, err := coresvc.NewAttachmentService().UploadFromURL(ctx, userID, rawURL)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	return data, common.CodeSuccess, nil
}

func normalizeWebDocumentName(name, contentType string, blob []byte) string {
	filename := filepath.Base(strings.ReplaceAll(strings.TrimSpace(name), "\\", "/"))
	if filepath.Ext(filename) != "" {
		return filename
	}
	lowerCT := strings.ToLower(strings.TrimSpace(strings.Split(contentType, ";")[0]))
	switch {
	case lowerCT == "application/pdf" || http.DetectContentType(blob) == "application/pdf" || coresvc.LooksLikePDF(blob):
		return filename + ".pdf"
	case lowerCT == "text/html" || lowerCT == "application/xhtml+xml" || coresvc.LooksLikeHTML(blob):
		return filename + ".html"
	default:
		return filename
	}
}

// newDatasetDocument builds a Document row for an upload, deriving parser_id,
// suffix and content hash. blob may be nil for the empty/virtual document.
// uploadParserConfig applies the same selection to linked files and uploads.
// A media-specific parser must never inherit another template's node IDs.
func uploadParserConfig(kb *entity.Knowledgebase, kind utility.FileType, filename string, config entity.JSONMap) (string, entity.JSONMap, error) {
	if ResolveIngestionPipelineID(nil, kb) != "" {
		return "", common.DeepMergeMaps(nil, config), nil
	}
	id := selectUploadParser(kind, filename, kb.ParserID)
	if id == kb.ParserID {
		return id, common.DeepMergeMaps(nil, config), nil
	}
	settings := coresvc.DatasetSettings(config)
	cfg, err := coresvc.BuiltinParserConfig(id, settings, nil)
	return id, cfg, err
}

func (s *DocumentService) newDatasetDocument(kb *entity.Knowledgebase, tenantID, filename, location, filetype string, parserConfig entity.JSONMap, src string, size int64, blob []byte) *entity.Document {
	docID := utility.GenerateUUID()
	zero, enabled := "0", "1"
	suffix := ""
	if i := strings.LastIndex(filename, "."); i >= 0 {
		suffix = filename[i+1:]
	}
	loc := location
	doc := &entity.Document{
		ID:           docID,
		KbID:         kb.ID,
		ParserID:     kb.ParserID,
		PipelineID:   kb.PipelineID,
		ParserConfig: parserConfig,
		CreatedBy:    tenantID,
		Type:         filetype,
		SourceType:   src,
		Name:         &filename,
		Location:     &loc,
		Size:         size,
		Suffix:       suffix,
		Run:          &zero,
		Status:       &enabled,
	}
	if blob != nil {
		hash := contentHashHex(blob)
		doc.ContentHash = &hash
	}
	return doc
}

// docToRawMap serialises a freshly created Document into the raw key shape the
// handler remaps (chunk_num→chunk_count, kb_id→dataset_id).
func docToRawMap(doc *entity.Document) map[string]interface{} {
	m := map[string]interface{}{
		"id":            doc.ID,
		"kb_id":         doc.KbID,
		"parser_id":     doc.ParserID,
		"parser_config": map[string]interface{}(doc.ParserConfig),
		"created_by":    doc.CreatedBy,
		"type":          doc.Type,
		"source_type":   doc.SourceType,
		"size":          doc.Size,
		"chunk_num":     doc.ChunkNum,
		"token_num":     doc.TokenNum,
		"suffix":        doc.Suffix,
		"run":           "0",
	}
	if doc.Name != nil {
		m["name"] = *doc.Name
	}
	if doc.Location != nil {
		m["location"] = *doc.Location
	}
	if doc.PipelineID != nil {
		m["pipeline_id"] = *doc.PipelineID
	}
	if doc.ContentHash != nil {
		m["content_hash"] = *doc.ContentHash
	}
	return m
}

var uploadCounter = regexp.MustCompile(`^(.*)\(([0-9]+)\)$`)

func uploadNameParts(name string) (string, string) {
	if i := strings.LastIndexByte(name, '.'); i > 0 && i < len(name)-1 {
		return name[:i], name[i:]
	}
	return name, ""
}

// uniqueUploadName increments a terminal counter before the last suffix,
// including names already numbered by Python's duplicate_name.
func uniqueUploadName(name string, taken map[string]bool) string {
	if !taken[name] {
		return name
	}
	base, ext := uploadNameParts(name)
	var counter big.Int
	if parts := uploadCounter.FindStringSubmatch(base); parts != nil {
		base = strings.TrimRightFunc(parts[1], unicode.IsSpace)
		counter.SetString(parts[2], 10)
	}
	one := big.NewInt(1)
	for {
		counter.Add(&counter, one)
		candidate := base + "(" + counter.String() + ")" + ext
		if !taken[candidate] {
			return candidate
		}
	}
}

// maxUploadDocSize bounds a single uploaded file held in memory, mirroring the
// Python DOC_MAXIMUM_SIZE default (128 MiB; overridable there via MAX_CONTENT_LENGTH).
const maxUploadDocSize = 128 * 1024 * 1024

func readFileHeaderBytes(fh *multipart.FileHeader) ([]byte, error) {
	if fh.Size > maxUploadDocSize {
		return nil, fmt.Errorf("file exceeds the maximum allowed size of %d bytes", maxUploadDocSize)
	}
	src, err := fh.Open()
	if err != nil {
		return nil, err
	}
	defer src.Close()
	blob, err := io.ReadAll(io.LimitReader(src, maxUploadDocSize+1))
	if err != nil {
		return nil, err
	}
	if len(blob) > maxUploadDocSize {
		return nil, fmt.Errorf("file exceeds the maximum allowed size of %d bytes", maxUploadDocSize)
	}
	return blob, nil
}

// UploadLocalDocuments processes files independently so a bad file doesn't
// discard documents already linked by this request.
func (s *DocumentService) UploadLocalDocuments(ctx context.Context, kb *entity.Knowledgebase, userID string, files []*multipart.FileHeader, parentPath string, parserConfigOverride map[string]interface{}) ([]map[string]interface{}, []string) {
	var results []map[string]interface{}
	var failures []string
	parent := strings.Trim(parentPath, "/")
	for _, fh := range files {
		if fh == nil {
			failures = append(failures, "No file selected!")
			continue
		}
		if ctx.Err() != nil {
			failures = append(failures, "Upload canceled")
			break
		}
		name := fh.Filename
		typ := utility.DocumentFilenameType(name, ResolveIngestionPipelineID(nil, kb) != "")
		if typ == string(utility.FileTypeOTHER) {
			failures = append(failures, name+": This type of file has not been supported yet!")
			continue
		}
		blob, err := readFileHeaderBytes(fh)
		if err != nil {
			failures = append(failures, name+": unable to read file or file too large")
			continue
		}
		merged := entity.JSONMap{}
		for k, v := range parserConfigOverride {
			if k == "table_column_mode" || k == "table_column_roles" {
				merged[k] = v
			}
		}
		doc := s.newDatasetDocument(kb, userID, name, parent, typ, merged, "local", int64(len(blob)), blob)
		if err = s.InsertDocument(ctx, kb, doc, blob); err != nil {
			failures = append(failures, name+": "+err.Error())
			continue
		}
		results = append(results, docToRawMap(doc))
	}
	return results, failures
}

func (s *DocumentService) UploadEmptyDocument(ctx context.Context, kb *entity.Knowledgebase, userID, name string) (map[string]interface{}, common.ErrorCode, error) {
	doc := s.newDatasetDocument(kb, userID, name, "", "virtual", nil, "local", 0, nil)
	if err := s.InsertDocument(ctx, kb, doc, nil); err != nil {
		if errors.Is(err, errDuplicateDocumentName) {
			return nil, common.CodeDataError, err
		}
		return nil, common.CodeServerError, err
	}
	return docToRawMap(doc), common.CodeSuccess, nil
}

func (s *DocumentService) UploadWebDocument(ctx context.Context, kb *entity.Knowledgebase, userID, name, url string) (map[string]interface{}, common.ErrorCode, error) {
	if coresvc.HasKBTeamPermission(s.db.WithContext(ctx), kb, userID) != nil {
		return nil, common.CodeAuthenticationError, coresvc.ErrDatasetAccessDenied
	}
	fetch := s.fetchWebDocument
	if fetch == nil {
		fetch = coresvc.FetchRemoteFileSafely
	}
	blob, headers, _, err := fetch(ctx, url, maxUploadDocSize)
	if err != nil {
		return nil, common.CodeDataError, errors.New("Unable to fetch the web document.")
	}
	media := headers.Get("Content-Type")
	filename := normalizeWebDocumentName(name, media, blob)
	filename, _, blob = coresvc.NormalizeUploadInfoContent(filename, media, blob)
	typ := utility.FilenameType(filename)
	if typ == string(utility.FileTypeOTHER) {
		return nil, common.CodeDataError, errors.New("This type of file has not been supported yet!")
	}
	doc := s.newDatasetDocument(kb, userID, filename, "", typ, nil, "web", int64(len(blob)), blob)
	if err := s.InsertDocument(ctx, kb, doc, blob); err != nil {
		return nil, common.CodeServerError, err
	}
	return docToRawMap(doc), common.CodeSuccess, nil
}

var errDuplicateDocumentName = errors.New("Duplicated document name in the same dataset.")

// InsertDocument locks the dataset during name allocation. Commit the
// counter, document, folders, file and mapping together. Verify each object
// write and compensate even when a failed Put has persisted its bytes.
func (s *DocumentService) InsertDocument(ctx context.Context, kb *entity.Knowledgebase, doc *entity.Document, blob []byte) error {
	store := storage.GetStorageFactory().GetStorage()
	var created []linkObject
	err := s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var current entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND tenant_id=?", doc.KbID, kb.TenantID).Take(&current).Error; err != nil {
			return err
		}
		// Serialize first-time folder creation for uploads to different datasets of one tenant.
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "NO KEY UPDATE"}).Where("id=?", current.TenantID).Take(&tenant).Error; err != nil {
			return err
		}
		if err := coresvc.HasKBTeamPermission(tx, &current, doc.CreatedBy); err != nil {
			return err
		}
		names, err := s.documentDAO.ListNamesByKbID(tx, current.ID)
		if err != nil {
			return err
		}
		taken := make(map[string]bool, len(names))
		for _, name := range names {
			taken[name] = true
		}
		name := *doc.Name
		if doc.Type == "virtual" && taken[name] {
			return errDuplicateDocumentName
		}
		name = uniqueUploadName(name, taken)
		if len(name) > 255 || !SafeStorageAddress(current.ID, name) || strings.Contains(name, "/") {
			return errors.New("invalid document name")
		}
		doc.Name = &name
		// Snapshot the ID and configuration under the same dataset lock.
		// Only the per-upload spreadsheet options may override that snapshot.
		doc.PipelineID = current.PipelineID
		parserID, parserConfig, err := uploadParserConfig(&current, utility.FileType(doc.Type), name, current.ParserConfig)
		if err != nil {
			return err
		}
		if parserConfig == nil {
			parserConfig = entity.JSONMap{}
		}
		for _, key := range []string{"table_column_mode", "table_column_roles"} {
			if value, ok := doc.ParserConfig[key]; ok && doc.Type != "virtual" {
				parserConfig[key] = value
			}
		}
		doc.ParserID, doc.ParserConfig = parserID, parserConfig
		if doc.Type != "virtual" {
			key := name
			if *doc.Location != "" {
				key = *doc.Location + "/" + key
			}
			checker, ok := store.(coresvc.AgentUploadObjectChecker)
			if !ok {
				return errors.New("object verification unavailable")
			}
			for {
				if len(key) > 255 || !SafeStorageAddress(current.ID, key) {
					return errors.New("invalid document path")
				}
				exists, err := checker.ObjectExistsContext(ctx, current.ID, key)
				if err != nil {
					return err
				}
				if !exists {
					break
				}
				key += "_"
			}
			doc.Location = &key
			if err := copyLinkSource(ctx, store, current.ID, key, blob, &created); err != nil {
				return err
			}
		}
		if err := tx.Create(doc).Error; err != nil {
			return err
		}
		folder, err := s.ensureKBFolder(tx, &current, current.TenantID)
		if err != nil {
			return err
		}
		if err := s.addFileFromKB(tx, doc, folder.ID, current.TenantID); err != nil {
			return err
		}
		updated := tx.Model(&entity.Knowledgebase{}).Where("id=?", current.ID).Update("doc_num", gorm.Expr("doc_num + 1"))
		if updated.Error != nil {
			return updated.Error
		}
		if updated.RowsAffected != 1 {
			return errors.New("dataset counter was not updated")
		}
		return ctx.Err()
	})
	if err == nil || errors.Is(err, errDuplicateDocumentName) {
		return err
	}
	if len(created) > 0 {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		defer cancel()
		committed, err := s.reconcileUpload(cleanup, store, doc, created)
		if err != nil {
			return errors.New("document failed and object cleanup could not be confirmed")
		}
		if committed {
			return nil
		}
	}
	return errors.New("document creation failed")
}

// Reacquire the same allocation lock after rollback. The original COMMIT may
// have succeeded, or another writer may now own a previously unoccupied key.
func (s *DocumentService) reconcileUpload(ctx context.Context, store storage.Storage, doc *entity.Document, created []linkObject) (bool, error) {
	var committed bool
	err := s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var kb entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=?", doc.KbID).Take(&kb).Error; err != nil {
			return err
		}
		var count int64
		if err := tx.Model(&entity.Document{}).Where("id=? AND kb_id=? AND location=?", doc.ID, kb.ID, doc.Location).Count(&count).Error; err != nil {
			return err
		}
		if count == 1 {
			committed = true
			return nil
		}
		for _, o := range created {
			if err := tx.Model(&entity.Document{}).Where("kb_id=? AND (location=? OR thumbnail=?)", kb.ID, o.key, o.key).Count(&count).Error; err != nil {
				return err
			}
			if count > 0 {
				continue
			}
			removeErr := store.(ContextRemover).RemoveContext(ctx, o.bucket, o.key)
			present, checkErr := store.(coresvc.AgentUploadObjectChecker).ObjectExistsContext(ctx, o.bucket, o.key)
			if removeErr != nil || checkErr != nil || present {
				return errors.New("unconfirmed object removal")
			}
		}
		return nil
	})
	return committed, err
}

const knowledgebaseFolderName = ".knowledgebase"

func (s *DocumentService) ensureKBFolder(tx *gorm.DB, kb *entity.Knowledgebase, tenantID string) (*entity.File, error) {
	var root entity.File
	err := dao.ExcludeSkillFiles(tx).Where("tenant_id=? AND parent_id=id AND type=?", tenantID, coresvc.FileTypeFolder).First(&root).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		id := utility.GenerateUUID()
		root = entity.File{ID: id, ParentID: id, TenantID: tenantID, CreatedBy: tenantID, Name: "/", Type: coresvc.FileTypeFolder}
		err = tx.Create(&root).Error
	}
	if err != nil {
		return nil, err
	}
	kbRoot, err := s.newAFileFromKB(tx, tenantID, knowledgebaseFolderName, root.ID)
	if err != nil {
		return nil, err
	}
	return s.newAFileFromKB(tx, tenantID, kb.Name, kbRoot.ID)
}

func (s *DocumentService) newAFileFromKB(tx *gorm.DB, tenantID, name, parentID string) (*entity.File, error) {
	var folder entity.File
	err := tx.Where("tenant_id=? AND parent_id=? AND name=? AND type=? AND source_type=?", tenantID, parentID, name, coresvc.FileTypeFolder, entity.FileSourceKnowledgebase).First(&folder).Error
	if err == nil {
		return &folder, nil
	}
	if !errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, err
	}
	loc := ""
	folder = entity.File{ID: utility.GenerateToken(), ParentID: parentID, TenantID: tenantID, CreatedBy: tenantID, Name: name, Type: coresvc.FileTypeFolder, Location: &loc, SourceType: string(entity.FileSourceKnowledgebase)}
	return &folder, tx.Create(&folder).Error
}

func (s *DocumentService) addFileFromKB(tx *gorm.DB, doc *entity.Document, kbFolderID, tenantID string) error {
	file := entity.File{ID: utility.GenerateToken(), ParentID: kbFolderID, TenantID: tenantID, CreatedBy: doc.CreatedBy, Name: *doc.Name, Type: doc.Type, Size: doc.Size, Location: doc.Location, SourceType: string(entity.FileSourceKnowledgebase)}
	if err := tx.Create(&file).Error; err != nil {
		return err
	}
	return dao.NewFile2DocumentDAO().CreateInTransaction(tx, &entity.File2Document{ID: utility.GenerateToken(), FileID: &file.ID, DocumentID: &doc.ID})
}

// GetThumbnails returns SQL-registered thumbnails after fresh active membership checks.
func (s *DocumentService) GetThumbnails(ctx context.Context, userID string, ids []string) (map[string]*string, error) {
	if len(ids) == 0 || len(ids) > 100 {
		return nil, ErrInvalidImage
	}
	for _, id := range ids {
		if !validImageID(id) {
			return nil, ErrInvalidImage
		}
	}
	documents, err := s.documentDAO.GetByIDsAndTenantIDs(ctx, ids, userID, coresvc.SharedReaderTenant(ctx))
	if err != nil {
		return nil, err
	}
	result := make(map[string]*string, len(documents))
	for _, doc := range documents {
		value := doc.Thumbnail
		if value != nil && *value != "" && !strings.HasPrefix(*value, "data:image/") {
			encoded := "/api/v1/documents/images/" + doc.KbID + "-" + url.PathEscape(*value)
			value = &encoded
		}
		result[doc.ID] = value
	}
	return result, nil
}
