package parser

import (
	"multirag/internal/common"

	"context"
	"fmt"
	"strings"
	"time"

	models "multirag/internal/entity/models"
)

const minerUPollTimeout = 30 * time.Second
const minerUPollInterval = 200 * time.Millisecond

func parsePDFWithMinerU(ctx context.Context, filename string, data []byte, parser *PDFParser) ParseResult {
	if len(data) == 0 {
		return emptyPDFResult(filename)
	}
	apiServer := strings.TrimSpace(parser.MinerUAPIServer)
	if apiServer == "" {
		apiServer = strings.TrimSpace(common.GetEnv(common.EnvMineruAPIServer))
	}
	if apiServer == "" {
		return ParseResult{Err: fmt.Errorf("parser: MinerU requires mineru_apiserver or MINERU_APISERVER")}
	}
	apiKey := parser.MinerUAPIKey
	if strings.TrimSpace(apiKey) == "" && strings.TrimSpace(parser.MinerUAPIServer) == "" {
		apiKey = strings.TrimSpace(common.GetEnv(common.EnvMineruAPIKey))
	}
	backend := strings.TrimSpace(parser.MinerUBackend)
	if backend == "" {
		backend = strings.TrimSpace(common.GetEnv(common.EnvMineruBackend))
	}
	if backend == "" {
		backend = "pipeline"
	}
	timeout := parser.MinerUPollTimeout
	if timeout <= 0 {
		timeout = minerUPollTimeout
	}

	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	driver := models.NewMinerULocalModel(
		map[string]string{"default": apiServer},
		models.URLSuffix{DocumentParse: "file_parse", Task: "tasks"},
	)
	apiConfig := &models.APIConfig{
		Context: ctx,
	}
	if apiKey != "" {
		apiConfig.APIKey = &apiKey
	}

	task, err := driver.ParseFile(&backend, data, "", apiConfig)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: MinerU submit: %w", err)}
	}
	content, err := pollMinerUTask(driver, task.TaskID, apiConfig)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: MinerU result: %w", err)}
	}
	pageCount := 0
	if strings.TrimSpace(content) != "" {
		pageCount = 1
	}
	return parseMinerUMarkdownResult(filename, content, parser.OutputFormat, pageCount)
}

func pollMinerUTask(driver *models.MinerULocalModel, taskID string, apiConfig *models.APIConfig) (string, error) {
	for {
		task, err := driver.ShowTask(taskID, apiConfig)
		if err != nil {
			return "", err
		}
		switch task.Status {
		case "success":
			var parts []string
			for _, segment := range task.Segments {
				if strings.TrimSpace(segment.Content) != "" {
					parts = append(parts, segment.Content)
				}
			}
			if len(parts) == 0 {
				return "", fmt.Errorf("empty MinerU task content")
			}
			return strings.Join(parts, "\n\n"), nil
		case "pending", "running", "processing":
			select {
			case <-apiConfig.Context.Done():
				return "", apiConfig.Context.Err()
			case <-time.After(minerUPollInterval):
			}
		default:
			return "", fmt.Errorf("MinerU task failed")
		}
	}
}

func parseMinerUMarkdownResult(filename, markdown, outputFormat string, pageCount int) ParseResult {
	fileMeta := pdfFileMeta(filename, pageCount)
	switch strings.ToLower(strings.TrimSpace(outputFormat)) {
	case "", "json":
		mp, err := NewMarkdownParser(GoMarkdown)
		if err != nil {
			return ParseResult{Err: err}
		}
		res := mp.ParseWithResult(filename, []byte(markdown))
		if res.Err != nil {
			return res
		}
		res.File = fileMeta
		return res
	case "markdown":
		return ParseResult{
			OutputFormat: "markdown",
			File:         fileMeta,
			Markdown:     markdown,
		}
	default:
		return ParseResult{Err: fmt.Errorf("parser: unsupported PDF output_format %q", outputFormat)}
	}
}
