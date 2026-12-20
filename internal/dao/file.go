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

package dao

import (
	"errors"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"strings"

	"github.com/google/uuid"

	"multirag/internal/entity"
)

// FileDAO file data access object
type FileDAO struct{}

// NewFileDAO create file DAO
func NewFileDAO() *FileDAO {
	return &FileDAO{}
}

// GetByID gets file by ID
func (dao *FileDAO) GetByID(id string) (*entity.File, error) {
	var file entity.File
	err := DB.Where("id = ?", id).First(&file).Error
	if err != nil {
		return nil, err
	}
	return &file, nil
}

// GetByPfID gets files by parent folder ID with pagination and filtering
func (dao *FileDAO) GetByPfID(tenantID, pfID string, page, pageSize int, orderby string, desc bool, keywords string) ([]*entity.File, int64, error) {
	var files []*entity.File
	var total int64

	query := ExcludeSkillFiles(DB.Model(&entity.File{})).
		Where("tenant_id = ? AND parent_id = ? AND id != ?", tenantID, pfID, pfID)

	// Apply keyword filter
	if keywords != "" {
		query = query.Where("LOWER(name) LIKE ?", "%"+strings.ToLower(keywords)+"%")
	}

	// Count total
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}

	// Keep ORDER BY identifiers out of user-controlled SQL (upstream allowlist fix).
	switch orderby {
	case "name", "create_time", "update_time", "size", "type":
	default:
		orderby = "create_time"
	}
	// Apply ordering
	orderDirection := "ASC"
	if desc {
		orderDirection = "DESC"
	}
	query = query.Order(orderby + " " + orderDirection).Order("id " + orderDirection)

	// Apply pagination
	if page > 0 && pageSize > 0 {
		offset := (page - 1) * pageSize
		if err := query.Offset(offset).Limit(pageSize).Find(&files).Error; err != nil {
			return nil, 0, err
		}
	} else {
		if err := query.Find(&files).Error; err != nil {
			return nil, 0, err
		}
	}

	return files, total, nil
}

// GetRootFolder gets or creates root folder for tenant
func (dao *FileDAO) GetRootFolder(tenantID string) (*entity.File, error) {
	file, _, err := dao.ensureFolder(tenantID, "", "/", "")
	return file, err
}

// GetParentFolder gets parent folder of a file
func (dao *FileDAO) GetParentFolder(fileID string) (*entity.File, error) {
	var file entity.File
	err := DB.Where("id = ?", fileID).First(&file).Error
	if err != nil {
		return nil, err
	}

	var parentFile entity.File
	err = DB.Where("id = ?", file.ParentID).First(&parentFile).Error
	if err != nil {
		return nil, err
	}
	return &parentFile, nil
}

// ListByParentID lists all files by parent ID (including subfolders)
func (dao *FileDAO) ListByParentID(parentID string) ([]*entity.File, error) {
	var files []*entity.File
	err := DB.Where("parent_id = ? AND id != ?", parentID, parentID).Find(&files).Error
	return files, err
}

// GetFolderSize calculates folder size recursively
func (dao *FileDAO) GetFolderSize(folderID, tenantID string) (int64, error) {
	var size int64

	var dfs func(parentID string) error
	dfs = func(parentID string) error {
		var files []*entity.File
		if err := ExcludeSkillFiles(DB).Select("id", "size", "type").
			Where("parent_id = ? AND id != ? AND tenant_id=?", parentID, parentID, tenantID).
			Find(&files).Error; err != nil {
			return err
		}

		for _, f := range files {
			size += f.Size
			if f.Type == "folder" {
				if err := dfs(f.ID); err != nil {
					return err
				}
			}
		}
		return nil
	}

	if err := dfs(folderID); err != nil {
		return 0, err
	}
	return size, nil
}

// HasChildFolder checks if folder has child folders
func (dao *FileDAO) HasChildFolder(folderID, tenantID string) (bool, error) {
	var count int64
	err := ExcludeSkillFiles(DB.Model(&entity.File{})).
		Where("parent_id = ? AND id != ? AND type = ? AND tenant_id=?", folderID, folderID, "folder", tenantID).
		Count(&count).Error
	return count > 0, err
}

// GetAllParentFolders gets all parent folders in path (from current to root)
func (dao *FileDAO) GetAllParentFolders(startID string) ([]*entity.File, error) {
	var parentFolders []*entity.File
	currentID := startID
	seen := make(map[string]bool)

	for currentID != "" {
		if seen[currentID] {
			return nil, errors.New("cycle in parent folders")
		}
		seen[currentID] = true
		var file entity.File
		err := DB.Where("id = ?", currentID).First(&file).Error
		if err != nil {
			return nil, err
		}

		parentFolders = append(parentFolders, &file)

		// Stop if we've reached the root folder (parent_id == id)
		if file.ParentID == file.ID {
			break
		}
		currentID = file.ParentID
	}

	return parentFolders, nil
}

// Create creates a new file
func (dao *FileDAO) Create(file *entity.File) error {
	return DB.Create(file).Error
}

// DeleteByTenantID deletes all files by tenant ID (hard delete)
func (dao *FileDAO) DeleteByTenantID(tenantID string) (int64, error) {
	result := DB.Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.File{})
	return result.RowsAffected, result.Error
}

// DeleteByIDs deletes files by IDs (hard delete)
func (dao *FileDAO) DeleteByIDs(ids []string) (int64, error) {
	if len(ids) == 0 {
		return 0, nil
	}
	result := DB.Unscoped().Where("id IN ?", ids).Delete(&entity.File{})
	return result.RowsAffected, result.Error
}

// GetAllIDsByTenantID gets all file IDs by tenant ID
func (dao *FileDAO) GetAllIDsByTenantID(tenantID string) ([]string, error) {
	var ids []string
	err := DB.Model(&entity.File{}).Where("tenant_id = ?", tenantID).Pluck("id", &ids).Error
	return ids, err
}

// GetByIDs gets files by multiple IDs
func (dao *FileDAO) GetByIDs(ids []string) ([]*entity.File, error) {
	var files []*entity.File
	if len(ids) == 0 {
		return files, nil
	}
	err := DB.Where("id IN ?", ids).Find(&files).Error
	return files, err
}

// ListAllFilesByParentID lists all files by parent folder ID
func (dao *FileDAO) ListAllFilesByParentID(parentID, tenantID string) ([]*entity.File, error) {
	var files []*entity.File
	err := DB.Where("parent_id = ? AND id != ? AND tenant_id = ?", parentID, parentID, tenantID).Find(&files).Error
	return files, err
}

// GetByParentIDAndName gets file by parent folder ID and name
func (dao *FileDAO) GetByParentIDAndName(parentID, name, tenantID string) (*entity.File, error) {
	var file entity.File
	err := DB.Where("parent_id = ? AND name = ? AND tenant_id = ?", parentID, name, tenantID).First(&file).Error
	if err != nil {
		return nil, err
	}
	return &file, nil
}

// GetIDListByID recursively gets list of file IDs by traversing folder structure
func (dao *FileDAO) GetIDListByID(id, tenantID string, names []string, count int, res []string) ([]string, error) {
	if count < len(names) {
		file, err := dao.GetByParentIDAndName(id, names[count], tenantID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return res, nil
		}
		if err != nil {
			return nil, err
		}
		res = append(res, file.ID)
		return dao.GetIDListByID(file.ID, tenantID, names, count+1, res)
	}
	return res, nil
}

// CreateFolder creates a folder in the database
func (dao *FileDAO) CreateFolder(parentID, tenantID, name, fileType string) (*entity.File, error) {
	file := &entity.File{
		ID:         generateUUID(),
		ParentID:   parentID,
		TenantID:   tenantID,
		CreatedBy:  tenantID,
		Name:       name,
		Type:       fileType,
		Size:       0,
		SourceType: "",
	}
	if err := DB.Create(file).Error; err != nil {
		return nil, err
	}
	return file, nil
}

// Insert inserts a new file record
func (dao *FileDAO) Insert(file *entity.File) error {
	return DB.Create(file).Error
}

// IsParentFolderExist checks if parent folder exists
func (dao *FileDAO) IsParentFolderExist(parentID, tenantID string) bool {
	var count int64
	err := DB.Model(&entity.File{}).Where("id = ? AND tenant_id = ? AND type = ?", parentID, tenantID, "folder").Count(&count).Error
	if err != nil || count == 0 {
		return false
	}
	return true
}

// Query scopes every sibling lookup to one tenant, even for a shared parent.
func (dao *FileDAO) Query(name, parentID, tenantID string) []*entity.File {
	var files []*entity.File
	query := DB.Model(&entity.File{}).Where("tenant_id = ?", tenantID)
	if name != "" {
		query = query.Where("name = ?", name)
	}
	if parentID != "" {
		query = query.Where("parent_id = ?", parentID)
	}
	query.Find(&files)
	return files
}

// UpdateByID updates file by ID with the given fields
func (dao *FileDAO) UpdateByID(id string, updates map[string]interface{}) error {
	return DB.Model(&entity.File{}).Where("id = ?", id).Updates(updates).Error
}

// Delete deletes a file by ID (hard delete)
func (dao *FileDAO) Delete(id string) error {
	return DB.Unscoped().Where("id = ?", id).Delete(&entity.File{}).Error
}

// GetDatasetIDByFileID gets dataset ID by file ID
func (dao *FileDAO) GetDatasetIDByFileID(fileID string) ([]string, error) {
	var datasetIDs []string
	rows, err := DB.Model(&entity.File{}).
		Select("t_ai_knowledgebases.id").
		Joins("JOIN t_ai_file2documents ON t_ai_file2documents.file_id = ?", fileID).
		Joins("JOIN t_ai_documents ON t_ai_documents.id = t_ai_file2documents.document_id").
		Joins("JOIN t_ai_knowledgebases ON t_ai_knowledgebases.id = t_ai_documents.kb_id").
		Where("t_ai_files.id = ?", fileID).
		Rows()
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	for rows.Next() {
		var kbID string
		if err := rows.Scan(&kbID); err != nil {
			continue
		}
		datasetIDs = append(datasetIDs, kbID)
	}

	return datasetIDs, nil
}

// generateUUID generates a UUID
func generateUUID() string {
	id := uuid.New().String()
	return strings.ReplaceAll(id, "-", "")
}

// DatasetFolderName is the virtual folder that mirrors dataset documents.
const DatasetFolderName = ".knowledgebase"

// InitDatasetDocs initializes dataset documents for a tenant.
// Mirrors Python FileService.init_knowledgebase_docs: on first listing of the
// root folder, create the .knowledgebase folder and mirror every dataset's
// documents into it (one folder per dataset, one file + file2document mapping
// per document).
func (dao *FileDAO) InitDatasetDocs(rootID, tenantID string) error {
	datasetFolder, created, err := dao.newAFileFromDataset(tenantID, DatasetFolderName, rootID)
	if err != nil || !created {
		return err
	}
	var datasets []entity.Knowledgebase
	if err := DB.Select("id", "name").
		Where("tenant_id = ?", tenantID).
		Find(&datasets).Error; err != nil {
		return err
	}

	for _, ds := range datasets {
		datasetFolderForDataset, _, err := dao.newAFileFromDataset(tenantID, ds.Name, datasetFolder.ID)
		if err != nil {
			return err
		}

		var documents []entity.Document
		if err := DB.Where("kb_id = ?", ds.ID).Find(&documents).Error; err != nil {
			return err
		}

		for i := range documents {
			if err := dao.addFileFromKB(&documents[i], datasetFolderForDataset.ID, tenantID); err != nil {
				return err
			}
		}
	}

	return nil
}

func (dao *FileDAO) newAFileFromDataset(tenantID, name, parentID string) (*entity.File, bool, error) {
	return dao.ensureFolder(tenantID, parentID, name, "knowledgebase")
}

// InitSkillsFolder is shared by file listings and Skill Space creation.
func (dao *FileDAO) InitSkillsFolder(rootID, tenantID string) (*entity.File, error) {
	folder, _, err := dao.ensureFolder(tenantID, rootID, "skills", "system")
	return folder, err
}

func (dao *FileDAO) ensureFolder(tenantID, parentID, name, source string) (*entity.File, bool, error) {
	if tenantID == "" || (parentID == "" && source != "") {
		return nil, false, gorm.ErrRecordNotFound
	}
	selectFolders := func(tx *gorm.DB) *gorm.DB {
		q := tx.Where("tenant_id=? AND type='folder' AND (source_type IS NULL OR source_type IN ?)", tenantID, []string{"", "local", "system", "knowledgebase"}).Order("create_time,id")
		if parentID == "" {
			return q.Where("id=parent_id")
		}
		return q.Where("parent_id=? AND id<>parent_id AND name=?", parentID, name)
	}
	var candidates []entity.File
	if err := selectFolders(DB).Limit(2).Find(&candidates).Error; err != nil {
		return nil, false, err
	}
	if len(candidates) == 1 || (parentID == "" && len(candidates) > 0) {
		return &candidates[0], false, nil
	}
	var result entity.File
	created := false
	err := DB.Transaction(func(tx *gorm.DB) error {
		// The namespace is shared with Python. No parent exists for a new root.
		if tx.Dialector.Name() == "postgres" {
			if err := tx.Exec("SELECT pg_advisory_xact_lock(hashtextextended(?,0))", "multirag:file-folder:"+tenantID).Error; err != nil {
				return err
			}
		} else if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id").Where("id=?", tenantID).Take(&entity.Tenant{}).Error; err != nil {
			return err
		}
		if parentID != "" {
			if err := tx.Select("id").Where("tenant_id=? AND id=? AND type='folder'", tenantID, parentID).Take(&entity.File{}).Error; err != nil {
				return err
			}
		}
		var folders []entity.File
		if err := selectFolders(tx).Clauses(clause.Locking{Strength: "UPDATE"}).Find(&folders).Error; err != nil {
			return err
		}
		if len(folders) > 0 {
			result = folders[0]
			if parentID != "" {
				for _, duplicate := range folders[1:] {
					if err := reparentAndDeleteFolder(tx, tenantID, duplicate.ID, result.ID); err != nil {
						return err
					}
				}
			}
			return nil
		}
		id := generateUUID()
		result = entity.File{ID: id, ParentID: parentID, TenantID: tenantID, CreatedBy: tenantID, Name: name, Type: "folder", SourceType: source}
		if parentID == "" {
			result.ParentID = id
		}
		created = true
		return tx.Create(&result).Error
	})
	if err != nil {
		return nil, false, err
	}
	return &result, created, nil
}

func reparentAndDeleteFolder(tx *gorm.DB, tenantID, dupID, keepID string) error {
	// Local blobs live under their parent ID. Retain that namespace and
	// never reparent another tenant's children or drop a registered source.
	var unsafe, links int64
	if err := tx.Model(&entity.File{}).Where("parent_id=? AND (tenant_id<>? OR (type<>'folder' AND (source_type IS NULL OR source_type<>'knowledgebase') AND location<>''))", dupID, tenantID).Count(&unsafe).Error; err != nil {
		return err
	}
	if err := tx.Model(&entity.File2Document{}).Where("file_id=?", dupID).Count(&links).Error; err != nil {
		return err
	}
	if unsafe+links > 0 {
		return tx.Model(&entity.File{}).Where("id=? AND tenant_id=?", dupID, tenantID).Update("name", "Recovered folder "+dupID).Error
	}
	if err := tx.Model(&entity.File{}).Where("parent_id=? AND tenant_id=?", dupID, tenantID).Update("parent_id", keepID).Error; err != nil {
		return err
	}
	return tx.Unscoped().Where("id=? AND tenant_id=?", dupID, tenantID).Delete(&entity.File{}).Error
}

// addFileFromKB mirrors a single KB document into the file tree and records the
// file2document mapping. It is a no-op when the document is already mapped.
// Mirrors Python FileService.add_file_from_kb.
func (dao *FileDAO) addFileFromKB(doc *entity.Document, datasetFolderID, tenantID string) error {
	if doc == nil || doc.ID == "" {
		return gorm.ErrRecordNotFound
	}
	return DB.Transaction(func(tx *gorm.DB) error {
		// Re-read after waiting: a deletion may have retired the snapshot document.
		var current entity.Document
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND kb_id = ?", doc.ID, doc.KbID).Take(&current).Error; err != nil {
			return err
		}
		var dataset entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND tenant_id = ?", current.KbID, tenantID).Take(&dataset).Error; err != nil {
			return err
		}
		var count int64
		if err := tx.Model(&entity.File2Document{}).Where("document_id = ?", current.ID).Count(&count).Error; err != nil {
			return err
		}
		if count > 0 {
			return nil
		}
		name, location := "", ""
		if current.Name != nil {
			name = *current.Name
		}
		if current.Location != nil {
			location = *current.Location
		}
		fileID := generateUUID()
		file := &entity.File{ID: fileID, ParentID: datasetFolderID, TenantID: tenantID, CreatedBy: tenantID, Name: name, Type: current.Type, Size: current.Size, Location: &location, SourceType: "knowledgebase"}
		if err := tx.Create(file).Error; err != nil {
			return err
		}
		docID := current.ID
		return NewFile2DocumentDAO().CreateInTransaction(tx, &entity.File2Document{ID: generateUUID(), FileID: &fileID, DocumentID: &docID})
	})
}
