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

package cli

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"strconv"
	"strings"
	"unicode/utf8"

	"multirag/internal/cli/contextengine"
)

// ExecuteFilesystemCommand dispatches filesystem commands for the current API user.
func (c *CLI) ExecuteFilesystemCommand(cmd *Command) (ResponseIf, error) {
	if c.client == nil || c.client.ServerType != "user" {
		return nil, fmt.Errorf("this command is only allowed in USER mode")
	}
	rawInput, _ := cmd.Params["command"].(string)
	args := parseFilesystemArgs(rawInput)
	if parsed, ok := cmd.Params["search_args"].([]string); ok {
		args = parsed
	} else if c.args != nil && rawInput == c.args.Command && len(c.args.CommandArgs) > 0 {
		args = c.args.CommandArgs
	}

	var output strings.Builder
	err := c.executeFilesystemInner(args, &output)
	if output.Len() == 0 {
		return nil, err
	}
	return &FileSystemResponse{Output: output.String()}, err
}

// executeFilesystemInner runs a parsed filesystem command and writes its output.
func (c *CLI) executeFilesystemInner(args []string, output io.Writer) error {
	if len(args) == 0 {
		return fmt.Errorf("no command provided")
	}
	cmdType := strings.ToLower(args[0])
	cmdArgs := args[1:]
	switch cmdType {
	case "skills":
		return c.executeSkills(cmdArgs, output)
	case "skill-core", "install-skill", "uninstall-skill":
		return c.executeSkillCore(cmdType, cmdArgs, output)
	}
	if c.contextEngine == nil {
		return fmt.Errorf("filesystem engine not available")
	}

	var ceCmd *contextengine.Command

	switch cmdType {
	case "ls", "list":
		listOpts, err := parseListCommandArgs(cmdArgs)
		if err != nil {
			return err
		}
		if listOpts == nil {
			printListHelp(output)
			return nil
		}
		ceCmd = &contextengine.Command{
			Type: contextengine.CommandList,
			Path: listOpts.Path,
			Params: map[string]interface{}{
				"limit": listOpts.Limit,
			},
		}
	case "search":
		searchOpts, err := parseSearchCommandArgs(cmdArgs)
		if err != nil {
			return err
		}
		if searchOpts == nil {
			fmt.Fprintln(output, searchHelp)
			return nil
		}
		// The parser always supplies a directory, defaulting to datasets.
		searchPath := searchOpts.Dirs[0]
		if searchPath == "skills" || strings.HasPrefix(searchPath, "skills/") {
			space := strings.TrimPrefix(strings.TrimPrefix(searchPath, "skills"), "/")
			if space == "" {
				space = "default"
			}
			pageSize := searchOpts.TopK
			if pageSize <= 0 {
				pageSize = 10
			}
			opts := &contextengine.SearchOptions{Query: searchOpts.Query, Limit: pageSize, TopK: pageSize}
			result, err := c.contextEngine.Search(context.Background(), "skills/"+space, opts)
			if err != nil {
				return err
			}
			return c.printSkillSearchResults(output, result, c.outputFormat)
		}
		ceCmd = &contextengine.Command{
			Type: contextengine.CommandSearch,
			Path: searchPath,
			Params: map[string]interface{}{
				"query":     searchOpts.Query,
				"limit":     searchOpts.TopK,
				"top_k":     searchOpts.TopK,
				"threshold": searchOpts.Threshold,
				"dirs":      searchOpts.Dirs,
			},
		}
	case "cat":
		if len(cmdArgs) == 0 {
			return fmt.Errorf("cat requires a path argument")
		}
		// cat returns raw bytes rather than a *Result.
		content, err := c.contextEngine.Cat(context.Background(), cmdArgs[0])
		if err != nil {
			return err
		}
		if len(content) == 0 {
			fmt.Fprintln(output, "(empty file)")
		} else if isBinaryContent(content) {
			return fmt.Errorf("cannot display binary file content")
		} else {
			fmt.Fprintln(output, string(content))
		}
		return nil
	default:
		return fmt.Errorf("unknown filesystem command: %s", cmdType)
	}

	result, err := c.contextEngine.Execute(context.Background(), ceCmd)
	if err != nil {
		return err
	}

	// search defaults to JSON output unless plain/table was explicitly selected.
	format := c.outputFormat
	if ceCmd.Type == contextengine.CommandSearch && format != OutputFormatPlain && format != OutputFormatTable {
		format = OutputFormatJSON
	}
	limit := 0
	if ceCmd.Type == contextengine.CommandList {
		limit, _ = ceCmd.Params["limit"].(int)
	}
	return c.printFilesystemResult(output, result, ceCmd.Type, format, limit)
}

// parseFilesystemArgs splits an input line into arguments, honoring single
// and double quotes so that quoted queries stay intact.
func parseFilesystemArgs(input string) []string {
	var args []string
	var current strings.Builder
	inQuote := false
	var quoteChar rune

	for _, ch := range input {
		switch ch {
		case '"', '\'':
			if !inQuote {
				inQuote = true
				quoteChar = ch
				if current.Len() > 0 {
					args = append(args, current.String())
					current.Reset()
				}
			} else if ch == quoteChar {
				inQuote = false
				args = append(args, current.String())
				current.Reset()
			} else {
				current.WriteRune(ch)
			}
		case ' ', '\t':
			if inQuote {
				current.WriteRune(ch)
			} else if current.Len() > 0 {
				args = append(args, current.String())
				current.Reset()
			}
		default:
			current.WriteRune(ch)
		}
	}

	if current.Len() > 0 {
		args = append(args, current.String())
	}

	return args
}

// printFilesystemResult renders the result of an ls/search command.
func (c *CLI) printFilesystemResult(output io.Writer, result *contextengine.Result, cmdType contextengine.CommandType, format OutputFormat, limit int) error {
	if result == nil {
		return nil
	}

	switch cmdType {
	case contextengine.CommandList:
		if len(result.Nodes) == 0 {
			fmt.Fprintln(output, "(empty)")
			return nil
		}
		displayCount := len(result.Nodes)
		if limit > 0 && displayCount > limit {
			displayCount = limit
		}
		if format == OutputFormatPlain {
			for i := 0; i < displayCount; i++ {
				node := result.Nodes[i]
				fmt.Fprintf(output, "%s %s %s %s\n", node.Name, node.Type, node.Path, node.CreatedAt.Format("2006-01-02 15:04"))
			}
		} else {
			fmt.Fprintf(output, "%-30s %-12s %-50s %-20s\n", "NAME", "TYPE", "PATH", "CREATED")
			fmt.Fprintln(output, strings.Repeat("-", 112))
			for i := 0; i < displayCount; i++ {
				node := result.Nodes[i]
				created := node.CreatedAt.Format("2006-01-02 15:04")
				if node.CreatedAt.IsZero() {
					created = "-"
				}
				displayPath := strings.TrimPrefix(node.Path, "/")
				fmt.Fprintf(output, "%-30s %-12s %-50s %-20s\n", node.Name, node.Type, displayPath, created)
			}
		}
		if limit > 0 && result.Total > limit {
			fmt.Fprintf(output, "\n... and %d more (use -n to show more)\n", result.Total-limit)
		}
		fmt.Fprintf(output, "Total: %d\n", result.Total)
	case contextengine.CommandSearch:
		if len(result.Nodes) == 0 {
			if format == OutputFormatJSON {
				fmt.Fprintln(output, "[]")
			} else {
				fmt.Fprintln(output, "No results found")
			}
			return nil
		}
		type searchResult struct {
			Content string  `json:"content"`
			Path    string  `json:"path"`
			Score   float64 `json:"score,omitempty"`
		}
		results := make([]searchResult, 0, len(result.Nodes))
		for _, node := range result.Nodes {
			content := node.Name
			if content == "" {
				content = "(empty)"
			}
			displayPath := strings.TrimPrefix(node.Path, "/")
			var score float64
			if s, ok := node.Metadata["similarity"].(float64); ok {
				score = s
			} else if s, ok := node.Metadata["_score"].(float64); ok {
				score = s
			}
			results = append(results, searchResult{
				Content: content,
				Path:    displayPath,
				Score:   score,
			})
		}
		if format == OutputFormatJSON {
			jsonData, err := json.MarshalIndent(results, "", "  ")
			if err != nil {
				return fmt.Errorf("marshal filesystem results: %w", err)
			}
			fmt.Fprintln(output, string(jsonData))
		} else if format == OutputFormatPlain {
			fmt.Fprintf(output, "%-70s  %-50s  %-10s\n", "CONTENT", "PATH", "SCORE")
			for i, sr := range results {
				content := strings.Join(strings.Fields(sr.Content), " ")
				if len(content) > 70 {
					content = content[:67] + "..."
				}
				displayPath := sr.Path
				if len(displayPath) > 50 {
					displayPath = displayPath[:47] + "..."
				}
				scoreStr := "-"
				if sr.Score > 0 {
					scoreStr = fmt.Sprintf("%.4f", sr.Score)
				}
				fmt.Fprintf(output, "%-70s  %-50s  %-10s\n", content, displayPath, scoreStr)
				if i >= 99 {
					fmt.Fprintf(output, "\n... and %d more results\n", result.Total-i-1)
					break
				}
			}
			fmt.Fprintf(output, "\nTotal: %d\n", result.Total)
		} else {
			col1Width, col2Width, col3Width := 70, 50, 10
			sep := "+" + strings.Repeat("-", col1Width+2) + "+" + strings.Repeat("-", col2Width+2) + "+" + strings.Repeat("-", col3Width+2) + "+"
			fmt.Fprintln(output, sep)
			fmt.Fprintf(output, "| %-70s | %-50s | %-10s |\n", "CONTENT", "PATH", "SCORE")
			fmt.Fprintln(output, sep)
			for i, sr := range results {
				content := strings.Join(strings.Fields(sr.Content), " ")
				if len(content) > 70 {
					content = content[:67] + "..."
				}
				displayPath := sr.Path
				if len(displayPath) > 50 {
					displayPath = displayPath[:47] + "..."
				}
				scoreStr := "-"
				if sr.Score > 0 {
					scoreStr = fmt.Sprintf("%.4f", sr.Score)
				}
				fmt.Fprintf(output, "| %-70s | %-50s | %-10s |\n", content, displayPath, scoreStr)
				if i >= 99 {
					fmt.Fprintf(output, "\n... and %d more results\n", result.Total-i-1)
					break
				}
			}
			fmt.Fprintln(output, sep)
			fmt.Fprintf(output, "Total: %d\n", result.Total)
		}
	}
	return nil
}

// printSkillSearchResults prints skill search results with full details
func (c *CLI) printSkillSearchResults(output io.Writer, result *contextengine.Result, format OutputFormat) error {
	if result == nil || len(result.Nodes) == 0 {
		if format == OutputFormatJSON {
			fmt.Fprintln(output, "[]")
		} else {
			fmt.Fprintln(output, "No skills found")
		}
		return nil
	}

	// Skill search result structure
	type skillSearchResult struct {
		SkillID     string  `json:"skill_id"`
		Name        string  `json:"name"`
		Description string  `json:"description"`
		Tags        string  `json:"tags"`
		Score       float64 `json:"score"`
		BM25Score   float64 `json:"bm25_score"`
		VectorScore float64 `json:"vector_score"`
	}

	results := make([]skillSearchResult, 0, len(result.Nodes))
	for _, node := range result.Nodes {
		// Extract metadata
		skillID := ""
		if id, ok := node.Metadata["skill_id"].(string); ok {
			skillID = id
		}
		description := ""
		if desc, ok := node.Metadata["description"].(string); ok {
			description = desc
		}
		tags := ""
		if t, ok := node.Metadata["tags"].([]string); ok {
			tags = strings.Join(t, ", ")
		}
		var score, bm25Score, vectorScore float64
		if s, ok := node.Metadata["score"].(float64); ok {
			score = s
		}
		if b, ok := node.Metadata["bm25_score"].(float64); ok {
			bm25Score = b
		}
		if v, ok := node.Metadata["vector_score"].(float64); ok {
			vectorScore = v
		}

		results = append(results, skillSearchResult{
			SkillID:     skillID,
			Name:        node.Name,
			Description: description,
			Tags:        tags,
			Score:       score,
			BM25Score:   bm25Score,
			VectorScore: vectorScore,
		})
	}

	if format == OutputFormatJSON {
		jsonData, err := json.MarshalIndent(results, "", "  ")
		if err != nil {
			return fmt.Errorf("marshal skill search results: %w", err)
		}
		fmt.Fprintln(output, string(jsonData))
	} else if format == OutputFormatPlain {
		fmt.Fprintf(output, "Found %d skill(s):\n", len(results))
		for _, sr := range results {
			fmt.Fprintf(output, "\nName: %s\n", sr.Name)
			fmt.Fprintf(output, "Skill ID: %s\n", sr.SkillID)
			fmt.Fprintf(output, "Description: %s\n", sr.Description)
			fmt.Fprintf(output, "Tags: %s\n", sr.Tags)
			fmt.Fprintf(output, "Score: %.6f (BM25: %.6f, Vector: %.6f)\n", sr.Score, sr.BM25Score, sr.VectorScore)
		}
	} else {
		// Table format
		fmt.Fprintf(output, "Found %d skill(s):\n", len(results))
		fmt.Fprintln(output)
		for _, sr := range results {
			fmt.Fprintf(output, "Name:        %s\n", sr.Name)
			fmt.Fprintf(output, "Skill ID:    %s\n", sr.SkillID)
			fmt.Fprintf(output, "Description: %s\n", sr.Description)
			fmt.Fprintf(output, "Tags:        %s\n", sr.Tags)
			fmt.Fprintf(output, "Score:       %.6f (BM25: %.6f, Vector: %.6f)\n", sr.Score, sr.BM25Score, sr.VectorScore)
			fmt.Fprintln(output)
		}
	}
	return nil
}

// isBinaryContent reports whether content looks binary (has null bytes or is
// not valid UTF-8), in which case cat refuses to print it.
func isBinaryContent(content []byte) bool {
	for _, b := range content {
		if b == 0 {
			return true
		}
	}
	return !utf8.Valid(content)
}

// SearchCommandOptions holds parsed `search` options.
type SearchCommandOptions struct {
	Query     string
	TopK      int
	Threshold float64
	Dirs      []string
}

// ListCommandOptions holds parsed `ls` options.
type ListCommandOptions struct {
	Path  string
	Limit int
}

// parseSearchCommandArgs accepts positional query/path and explicit flags.
// A nil result with nil error requests help.
func parseSearchCommandArgs(args []string) (*SearchCommandOptions, error) {
	opts := &SearchCommandOptions{
		TopK:      10,
		Threshold: 0.2,
		Dirs:      []string{},
	}

	for _, arg := range args {
		if arg == "-h" || arg == "--help" {
			return nil, nil
		}
	}

	i := 0
	for i < len(args) {
		arg := args[i]
		switch arg {
		case "-d", "--dir":
			if i+1 >= len(args) {
				return nil, fmt.Errorf("missing value for %s flag", arg)
			}
			opts.Dirs = append(opts.Dirs, args[i+1])
			i += 2
		case "-q", "--query":
			if i+1 >= len(args) {
				return nil, fmt.Errorf("missing value for %s flag", arg)
			}
			opts.Query = args[i+1]
			i += 2
		case "-n", "--number", "-k", "--top-k":
			if i+1 >= len(args) {
				return nil, fmt.Errorf("missing value for %s flag", arg)
			}
			topK, err := strconv.Atoi(args[i+1])
			if err != nil || topK < 1 {
				return nil, fmt.Errorf("%s requires a positive integer", arg)
			}
			opts.TopK = topK
			i += 2
		case "-t", "--threshold":
			if i+1 >= len(args) {
				return nil, fmt.Errorf("missing value for %s flag", arg)
			}
			threshold, err := strconv.ParseFloat(args[i+1], 64)
			if err != nil {
				return nil, fmt.Errorf("invalid threshold value: %s", args[i+1])
			}
			opts.Threshold = threshold
			i += 2
		default:
			if strings.HasPrefix(arg, "-") {
				return nil, fmt.Errorf("unknown flag: %s", arg)
			}
			if opts.Query == "" {
				opts.Query = arg
			} else if len(opts.Dirs) == 0 {
				opts.Dirs = append(opts.Dirs, arg)
			} else {
				return nil, fmt.Errorf("search accepts one positional path, use repeated -d flags for multiple datasets")
			}
			i++
		}
	}

	if opts.Query == "" {
		return nil, fmt.Errorf("query is required")
	}
	if len(opts.Dirs) == 0 {
		opts.Dirs = []string{"datasets"}
	}

	return opts, nil
}

// printListHelp prints help for the ls command.
func printListHelp(output io.Writer) {
	fmt.Fprintln(output, `List command usage: ls [path] [options]

List contents of a path in the context filesystem.

Arguments:
  [path]                 Path to list (default: root - all providers and folders)
                         Examples: datasets, datasets/kb1, myfolder

Options:
  -n, --limit <number>   Maximum number of items to display (default: 10)
  -h, --help             Show this help message

Examples:
  ls                          # List root (providers and file_manager folders)
  ls datasets                 # List all datasets
  ls datasets/kb1             # List documents in dataset kb1
  ls -n 5                     # List 5 items at root`)
}

// parseListCommandArgs parses: ls [path] [-n limit]
// A nil result with nil error requests help.
func parseListCommandArgs(args []string) (*ListCommandOptions, error) {
	opts := &ListCommandOptions{
		Path:  "", // empty path lists the root (providers and file_manager folders)
		Limit: 10,
	}

	for _, arg := range args {
		if arg == "-h" || arg == "--help" {
			return nil, nil
		}
	}

	i := 0
	for i < len(args) {
		arg := args[i]
		switch arg {
		case "-n", "--limit":
			if i+1 >= len(args) {
				return nil, fmt.Errorf("missing value for %s flag", arg)
			}
			limit, err := strconv.Atoi(args[i+1])
			if err != nil {
				return nil, fmt.Errorf("invalid limit value: %s", args[i+1])
			}
			opts.Limit = limit
			i += 2
		default:
			if !strings.HasPrefix(arg, "-") {
				opts.Path = arg
			} else {
				return nil, fmt.Errorf("unknown flag: %s", arg)
			}
			i++
		}
	}

	return opts, nil
}

// looksLikeFilesystem detects the filesystem command grammar.
// Notes:
//   - "list" is intentionally excluded so that "LIST DATASETS" stays SQL.
//   - "search" collides with the SQL command `SEARCH '...' ON DATASETS '...'`;
//     it is routed to SQL when that `ON DATASETS` clause is present, otherwise uses the filesystem grammar.
func looksLikeFilesystem(input string) bool {
	fields := strings.Fields(strings.TrimSpace(input))
	if len(fields) == 0 {
		return false
	}
	switch strings.ToLower(fields[0]) {
	case "ls", "cat":
		return true
	case "search":
		return !strings.Contains(strings.ToUpper(input), " ON DATASETS")
	}
	return isSkillCommand(fields[0])
}
