package cli

import (
	"encoding/json"
	"fmt"
	"strings"

	"github.com/google/uuid"
)

type ListDocumentsResponse struct {
	Docs         []map[string]any `json:"docs"`
	Total        int64            `json:"total"`
	Page         int              `json:"page"`
	PageSize     int              `json:"page_size"`
	Duration     float64          `json:"-"`
	outputFormat OutputFormat
}

func (r *ListDocumentsResponse) Type() string                        { return "list_documents" }
func (r *ListDocumentsResponse) TimeCost() float64                   { return r.Duration }
func (r *ListDocumentsResponse) SetOutputFormat(format OutputFormat) { r.outputFormat = format }
func (r *ListDocumentsResponse) PrintOut() {
	if r.outputFormat == OutputFormatJSON {
		raw, _ := json.MarshalIndent(r, "", "  ")
		fmt.Println(string(raw))
		return
	}
	fmt.Printf("Total: %d\n", r.Total)
	PrintTableSimpleByFormat(r.Docs, r.outputFormat)
}

func (c *MultiRAGClient) documentDatasetID(reference string) (string, error) {
	if id, err := uuid.Parse(reference); err == nil {
		if id == uuid.Nil {
			return "", fmt.Errorf("dataset ID cannot be the nil UUID")
		}
		return strings.ReplaceAll(id.String(), "-", ""), nil
	}
	return c.getDatasetIDByName(reference)
}

func decodeDatasetDocuments(response *Response) (*ListDocumentsResponse, error) {
	if err := checkAuthResponse("list documents", response); err != nil {
		return nil, err
	}
	var envelope struct {
		Data *struct {
			Docs     *[]map[string]any `json:"docs"`
			Total    *int64            `json:"total"`
			Page     int               `json:"page"`
			PageSize int               `json:"page_size"`
		} `json:"data"`
	}
	if err := json.Unmarshal(response.Body, &envelope); err != nil || envelope.Data == nil || envelope.Data.Docs == nil || envelope.Data.Total == nil {
		return nil, fmt.Errorf("missing document list or total")
	}
	d := envelope.Data
	if *d.Total < 0 || int64(len(*d.Docs)) > *d.Total {
		return nil, fmt.Errorf("invalid document total")
	}
	seen := map[string]bool{}
	for _, doc := range *d.Docs {
		id, ok := doc["id"].(string)
		if !ok || id == "" || seen[id] {
			return nil, fmt.Errorf("invalid document ID")
		}
		seen[id] = true
	}
	return &ListDocumentsResponse{Docs: *d.Docs, Total: *d.Total, Page: d.Page, PageSize: d.PageSize}, nil
}
