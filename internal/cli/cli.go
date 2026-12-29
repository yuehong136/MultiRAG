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
	"multirag/internal/common"

	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"strconv"
	"strings"

	"github.com/peterh/liner"
	"golang.org/x/term"
	"gopkg.in/yaml.v3"

	"multirag/internal/cli/contextengine"
)

// HistoryFile returns the path to the history file
func HistoryFile() string {
	if path := common.GetEnv(common.EnvMultiRAGCLIHistory); path != "" {
		return path
	}
	return common.GetEnv(common.EnvHome) + "/" + historyFileName
}

const historyFileName = ".multirag_cli_history"

// configFileName is the default connection config read from the current directory.
const configFileName = "multirag.yml"

// OutputFormat represents the output format type
type OutputFormat string

const (
	OutputFormatTable OutputFormat = "table" // Table format with borders
	OutputFormatPlain OutputFormat = "plain" // Plain text, space-separated (no borders)
	OutputFormatJSON  OutputFormat = "json"  // JSON format
)

// validateOutputFormat reports whether format is one of the supported formats.
func validateOutputFormat(format string) error {
	switch OutputFormat(format) {
	case OutputFormatTable, OutputFormatPlain, OutputFormatJSON:
		return nil
	default:
		return fmt.Errorf("invalid output format: %s (expected table, plain or json)", format)
	}
}

// ConfigFile represents the multirag.yml connection config file structure.
type ConfigFile struct {
	Host          string                   `yaml:"host"`
	APIKey        string                   `yaml:"api_key"`
	UserName      string                   `yaml:"user_name"`
	Password      string                   `yaml:"password"`
	PublicKeyFile string                   `yaml:"key_file,omitempty"`
	APIServers    map[string]*ServerConfig `yaml:"api_servers,omitempty"`
	AdminServer   *ServerConfig            `yaml:"admin_server,omitempty"`
}

// ConnectionArgs holds the parsed command line / config-file connection options.
type ConnectionArgs struct {
	Host         string
	Port         int
	Password     string
	APIKey       string
	KeyFile      string
	UserName     string
	Command      string   // single command to run non-interactively (empty -> REPL)
	CommandArgs  []string // filesystem arguments already split by the shell
	IsSQLMode    bool     // true -> SQL parser; false -> Context Engine command
	OutputFormat string
	ShowHelp     bool
	AdminMode    bool
	Config       *ConfigFile
}

// LoadDefaultConfigFile reads multirag.yml from the current directory if present.
// It returns (nil, nil) when the file does not exist.
func LoadDefaultConfigFile() (*ConfigFile, error) {
	data, err := os.ReadFile(configFileName)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}

	return decodeConnectionConfig(data)
}

// LoadConfigFileFromPath reads a connection config file from the given path.
func LoadConfigFileFromPath(path string) (*ConfigFile, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("failed to read config file %s: %v", path, err)
	}

	return decodeConnectionConfig(data)
}

// parseHostPort splits a "host:port" string into its host and port parts.
func parseHostPort(hostPort string) (string, int, error) {
	if hostPort == "" {
		return "", -1, nil
	}

	return validatedServerAddress(hostPort)
}

// ParseConnectionArgs parses CLI connection options with priority
// command line > config file > defaults. Authentication is either an API key
// (-t/--token) or username/password (-u/--user, -p/--password); the two are
// mutually exclusive. Admin mode reads only admin_server from an explicitly supplied config file.
func ParseConnectionArgs(args []string) (*ConnectionArgs, error) {
	// First pass: help, config file path and admin mode. Once a command word
	// (non-flag arg) appears, stop treating "--help" as global help so that a
	// subcommand like "search --help" handles its own help.
	var configFilePath, hostOverride string
	var adminMode bool
	foundCommand := false
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if !strings.HasPrefix(arg, "-") {
			foundCommand = true
			continue
		}
		switch {
		case !foundCommand && (arg == "--help" || arg == "-help"):
			return &ConnectionArgs{ShowHelp: true}, nil
		case (arg == "-f" || arg == "--config") && i+1 < len(args):
			configFilePath = args[i+1]
			i++
		case arg == "--admin" || arg == "-admin":
			adminMode = true
		case !foundCommand && (arg == "-h" || arg == "--host" || arg == "-k" || arg == "--key" || arg == "-t" || arg == "--token" || arg == "-u" || arg == "--user" || arg == "-p" || arg == "--password") || arg == "-o" || arg == "--output":
			if i+1 >= len(args) {
				return nil, fmt.Errorf("missing flag value")
			}
			if arg == "-h" || arg == "--host" {
				hostOverride = args[i+1]
			}
			i++
		}
	}

	result := &ConnectionArgs{AdminMode: adminMode}

	// Apply config first. Admin mode reads only its explicit admin_server block.
	if !adminMode || configFilePath != "" {
		var config *ConfigFile
		var err error
		if configFilePath != "" {
			config, err = LoadConfigFileFromPath(configFilePath)
		} else {
			config, err = LoadDefaultConfigFile()
		}
		if err != nil {
			return nil, err
		}
		if config != nil {
			result.Config = config
			if adminMode {
				config = configForAdmin(config)
			}
			if config.Host != "" {
				h, port, err := parseHostPort(config.Host)
				if err != nil {
					return nil, fmt.Errorf("invalid host in config file: %v", err)
				}
				result.Host = h
				result.Port = port
			}
			// An endpoint override must not forward a saved profile's credentials.
			configuredHost := config.Host
			if configuredHost == "" {
				configuredHost = "127.0.0.1:9380"
				if adminMode {
					configuredHost = "127.0.0.1:9381"
				}
			}
			if hostOverride == "" || hostOverride == configuredHost {
				result.UserName = config.UserName
				result.Password = config.Password
				result.APIKey = config.APIKey
			} else if adminMode && result.Config.AdminServer != nil {
				result.Config.AdminServer = nil
			} else if !adminMode {
				result.Config.PublicKeyFile = ""
			}
		}
	}

	// Override with command line flags (higher priority). Both short and long
	// forms are supported.
	var outputFormat string
	var nonFlagArgs []string
	cmdStarted := false
	for i := 0; i < len(args); i++ {
		arg := args[i]
		// Once the command word is reached, the rest belongs to the subcommand
		// (including its own flags like -d/-q/-k/-t/-n).
		if cmdStarted && arg != "-o" && arg != "--output" && arg != "--admin" && arg != "-admin" && arg != "-f" && arg != "--config" {
			nonFlagArgs = append(nonFlagArgs, arg)
			continue
		}
		if arg == "-h" || arg == "--host" || arg == "-k" || arg == "--key" || arg == "-t" || arg == "--token" || arg == "-u" || arg == "--user" || arg == "-p" || arg == "--password" || arg == "-f" || arg == "--config" {
			if i+1 >= len(args) || strings.HasPrefix(args[i+1], "-") {
				return nil, fmt.Errorf("missing flag value")
			}
		}
		switch arg {
		case "-h", "--host":
			if i+1 < len(args) && !strings.HasPrefix(args[i+1], "-") {
				h, port, err := parseHostPort(args[i+1])
				if err != nil {
					return nil, fmt.Errorf("invalid host format: %v", err)
				}
				result.Host = h
				result.Port = port
				i++
			}
		case "-k", "--key":
			if strings.TrimSpace(args[i+1]) == "" {
				return nil, fmt.Errorf("missing public key file")
			}
			result.KeyFile = args[i+1]
			i++
		case "-t", "--token":
			if i+1 < len(args) && !strings.HasPrefix(args[i+1], "-") {
				result.APIKey = args[i+1]
				i++
			}
		case "-u", "--user":
			if i+1 < len(args) && !strings.HasPrefix(args[i+1], "-") {
				result.UserName = args[i+1]
				i++
			}
		case "-p", "--password":
			if i+1 < len(args) && !strings.HasPrefix(args[i+1], "-") {
				result.Password = args[i+1]
				i++
			}
		case "-o", "--output":
			if i+1 >= len(args) {
				return nil, fmt.Errorf("missing output format")
			}
			if i+1 < len(args) {
				outputFormat = args[i+1]
				i++
			}
		case "-f", "--config":
			// Config file path already parsed above.
			if i+1 < len(args) {
				i++
			}
		case "--admin", "-admin":
			result.AdminMode = true
		case "--help", "-help":
			continue
		default:
			// Non-flag argument (command word). Everything after it belongs to
			// the command/subcommand.
			if !strings.HasPrefix(arg, "-") {
				nonFlagArgs = append(nonFlagArgs, arg)
				cmdStarted = true
			}
		}
	}

	if outputFormat != "" {
		if err := validateOutputFormat(outputFormat); err != nil {
			return nil, err
		}
		result.OutputFormat = outputFormat
	}

	// Defaults. Ports are MultiRAG's actual listeners: 9381 (admin) / 9380 (user).
	if result.Host == "" {
		result.Host = "127.0.0.1"
	}
	if result.Port == -1 || result.Port == 0 {
		if result.AdminMode {
			result.Port = 9381
		} else {
			result.Port = 9380
		}
	}

	if result.UserName == "" && result.Password != "" {
		return nil, fmt.Errorf("username (-u/--user) is required when using a password (-p/--password)")
	}

	if result.AdminMode {
		// Admin uses the superuser login; API keys do not apply.
		result.APIKey = ""
		if result.UserName == "" {
			result.UserName = "admin@multirag.com"
			result.Password = ""
		}
	} else {
		// User mode: API key and username/password are mutually exclusive.
		hasToken := result.APIKey != ""
		hasUserPass := result.UserName != "" || result.Password != ""
		if hasToken && hasUserPass {
			return nil, fmt.Errorf("cannot use both API key (-t/--token) and username/password (-u/--user, -p/--password); use one authentication method")
		}
	}

	// Single command to run non-interactively. Decide between SQL mode and
	// Context Engine mode based on the leading word.
	if len(nonFlagArgs) > 0 {
		if looksLikeFilesystem(strings.Join(nonFlagArgs, " ")) {
			// Context Engine command (ls/search/cat): keep the args split so the
			// subcommand flag parser (-d/-q/-k/-t/-n) sees them, and do not append
			// a trailing semicolon.
			result.IsSQLMode = false
			if len(nonFlagArgs) > 1 {
				result.CommandArgs = nonFlagArgs
			}
			result.Command = strings.Join(nonFlagArgs, " ")
		} else {
			// SQL command. Our parser expects a trailing semicolon.
			result.IsSQLMode = true
			cmd := strings.Join(nonFlagArgs, " ")
			if !strings.HasSuffix(strings.TrimSpace(cmd), ";") {
				cmd += ";"
			}
			result.Command = cmd
		}
	}

	return result, nil
}

// PrintUsage prints the CLI usage information.
func PrintUsage() {
	fmt.Print(`MultiRAG CLI Client

Usage: multirag-cli [options] [command]

Options:
  -h, --host string      MultiRAG service address (host:port, default "127.0.0.1:9380")
  -k, --key file         RSA public key for the initial server (before command)
  -t, --token string     API key for authentication
  -u, --user string      Username for authentication
  -p, --password string  Password for authentication
  -o, --output string    Output format: table (default), plain or json
  -f, --config string    Path to config file (YAML format)
  --admin, -admin        Run in admin mode
  -o/--output and --admin also work after the command.
  --help                 Show this help message
  --version              Show the CLI release tag and source commit

Mode:
  --admin, -admin        Run in admin mode (prompt: MultiRAG(admin)>)
  Default is user mode (prompt: MultiRAG(user)>).

Authentication:
  You can authenticate using either:
    1. API key: -t or --token
    2. Username and password: -u/--user and -p/--password
  Note: these two methods are mutually exclusive.

Configuration File:
  The CLI automatically reads multirag.yml from the current directory if it exists.
  Use -f or --config to specify a custom config file path.
  Command line options override config file values.
  Admin mode reads only admin_server from an explicitly supplied config file.

  Config file format:
    host: 127.0.0.1:9380
    api_key: your-api-token
    key_file: path/to/public.pem
    user_name: your-username
    password: your-password

  Note: api_key and user_name/password are mutually exclusive in the config file.

Commands:
  SQL commands like: LOGIN USER 'email'; LIST USERS; etc.
  Context Engine commands: ls datasets, search "AI" datasets/test -n 20, cat path
  If no command is provided, the CLI runs in interactive mode.

Examples:
  multirag-cli -f private.yml "RETRIEVE 'AI' ON DATASETS 'test' WITH top_k 20;"
  multirag-cli -f private.yml search "AI" datasets/test -n 20
  multirag-cli search --help
`)
}

// CLI represents the command line interface
type CLI struct {
	client            *MultiRAGClient
	contextEngine     *contextengine.Engine
	prompt            string
	running           bool
	line              *liner.State
	outputFormat      OutputFormat
	args              *ConnectionArgs
	apiServers        map[string]*MultiRAGClient
	serverConfigs     map[string]*ServerConfig
	AdminServerClient *HTTPClient
	adminConfig       *ServerConfig
	activeAPI         string
	lastAPI           string // target for the local backslash-user command while in admin mode
}

// NewCLIWithArgs creates a new CLI instance, applying the given connection
// arguments when provided. A nil args is treated as "interactive, user mode,
// defaults".
func NewCLIWithArgs(args *ConnectionArgs) (*CLI, error) {
	// Create liner first
	line := liner.NewLiner()

	// Determine server type from the --admin flag; default to user mode.
	serverType := "user"
	if args != nil && args.AdminMode {
		serverType = "admin"
	}

	// Create client with password prompt using liner
	client := NewMultiRAGClient(serverType)
	client.PasswordPrompt = line.PasswordPrompt

	// Apply connection arguments when provided. NewMultiRAGClient already set the
	// default port for the mode, so only override when explicitly given.
	if args != nil {
		if args.Host != "" {
			client.HTTPClient.Host = args.Host
		}
		if args.Port > 0 {
			client.HTTPClient.Port = args.Port
		}
		if args.APIKey != "" {
			client.HTTPClient.APIKey = args.APIKey
		}
	}

	prompt := "MultiRAG(user)> "
	if serverType == "admin" {
		prompt = "MultiRAG(admin)> "
	}

	registry := &CLI{client: client, args: args, line: line}
	if err := registry.initServers(); err != nil {
		line.Close()
		return nil, err
	}
	client = registry.client
	// Auto-login when both username and password are supplied (and no API key).
	// This makes single-command mode (and config-file credentials) authenticated
	// without an interactive prompt. The "username without password" case is still
	// handled by Run() -> verifyPassword().
	if args != nil && args.UserName != "" && args.Password != "" && args.APIKey == "" {
		if err := client.LoginUserInteractive(args.UserName, args.Password); err != nil {
			line.Close()
			return nil, fmt.Errorf("auto-login failed: %w", err)
		}
	}

	outputFormat := OutputFormatTable
	if args != nil && args.OutputFormat != "" {
		outputFormat = OutputFormat(args.OutputFormat)
	}
	client.OutputFormat = outputFormat

	// Build the Context Engine and register its providers. They issue requests
	// through the CLI's HTTP client (auto auth) using existing RESTful APIs.
	engine := contextengine.NewEngine()
	engine.RegisterProvider(contextengine.NewDatasetProvider(&httpClientAdapter{client: client.HTTPClient}))
	engine.RegisterProvider(contextengine.NewFileProvider(&httpClientAdapter{client: client.HTTPClient}))
	engine.RegisterProvider(contextengine.NewSkillProvider(&skillCoreClient{client: client.HTTPClient, ctx: context.Background()}))

	registry.prompt = prompt
	registry.contextEngine = engine
	registry.outputFormat = outputFormat
	return registry, nil
}

// sanitizeCLIError removes single-quoted values interpolated into CLI errors.
// Keep an unmatched quote, which may just be part of a word.
func sanitizeCLIError(err error) string {
	if err == nil {
		return ""
	}
	var fileErr *os.PathError
	if errors.As(err, &fileErr) {
		return "local file operation failed"
	}
	isWordLetter := func(b byte) bool { return b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' }
	remaining := err.Error()
	var out strings.Builder
	for {
		left := strings.IndexByte(remaining, '\'')
		// Apostrophes within a word must not consume a later opening quote.
		if left > 0 && left+1 < len(remaining) && isWordLetter(remaining[left-1]) && isWordLetter(remaining[left+1]) {
			out.WriteString(remaining[:left+1])
			remaining = remaining[left+1:]
			continue
		}
		if left < 0 {
			break
		}
		right := strings.IndexByte(remaining[left+1:], '\'')
		if right < 0 {
			break
		}
		head := strings.TrimRight(remaining[:left], " ")
		if head != "" {
			out.WriteString(head)
			out.WriteByte(' ')
		}
		remaining = strings.TrimLeft(remaining[left+right+2:], " ")
	}
	out.WriteString(remaining)
	if safe := strings.TrimSpace(out.String()); safe != "" {
		return safe
	}
	return "command failed"
}

// Run starts the interactive CLI
func (c *CLI) Run() error {
	// When a username was given without a password (admin mode defaults a
	// username, or -u without -p), prompt for the password and verify before
	// entering the REPL.
	if c.args != nil && c.args.UserName != "" && c.args.Password == "" && c.args.APIKey == "" {
		if err := c.verifyPassword(); err != nil {
			return err
		}
	}

	c.running = true

	// Load history from file
	histFile := HistoryFile()
	if f, err := os.Open(histFile); err == nil {
		c.line.ReadHistory(f)
		f.Close()
	}

	// Save history on exit
	defer func() {
		c.saveHistory(histFile)
		c.Cleanup()
	}()

	fmt.Println("Welcome to MultiRAG CLI")
	fmt.Println("Type \\? for help, \\q to quit")
	fmt.Println()

	for c.running {
		input, err := c.line.Prompt(c.prompt)
		if err != nil {
			fmt.Printf("Error reading input: %v\n", err)
			continue
		}

		input = strings.TrimSpace(input)

		if input == "" {
			continue
		}

		c.appendHistory(input)

		if err := c.execute(input); err != nil {
			fmt.Printf("multirag-cli error: %s\n", sanitizeCLIError(err))
		}
	}

	return nil
}

// credentialInput also recognizes incomplete CHECK PROVIDER commands, before
// parsing can report an error containing a credential token.
func credentialInput(input string) bool {
	if strings.ContainsRune(input, 0) {
		return true
	}
	lexer := NewLexer(input)
	previous := TokenEOF
	for token := lexer.NextToken(); token.Type != TokenEOF; token = lexer.NextToken() {
		if previous == TokenSet && token.Type == TokenVar || previous == TokenCreate && token.Type == TokenUser || token.Type == TokenToken || token.Type == TokenPassword || token.Type == TokenKey || (previous == TokenCheck || previous == TokenAdd || previous == TokenCreate || previous == TokenAlter) && token.Type == TokenProvider {
			return true
		}
		previous = token.Type
	}
	return false
}

func (c *CLI) appendHistory(input string) {
	if !strings.HasPrefix(input, "\\") && !credentialInput(input) {
		c.line.AppendHistory(input)
	}
}

func (c *CLI) saveHistory(path string) {
	if f, err := os.Create(path); err == nil {
		c.line.WriteHistory(f)
		f.Close()
	}
}

func (c *CLI) execute(input string) (executeErr error) {
	if credentialInput(input) {
		defer func() {
			if executeErr != nil && !errors.Is(executeErr, errDuplicateModelTokenLimit) {
				var safeAuth *authError
				if errors.As(executeErr, &safeAuth) {
					executeErr = safeAuth
				} else {
					executeErr = fmt.Errorf("credential command failed; check syntax, authentication and provider configuration")
				}
			}
		}()
	}
	input = strings.TrimSpace(input)
	if input == "" {
		return nil
	}
	p := NewParser(input)
	cmd, err := p.Parse(c.client.ServerType == "admin")
	if err != nil {
		return err
	}
	if cmd == nil {
		return nil
	}
	if cmd.Type == "meta" {
		return c.handleMetaCommand(cmd)
	}
	result, err := c.ExecuteCommand(cmd)
	if result != nil {
		result.SetOutputFormat(c.outputFormat)
		result.PrintOut()
	}
	return err
}

// printSearchHelp prints help for the search command.
func printSearchHelp() {
	fmt.Println(searchHelp)
}

const searchHelp = `Search command usage: search <query> [path] [-n number]
                      search -q <query> [options]

Search one path (default: datasets). Repeat -d with full dataset paths
to select several datasets. Use SQL for WITH options.

Options:
  -n, --number <num>     Positive limit (default: 10, first page size for files)
  -d, --dir <path>       Directory to search in (repeatable, e.g. -d datasets/kb1)
  -q, --query <query>    Search query (required)
  -k, --top-k <number>   Number of top results to return (default: 10)
  -t, --threshold <num>  Dataset similarity threshold (0 < value <= 1, default: 0.2)
  -h, --help             Show this help message

Use -o json to request JSON output.

Examples:
  search "AI" datasets/kb1 -n 20
  search -d datasets/kb1 -d datasets/kb2 -q "neural networks"
  search -q "data mining"
  search -q "RAG" -k 20 -t 0.5

SQL dataset search (end interactive statements with a semicolon):
  RETRIEVE 'query' ON DATASETS 'kb1, kb2' WITH top_k 20 similarity_threshold 0.0;
  SEARCH 'query' ON DATASETS 'kb1' 'kb2' WITH top_k 20 similarity_threshold 0.0;
  WITH options are space-separated:
    page and page_size (alias size) >= 1, top_k 1..2048 (Go API also accepts 0)
    similarity_threshold <number>, vector_similarity_weight <number> (0..1)
    keyword true|false, use_kg true|false
    doc_ids ['id', ...], cross_languages ['Chinese', ...] (empty [] preserved)
    tenant_rerank_id <positive integer or quoted registered ID>, rerank_id 'model selector' (choose one)
    meta_data_filter '{...}', search_id 'saved search ID'
  DOC_IDS [] returns no chunks. Omit DOC_IDS to leave the document scope unrestricted.
  Saved-search and knowledge-graph combinations follow the server contract.`

func (c *CLI) canChangeEndpoint() bool {
	h := c.client.HTTPClient
	profile := c.serverConfigs[c.activeAPI]
	if c.client.ServerType == "admin" {
		profile = c.adminConfig
	}
	return h.LoginToken == "" && h.APIKey == "" && c.client.PublicKeyFile == "" && (profile == nil || (profile.UserName == "" && profile.Password == ""))
}

func (c *CLI) handleMetaCommand(cmd *Command) error {
	command := cmd.Params["command"].(string)
	args, _ := cmd.Params["args"].([]string)

	switch command {
	case "q", "quit", "exit":
		fmt.Println("Goodbye!")
		c.running = false
	case "?", "h", "help":
		c.printHelp()
	case "c", "clear":
		// Clear screen (simple approach)
		fmt.Print("\033[H\033[2J")
	case "admin":
		return c.selectMode("admin")
	case "user":
		return c.selectMode("user")
	case "host":
		if len(args) == 0 {
			fmt.Printf("Current host: %s\n", c.client.HTTPClient.Host)
		} else {
			if c.client.HTTPClient.Host != args[0] && !c.canChangeEndpoint() {
				return fmt.Errorf("switch server profiles to change an authenticated endpoint")
			}
			c.client.HTTPClient.Host = args[0]
			fmt.Printf("Host set to: %s\n", args[0])
		}
	case "port":
		if len(args) == 0 {
			fmt.Printf("Current port: %d\n", c.client.HTTPClient.Port)
		} else {
			port, err := strconv.Atoi(args[0])
			if err != nil {
				return fmt.Errorf("invalid port number: %s", args[0])
			}
			if port < 1 || port > 65535 {
				return fmt.Errorf("port must be between 1 and 65535")
			}
			if c.client.HTTPClient.Port != port && !c.canChangeEndpoint() {
				return fmt.Errorf("switch server profiles to change an authenticated endpoint")
			}
			c.client.HTTPClient.Port = port
			fmt.Printf("Port set to: %d\n", port)
		}
	case "status":
		fmt.Printf("Server: %s:%d (mode: %s)\n", c.client.HTTPClient.Host, c.client.HTTPClient.Port, c.client.ServerType)
	case "format", "f":
		if len(args) == 0 {
			fmt.Printf("Current output format: %s\n", c.outputFormat)
		} else {
			switch strings.ToLower(args[0]) {
			case "table":
				c.outputFormat = OutputFormatTable
			case "plain":
				c.outputFormat = OutputFormatPlain
			case "json":
				c.outputFormat = OutputFormatJSON
			default:
				return fmt.Errorf("invalid output format: %s (expected table, plain or json)", args[0])
			}
			fmt.Printf("Output format set to: %s\n", c.outputFormat)
		}
	default:
		return fmt.Errorf("unknown meta command: \\%s", command)
	}
	return nil
}

func (c *CLI) printHelp() {
	help := `
MultiRAG CLI Help
================

Meta Commands:
  \admin        - Switch to ADMIN mode (port 9381)
  \user         - Switch to USER mode (port 9380)
  \host [ip]    - Show or set server host (default: 127.0.0.1)
  \port [num]   - Show or set server port (default: 9380 for user, 9381 for admin)
  \format [fmt] - Show or set output format: table (default), plain, json
  \status       - Show current connection status
  \? or \h      - Show this help
  \q or \quit   - Exit CLI
  \c or \clear  - Clear screen

Local Connection Commands (either mode):
  ADD API 'name' HOST 'host:port';
  DELETE API 'name'; / LIST API SERVER; / SHOW API SERVER 'name';
  ADD ADMIN HOST 'host:port'; / DELETE ADMIN; / SHOW ADMIN SERVER;
  USE API 'name'; / USE ADMIN;
  SHOW CURRENT; / SAVE CONFIG AS 'private-file.yml';

SQL Commands (User Mode):
  LOGIN USER 'email';                                    - Login as user
  LOGOUT;                                                - End the current session
  REGISTER USER 'name' AS 'nickname' PASSWORD 'pwd';     - Register new user
  SHOW VERSION;                                          - Show version info
  PING;                                                  - Ping server
  LIST DATASETS;                                         - List user datasets
  LIST DATASET 'id-or-name' DOCUMENTS;                   - List dataset documents
  LIST DATASET 'name' FILES;                             - List files as dataset documents
  LIST DATASET 'name' INGESTION TASKS;                   - Resolve a dataset by name
  START INGESTION 'doc-id' FROM 'dataset-id';            - Submit one document
  PARSE DOCUMENTS 'doc1 doc2' FROM 'dataset-id';         - Submit multiple documents
  STOP INGESTION TASKS 'id1 id2';                       - Request cancellation of selected jobs
  REMOVE INGESTION TASKS 'id1 id2';                      - Remove inactive jobs
  LIST INGESTION TASKS [FROM 'dataset-id'];              - List your ingestion tasks
  LIST SEARCHES;                                         - List search apps
  LIST AGENTS;                                           - List user agents
  LIST MEMORIES;                                         - List accessible memories
  LIST CHATS;                                            - List user chats
  LIST MODELS;  SHOW MODEL 'name';                       - Global model catalog
  RESET DEFAULT CHAT MODEL;                            - Clear the selected default
  LIST ENVS; LIST VARS; SHOW VAR 'name'; SET VAR 'name' 'value';  - Administrator session
  SHOW LOG LEVEL; SET LOG LEVEL INFO;                    - Administrator session
  LIST DEFAULT MODELS;                                   - List default models
  LIST PROVIDERS;                                        - List configured LLM providers
  CREATE KEY; LIST KEYS; DROP KEY 'api-key';
  SET KEY 'api-key'; SHOW KEY; RESET KEY;                          - Active API server only
  LIST AVAILABLE PROVIDERS;                              - List available LLM providers
  LIST PROVIDER 'name' INSTANCES;                        - List provider instances
  LIST PROVIDER 'p' INSTANCE 'i' MODELS [SYNC];          - Stored or supported models
  LIST PROVIDER 'Gitee' INSTANCE 'one' TASKS;             - List parse tasks
  SHOW PROVIDER 'name';                                  - Show provider details
  SHOW CURRENT MODEL;                                    - Show current model settings
  SHOW PROVIDER 'p' INSTANCE 'i' [BALANCE];              - Details or balance
  ADD PROVIDER 'name';                                   - Add a provider without API key
  DELETE PROVIDER 'name';                                - Delete a provider
  LIST PROVIDER 'p' MODELS; SHOW PROVIDER 'p' MODEL 'm';
  CREATE AGENT 'name'; CREATE CHAT 'name'; CREATE SEARCH 'name'; CREATE MEMORY 'name';
  CREATE DATASET 'name';                                 - Use configured defaults
  DROP AGENT 'name'; DROP CHAT 'name'; DROP SEARCH 'name'; DROP MEMORY 'name'; DROP DATASET 'name';
  CREATE PROVIDER 'name' INSTANCE 'instance' [KEY 'api_key'] [URL 'url'] [REGION 'region'];
  SHOW PROVIDER 'name' INSTANCE 'instance' TASK 'task-id';
  ADD PROVIDER 'name' INSTANCE 'instance' KEY 'api_key';  - Create a provider instance
  ALTER PROVIDER 'p' INSTANCE 'i' [NAME 'new'] [KEY 'key'];
  DELETE PROVIDER 'provider' INSTANCE 'name';         - Delete a provider instance
  ENABLE MODEL 'model' FROM 'provider' 'instance';       - Enable a model on an instance
  DISABLE MODEL 'model' FROM 'provider' 'instance';      - Disable a model on an instance
  USE MODEL 'model@instance@provider';                   - Set current model for chat
  ADD MODEL 'm1 m2' TO PROVIDER 'p' INSTANCE 'i' CHAT TOKENS 0, EMBEDDING;
  DELETE PROVIDER 'p' INSTANCE 'i' MODELS 'm1 m2';    - Atomic batch deletion
  EMBED TEXT 'text' WITH 'model@instance@provider' [DIMENSION N];
  RETRIEVE 'query' ON DATASETS 'name' [WITH option value ...];  (alias: SEARCH)
  GET METADATA OF DATASET 'name' 'another name';
  CHAT COMPLETIONS 'question' [options];                - Chat with optional saved history (CHAT COMPLETIONS -h for options)
  OPENAI_CHAT 'chat_id' 'message' [options];             - Chat with a dialog (OPENAI_CHAT -h for options)
  CHAT 'message';                                        - Chat using current model
  CHAT 'model@instance@provider' 'message';              - Chat with specified model
  CREATE CHUNK STORE FOR DATASET 'name' VECTOR SIZE N;             - Create dataset table in doc engine
  DROP CHUNK STORE FOR DATASET 'name';                             - Drop dataset table in doc engine
  CREATE METADATA STORE;                                 - Create doc metadata table
  DROP METADATA STORE;                                   - Drop doc metadata table
  UPDATE CHUNK 'id' OF DOCUMENT 'doc_id' IN DATASET 'name' SET '{...}';       - Update chunk fields (JSON)
  REMOVE TAGS 'tag1','tag2' FROM DATASET 'name';         - Remove tags from a dataset
  REMOVE CHUNKS 'id1' 'id2' FROM DOCUMENT 'doc_id' IN DATASET 'name';      - Remove chunks from a document
  REMOVE ALL CHUNKS FROM DOCUMENT 'doc_id' IN DATASET 'name';              - Remove all chunks of a document
  DELETE METADATA OF DOCUMENT 'doc_id' KEYS '["key"]'; - Delete literal metadata keys; omit KEYS for all
  SET METADATA OF DOCUMENT 'doc_id' TO '{...}';          - Replace document metadata (JSON); omitted keys are removed

Media Commands (User Mode):
  ASR WITH 'model@instance@provider' AUDIO './speech.wav';
  TTS WITH 'model@instance@provider' TEXT 'hello';
  OCR WITH 'model@instance@provider' FILE './image.png';
  OCR WITH 'model@instance@provider' URL 'https://example.com/image.png';
  STREAM ASR ...; / STREAM TTS ...;                       - Stream media results
  CHAT WITH 'model@instance@provider' AUDIO './speech.wav';
  WAV/MP3 files are limited to 20 MiB. Drivers must implement the capability;
  ASR/TTS accept PARAM '{...}'. TTS accepts FORMAT wav, SAVE 'directory', PLAY.
  MiniMax/FishAudio support TTS streaming; OpenRouter supports TTS; FishAudio supports ASR.
  Gitee supports OCR. Other missing capabilities return code 501.
  SAVE/PLAY are explicit; default TTS creates no local file. PLAY uses afplay or mpv/ffplay.

SQL Commands (Admin Mode):
  LOGIN ADMIN 'email' [PASSWORD 'password'];          - Login as admin
  LOGOUT;                                                - End the current session
  LIST USERS;                                            - List all users
  SHOW USERS PLAN QUOTA <0-100>;                         - Plan quota threshold (enterprise)
  SHOW USERS PLAN SUMMARY;                               - Plan usage (enterprise)
  SHOW USER 'email';                                     - Show user details
  CREATE USER 'email' 'password';                        - Create new user
  DROP USER 'email';                                     - Delete user
  ALTER USER PASSWORD 'email' 'new_password';            - Change user password
  ALTER USER ACTIVE 'email' on/off;                      - Activate/deactivate user
  GRANT ADMIN 'email';                                   - Grant admin role
  REVOKE ADMIN 'email';                                  - Revoke admin role
  LIST SERVICES;                                         - List services
  SHOW SERVICE 'name';                                   - Show service details
  START|RESTART|SHUTDOWN SERVICE 'name';                 - Request service control
  LIVE; HEALTH;                                          - Admin liveness and dependency readiness
  PING STORE|CACHE|ENGINE|MQ;                            - Check an admin service
  LIST BUCKET 'id' OBJECTS;                              - List object keys
  PING;                                                  - Ping server
  LIST CONFIGS;  LIST VARS;  LIST ENVS;
  LIST USER 'email' DATASETS|AGENTS|CHATS|SEARCHES|MODELS|FILES|KEYS|PROVIDERS;
  LIST USER 'email' PROVIDER 'name' INSTANCES;
  LIST USER 'email' PROVIDER 'name' INSTANCE 'name' MODELS;
  LIST USER 'email' DEFAULT MODELS;
  SHOW USER 'email' STORAGE|INDEX|QUOTA;                 - Admin usage reports
  SHOW ROLE 'name' [PERMISSION];  ALTER ROLE 'name' SET DESCRIPTION 'description';
  LIST MODELS;  SHOW MODEL 'name';  LIST AVAILABLE PROVIDERS;  LIST PROVIDERS;
  SHOW PROVIDER 'p' [MODEL 'm']; LIST PROVIDER 'p' MODELS;
  Unsupported admin commands:
  SHOW ROLE 'r' DEFAULT MODELS; SET ROLE 'r' DEFAULT CHAT '42'; RESET ROLE 'r' DEFAULT CHAT;
  ADD PROVIDER 'p' [INSTANCE 'i' [MODEL 'm']]; DELETE PROVIDER 'p' [INSTANCE 'i' [MODEL 'm']];
  LIST PROVIDER 'p' INSTANCES; LIST PROVIDER 'p' INSTANCE 'i' MODELS;
  SHOW PROVIDER 'p' INSTANCE 'i' [BALANCE]; CHECK PROVIDER 'p' INSTANCE 'i';
  CHECK PROVIDER 'p' REGION 'region' KEY 'key' [URL 'url'];
  ALTER PROVIDER 'p' INSTANCE 'i' [NAME 'new'] [KEY 'key'];
  ENABLE PROVIDER 'p' INSTANCE 'i' MODEL 'm'; DISABLE PROVIDER 'p' INSTANCE 'i' MODEL 'm';
  GRANT 'actions' ON 'resource' TO ROLE 'name';
  REVOKE 'actions' ON 'resource' FROM ROLE 'name';

Context Engine Commands (no quotes, no semicolon):
  ls [path] [-n limit]          - List datasets/files (default: root listing)
                                  e.g. ls, ls datasets, ls datasets/kb1, ls myfolder
  search <query> [path] [-n N]  - Search datasets, files or skills
  search -q <query> [-d dir]    - Semantic search in datasets
        [-k top_k] [-t thresh]    e.g. search -d datasets/kb1 -q "neural networks"
  cat <path>                    - Show a text file's content (e.g. cat myfolder/a.md)
  Use 'ls -h' or 'search -h' for detailed options.

For more information, see documentation.
`
	fmt.Println(help)
}

// Cleanup performs cleanup before exit, restoring the terminal state.
func (c *CLI) Cleanup() {
	for _, client := range c.apiServers {
		if client != nil && client.HTTPClient != nil && client.HTTPClient.client != nil {
			client.HTTPClient.client.CloseIdleConnections()
		}
	}
	if c.AdminServerClient != nil && c.AdminServerClient.client != nil {
		c.AdminServerClient.client.CloseIdleConnections()
	}
	if c.line != nil {
		c.line.Close()
	}
}

// RunSingleCommand executes a single command non-interactively and returns.
func (c *CLI) RunSingleCommand(command string) error {
	// Restore terminal state on exit; the liner was created in NewCLIWithArgs.
	defer c.Cleanup()
	if err := c.execute(command); err != nil {
		return &authError{message: sanitizeCLIError(err), cause: err}
	}
	return nil
}

// verifyPassword prompts for the password and verifies it, allowing up to 3
// attempts. Used when a username is supplied without a password at startup.
func (c *CLI) verifyPassword() error {
	const maxAttempts = 3
	for attempt := 1; attempt <= maxAttempts; attempt++ {
		var input string
		var err error

		if term.IsTerminal(int(os.Stdin.Fd())) {
			input, err = c.line.PasswordPrompt("Please input your password: ")
		} else {
			fmt.Println("Warning: this terminal does not support secure password input")
			input, err = c.line.Prompt("Please input your password (will be visible): ")
		}
		if err != nil {
			fmt.Printf("Error reading input: %v\n", err)
			return err
		}

		input = strings.TrimSpace(input)
		if input == "" {
			if attempt < maxAttempts {
				fmt.Println("Password cannot be empty, please try again")
				continue
			}
			return errors.New("no password provided after 3 attempts")
		}

		c.args.Password = input
		if err = c.VerifyAuth(); err != nil {
			if attempt < maxAttempts {
				fmt.Printf("Authentication failed: %v (%d/%d attempts)\n", err, attempt, maxAttempts)
				continue
			}
			return fmt.Errorf("authentication failed after %d attempts: %v", maxAttempts, err)
		}
		return nil
	}
	return nil
}

// VerifyAuth logs in using the connection arguments to verify the credentials,
// storing the resulting session token on the client when successful.
func (c *CLI) VerifyAuth() error {
	if c.args == nil {
		return nil
	}

	// API key auth is applied at client construction; nothing to verify here.
	if c.args.APIKey != "" {
		return nil
	}

	if c.args.UserName == "" {
		return errors.New("username is required")
	}
	if c.args.Password == "" {
		return errors.New("password is required")
	}

	cmd := NewCommand("login_user_on_startup")
	cmd.Params["email"], cmd.Params["password"] = c.args.UserName, c.args.Password
	_, err := c.client.LoginUserByCommand(cmd)
	return err
}

// printOpenaiChatHelp prints help for the OPENAI_CHAT command.
func printOpenaiChatHelp() {
	help := `OPENAI_CHAT — hit POST /api/v1/openai/<chat_id>/chat/completions

Syntax:
  CHAT COMPLETIONS 'question' [options];                - Chat with optional saved history (CHAT COMPLETIONS -h for options)
  OPENAI_CHAT 'chat_id' 'message'
       [system "..."]
       [history "user:...;assistant:...;user:..."]
       [history_delimiter "<char>"]
       [model <string>]
       [temperature <float>] [max_tokens <int>] [stream <bool>]
       [top_p <float>] [frequency_penalty <float>] [presence_penalty <float>]
       [extra_body <json>] ;

Required positional:
  'chat_id'   the dialog id (becomes the URL path segment)
  'message'   the user message content

Named options (any order; all optional with defaults):
  system            '...'           override the system prompt
  history           '...'           prior turns: user:...;assistant:...;user:...
  history_delimiter '...'           turn separator for history (default ';')
  model             '...'           'model' (sentinel) or composite (default 'model')
  temperature       <float>         0..2  (default 0)
  max_tokens        <int>           (default 0 = server/model default)
  stream            <bool>          true|false  (default false)
  top_p             <float>         0..1
  frequency_penalty <float>         -2..2
  presence_penalty  <float>         -2..2
  extra_body        <json>          '{"reference":true,...}'

Defaults:
  model       'model'  — server resolves to the dialog's configured LLM
  stream      false
  temperature 0
  history_delimiter ';'      — commas in content survive unchanged

extra_body allowlist:
  reference            bool
  reference_metadata   { include?: bool, fields?: string[] }
  metadata_condition   { logic?: "and"|"or", conditions?: [{key, operator, value}] }

Examples:
  OPENAI_CHAT 'cid' 'Hello, how are you?';
  OPENAI_CHAT 'cid' 'Hello' model 'Qwen/Qwen3-8B@ling@SILICONFLOW' temperature 0.7 max_tokens 512;
  OPENAI_CHAT 'cid' 'Hello' stream true;
  OPENAI_CHAT 'cid' 'next' system 'You are concise.' history 'user:q1;assistant:a1';
  OPENAI_CHAT 'cid' 'Hello' extra_body '{"reference":true,"metadata_condition":{"logic":"and","conditions":[{"key":"doc_type","operator":"is","value":"faq"}]}}';
`
	fmt.Println(help)
}

func decodeConnectionConfig(data []byte) (*ConfigFile, error) {
	var config ConfigFile
	if len(bytes.TrimSpace(data)) == 0 {
		return &config, nil
	}
	decoder := yaml.NewDecoder(bytes.NewReader(data))
	// A misspelled or obsolete key setting must never silently select the built-in key.
	decoder.KnownFields(true)
	if err := decoder.Decode(&config); err != nil {
		return nil, fmt.Errorf("invalid connection configuration (use api_key and key_file)")
	}
	return &config, nil
}

// printChatCompletionsHelp prints help for the CHAT COMPLETIONS command.
func printChatCompletionsHelp() {
	help := `CHAT COMPLETIONS — hit POST /api/v1/chat/completions

Syntax:
  CHAT COMPLETIONS 'question'
       [chat_id '...']
       [session "..."] [llm "..."]
       [system "..."] [history "..."] [history_delimiter "<char>"]
       [temperature <float>] [max_tokens <int>] [stream <bool>]
       [top_p <float>] [frequency_penalty <float>] [presence_penalty <float>]
       [pass_all_history <bool>] [legacy <bool>] ;

Required positional:
  'question'  the user question

Named options (any order; all optional with defaults):
  chat_id           '...'  the dialog id (optional)
  session           '...'  existing session/conversation id
  llm               '...'  override the dialog's LLM
  system            '...'  history context (server controls the system prompt)
  history           '...'  prior turns: user:...;assistant:...;user:...
  history_delimiter '...'  turn separator for history (default ';')
  temperature       <float>  0..2  (default from model)
  max_tokens        <int>    (omit to inherit model limit)
  stream            <bool>   true|false  (default false)
  top_p             <float>  0..1
  frequency_penalty <float>  -2..2
  presence_penalty  <float>  -2..2
  pass_all_history  <bool>   pass all history messages
  legacy            <bool>   use legacy SSE format

Defaults:
  stream            false
  history_delimiter ';'

Examples:
  CHAT COMPLETIONS 'Hello, how are you?' chat_id 'cid';
  CHAT COMPLETIONS 'Explain quantum computing' chat_id 'cid' stream true;
  CHAT COMPLETIONS 'Next question' chat_id 'cid' session 'sess-abc123';
  CHAT COMPLETIONS 'What about X?' chat_id 'cid' pass_all_history true history 'user:Tell me about Y;assistant:Y is...';
  CHAT COMPLETIONS 'Summarize' chat_id 'cid' llm 'Qwen/Qwen3-8B@ling@SILICONFLOW' temperature 0.7 max_tokens 512;
`
	fmt.Println(help)
}
