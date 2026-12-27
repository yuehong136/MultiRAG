package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"multirag/internal/parser/chunk"
	"multirag/internal/parser/parser"
	"multirag/internal/utility"
	"os"
	"path/filepath"
)

func readLocalInput(path string, limit int64) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("local input exceeds %d bytes", limit)
	}
	return data, nil
}
func (p *Parser) parseAPIParseLocalFile() (*Command, error) {
	p.nextToken()
	filename, err := p.parseQuotedString()
	if err != nil || filename == "" {
		return nil, fmt.Errorf("local filename required")
	}
	p.nextToken()
	cmd := NewCommand("user_parse_local_file_command")
	cmd.Params["filename"] = filename
	if p.curToken.Type == TokenWith {
		p.nextToken()
		config, err := p.parseQuotedString()
		if err != nil || config == "" {
			return nil, fmt.Errorf("config filename required")
		}
		cmd.Params["config"] = config
		p.nextToken()
	}
	if err := p.finishParseCommand(); err != nil {
		return nil, err
	}
	return cmd, nil
}
func (p *Parser) parseDevChunk() (*Command, error) {
	explain := p.curToken.Type == TokenExplain
	p.nextToken()
	if explain {
		if p.curToken.Type != TokenChunk {
			return nil, fmt.Errorf("expected CHUNK")
		}
		p.nextToken()
	}
	filename, err := p.parseQuotedString()
	if err != nil || filename == "" {
		return nil, fmt.Errorf("filename required")
	}
	p.nextToken()
	if p.curToken.Type != TokenWith {
		return nil, fmt.Errorf("expected WITH")
	}
	p.nextToken()
	dsl, err := p.parseQuotedString()
	if err != nil || dsl == "" {
		return nil, fmt.Errorf("chunk options file required")
	}
	p.nextToken()
	if err := p.finishParseCommand(); err != nil {
		return nil, err
	}
	kind := "dev_chunk"
	if explain {
		kind = "dev_explain_chunk"
	}
	cmd := NewCommand(kind)
	cmd.Params["file"], cmd.Params["dsl"] = filename, dsl
	return cmd, nil
}
func (c *MultiRAGClient) APIParseLocalFileCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("local parsing requires USER mode")
	}
	filename, ok := cmd.Params["filename"].(string)
	if !ok || filename == "" {
		return nil, fmt.Errorf("filename not provided")
	}
	var config map[string]string
	if path, ok := cmd.Params["config"].(string); ok {
		data, err := readLocalInput(path, 1<<20)
		if err != nil {
			return nil, err
		}
		if err := json.Unmarshal(data, &config); err != nil || config == nil || len(config) != 0 {
			return nil, fmt.Errorf("local parsing uses the build-selected backend, expected an empty config object")
		}
	}
	fileParser, err := parser.GetParser(utility.GetFileType(filename))
	if err != nil {
		return nil, err
	}
	data, err := readLocalInput(filename, parser.MaxDocumentBytes)
	if err != nil {
		return nil, err
	}
	parsed := fileParser.ParseWithResult(context.Background(), filename, data)
	if parsed.Err != nil {
		return nil, parsed.Err
	}
	if office := parsed.Office; office != nil {
		return &CommonDataResponse{Data: map[string]any{"format": office.Format, "text": office.Text, "markdown": office.Markdown, "backend": office.Backend}}, nil
	}
	result := &SimpleResponse{Message: fmt.Sprintf("Success to parse local file %q", filepath.Base(filename))}
	fmt.Println(result.Message)
	return result, nil
}
func (c *MultiRAGClient) DevChunkCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("local chunking requires USER mode")
	}
	filename, _ := cmd.Params["file"].(string)
	dsl, _ := cmd.Params["dsl"].(string)
	raw, err := readLocalInput(dsl, 1<<20)
	if err != nil {
		return nil, err
	}
	options, err := parseChunkOptions(raw)
	if err != nil {
		return nil, err
	}
	if cmd.Type == "dev_explain_chunk" {
		text, err := explainChunkOptions(options)
		if err != nil {
			return nil, err
		}
		return &CommonDataResponse{Data: map[string]any{"explanation": text}}, nil
	}
	raw, err = readLocalInput(filename, 32<<20)
	if err != nil {
		return nil, err
	}
	result, err := chunk.Run(string(raw), options)
	if err != nil {
		return nil, err
	}
	rows := make([]map[string]any, 0, len(result.ResultChunks))
	for _, chunk := range result.ResultChunks {
		rows = append(rows, map[string]any{"content": chunk.Content, "size": chunk.Size, "index": chunk.Index, "metadata": chunk.Metadata})
	}
	return &CommonResponse{Data: rows}, nil
}

func parseChunkOptions(raw []byte) (chunk.ChunkOptions, error) {
	var options chunk.ChunkOptions
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
		return options, fmt.Errorf("chunk options must be an object")
	}
	if err := dec.Decode(&options); err != nil {
		return options, fmt.Errorf("failed to parse chunk options file: %w", err)
	}
	if dec.Decode(new(any)) != io.EOF {
		return options, fmt.Errorf("unexpected trailing chunk options")
	}
	return options, options.Validate()
}

func explainChunkOptions(options chunk.ChunkOptions) (string, error) {
	formatted, err := json.MarshalIndent(options, "", "  ")
	if err != nil {
		return "", err
	}
	return string(formatted), nil
}
