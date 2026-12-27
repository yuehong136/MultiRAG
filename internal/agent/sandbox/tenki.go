package sandbox

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"net/url"
	"os"
	"path"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	sdk "github.com/LuxorLabs/tenki-sdk-go/sandbox"
	"github.com/google/uuid"

	"multirag/internal/common"
)

const tenkiURL = "https://api.tenki.cloud"

type tenkiConfig struct {
	endpoint, key, image                                                             string
	allowOutbound                                                                    bool
	timeout, lifetime, cpus, memory, disk, maxOutput, maxArtifacts, maxArtifactBytes int
}

// Python stores lower-case field names. The original Go settings used
// upper-case names and API_URL. Reject ambiguous duplicate spellings.
func parseTenkiConfig(raw map[string]any) (tenkiConfig, error) {
	env := map[string]string{
		"api_key": common.EnvTenkiAPIKey, "base_url": common.EnvTenkiAPIURL, "allow_outbound": common.EnvTenkiAllowOutbound,
		"image": common.EnvTenkiImage, "timeout": common.EnvTenkiTimeout, "max_lifetime": common.EnvTenkiMaxLifetime,
		"cpu_cores": common.EnvTenkiCPUCores, "memory_mb": common.EnvTenkiMemoryMB, "disk_size_gb": common.EnvTenkiDiskSizeGB,
		"max_output_bytes": common.EnvTenkiMaxOutputBytes, "max_artifacts": common.EnvTenkiMaxArtifacts, "max_artifact_bytes": common.EnvTenkiMaxArtifactBytes,
	}
	var cfg tenkiConfig
	values := map[string]string{}
	for field, value := range raw {
		key := strings.ToLower(field)
		if key == "api_url" {
			key = "base_url"
		}
		if _, dup := values[key]; dup || env[key] == "" || value == nil {
			return cfg, errors.New("tenki: unknown or duplicate field")
		}
		switch key {
		case "api_key", "base_url", "image":
			if _, ok := value.(string); !ok {
				return cfg, fmt.Errorf("tenki: invalid %s", key)
			}
		}
		values[key] = strings.TrimSpace(configString(raw, field))
	}
	normalize := func(endpoint string) string {
		if endpoint == "" {
			return tenkiURL
		}
		return strings.TrimSuffix(endpoint, "/")
	}
	saved := normalize(values["base_url"])
	_, overrideURL := os.LookupEnv(common.EnvTenkiAPIURL)
	_, overrideKey := os.LookupEnv(common.EnvTenkiAPIKey)
	for key, variable := range env {
		if v, ok := os.LookupEnv(variable); ok {
			values[key] = strings.TrimSpace(v)
		}
	}
	cfg.key, cfg.endpoint, cfg.image = values["api_key"], normalize(values["base_url"]), values["image"]
	if overrideURL && !overrideKey && saved != cfg.endpoint || overrideKey && !overrideURL && saved != tenkiURL {
		return cfg, errors.New("tenki: set TENKI_API_KEY and TENKI_API_URL together for a custom endpoint")
	}
	if cfg.key == "" || strings.ContainsAny(cfg.key+cfg.image, "\r\n") {
		return cfg, errors.New("tenki: valid API key and image required")
	}
	u, err := url.Parse(cfg.endpoint)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.Path != "" || strings.ContainsAny(cfg.endpoint, "?#\\") {
		return cfg, errors.New("tenki: expected an HTTPS origin")
	}
	if port := u.Port(); port != "" {
		v, err := strconv.Atoi(port)
		if err != nil || v <= 0 || v > 65535 {
			return cfg, errors.New("tenki: invalid port")
		}
	}
	if v, ok := values["allow_outbound"]; ok {
		if !strings.EqualFold(v, "true") && !strings.EqualFold(v, "false") {
			return cfg, errors.New("tenki: allow_outbound must be true or false")
		}
		cfg.allowOutbound = strings.EqualFold(v, "true")
	}
	for _, bound := range []struct {
		name              string
		dest              *int
		initial, min, max int
	}{
		{"timeout", &cfg.timeout, 30, 1, 600}, {"max_lifetime", &cfg.lifetime, 3600, 60, 86400},
		{"cpu_cores", &cfg.cpus, 0, 0, 16}, {"memory_mb", &cfg.memory, 0, 0, 65536}, {"disk_size_gb", &cfg.disk, 0, 0, 100},
		{"max_output_bytes", &cfg.maxOutput, 1 << 20, 1024, 10 << 20}, {"max_artifacts", &cfg.maxArtifacts, 20, 0, 100}, {"max_artifact_bytes", &cfg.maxArtifactBytes, 10 << 20, 1024, 100 << 20},
	} {
		*bound.dest = bound.initial
		if raw, ok := values[bound.name]; ok {
			n, err := strconv.Atoi(raw)
			if err != nil || n < bound.min || n > bound.max {
				return cfg, fmt.Errorf("tenki: invalid %s", bound.name)
			}
			*bound.dest = n
		}
	}
	if cfg.memory > 0 && cfg.memory < 256 || cfg.disk > 0 && cfg.disk < 5 {
		return cfg, errors.New("tenki: memory or disk below minimum")
	}
	return cfg, nil
}

type tenkiSession interface {
	WaitReady(context.Context, time.Duration) error
	Mkdir(context.Context, string) error
	WriteFile(context.Context, string, []byte) error
	Exec(context.Context, string, ...sdk.ExecOption) (*sdk.Result, error)
	List(context.Context, string, ...sdk.ListOptions) ([]sdk.FileInfo, error)
	ReadStream(context.Context, string, int64, int64) (io.ReadCloser, error)
	Close(context.Context) error
}

type tenkiRun struct {
	box       tenkiSession
	dir, lang string
}

// TenkiProvider only accepts instance handles created by this process.
type TenkiProvider struct {
	cfg       tenkiConfig
	configErr error
	mu        sync.Mutex
	create    func(context.Context, ...sdk.CreateOption) (tenkiSession, error)
	probe     func(context.Context) (*sdk.Identity, error)
	runs      map[string]tenkiRun
}

func newTenkiProvider(values map[string]any) *TenkiProvider {
	cfg, err := parseTenkiConfig(values)
	return &TenkiProvider{cfg: cfg, configErr: err, runs: make(map[string]tenkiRun)}
}
func (*TenkiProvider) ProviderType() ProviderType   { return ProviderTenki }
func (*TenkiProvider) SupportedLanguages() []string { return []string{"python", "nodejs"} }

func (p *TenkiProvider) Initialize(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if p.configErr != nil {
		return p.configErr
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.create != nil {
		return nil
	}
	client, err := sdk.New(sdk.WithAuthToken(p.cfg.key), sdk.WithBaseURL(p.cfg.endpoint), sdk.WithHTTPClient(&http.Client{
		Timeout:       time.Duration(p.cfg.timeout) * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}))
	if err != nil {
		return errors.New("tenki: invalid SDK configuration")
	}
	p.probe = client.WhoAmI
	p.create = func(ctx context.Context, opts ...sdk.CreateOption) (tenkiSession, error) {
		return client.Create(ctx, opts...)
	}
	return nil
}

// Return only known sentinel errors. Transport errors can include tokens,
// user code, diagnostic output and the full command line.
func tenkiFailure(ctx context.Context, err error) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	for _, known := range []error{context.Canceled, context.DeadlineExceeded, sdk.ErrCommandTimeout, sdk.ErrUnauthorized, sdk.ErrPermissionDenied, sdk.ErrQuotaExceeded, sdk.ErrRateLimited, sdk.ErrSessionNotFound, sdk.ErrSessionExpired, sdk.ErrSessionTerminated} {
		if errors.Is(err, known) {
			return known
		}
	}
	return errors.New("tenki: remote operation failed")
}

func (p *TenkiProvider) HealthCheck(ctx context.Context) error {
	p.mu.Lock()
	probe := p.probe
	p.mu.Unlock()
	if probe == nil {
		return errors.New("tenki: provider not initialized")
	}
	if _, err := probe(ctx); err != nil {
		return tenkiFailure(ctx, err)
	}
	return nil
}

func (p *TenkiProvider) CreateInstance(ctx context.Context, template string) (*SandboxInstance, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	lang := normalizeLanguage(template)
	if lang == "" {
		return nil, errors.New("tenki: unsupported language")
	}
	p.mu.Lock()
	create := p.create
	p.mu.Unlock()
	if create == nil {
		return nil, errors.New("tenki: provider not initialized")
	}
	cfg := p.cfg
	opts := []sdk.CreateOption{sdk.WithWaitReady(false), sdk.WithAllowInbound(false), sdk.WithAllowOutbound(cfg.allowOutbound), sdk.WithMaxDuration(time.Duration(cfg.lifetime) * time.Second)}
	if cfg.image != "" {
		opts = append(opts, sdk.WithImage(cfg.image))
	}
	if cfg.cpus > 0 {
		opts = append(opts, sdk.WithCPUCores(int32(cfg.cpus)))
	}
	if cfg.memory > 0 {
		opts = append(opts, sdk.WithMemoryMB(int32(cfg.memory)))
	}
	if cfg.disk > 0 {
		opts = append(opts, sdk.WithDiskSizeGB(cfg.disk))
	}
	timeout := time.Duration(cfg.timeout) * time.Second
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	box, err := create(ctx, opts...)
	if err != nil || box == nil {
		return nil, tenkiFailure(ctx, err)
	}
	id := uuid.NewString()
	run := tenkiRun{box: box, dir: "/home/tenki/multirag-" + id, lang: lang}
	// Wait separately so a readiness failure never loses an allocated session.
	if err = box.WaitReady(ctx, timeout); err == nil {
		err = box.Mkdir(ctx, run.dir+"/artifacts")
	}
	if err == nil {
		err = ctx.Err()
	}
	if err != nil {
		cleanup, stop := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer stop()
		return nil, errors.Join(tenkiFailure(ctx, err), closeTenki(cleanup, box))
	}
	p.mu.Lock()
	p.runs[id] = run
	p.mu.Unlock()
	return &SandboxInstance{InstanceID: id, Provider: ProviderTenki, Status: "running", Metadata: map[string]any{"language": lang}}, nil
}

func closeTenki(ctx context.Context, box tenkiSession) error {
	err := box.Close(ctx)
	if err == nil || errors.Is(err, sdk.ErrSessionNotFound) || errors.Is(err, sdk.ErrSessionTerminated) || errors.Is(err, sdk.ErrSessionExpired) {
		return nil
	}
	return tenkiFailure(ctx, err)
}

func (p *TenkiProvider) DestroyInstance(ctx context.Context, inst *SandboxInstance) error {
	if inst == nil || inst.Provider != ProviderTenki || inst.InstanceID == "" {
		return errors.New("tenki: invalid instance")
	}
	p.mu.Lock()
	run, ok := p.runs[inst.InstanceID]
	delete(p.runs, inst.InstanceID)
	p.mu.Unlock()
	if !ok {
		return nil
	}
	return closeTenki(ctx, run.box)
}

func (p *TenkiProvider) ExecuteCode(ctx context.Context, inst *SandboxInstance, code, language string, timeoutSec int, args map[string]any) (*ExecutionResult, error) {
	if inst == nil || inst.Provider != ProviderTenki {
		return nil, errors.New("tenki: invalid instance")
	}
	p.mu.Lock()
	run, ok := p.runs[inst.InstanceID]
	p.mu.Unlock()
	if !ok || run.lang != normalizeLanguage(language) {
		return nil, errors.New("tenki: invalid instance or language")
	}
	if _, err := validateTimeout(timeoutSec); err != nil {
		return nil, err
	}
	data, err := argsToJSON(args)
	if err != nil {
		return nil, err
	}
	command, file, wrap := "python3", "main.py", BuildPythonWrapper
	if run.lang == "nodejs" {
		command, file, wrap = "node", "main.js", BuildJavaScriptWrapper
	}
	timeout := time.Duration(min(timeoutSec, p.cfg.timeout)) * time.Second
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	start := time.Now()
	script := run.dir + "/" + file
	if err = run.box.WriteFile(ctx, script, []byte(wrap(code, data))); err != nil {
		return nil, tenkiFailure(ctx, err)
	}
	remaining := p.cfg.maxOutput
	res, err := run.box.Exec(ctx, command, sdk.WithArgs(script), sdk.WithDir(run.dir), sdk.WithTimeout(timeout), sdk.WithOnOutput(func(chunk sdk.Output) {
		remaining -= len(chunk.Data)
		if remaining < 0 {
			cancel()
		}
	}))
	if remaining < 0 {
		return nil, errors.New("tenki: output limit exceeded")
	}
	if err != nil || res == nil || ctx.Err() != nil {
		return nil, tenkiFailure(ctx, err)
	}
	if res.Status.IsTimedOut() {
		return nil, sdk.ErrCommandTimeout
	}
	if len(res.Stdout)+len(res.Stderr) > p.cfg.maxOutput {
		return nil, errors.New("tenki: output limit exceeded")
	}
	stdout, result := ExtractStructuredResult(string(res.Stdout))
	if res.ExitCode == 0 && result["present"] != true {
		return nil, errors.New("tenki: missing main result")
	}
	files, err := p.cfg.artifacts(ctx, run)
	if err != nil {
		return nil, err
	}
	return &ExecutionResult{Stdout: stdout, Stderr: string(res.Stderr), ExitCode: int(res.ExitCode), ExecutionTime: time.Since(start).Seconds(),
		Metadata: map[string]any{"language": run.lang, "structured_result": result, "artifacts": files, "tenki_status": string(res.Status)}}, nil
}

func (c tenkiConfig) artifacts(ctx context.Context, run tenkiRun) ([]map[string]any, error) {
	files := make([]map[string]any, 0)
	root := run.dir + "/artifacts"
	budget := int64(64 << 20)
	var walk func(string, int) error
	walk = func(dir string, depth int) error {
		if depth > 16 {
			return errors.New("tenki: artifact depth exceeded")
		}
		entries, err := run.box.List(ctx, path.Join(root, dir), sdk.ListOptions{IncludeHidden: true})
		if err != nil {
			return tenkiFailure(ctx, err)
		}
		slices.SortFunc(entries, func(a, b sdk.FileInfo) int { return strings.Compare(a.Path, b.Path) })
		for i, entry := range entries {
			name := entry.Path
			if name == "" || name == "." || name == ".." || strings.ContainsAny(name, "/\\\x00") || entry.IsSymlink || i > 0 && name == entries[i-1].Path {
				return errors.New("tenki: unsafe or duplicate artifact name")
			}
			relative := path.Join(dir, name)
			kind := entry.Mode & 0170000
			if entry.IsDir && (kind == 0 || kind == 0040000) {
				if err := walk(relative, depth+1); err != nil {
					return err
				}
				continue
			}
			ext := strings.ToLower(path.Ext(name))
			if _, ok := allowedArtifactExts[ext]; !ok || entry.IsDir || kind != 0 && kind != 0100000 || entry.Size < 0 || entry.Size > budget || entry.Size > int64(c.maxArtifactBytes) || len(files) >= c.maxArtifacts {
				return errors.New("tenki: invalid artifact type, count or size")
			}
			stream, err := run.box.ReadStream(ctx, path.Join(root, relative), 0, entry.Size+1)
			if err != nil {
				return tenkiFailure(ctx, err)
			}
			data, readErr := io.ReadAll(io.LimitReader(stream, entry.Size+1))
			closeErr := stream.Close()
			if readErr != nil || closeErr != nil || int64(len(data)) != entry.Size {
				return errors.New("tenki: incomplete or changed artifact")
			}
			budget -= entry.Size
			mimeType, _, _ := strings.Cut(mime.TypeByExtension(ext), ";")
			if mimeType == "" {
				mimeType = "application/octet-stream"
			}
			files = append(files, map[string]any{"name": relative, "size": len(data), "mime_type": mimeType, "content_b64": base64.StdEncoding.EncodeToString(data)})
		}
		return nil
	}
	if err := walk("", 0); err != nil {
		return nil, err
	}
	return files, nil
}
