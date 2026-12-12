package cli

import (
	"context"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"

	"gopkg.in/yaml.v3"
	"multirag/internal/cli/contextengine"
)

// ServerConfig contains persistent connection credentials, never session tokens.
type ServerConfig struct {
	Host          string `yaml:"host"`
	APIKey        string `yaml:"api_key,omitempty"`
	UserName      string `yaml:"user_name,omitempty"`
	Password      string `yaml:"password,omitempty"`
	PublicKeyFile string `yaml:"key_file,omitempty"`
}

func configForAdmin(config *ConfigFile) *ConfigFile {
	if config.AdminServer == nil {
		return &ConfigFile{}
	}
	a := config.AdminServer
	return &ConfigFile{Host: a.Host, UserName: a.UserName, Password: a.Password, PublicKeyFile: a.PublicKeyFile}
}

func validatedServerAddress(address string) (string, int, error) {
	host, port, err := net.SplitHostPort(address)
	if err != nil || strings.TrimSpace(host) == "" || strings.ContainsAny(host, "/\\?#@ \t\n\r") {
		return "", 0, fmt.Errorf("expected server host:port")
	}
	number, err := strconv.Atoi(port)
	if err != nil || number < 1 || number > 65535 {
		return "", 0, fmt.Errorf("server port must be between 1 and 65535")
	}
	return host, number, nil
}

func newServerClient(kind string, config *ServerConfig) (*MultiRAGClient, error) {
	if config == nil {
		return nil, fmt.Errorf("server configuration required")
	}
	host, port, err := validatedServerAddress(config.Host)
	if err != nil {
		return nil, err
	}
	if config.APIKey != "" && (config.UserName != "" || config.Password != "") {
		return nil, fmt.Errorf("choose token or username/password")
	}
	if config.Password != "" && config.UserName == "" {
		return nil, fmt.Errorf("username required")
	}
	if kind == "admin" && config.APIKey != "" {
		return nil, fmt.Errorf("admin server does not accept API tokens")
	}
	client := NewMultiRAGClient(kind)
	client.HTTPClient.Host, client.HTTPClient.Port, client.HTTPClient.APIKey = host, port, config.APIKey
	client.PublicKeyFile = config.PublicKeyFile
	return client, nil
}

func (c *CLI) initServers() error {
	c.activeAPI = "default"
	c.apiServers = map[string]*MultiRAGClient{}
	c.serverConfigs = map[string]*ServerConfig{}
	current := c.client
	defaultConfig := &ServerConfig{Host: net.JoinHostPort(current.HTTPClient.Host, strconv.Itoa(current.HTTPClient.Port)), APIKey: current.HTTPClient.APIKey}
	if c.args != nil {
		defaultConfig.UserName = c.args.UserName
		defaultConfig.Password = c.args.Password
		if c.args.Config != nil {
			config := c.args.Config
			if current.ServerType == "admin" {
				config = configForAdmin(config)
			}
			defaultConfig.PublicKeyFile = config.PublicKeyFile
			current.PublicKeyFile = config.PublicKeyFile
		}
		if c.args.KeyFile != "" {
			current.PublicKeyFile = c.args.KeyFile
			defaultConfig.PublicKeyFile = c.args.KeyFile
		}
	}
	if current.ServerType == "admin" {
		c.AdminServerClient, c.adminConfig = current.HTTPClient, defaultConfig
		defaultConfig = &ServerConfig{Host: "127.0.0.1:9380"}
		if c.args != nil && c.args.Config != nil {
			config := c.args.Config
			defaultConfig = &ServerConfig{Host: config.Host, APIKey: config.APIKey, UserName: config.UserName, Password: config.Password, PublicKeyFile: config.PublicKeyFile}
			if defaultConfig.Host == "" {
				defaultConfig.Host = "127.0.0.1:9380"
			}
		}
	} else {
		c.apiServers["default"] = current
	}
	if c.args != nil && c.args.Config != nil {
		for name, config := range c.args.Config.APIServers {
			if name == "default" || strings.TrimSpace(name) == "" {
				return fmt.Errorf("reserved or empty API server name")
			}
			client, err := newServerClient("user", config)
			if err != nil {
				return fmt.Errorf("invalid API server configuration: %w", err)
			}
			value := *config
			c.serverConfigs[name] = &value
			c.apiServers[name] = client
		}
		if current.ServerType != "admin" && c.args.Config.AdminServer != nil {
			config := *c.args.Config.AdminServer
			client, err := newServerClient("admin", &config)
			if err != nil {
				return err
			}
			c.AdminServerClient, c.adminConfig = client.HTTPClient, &config
		}
	}
	c.serverConfigs["default"] = defaultConfig
	if c.apiServers["default"] == nil {
		client, err := newServerClient("user", defaultConfig)
		if err != nil {
			return err
		}
		c.apiServers["default"] = client
	}
	return nil
}

// selectMode swaps whole clients, so admin credentials cannot reach an API host.
func (c *CLI) selectMode(mode string) error {
	if c.apiServers == nil {
		if err := c.initServers(); err != nil {
			return err
		}
	}
	return c.selectServer(mode, c.activeAPI)
}

// selectServer validates the complete target before changing the active state.
// Runtime selection never creates an unconfigured connection.
func (c *CLI) selectServer(mode, name string) error {
	if c.apiServers == nil {
		if err := c.initServers(); err != nil {
			return err
		}
	}
	var client *MultiRAGClient
	switch mode {
	case "admin":
		if c.adminConfig == nil || c.AdminServerClient == nil {
			return fmt.Errorf("admin server is not configured")
		}
		if c.client != nil && c.client.ServerType == "admin" && c.client.HTTPClient == c.AdminServerClient {
			client = c.client
		} else {
			client = &MultiRAGClient{ServerType: "admin", HTTPClient: c.AdminServerClient, PublicKeyFile: c.adminConfig.PublicKeyFile}
		}
	case "user":
		client = c.apiServers[name]
		if c.serverConfigs[name] == nil {
			return fmt.Errorf("API server does not exist")
		}
	default:
		return fmt.Errorf("invalid server mode")
	}
	if client == nil || client.HTTPClient == nil || client.HTTPClient.client == nil {
		return fmt.Errorf("selected server is not configured")
	}
	if c.client != nil && c.client != client && c.client.HTTPClient != nil && c.client.HTTPClient.client != nil {
		c.client.HTTPClient.client.CloseIdleConnections()
	}
	c.client = client
	if mode == "user" {
		c.activeAPI = name
	}
	if c.line != nil {
		client.PasswordPrompt = c.line.PasswordPrompt
	}
	client.OutputFormat = c.outputFormat
	c.prompt = "MultiRAG(" + mode + ")> "
	if mode == "user" {
		c.prompt = "MultiRAG(user/" + name + ")> "
	}
	engine := contextengine.NewEngine()
	engine.RegisterProvider(contextengine.NewDatasetProvider(&httpClientAdapter{client: client.HTTPClient}))
	engine.RegisterProvider(contextengine.NewFileProvider(&httpClientAdapter{client: client.HTTPClient}))
	engine.RegisterProvider(contextengine.NewSkillProvider(&skillCoreClient{client: client.HTTPClient, ctx: context.Background()}))
	c.contextEngine = engine
	return nil
}

func serverInfo(name string, config *ServerConfig, client *HTTPClient) map[string]interface{} {
	data := map[string]interface{}{"server": name, "configured": config != nil}
	if config == nil || client == nil {
		return data
	}
	data["host"] = net.JoinHostPort(client.Host, strconv.Itoa(client.Port))
	data["user_name"] = config.UserName
	data["password_configured"] = config.Password != ""
	data["api_key_configured"] = client.APIKey != ""
	data["logged_in"] = client.LoginToken != ""
	return data
}

// ShowCommonCurrent returns the selected connection and output settings.
func (c *CLI) CommonShowCurrent(cmd *Command) (ResponseIf, error) {
	if c.apiServers == nil {
		if err := c.initServers(); err != nil {
			return nil, err
		}
	}
	config := c.serverConfigs[c.activeAPI]
	name := c.activeAPI
	if c.client.ServerType == "admin" {
		config = c.adminConfig
		name = "admin"
	}
	data := serverInfo(name, config, c.client.HTTPClient)
	data["mode"] = c.client.ServerType
	data["output"] = c.outputFormat
	return &CommonDataResponse{Data: data}, nil
}

// executeCommon is the single dispatcher for local configuration in both modes.
func (c *CLI) executeCommon(cmd *Command) (ResponseIf, bool, error) {
	switch cmd.Type {
	case "add_api_server", "delete_api_server", "show_api_server", "list_api_server", "add_admin_server", "delete_admin_server", "show_admin_server", "save_config", "login_admin", "use_api_server", "use_admin_server":
	default:
		return nil, false, nil
	}
	if c.apiServers == nil {
		if err := c.initServers(); err != nil {
			return nil, true, err
		}
	}
	name, _ := cmd.Params["name"].(string)
	switch cmd.Type {
	case "use_api_server":
		if err := c.selectServer("user", name); err != nil {
			return nil, true, err
		}
	case "use_admin_server":
		if err := c.selectMode("admin"); err != nil {
			return nil, true, err
		}
	case "login_admin":
		if c.client.ServerType != "admin" {
			return nil, true, fmt.Errorf("LOGIN ADMIN requires admin mode")
		}
		return nil, true, c.client.LoginUser(cmd)
	case "show_admin_server":
		return &CommonDataResponse{Data: serverInfo("admin", c.adminConfig, c.AdminServerClient)}, true, nil
	case "show_api_server":
		if c.apiServers[name] == nil {
			return nil, true, fmt.Errorf("API server does not exist")
		}
		return &CommonDataResponse{Data: serverInfo(name, c.serverConfigs[name], c.apiServers[name].HTTPClient)}, true, nil
	case "list_api_server":
		names := make([]string, 0, len(c.apiServers))
		for name := range c.apiServers {
			names = append(names, name)
		}
		sort.Strings(names)
		rows := make([]map[string]interface{}, 0, len(names))
		for _, name := range names {
			rows = append(rows, serverInfo(name, c.serverConfigs[name], c.apiServers[name].HTTPClient))
		}
		return &CommonResponse{Data: rows}, true, nil
	case "add_api_server", "add_admin_server":
		host, _ := cmd.Params["host"].(string)
		token, _ := cmd.Params["token"].(string)
		kind := "user"
		if cmd.Type == "add_admin_server" {
			kind = "admin"
		} else if name == "" || c.apiServers[name] != nil {
			return nil, true, fmt.Errorf("API server name is empty or already exists")
		}
		config := &ServerConfig{Host: host, APIKey: token}
		client, err := newServerClient(kind, config)
		if err != nil {
			return nil, true, err
		}
		if kind == "admin" {
			if c.AdminServerClient != nil && c.AdminServerClient.LoginToken != "" {
				return nil, true, fmt.Errorf("logout before replacing admin server")
			}
			if c.AdminServerClient != nil {
				c.AdminServerClient.client.CloseIdleConnections()
			}
			c.AdminServerClient, c.adminConfig = client.HTTPClient, config
			if c.client.ServerType == "admin" {
				if err := c.selectMode("admin"); err != nil {
					return nil, true, err
				}
			}
		} else {
			c.apiServers[name] = client
			c.serverConfigs[name] = config
		}
	case "delete_api_server":
		if name == c.activeAPI {
			return nil, true, fmt.Errorf("cannot delete active API server")
		}
		if c.apiServers[name] == nil {
			return nil, true, fmt.Errorf("API server does not exist")
		}
		c.apiServers[name].HTTPClient.client.CloseIdleConnections()
		delete(c.apiServers, name)
		delete(c.serverConfigs, name)
	case "delete_admin_server":
		if c.AdminServerClient == nil {
			return nil, true, fmt.Errorf("admin server is not configured")
		}
		if c.client.ServerType == "admin" || c.AdminServerClient.LoginToken != "" {
			return nil, true, fmt.Errorf("leave admin mode and logout before deletion")
		}
		c.AdminServerClient.client.CloseIdleConnections()
		c.AdminServerClient = nil
		c.adminConfig = nil
	case "save_config":
		path, _ := cmd.Params["path"].(string)
		if err := c.saveServerConfig(path); err != nil {
			return nil, true, err
		}
	}
	return &SimpleResponse{Message: "Configuration updated"}, true, nil
}

func (c *CLI) saveServerConfig(path string) error {
	if strings.TrimSpace(path) == "" {
		return fmt.Errorf("configuration path required")
	}
	value := c.serverConfigs["default"]
	config := &ConfigFile{APIServers: map[string]*ServerConfig{}, AdminServer: c.adminConfig}
	if value != nil {
		config.Host = value.Host
		config.APIKey = value.APIKey
		config.UserName = value.UserName
		config.Password = value.Password
		config.PublicKeyFile = value.PublicKeyFile
	}
	for name, value := range c.serverConfigs {
		if name != "default" {
			config.APIServers[name] = value
		}
	}
	// Include current host changes and API keys; session tokens never persist.
	for name, client := range c.apiServers {
		item := ServerConfig{Host: net.JoinHostPort(client.HTTPClient.Host, strconv.Itoa(client.HTTPClient.Port)), APIKey: client.HTTPClient.APIKey}
		if saved := c.serverConfigs[name]; saved != nil {
			item.UserName = saved.UserName
			item.Password = saved.Password
			if item.APIKey != "" {
				item.UserName = ""
				item.Password = ""
			}
			item.PublicKeyFile = saved.PublicKeyFile
		}
		if name == "default" {
			config.Host = item.Host
			config.APIKey = item.APIKey
			config.UserName = item.UserName
			config.Password = item.Password
		} else {
			config.APIServers[name] = &item
		}
	}
	if c.AdminServerClient != nil {
		item := *c.adminConfig
		item.Host = net.JoinHostPort(c.AdminServerClient.Host, strconv.Itoa(c.AdminServerClient.Port))
		config.AdminServer = &item
	}
	data, err := yaml.Marshal(config)
	if err != nil {
		return fmt.Errorf("cannot encode configuration")
	}
	if info, err := os.Lstat(path); err == nil && !info.Mode().IsRegular() {
		return fmt.Errorf("configuration target must be a regular file")
	} else if err != nil && !os.IsNotExist(err) {
		return fmt.Errorf("cannot inspect configuration target")
	}
	file, err := os.CreateTemp(filepath.Dir(path), ".multirag-config-*")
	if err != nil {
		return fmt.Errorf("cannot create private configuration")
	}
	temporary := file.Name()
	defer os.Remove(temporary)
	if err = file.Chmod(0600); err == nil {
		_, err = file.Write(data)
	}
	if err == nil {
		err = file.Sync()
	}
	closeErr := file.Close()
	if err == nil {
		err = closeErr
	}
	if err != nil {
		return fmt.Errorf("cannot write configuration")
	}
	if err = os.Rename(temporary, path); err != nil {
		return fmt.Errorf("cannot replace configuration")
	}
	return nil
}
