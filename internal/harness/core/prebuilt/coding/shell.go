package coding

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"

	"multirag/internal/harness/core"
	"multirag/internal/harness/core/schema"
)

// ShellAllowListConfig configures the shell allow-list middleware.
type ShellAllowListConfig struct {
	// AllowedCommands lists shell command prefixes that are allowed.
	// A command matches an entry at the end of a command word.
	// Example: "git", "go", "npm" allows "git commit", "go build", "npm install".
	// An explicit empty list allows any single command unless blocked.
	AllowedCommands []string

	// BlockedCommands lists shell command prefixes that are explicitly blocked,
	// even if they match AllowedCommands. BlockedCommands takes precedence.
	// Example: "git push --force" or "rm -rf".
	BlockedCommands []string

	// DenyMessage is returned to the LLM when a command is blocked.
	DenyMessage string

	// Passthrough when true allows all commands (disables filtering).
	// Default: false.
	Passthrough bool
}

// DefaultShellAllowList returns sensible defaults for coding agents.
func DefaultShellAllowList() []string {
	return []string{
		"git", "go", "make", "npm", "npx", "yarn", "pnpm",
		"cargo", "rustc", "python", "python3", "pip", "pip3",
		"ls", "cat", "head", "tail", "wc", "sort", "uniq",
		"grep", "find", "which", "type", "file", "du", "df",
		"echo", "printf", "env", "pwd", "date",
		"ps", "top", "htop", "kill", "killall",
		"curl", "wget", "ping", "nslookup", "dig",
		"diff", "patch", "cmp", "tar", "gzip", "gunzip", "zip", "unzip",
		"docker", "docker-compose",
		"sed", "awk", "xargs",
		"ssh", "scp", "rsync",
		"goctl", "mockgen", "protoc",
	}
}

// DefaultBlockedCommands returns commands that should always be blocked.
func DefaultBlockedCommands() []string {
	return []string{
		"rm -rf /", "rm -rf ~", "rm -rf .",
		"chmod -R", "chown -R",
		"dd if=", "mkfs", "fdisk",
		"> /dev/", "> /etc/", "> /boot/",
		":(){ :|:& };:", // fork bomb
	}
}

// ShellAllowListMiddleware filters shell commands before execution.
// Filtering limits the command text passed to the configured backend.
// Executable arguments and filesystem permissions are controlled by that backend.
type ShellAllowListMiddleware struct {
	core.BaseMiddleware[*schema.Message]
	cfg    *ShellAllowListConfig
	once   sync.Once
	parsed struct {
		allowed []string
		blocked []string
	}
}

// NewShellAllowList creates a ShellAllowListMiddleware.
// A nil configuration uses the default command lists.
func NewShellAllowList(cfg *ShellAllowListConfig) *ShellAllowListMiddleware {
	if cfg == nil {
		cfg = &ShellAllowListConfig{}
	}
	settings := *cfg
	if settings.DenyMessage == "" {
		settings.DenyMessage = "Error: command blocked by security policy. Use allowed commands only."
	}
	m := &ShellAllowListMiddleware{cfg: &settings}
	m.once.Do(m.init)
	return m
}

func (m *ShellAllowListMiddleware) init() {
	if m.cfg.AllowedCommands == nil {
		m.parsed.allowed = DefaultShellAllowList()
	} else {
		m.parsed.allowed = normalizeCommands(m.cfg.AllowedCommands)
	}
	if m.cfg.BlockedCommands == nil {
		m.parsed.blocked = DefaultBlockedCommands()
	} else {
		m.parsed.blocked = normalizeCommands(m.cfg.BlockedCommands)
	}
}

// WrapToolInvoke intercepts the "execute" tool call (or any tool matching
// the execute command) and checks if the shell command is allowed.
func (m *ShellAllowListMiddleware) WrapToolInvoke(ctx context.Context, ep core.InvokableToolEndpoint, tc *core.ToolContext) (core.InvokableToolEndpoint, error) {
	if tc.Name != "execute" || m.cfg.Passthrough {
		return ep, nil
	}
	m.once.Do(m.init)

	return func(ctx context.Context, args string, opts ...core.ToolOption) (string, error) {
		command, err := m.command(args)
		if err != nil {
			return err.Error(), nil
		}
		return ep(ctx, command, opts...)
	}, nil
}

// WrapEnhancedInvokableToolCall intercepts enhanced tool calls as well.
func (m *ShellAllowListMiddleware) WrapEnhancedInvokableToolCall(ctx context.Context, ep core.EnhancedInvokableToolEndpoint, tc *core.ToolContext) (core.EnhancedInvokableToolEndpoint, error) {
	if tc.Name != "execute" || m.cfg.Passthrough {
		return ep, nil
	}
	m.once.Do(m.init)

	return func(ctx context.Context, args *schema.ToolArgument, opts ...core.ToolOption) (*schema.ToolResult, error) {
		command, err := m.command(args.Arguments)
		if err != nil {
			return &schema.ToolResult{Name: args.Name, Content: err.Error()}, nil
		}
		parsed := *args
		parsed.Arguments = command
		return ep(ctx, &parsed, opts...)
	}, nil
}

// command validates the exact command that the coding backend will receive.
func (m *ShellAllowListMiddleware) command(args string) (string, error) {
	command := strings.TrimSpace(args)
	if strings.HasPrefix(command, "{") {
		var input struct {
			Command string `json:"command"`
		}
		if err := json.Unmarshal([]byte(command), &input); err != nil {
			return "", fmt.Errorf("invalid execute arguments: %w", err)
		}
		command = strings.TrimSpace(input.Command)
	}
	if command == "" {
		return "", errors.New("execute requires a command")
	}
	if m.cfg.Passthrough {
		return command, nil
	}
	// Filtered commands must be single commands without shell operators or substitutions.
	if strings.ContainsAny(command, "\x00\r\n;&|<>()$`\\") {
		return "", errors.New(m.cfg.DenyMessage)
	}
	words := strings.FieldsFunc(command, func(r rune) bool { return r == ' ' || r == '\t' })
	normalized := strings.Join(words, " ")
	for _, blocked := range m.parsed.blocked {
		if strings.HasPrefix(normalized, blocked) {
			return "", errors.New(m.cfg.DenyMessage)
		}
	}
	if len(m.parsed.allowed) == 0 {
		return command, nil
	}
	for _, allowed := range m.parsed.allowed {
		if normalized == allowed || strings.HasPrefix(normalized, allowed+" ") {
			return command, nil
		}
	}
	return "", fmt.Errorf("Error: command %q is not in the allowed list.", words[0])
}

// ---- Helpers ----

func normalizeCommands(cmds []string) []string {
	out := make([]string, 0, len(cmds))
	for _, c := range cmds {
		c = strings.TrimSpace(c)
		if c != "" {
			out = append(out, c)
		}
	}
	return out
}
