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
	"bufio"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"sort"
	"strconv"
	"strings"

	"multirag/internal/common"
	"multirag/internal/entity"

	"github.com/google/uuid"
	"golang.org/x/term"
)

// LoginUserByCommand uses the selected connection for explicit and startup login.
func (c *MultiRAGClient) LoginUserByCommand(cmd *Command) (ResponseIf, error) {
	email, ok := cmd.Params["email"].(string)
	if !ok || strings.TrimSpace(email) == "" {
		return nil, fmt.Errorf("email not provided")
	}
	password, _ := cmd.Params["password"].(string)
	if err := c.LoginUserInteractive(email, password); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "Login successful"}, nil
}

// LoginUserInteractive performs interactive login with username and password.
func (c *MultiRAGClient) LoginUserInteractive(email, password string) error {
	var baseURL string
	switch c.ServerType {
	case "admin":
		baseURL = "/admin/login"
	case "user":
		baseURL = "/auth/login"
	default:
		return fmt.Errorf("invalid server type")
	}
	httpClient := c.HTTPClient
	resp, err := httpClient.Request("GET", c.pingPath(), "", nil, nil)
	if err != nil {
		return &authError{message: "login ping failed", cause: err}
	}
	if !pingResponseOK(resp) {
		return fmt.Errorf("server is down")
	}

	// Get password from user input (hidden)
	if password == "" && c.PasswordPrompt != nil {
		pwd, err := c.PasswordPrompt(fmt.Sprintf("password for %s: ", email))
		if err != nil {
			return fmt.Errorf("failed to read password: %w", err)
		}
		password = pwd
	} else if password == "" {
		fmt.Fprintf(os.Stderr, "password for %s: ", email)
		pwd, err := readPassword()
		if err != nil {
			return fmt.Errorf("failed to read password: %w", err)
		}
		password = pwd
	}
	password = strings.TrimSpace(password)

	// Login
	token, err := c.loginUser(httpClient, baseURL, email, password)
	if err != nil {
		return err
	}

	httpClient.LoginToken = token
	fmt.Fprintf(os.Stderr, "Login user %s successfully\n", email)
	return nil
}

// loginUser performs the actual login request
func (c *MultiRAGClient) loginUser(httpClient *HTTPClient, baseURL, email, password string) (string, error) {
	// Encrypt with the selected connection's RSA public key.
	encryptedPassword, err := c.encryptPassword(password)
	if err != nil {
		return "", fmt.Errorf("failed to encrypt password: %w", err)
	}

	payload := map[string]interface{}{
		"email":    email,
		"password": encryptedPassword,
	}

	if baseURL == "/auth/login" {
		delete(payload, "email")
		payload["username"] = email
	}

	resp, err := httpClient.Request("POST", baseURL, "", nil, payload)
	if err != nil {
		return "", &authError{message: "login request failed", cause: err}
	}

	if err := checkLoginResponse(resp); err != nil {
		return "", err
	}

	token := resp.Headers.Get("Authorization")
	if token == "" {
		return "", &authError{message: "login failed: missing Authorization header"}
	}

	return token, nil
}

// Logout ends the current session for both admin and user modes.
func (c *MultiRAGClient) Logout() (ResponseIf, error) {
	if c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("not logged in")
	}
	path, method := "/auth/logout", http.MethodPost
	var headers map[string]string
	if c.ServerType == "admin" {
		path, method = "/admin/logout", http.MethodPost
	} else {
		// Python's user auth dependency requires the Bearer scheme. The Go
		// user router accepts it too; admin retains its legacy raw token.
		token := strings.TrimPrefix(c.HTTPClient.LoginToken, "Bearer ")
		headers = map[string]string{"Authorization": "Bearer " + token}
	}
	resp, err := c.HTTPClient.Request(method, path, "web", headers, nil)
	if err != nil {
		return nil, fmt.Errorf("logout failed: %w", err)
	}
	if err := checkAuthResponse("logout", resp); err != nil {
		return nil, err
	}
	c.HTTPClient.LoginToken = ""
	return &SimpleResponse{Code: 0, Message: "Logout successful"}, nil
}

// ShowCurrentUser shows the current logged-in user information
// TODO: Implement showing current user information when API is available
func (c *MultiRAGClient) ShowCurrentUser(cmd *Command) (ResponseIf, error) {
	// TODO: Call the appropriate API to get current user information
	// Currently there is no /admin/user/info or /user/info API available
	// The /admin/auth API only verifies authorization, does not return user info
	return nil, fmt.Errorf("command 'SHOW CURRENT USER' is not yet implemented")
}

// readPassword reads a password from the terminal without echoing. Callers are
// expected to print their own prompt beforehand. Falls back to plain (visible)
// input when stdin is not a terminal (e.g. piped input).
func readPassword() (string, error) {
	if !term.IsTerminal(int(os.Stdin.Fd())) {
		return readPasswordFallback()
	}

	passwordBytes, err := term.ReadPassword(int(os.Stdin.Fd()))
	fmt.Fprintln(os.Stderr) // ReadPassword does not echo the trailing newline
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(passwordBytes)), nil
}

// readPasswordFallback reads password as plain text (fallback mode)
func readPasswordFallback() (string, error) {
	reader := bufio.NewReader(os.Stdin)
	password, err := reader.ReadString('\n')
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(password), nil
}

// ==================== Model provider pool ====================

func (c *MultiRAGClient) CommonAvailableProvidersCommand(cmd *Command) (ResponseIf, error) {
	endPoint := "/providers?available=true"
	auth := "api"
	if c.ServerType == "admin" {
		auth = "admin"
		endPoint = "/admin/providers?available=true"
	}

	return providerInventory(cmd.Type, endPoint, func(path string) (*Response, error) {
		return c.HTTPClient.Request("GET", path, auth, nil, nil)
	})
}

func (c *MultiRAGClient) CommonShowProviderCommand(cmd *Command) (ResponseIf, error) {
	return c.showProviderObject(cmd, "", false)
}

func (c *MultiRAGClient) showProviderObject(cmd *Command, suffix string, instance bool) (ResponseIf, error) {
	resp, err := c.providerRequest(cmd, http.MethodGet, suffix, instance, nil)
	if err != nil {
		return nil, fmt.Errorf("provider request failed")
	}
	if resp.StatusCode == http.StatusNotImplemented {
		return nil, fmt.Errorf("provider operation is not supported")
	}
	if err := checkResponse(cmd.Type, resp, true); err != nil {
		return nil, err
	}
	var result CommonDataResponse
	if json.Unmarshal(resp.Body, &result) != nil || result.Data == nil || result.Data["error"] != nil {
		return nil, fmt.Errorf("invalid provider response")
	}
	result.Duration = resp.Duration
	result.Message = ""
	return &result, nil
}

func (c *MultiRAGClient) CommonListModelsCommand(cmd *Command) (ResponseIf, error) {
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	endPoint := fmt.Sprintf("/providers/%s/models", url.PathEscape(providerName))
	auth := "api"
	if c.ServerType == "admin" {
		auth = "admin"
		endPoint = fmt.Sprintf("/admin/providers/%s/models", url.PathEscape(providerName))
	}

	return providerInventory(cmd.Type, endPoint, func(path string) (*Response, error) {
		return c.HTTPClient.Request("GET", path, auth, nil, nil)
	})
}

func (c *CLI) CommonShowProviderModelCommand(cmd *Command) (ResponseIf, error) {
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok || strings.TrimSpace(providerName) == "" {
		return nil, fmt.Errorf("provider_name required")
	}
	modelName, ok := cmd.Params["model_name"].(string)
	if !ok || strings.TrimSpace(modelName) == "" {
		return nil, fmt.Errorf("model_name required")
	}
	endpoint := fmt.Sprintf("/providers/%s/models/%s", url.PathEscape(providerName), url.PathEscape(modelName))
	resp, err := c.catalogRequest(endpoint)
	if err != nil {
		return nil, err
	}
	data, err := catalogResponseData(resp.Body)
	if err != nil {
		return nil, err
	}
	var row map[string]interface{}
	if err := json.Unmarshal(data, &row); err != nil || !validCatalogModel(row) {
		return nil, fmt.Errorf("invalid provider model")
	}
	return &CommonDataResponse{Data: row, Duration: resp.Duration}, nil
}

func (c *MultiRAGClient) APISetDefaultModelCommand(cmd *Command) (ResponseIf, error) {
	modelType, ok := cmd.Params["model_type"].(string)
	if !ok {
		return nil, fmt.Errorf("model_type not provided")
	}
	payload := map[string]any{"model_type": modelType}
	if raw, ok := cmd.Params["model_selector"].(string); ok {
		selected, err := modelSelectionPayload(raw)
		if err != nil {
			return nil, err
		}
		for k, v := range selected {
			if k == "provider_name" {
				k = "model_provider"
			}
			if k == "instance_name" {
				k = "model_instance"
			}
			payload[k] = v
		}
	} else {
		for _, k := range []string{"model_provider", "model_instance", "model_name"} {
			value, ok := cmd.Params[k].(string)
			if !ok || value == "" {
				return nil, fmt.Errorf("%s not provided", k)
			}
			payload[k] = value
		}
	}

	resp, err := c.HTTPClient.Request("PATCH", "/models/default", "web", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to set default model: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to set default model: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result SimpleResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to set default model: invalid JSON (%w)", err)
	}
	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

func (c *CLI) APIResetDefaultModelCommand(cmd *Command) (ResponseIf, error) {
	kind, _ := cmd.Params["model_type"].(string)
	if c.client.ServerType != "user" || kind == "" || c.client.HTTPClient.LoginToken == "" && c.client.HTTPClient.APIKey == "" {
		return nil, fmt.Errorf("authenticated user and model type required")
	}
	resp, err := c.client.HTTPClient.Request("PATCH", "/models/default", "api", nil, map[string]any{"model_type": kind})
	if err != nil {
		return nil, fmt.Errorf("default model reset failed")
	}
	if err := checkResponse(cmd.Type, resp, true); err != nil {
		return nil, err
	}
	return &SimpleResponse{Duration: resp.Duration}, nil
}

// systemCommand selects the listener and enforces its authentication scheme.
// The API listener uses Bearer sessions. Admin profiles hold a separate token.
func (c *CLI) systemCommand(cmd *Command, method, suffix string) (ResponseIf, error) {
	client := c.client.HTTPClient
	prefix, auth := "/system", "api"
	if c.client.ServerType == "admin" && strings.HasPrefix(cmd.Type, "admin_") && c.hasAdminSession() {
		client, prefix, auth = c.AdminServerClient, "/admin", "admin"
	} else if c.client.ServerType != "user" || !strings.HasPrefix(cmd.Type, "api_") || client.LoginToken == "" && client.APIKey == "" {
		return nil, fmt.Errorf("administrator session required")
	}
	var payload map[string]any
	if method == "PUT" {
		switch suffix {
		case "/config/log":
			level, _ := cmd.Params["level"].(string)
			if level == "" {
				return nil, fmt.Errorf("log level required")
			}
			payload = map[string]any{"level": level}
		case "/variables":
			name, _ := cmd.Params["var_name"].(string)
			value, ok := cmd.Params["var_value"].(string)
			if strings.TrimSpace(name) == "" || !ok {
				return nil, fmt.Errorf("variable name and value required")
			}
			payload = map[string]any{"var_name": name, "var_value": value}
		}
	}
	resp, err := client.RequestBounded(method, prefix+suffix, auth, nil, payload, 4<<20)
	if err != nil {
		return nil, fmt.Errorf("system request failed")
	}
	if err := checkResponse(cmd.Type, resp, true); err != nil {
		return nil, err
	}
	if method == "PUT" {
		return &MessageResponse{Message: "success"}, nil
	}
	if suffix == "/config/log" {
		var result CommonDataResponse
		if json.Unmarshal(resp.Body, &result) != nil || result.Data == nil {
			return nil, fmt.Errorf("invalid log response")
		}
		result.Duration = resp.Duration
		return &result, nil
	}
	var result CommonResponse
	if json.Unmarshal(resp.Body, &result) != nil || result.Data == nil {
		return nil, fmt.Errorf("invalid settings response")
	}
	for i, row := range result.Data {
		if suffix == "/environments" {
			name, _ := row["env"].(string)
			switch name {
			case "DOC_ENGINE", "DEFAULT_SUPERUSER_EMAIL", "DB_TYPE", "DEVICE", "STORAGE_IMPL":
				result.Data[i] = map[string]any{"env": name, "value": row["value"]}
			default:
				return nil, fmt.Errorf("unrecognized environment")
			}
			continue
		}
		name, _ := row["name"].(string)
		kind, _ := row["data_type"].(string)
		value, ok := row["value"].(string)
		if name == "" || kind == "" || !ok {
			return nil, fmt.Errorf("invalid variable")
		}
		result.Data[i] = common.FormatSystemSetting(entity.SystemSettings{Name: name, DataType: kind, Value: value})
	}
	result.Duration = resp.Duration
	return &result, nil
}

func (c *MultiRAGClient) APIListDefaultModelsCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" || c.HTTPClient.LoginToken == "" && c.HTTPClient.APIKey == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	resp, err := c.HTTPClient.Request("GET", "/models/default", "api", nil, nil)
	if err != nil {
		return nil, err
	}
	if err := checkResponse("list default models", resp, true); err != nil {
		return nil, err
	}
	var result DefaultModelsResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("invalid default-model response: %w", err)
	}
	result.Duration = resp.Duration
	return &result, nil
}

// CommonListAllModels reads static metadata, independent of tenant instances.
func (c *CLI) CommonListAllModels(cmd *Command) (ResponseIf, error) {
	endpoint := "/all-models"
	query := url.Values{}
	for _, key := range []string{"page", "page_size"} {
		if value, exists := cmd.Params[key]; exists {
			n, ok := value.(int)
			if !ok {
				return nil, fmt.Errorf("invalid %s", key)
			}
			query.Set(key, strconv.Itoa(n))
		}
	}
	if len(query) != 0 {
		if _, _, err := common.CatalogPagination(query.Encode()); err != nil {
			return nil, err
		}
		endpoint += "?" + query.Encode()
	}
	resp, err := c.catalogRequest(endpoint)
	if err != nil {
		return nil, err
	}
	data, err := catalogResponseData(resp.Body)
	if err != nil {
		return nil, err
	}
	var rows []map[string]interface{}
	if err := json.Unmarshal(data, &rows); err != nil || rows == nil {
		return nil, fmt.Errorf("invalid catalog list")
	}
	for _, row := range rows {
		if !validCatalogModel(row) {
			return nil, fmt.Errorf("invalid catalog model")
		}
	}
	return &CommonResponse{Data: rows, Duration: resp.Duration}, nil
}

func (c *CLI) CommonShowModelCommand(cmd *Command) (ResponseIf, error) {
	name, ok := cmd.Params["model_name"].(string)
	if !ok || strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("model_name required")
	}
	encodedModelName := common.EncodeToBase64(name)
	resp, err := c.catalogRequest("/all-models/" + url.PathEscape(encodedModelName))
	if err != nil {
		return nil, err
	}
	data, err := catalogResponseData(resp.Body)
	if err != nil {
		return nil, err
	}
	var row map[string]interface{}
	if err := json.Unmarshal(data, &row); err != nil || !validCatalogModel(row) {
		return nil, fmt.Errorf("invalid catalog detail")
	}
	return &CommonDataResponse{Data: row, Duration: resp.Duration}, nil
}

func (c *CLI) catalogRequest(endpoint string) (*Response, error) {
	var httpClient *HTTPClient
	auth := "api"
	switch c.client.ServerType {
	case "admin":
		if !c.hasAdminSession() {
			return nil, fmt.Errorf("admin session required")
		}
		httpClient = c.AdminServerClient
		endpoint = "/admin" + endpoint
		auth = "admin"
	case "user":
		httpClient = c.client.HTTPClient
	default:
		return nil, fmt.Errorf("invalid server type")
	}
	response, err := httpClient.Request(http.MethodGet, endpoint, auth, nil, nil)
	if err != nil {
		return nil, fmt.Errorf("catalog request failed: %w", err)
	}
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("catalog request failed: HTTP %d", response.StatusCode)
	}
	return response, nil
}

func catalogResponseData(body []byte) (json.RawMessage, error) {
	var envelope struct {
		Code *int            `json:"code"`
		Data json.RawMessage `json:"data"`
	}
	if err := json.Unmarshal(body, &envelope); err != nil || envelope.Code == nil {
		return nil, fmt.Errorf("invalid catalog response")
	}
	if *envelope.Code != 0 {
		return nil, fmt.Errorf("catalog request failed (code %d)", *envelope.Code)
	}
	if len(envelope.Data) == 0 || string(envelope.Data) == "null" {
		return nil, fmt.Errorf("missing catalog data")
	}
	return envelope.Data, nil
}

func validCatalogModel(row map[string]interface{}) bool {
	name, ok := row["name"].(string)
	return ok && strings.TrimSpace(name) != ""
}

// providerRequest selects the authenticated surface before sending any credentials.
func (c *MultiRAGClient) providerRequest(cmd *Command, method, suffix string, instance bool, payload map[string]any) (*Response, error) {
	provider, ok := cmd.Params["provider_name"].(string)
	if !ok || strings.TrimSpace(provider) == "" {
		return nil, fmt.Errorf("provider name required")
	}
	path := "/providers/" + url.PathEscape(provider)
	if instance {
		name, ok := cmd.Params["instance_name"].(string)
		if !ok || strings.TrimSpace(name) == "" {
			return nil, fmt.Errorf("instance name required")
		}
		path += "/instances/" + url.PathEscape(name)
	}
	auth := "api"
	if c.ServerType == "admin" {
		if c.HTTPClient.LoginToken == "" || !strings.HasPrefix(cmd.Type, "admin_") {
			return nil, fmt.Errorf("admin session required")
		}
		path = "/admin" + path
		auth = "admin"
	} else if c.ServerType != "user" || strings.HasPrefix(cmd.Type, "admin_") || c.HTTPClient.LoginToken == "" && c.HTTPClient.APIKey == "" {
		return nil, fmt.Errorf("user authentication required")
	}
	if method != http.MethodGet || suffix == "/connection" {
		if auth == "api" && suffix == "/connection" {
			// CHECK validates credentials. It never spends tokens or updates model verification.
			suffix += "?connection_only=true"
		}
		resp, err := c.HTTPClient.RequestBounded(method, path+suffix, auth, nil, payload, 64*1024)
		if err != nil {
			return nil, fmt.Errorf("provider request failed")
		}
		return resp, nil
	}
	return c.HTTPClient.Request(method, path+suffix, auth, nil, nil)
}
func (c *MultiRAGClient) CommonListProviderInstancesCommand(cmd *Command) (ResponseIf, error) {
	return providerInventory(cmd.Type, "/instances", func(path string) (*Response, error) {
		return c.providerRequest(cmd, http.MethodGet, path, false, nil)
	})
}
func (c *MultiRAGClient) CommonShowProviderInstanceCommand(cmd *Command) (ResponseIf, error) {
	return c.showProviderObject(cmd, "", true)
}
func (c *MultiRAGClient) CommonShowProviderInstanceBalanceCommand(cmd *Command) (ResponseIf, error) {
	return c.showProviderObject(cmd, "/balance", true)
}
func (c *MultiRAGClient) CommonListInstanceModelsCommand(cmd *Command) (ResponseIf, error) {
	return providerInventory(cmd.Type, "/models", func(path string) (*Response, error) {
		return c.providerRequest(cmd, http.MethodGet, path, true, nil)
	})
}

// CommonListInstanceModelsSyncCommand reads the provider's supported inventory.
// It never installs or updates tenant models.
func (c *MultiRAGClient) CommonListInstanceModelsSyncCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "user" {
		return nil, fmt.Errorf("SYNC requires user mode")
	}
	return providerInventory(cmd.Type, "/models?supported=true", func(path string) (*Response, error) {
		return c.providerRequest(cmd, http.MethodGet, path, true, nil)
	})
}

// Go returns the complete array. The Python provider API returns a one-based
// page of items. Read the remaining pages before rendering either as one list.
func providerInventory(operation, path string, fetch func(string) (*Response, error)) (ResponseIf, error) {
	result := &CommonResponse{Data: []map[string]any{}}
	total, size := -1, 0
	for page := 1; page <= 1000; page++ {
		target := path
		if page > 1 {
			sep := "?"
			if strings.Contains(path, "?") {
				sep = "&"
			}
			target += fmt.Sprintf("%spage=%d&page_size=%d", sep, page, size)
		}
		resp, err := fetch(target)
		if err != nil {
			return nil, err
		}
		if resp.StatusCode == http.StatusNotImplemented {
			return nil, fmt.Errorf("%s is not supported", operation)
		}
		if err := checkResponse(operation, resp, true); err != nil {
			return nil, err
		}
		var envelope struct {
			Data json.RawMessage `json:"data"`
		}
		if err := json.Unmarshal(resp.Body, &envelope); err != nil || len(envelope.Data) == 0 {
			return nil, fmt.Errorf("%s: missing inventory", operation)
		}
		var rows []map[string]any
		if envelope.Data[0] == '[' && page == 1 {
			if err := json.Unmarshal(envelope.Data, &rows); err != nil {
				return nil, fmt.Errorf("%s: invalid inventory", operation)
			}
			total = len(rows)
		} else {
			var data struct {
				Items    []map[string]any `json:"items"`
				Page     int              `json:"page"`
				PageSize int              `json:"page_size"`
				Total    *int             `json:"total"`
			}
			if err := json.Unmarshal(envelope.Data, &data); err != nil || data.Items == nil || data.Total == nil || data.Page != page || data.PageSize < 1 || data.PageSize > 100 {
				return nil, fmt.Errorf("%s: invalid inventory page", operation)
			}
			if page == 1 {
				total, size = *data.Total, data.PageSize
			}
			if total != *data.Total || size != data.PageSize || total < len(result.Data) || len(data.Items) != min(size, total-len(result.Data)) {
				return nil, fmt.Errorf("%s: inconsistent inventory page", operation)
			}
			rows = data.Items
		}
		for _, row := range rows {
			if _, failed := row["error"]; row == nil || failed {
				return nil, fmt.Errorf("%s: invalid inventory row", operation)
			}
			if strings.HasSuffix(operation, "_models_sync") || strings.HasSuffix(operation, "_provider_models") {
				if name, ok := row["model_name"].(string); ok && size > 0 && row["name"] == nil {
					row["name"] = name
					delete(row, "model_name")
				}
				if !validCatalogModel(row) {
					return nil, fmt.Errorf("supported model requires name")
				}
			}
		}
		result.Duration += resp.Duration
		result.Data = append(result.Data, rows...)
		if len(result.Data) == total {
			return result, nil
		}
	}
	return nil, fmt.Errorf("%s: inventory exceeds page limit", operation)
}

func decodeAPIRows(operation string, resp *Response) (*CommonResponse, error) {
	if err := checkResponse(operation, resp, true); err != nil {
		return nil, err
	}
	var result CommonResponse
	if err := json.Unmarshal(resp.Body, &result); err != nil || result.Data == nil {
		return nil, fmt.Errorf("%s: invalid list", operation)
	}
	for _, row := range result.Data {
		if _, failed := row["error"]; row == nil || failed {
			return nil, fmt.Errorf("%s: invalid entry", operation)
		}
	}
	result.Duration = resp.Duration
	return &result, nil
}

func providerOperation(resp *Response, err error) (ResponseIf, error) {
	if err != nil {
		return nil, err
	}
	if resp.StatusCode == http.StatusNotImplemented {
		return nil, fmt.Errorf("provider operation is not supported")
	}
	return HandleSimpleResponse(resp, "provider operation")
}
func (c *MultiRAGClient) CommonCheckProviderWithKeyCommand(cmd *Command) (ResponseIf, error) {
	payload := make(map[string]interface{})
	for _, field := range []string{"api_key", "region", "base_url"} {
		value, present := cmd.Params[field]
		if !present && field != "api_key" {
			continue
		}
		text, ok := value.(string)
		if !ok {
			return nil, fmt.Errorf("%s must be a string", field)
		}
		payload[field] = text
	}

	return providerOperation(c.providerRequest(cmd, http.MethodPost, "/connection", false, payload))
}
func (c *MultiRAGClient) CommonCheckProviderConnectionCommand(cmd *Command) (ResponseIf, error) {
	return providerOperation(c.providerRequest(cmd, http.MethodGet, "/connection", true, nil))
}
func (c *MultiRAGClient) CommonAlterProviderInstanceCommand(cmd *Command) (ResponseIf, error) {
	payload := map[string]any{}
	for _, field := range []string{"instance_name", "api_key"} {
		if value, present := cmd.Params["new_"+field]; present {
			text, ok := value.(string)
			if !ok || field == "instance_name" && strings.TrimSpace(text) == "" {
				return nil, fmt.Errorf("invalid %s", field)
			}
			payload[field] = text
		}
	}
	if len(payload) == 0 {
		return nil, fmt.Errorf("instance changes required")
	}
	return providerOperation(c.providerRequest(cmd, http.MethodPut, "", true, payload))
}
func (c *MultiRAGClient) CommonEnableOrDisableModelCommand(cmd *Command, status string) (ResponseIf, error) {
	model, ok := cmd.Params["model_name"].(string)
	if !ok || strings.TrimSpace(model) == "" || status != "active" && status != "inactive" {
		return nil, fmt.Errorf("model name and status required")
	}
	return providerOperation(c.providerRequest(cmd, http.MethodPatch, "/models/"+url.PathEscape(model), true, map[string]any{"status": status}))
}

func (c *CLI) AddAPIServerCommand(cmd *Command) (ResponseIf, error) {
	name, _ := cmd.Params["server_name"].(string)
	if strings.TrimSpace(name) == "" || c.apiServers[name] != nil {
		return nil, fmt.Errorf("API server name is empty or already exists")
	}
	host, _ := cmd.Params["host"].(string)
	config := &ServerConfig{Host: host}
	client, err := newServerClient("user", config)
	if err != nil {
		return nil, err
	}
	c.apiServers[name], c.serverConfigs[name] = client, config
	return &SimpleResponse{Message: "API server added successfully"}, nil
}

func (c *CLI) DeleteAPIServerCommand(cmd *Command) (ResponseIf, error) {
	name, _ := cmd.Params["server_name"].(string)
	if name == c.activeAPI {
		return nil, fmt.Errorf("cannot delete active API server")
	}
	if c.apiServers[name] == nil {
		return nil, fmt.Errorf("API server does not exist")
	}
	c.apiServers[name].HTTPClient.client.CloseIdleConnections()
	delete(c.apiServers, name)
	delete(c.serverConfigs, name)
	if c.lastAPI == name {
		c.lastAPI = "default"
	}
	return &SimpleResponse{Message: "API server deleted successfully"}, nil
}

func (c *CLI) AddAdminServerCommand(cmd *Command) (ResponseIf, error) {
	if c.client.ServerType == "admin" {
		return nil, fmt.Errorf("cannot add admin server in admin mode")
	}
	if c.AdminServerClient != nil && c.AdminServerClient.LoginToken != "" {
		return nil, fmt.Errorf("logout before replacing admin server")
	}
	host, _ := cmd.Params["host"].(string)
	config := &ServerConfig{Host: host}
	client, err := newServerClient("admin", config)
	if err != nil {
		return nil, err
	}
	if c.AdminServerClient != nil {
		c.AdminServerClient.client.CloseIdleConnections()
	}
	c.AdminServerClient, c.adminConfig = client.HTTPClient, config
	return &SimpleResponse{Message: "Admin server added successfully"}, nil
}

func (c *CLI) DeleteAdminServerCommand(cmd *Command) (ResponseIf, error) {
	if c.AdminServerClient == nil {
		return nil, fmt.Errorf("admin server is not configured")
	}
	if c.client.ServerType == "admin" {
		return nil, fmt.Errorf("cannot delete current admin server")
	}
	c.AdminServerClient.client.CloseIdleConnections()
	c.AdminServerClient.LoginToken = ""
	c.AdminServerClient = nil
	c.adminConfig = nil
	return &SimpleResponse{Message: "Admin server deleted successfully"}, nil
}

// A dataset name may itself look like a UUID. Only DOCUMENTS permits an ID.
func (c *MultiRAGClient) getDatasetIDByName(reference string) (string, error) {
	match := ""
	for page := 1; page <= 100; page++ {
		query := url.Values{"keywords": {reference}, "page": {fmt.Sprint(page)}, "page_size": {"100"}}
		response, err := c.HTTPClient.RequestBounded("GET", "/datasets?"+query.Encode(), "api", nil, nil, 4*1024*1024)
		if err != nil {
			return "", err
		}
		if err := checkAuthResponse("resolve dataset", response); err != nil {
			return "", err
		}
		var envelope struct {
			Data *[]struct {
				ID   string `json:"id"`
				Name string `json:"name"`
			} `json:"data"`
			Total *int `json:"total_datasets"`
		}
		if err := json.Unmarshal(response.Body, &envelope); err != nil || envelope.Data == nil {
			return "", fmt.Errorf("invalid dataset list")
		}
		for _, dataset := range *envelope.Data {
			if dataset.Name != reference {
				continue
			}
			if match != "" {
				return "", fmt.Errorf("dataset name is ambiguous; use its ID")
			}
			id, err := uuid.Parse(dataset.ID)
			if err != nil || id == uuid.Nil {
				return "", fmt.Errorf("invalid resolved dataset ID")
			}
			match = strings.ReplaceAll(id.String(), "-", "")
		}
		if len(*envelope.Data) < 100 || envelope.Total != nil && *envelope.Total <= page*100 {
			if match == "" {
				return "", fmt.Errorf("dataset name not found")
			}
			return match, nil
		}
	}
	return "", fmt.Errorf("dataset name lookup exceeds limit; use its ID")
}

// CommonShowCurrentCommand returns the selected connection and output settings.
func (c *CLI) CommonShowCurrentCommand(cmd *Command) (ResponseIf, error) {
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

func (c *CLI) CommonUseAPIServerCommand(cmd *Command) (ResponseIf, error) {
	name, _ := cmd.Params["server_name"].(string)
	if err := c.selectServer("user", name); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "Configuration updated"}, nil
}

func (c *CLI) CommonUseAdminServerCommand(cmd *Command) (ResponseIf, error) {
	if err := c.selectMode("admin"); err != nil {
		return nil, err
	}
	return &SimpleResponse{Message: "Configuration updated"}, nil
}

func (c *CLI) CommonListAPIServersCommand(cmd *Command) (ResponseIf, error) {
	if c.apiServers == nil {
		if err := c.initServers(); err != nil {
			return nil, err
		}
	}
	names := make([]string, 0, len(c.apiServers))
	for name := range c.apiServers {
		names = append(names, name)
	}
	sort.Strings(names)
	rows := make([]map[string]interface{}, 0, len(names))
	for _, name := range names {
		rows = append(rows, serverInfo(name, c.serverConfigs[name], c.apiServers[name].HTTPClient))
	}
	return &CommonResponse{Data: rows}, nil
}
