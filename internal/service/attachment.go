package service

import (
	"multirag/internal/dao"
)

// AttachmentService handles reads and uploads shared by chat, agents and files.
// It does not own dataset links or document retirement.
type AttachmentService struct {
	fileDAO          *dao.FileDAO
	file2DocumentDAO *dao.File2DocumentDAO
}

func NewAttachmentService() *AttachmentService {
	return &AttachmentService{fileDAO: dao.NewFileDAO(), file2DocumentDAO: dao.NewFile2DocumentDAO()}
}
