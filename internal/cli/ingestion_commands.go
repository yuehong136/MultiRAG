package cli

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"unicode"
	"unicode/utf8"

	"multirag/internal/common"
)

func (p *Parser) parseUserStartIngestion() (*Command, error) {
	if p.curToken.Type != TokenStart || p.peekToken.Type != TokenIngestion {
		return nil, errors.New("expected START INGESTION")
	}
	p.nextToken()
	return p.parseIngestionDocuments(true)
}

func (p *Parser) parseAPIParseDocuments() (*Command, error) {
	if p.curToken.Type != TokenDocument && p.curToken.Type != TokenDocuments {
		return nil, errors.New("expected DOCUMENT or DOCUMENTS")
	}
	return p.parseIngestionDocuments(false)
}

func (p *Parser) parseIngestionDocuments(start bool) (*Command, error) {
	p.nextToken()
	if p.curToken.Type != TokenQuotedString || p.peekToken.Type != TokenFrom {
		return nil, errors.New("expected quoted document IDs followed by FROM")
	}
	ids := strings.Fields(p.curToken.Value)
	p.nextToken()
	p.nextToken()
	dataset := p.curToken.Value
	if p.curToken.Type != TokenQuotedString || !validIngestionDocuments(dataset, ids) || (start && len(ids) != 1) {
		return nil, errors.New("invalid ingestion document or dataset IDs")
	}
	cmd := NewCommand("api_parse_documents")
	if start {
		cmd.Type = "api_start_ingestion"
		cmd.Params["document_id"] = ids[0]
	} else {
		cmd.Params["documents"] = ids
	}
	cmd.Params["dataset_id"] = dataset
	return p.finishIngestionCommand(cmd)
}

func (p *Parser) parseUserStopIngestion() (*Command, error) {
	if p.curToken.Type != TokenStop || p.peekToken.Type != TokenIngestion {
		return nil, errors.New("expected STOP INGESTION")
	}
	p.nextToken()
	p.nextToken()
	if p.curToken.Type != TokenTasks || p.peekToken.Type != TokenQuotedString {
		return nil, errors.New("expected TASKS followed by quoted task IDs")
	}
	p.nextToken()
	ids := strings.Fields(p.curToken.Value)
	if !common.ValidIngestionTaskIDs(ids) {
		return nil, errors.New("invalid ingestion task IDs")
	}
	cmd := NewCommand("api_stop_ingestion")
	cmd.Params["tasks"] = ids
	return p.finishIngestionCommand(cmd)
}

func (p *Parser) finishIngestionCommand(cmd *Command) (*Command, error) {
	p.nextToken()
	if p.curToken.Type == TokenSemicolon {
		p.nextToken()
	}
	if p.curToken.Type != TokenEOF {
		return nil, errors.New("unexpected trailing input")
	}
	return cmd, nil
}

func validIngestionDocuments(dataset string, ids []string) bool {
	if dataset == "" || dataset == "." || dataset == ".." || !utf8.ValidString(dataset) || strings.ContainsAny(dataset, "/\\?#%") || strings.IndexFunc(dataset, unicode.IsSpace) >= 0 || strings.IndexFunc(dataset, unicode.IsControl) >= 0 || len(ids) == 0 {
		return false
	}
	seen := map[string]bool{}
	for _, id := range ids {
		if id == "" || !utf8.ValidString(id) || strings.IndexFunc(id, unicode.IsSpace) >= 0 || strings.IndexFunc(id, unicode.IsControl) >= 0 || seen[id] {
			return false
		}
		seen[id] = true
	}
	return true
}

func (c *MultiRAGClient) ingestionRequest(method, path string, payload map[string]any) (*Response, error) {
	if c == nil || c.ServerType != "user" || c.HTTPClient == nil || c.HTTPClient.APIKey == "" && c.HTTPClient.LoginToken == "" {
		return nil, errors.New("user authentication required")
	}
	resp, err := c.HTTPClient.RequestBounded(method, path, "api", nil, payload, 4<<20)
	if err != nil {
		return nil, errors.New("ingestion request failed")
	}
	if err := checkResponse("ingestion", resp, true); err != nil {
		return nil, err
	}
	return resp, nil
}

func (c *MultiRAGClient) APIParseDocumentsCommand(cmd *Command) (ResponseIf, error) {
	if cmd == nil {
		return nil, errors.New("missing parse command")
	}
	dataset, _ := cmd.Params["dataset_id"].(string)
	ids, _ := cmd.Params["documents"].([]string)
	return c.submitIngestionDocuments(dataset, ids)
}

func (c *MultiRAGClient) APIStartIngestionCommand(cmd *Command) (ResponseIf, error) {
	if cmd == nil {
		return nil, errors.New("missing start command")
	}
	dataset, _ := cmd.Params["dataset_id"].(string)
	id, _ := cmd.Params["document_id"].(string)
	return c.submitIngestionDocuments(dataset, []string{id})
}

func (c *MultiRAGClient) submitIngestionDocuments(dataset string, ids []string) (ResponseIf, error) {
	if !validIngestionDocuments(dataset, ids) {
		return nil, errors.New("invalid ingestion document or dataset IDs")
	}
	resp, err := c.ingestionRequest(http.MethodPost, "/datasets/"+url.PathEscape(dataset)+"/documents/parse", map[string]any{"document_ids": ids})
	if err != nil {
		return nil, err
	}
	var result struct {
		Data struct {
			Count  int      `json:"success_count"`
			Errors []string `json:"errors"`
		} `json:"data"`
	}
	if json.Unmarshal(resp.Body, &result) != nil || result.Data.Count != len(ids) || len(result.Data.Errors) != 0 {
		return nil, errors.New("document submission not confirmed")
	}
	return &CommonResponse{Data: []map[string]any{{"success_count": result.Data.Count}}, Duration: resp.Duration}, nil
}

func (c *MultiRAGClient) APIStopIngestionCommand(cmd *Command) (ResponseIf, error) {
	if cmd == nil {
		return nil, errors.New("missing stop command")
	}
	ids, _ := cmd.Params["tasks"].([]string)
	if !common.ValidIngestionTaskIDs(ids) {
		return nil, errors.New("invalid ingestion task IDs")
	}
	resp, err := c.ingestionRequest(http.MethodPut, "/datasets/ingestion/tasks", map[string]any{"tasks": ids})
	if err != nil {
		return nil, err
	}
	var result CommonResponse
	if json.Unmarshal(resp.Body, &result) != nil || len(result.Data) != len(ids) {
		return nil, errors.New("invalid stop ingestion result")
	}
	for i, row := range result.Data {
		status, _ := row["status"].(string)
		if row["id"] != ids[i] || (status != "STOPPING" && status != "STOPPED") {
			return nil, errors.New("task cancellation not confirmed")
		}
		result.Data[i] = map[string]any{"id": ids[i], "status": status}
	}
	result.Duration, result.Message = resp.Duration, ""
	return &result, nil
}
