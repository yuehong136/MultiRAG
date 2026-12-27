package document

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"unicode"

	"github.com/redis/go-redis/v9"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/utility"
)

var ErrDocumentFileUnavailable = errors.New("document not found")

var ErrDocumentDownloadDenied = errors.New("no download permission")

var ErrDocumentFileStorage = errors.New("document could not be read")

// DocumentFile contains authorized source bytes; empty objects remain valid files.
type DocumentFile struct {
	Data        []byte
	FileName    string
	ContentType string
}

type artifactBinding struct {
	OwnerID   string  `json:"owner_id"`
	RunID     string  `json:"run_id"`
	SessionID *string `json:"session_id"`
}

// DocumentFileService keeps binary access separate from document management.
type DocumentFileService struct {
	db            *gorm.DB
	store         storage.Storage
	bindingReader func(context.Context, string) (string, error)
}

func NewDocumentFileService(transaction ...*gorm.DB) *DocumentFileService {
	db := dao.DB
	if len(transaction) > 0 {
		db = transaction[0]
	}
	return &DocumentFileService{db: db}
}

func (s *DocumentFileService) ReadObject(ctx context.Context, bucket, key string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	store := s.store
	if store == nil {
		store = storage.GetStorageFactory().GetStorage()
	}
	if store == nil {
		return nil, ErrDocumentFileStorage
	}
	confirmed := false
	if probe, ok := store.(interface {
		ObjectExistsContext(context.Context, string, string) (bool, error)
	}); ok {
		exists, err := probe.ObjectExistsContext(ctx, bucket, key)
		if err != nil {
			return nil, ErrDocumentFileStorage
		}
		if !exists {
			return nil, ErrDocumentFileUnavailable
		}
		confirmed = true
	}
	var data []byte
	var err error
	if reader, ok := store.(storage.ContextReader); ok {
		data, err = reader.GetContext(ctx, bucket, key)
	} else {
		data, err = store.Get(bucket, key)
	}
	if err != nil {
		if errors.Is(err, storage.ErrNotFound) || errors.Is(err, storage.ErrBucketNotFound) {
			return nil, ErrDocumentFileUnavailable
		}
		return nil, ErrDocumentFileStorage
	}
	if data == nil {
		if !confirmed {
			return nil, ErrDocumentFileUnavailable
		}
		data = []byte{}
	}
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	return data, nil
}

// GetDocumentPreview resolves fresh membership and exact registered source bytes.
func (s *DocumentFileService) GetDocumentPreview(ctx context.Context, userID, docID string, download bool) (*DocumentFile, error) {
	if s.db == nil {
		return nil, ErrDocumentFileStorage
	}
	var row struct {
		entity.Document
		TenantID string
		Role     string
	}
	err := s.db.WithContext(ctx).Table("t_ai_documents AS doc").
		Select("doc.*,kb.tenant_id,membership.role").
		Joins("JOIN t_ai_knowledgebases AS kb ON kb.id=doc.kb_id AND kb.status='1'").
		Joins("JOIN t_ai_tenants AS tenant ON tenant.id=kb.tenant_id AND tenant.status='1'").
		Joins("JOIN t_ai_user_tenants AS membership ON membership.tenant_id=kb.tenant_id AND membership.user_id=? AND membership.status='1' AND membership.role IN ('owner','admin','normal')", userID).
		Joins("JOIN t_ai_users AS actor ON actor.id=membership.user_id AND actor.status='1' AND actor.is_active=true").
		Where("doc.id=? AND doc.status='1'", docID).Take(&row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrDocumentFileUnavailable
	}
	if err != nil {
		return nil, err
	}
	if shared := coresvc.SharedReaderTenant(ctx); shared != "" && (download || row.TenantID != shared) {
		return nil, ErrDocumentFileUnavailable
	}
	if download && row.Role != "owner" && row.Role != "admin" {
		return nil, ErrDocumentDownloadDenied
	}
	return s.readDocument(ctx, &row.Document)
}

// DownloadDocument uses the API token's tenant, never a request-supplied owner.
func (s *DocumentFileService) DownloadDocument(ctx context.Context, tenantID, datasetID, docID string) (*DocumentFile, error) {
	if s.db == nil {
		return nil, ErrDocumentFileStorage
	}
	var doc entity.Document
	err := s.db.WithContext(ctx).Model(&entity.Document{}).
		Joins("JOIN t_ai_knowledgebases AS kb ON kb.id=t_ai_documents.kb_id AND kb.status='1' AND kb.tenant_id=?", tenantID).
		Joins("JOIN t_ai_tenants AS tenant ON tenant.id=kb.tenant_id AND tenant.status='1'").
		Where("t_ai_documents.id=? AND t_ai_documents.kb_id=? AND t_ai_documents.status='1'", docID, datasetID).Take(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrDocumentFileUnavailable
	}
	if err != nil {
		return nil, err
	}
	return s.readDocument(ctx, &doc)
}

func SafeStorageAddress(bucket, key string) bool {
	if bucket == "" || bucket == "." || bucket == ".." || strings.ContainsAny(bucket, "/\\") || strings.ContainsFunc(bucket, unicode.IsControl) {
		return false
	}
	if key == "" || strings.HasPrefix(key, "/") || strings.Contains(key, "\\") || strings.ContainsFunc(key, unicode.IsControl) {
		return false
	}
	for _, part := range strings.Split(key, "/") {
		if part == "." || part == ".." {
			return false
		}
	}
	return true
}

func (s *DocumentFileService) readDocument(ctx context.Context, doc *entity.Document) (*DocumentFile, error) {
	bucket, key, err := s.GetDocumentStorageAddress(ctx, doc)
	if err != nil {
		return nil, err
	}
	data, err := s.ReadObject(ctx, bucket, key)
	if err != nil {
		return nil, err
	}
	name := ""
	if doc.Name != nil {
		name = *doc.Name
	}
	mime := utility.CONTENT_TYPE_MAP[utility.GetFileExtension(name)]
	if mime == "" {
		mime = "application/octet-stream"
	}
	return &DocumentFile{Data: data, FileName: name, ContentType: mime}, nil
}

var artifactName = regexp.MustCompile(`^[0-9a-f]{32}\.(png|jpg|jpeg|svg|pdf|csv|json|html)$`)

var artifactRunID = regexp.MustCompile(`^[0-9a-f]{32}$`)

// GetDocumentArtifact reads Python CodeExec ownership records without executing plugins.
func (s *DocumentFileService) GetDocumentArtifact(ctx context.Context, userID, filename, runID string, sessionID *string) (*DocumentFile, error) {
	if !artifactName.MatchString(filename) || !artifactRunID.MatchString(runID) || userID == "" || (sessionID != nil && !artifactRunID.MatchString(*sessionID)) {
		return nil, ErrDocumentFileUnavailable
	}
	reader := s.bindingReader
	if reader == nil {
		redisClient := redisengine.Get()
		if redisClient == nil {
			return nil, ErrDocumentFileStorage
		}
		reader = func(ctx context.Context, key string) (string, error) {
			return redisClient.GetClient().Get(ctx, key).Result()
		}
	}
	raw, err := reader(ctx, "multirag:sandbox_artifact:"+filename)
	if err != nil {
		// Missing ownership must never authorize an object; backend failures stay failures.
		if errors.Is(err, redis.Nil) {
			return nil, ErrDocumentFileUnavailable
		}
		return nil, ErrDocumentFileStorage
	}
	var fields map[string]json.RawMessage
	var binding artifactBinding
	if json.Unmarshal([]byte(raw), &fields) != nil || fields["session_id"] == nil || json.Unmarshal([]byte(raw), &binding) != nil || binding.OwnerID != userID || binding.RunID != runID || !sameArtifactSession(binding.SessionID, sessionID) {
		return nil, ErrDocumentFileUnavailable
	}
	if sessionID != nil {
		if s.db == nil {
			return nil, ErrDocumentFileStorage
		}
		var conversation entity.API4Conversation
		err = s.db.WithContext(ctx).Where("id=? AND source=? AND (user_id=? OR exp_user_id=?)", *sessionID, "agent", userID, userID).Take(&conversation).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrDocumentFileUnavailable
		}
		if err != nil {
			return nil, err
		}
		_, err = dao.NewUserCanvasVersionDAO().AccessibleCanvas(ctx, s.db, userID, conversation.DialogID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrDocumentFileUnavailable
		}
		if err != nil {
			return nil, err
		}
	}
	bucket := common.GetEnv(common.EnvSandboxArtifactBucket)
	if bucket == "" {
		bucket = "sandbox-artifacts"
	}
	data, err := s.ReadObject(ctx, bucket, filename)
	if err != nil {
		return nil, err
	}
	mime := utility.CONTENT_TYPE_MAP[utility.GetFileExtension(filename)]
	if mime == "" {
		return nil, fmt.Errorf("artifact content type unavailable")
	}
	return &DocumentFile{Data: data, FileName: filename, ContentType: mime}, nil
}

func sameArtifactSession(a, b *string) bool {
	return (a == nil && b == nil) || (a != nil && b != nil && *a == *b)
}

func (s *DocumentFileService) GetDocumentStorageAddress(ctx context.Context, doc *entity.Document) (string, string, error) {
	var links []entity.File2Document
	if err := s.db.WithContext(ctx).Where("document_id=?", doc.ID).Limit(2).Find(&links).Error; err != nil {
		return "", "", err
	}
	if len(links) > 1 {
		return "", "", ErrDocumentFileUnavailable
	}
	bucket, key := doc.KbID, ""
	if doc.Location != nil {
		key = *doc.Location
	}
	if len(links) == 1 {
		if links[0].FileID == nil {
			return "", "", ErrDocumentFileUnavailable
		}
		var file entity.File
		err := s.db.WithContext(ctx).Where("id=?", *links[0].FileID).Take(&file).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return "", "", ErrDocumentFileUnavailable
		}
		if err != nil {
			return "", "", err
		}
		if file.SourceType == "" || file.SourceType == "local" {
			var folder entity.File
			err = s.db.WithContext(ctx).Where("id=? AND tenant_id=? AND type=?", file.ParentID, file.TenantID, "folder").Take(&folder).Error
			if file.TenantID == "" || errors.Is(err, gorm.ErrRecordNotFound) {
				return "", "", ErrDocumentFileUnavailable
			}
			if err != nil {
				return "", "", err
			}
			bucket, key = folder.ID, ""
			if file.Location != nil {
				key = *file.Location
			}
		}
	}
	if !SafeStorageAddress(bucket, key) {
		return "", "", ErrDocumentFileUnavailable
	}
	return bucket, key, nil
}
