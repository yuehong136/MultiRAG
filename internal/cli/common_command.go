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
	"strings"

	"golang.org/x/term"
)

// LoginUserInteractive performs interactive login with username and password
func (c *MultiRAGClient) LoginUserInteractive(username, password string) error {
	resp, err := c.HTTPClient.Request("GET", c.pingPath(), "", nil, nil)
	if err != nil {
		return &authError{message: "login ping failed", cause: err}
	}
	if !pingResponseOK(resp) {
		return fmt.Errorf("server is down")
	}

	// If password is not provided, prompt for it
	if password == "" {
		fmt.Printf("password for %s: ", username)
		var err error
		password, err = readPassword()
		if err != nil {
			return fmt.Errorf("failed to read password: %w", err)
		}
		password = strings.TrimSpace(password)
	}

	// Login
	token, err := c.loginUser(username, password)
	if err != nil {
		return err
	}

	c.HTTPClient.LoginToken = token
	fmt.Printf("Login user %s successfully\n", username)
	return nil
}

// LoginUser performs user login
func (c *MultiRAGClient) LoginUser(cmd *Command) error {
	resp, err := c.HTTPClient.Request("GET", c.pingPath(), "", nil, nil)
	if err != nil {
		return &authError{message: "login ping failed", cause: err}
	}
	if !pingResponseOK(resp) {
		return fmt.Errorf("server is down")
	}

	email, ok := cmd.Params["email"].(string)
	if !ok {
		return fmt.Errorf("email not provided")
	}

	// Get password from user input (hidden)
	password, _ := cmd.Params["password"].(string)
	if password == "" && c.PasswordPrompt != nil {
		pwd, err := c.PasswordPrompt(fmt.Sprintf("password for %s: ", email))
		if err != nil {
			return fmt.Errorf("failed to read password: %w", err)
		}
		password = pwd
	} else if password == "" {
		fmt.Printf("password for %s: ", email)
		pwd, err := readPassword()
		if err != nil {
			return fmt.Errorf("failed to read password: %w", err)
		}
		password = pwd
	}
	password = strings.TrimSpace(password)

	// Login
	token, err := c.loginUser(email, password)
	if err != nil {
		return err
	}

	c.HTTPClient.LoginToken = token
	fmt.Printf("Login user %s successfully\n", email)
	return nil
}

// loginUser performs the actual login request
func (c *MultiRAGClient) loginUser(email, password string) (string, error) {
	// Encrypt with the selected connection's RSA public key.
	encryptedPassword, err := c.encryptPassword(password)
	if err != nil {
		return "", fmt.Errorf("failed to encrypt password: %w", err)
	}

	payload := map[string]interface{}{
		"email":    email,
		"password": encryptedPassword,
	}

	var path string
	if c.ServerType == "admin" {
		path = "/admin/login"
	} else {
		path = "/auth/login"
		delete(payload, "email")
		payload["username"] = email
	}

	resp, err := c.HTTPClient.Request("POST", path, "", nil, payload)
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
	fmt.Println() // ReadPassword does not echo the trailing newline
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
	if c.ServerType == "admin" {
		endPoint = "/admin/providers?available=true"
	}

	resp, err := c.HTTPClient.Request("GET", endPoint, "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list providers: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list providers: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to list providers: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

func (c *MultiRAGClient) CommonShowProviderCommand(cmd *Command) (ResponseIf, error) {
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	endPoint := fmt.Sprintf("/providers/%s", providerName)
	if c.ServerType == "admin" {
		endPoint = fmt.Sprintf("/admin/providers/%s", url.PathEscape(providerName))
	}

	resp, err := c.HTTPClient.Request("GET", endPoint, "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to show provider: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to show provider: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonDataResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to show provider: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

func (c *MultiRAGClient) CommonListModelsCommand(cmd *Command) (ResponseIf, error) {
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	endPoint := fmt.Sprintf("/providers/%s/models", providerName)
	if c.ServerType == "admin" {
		endPoint = fmt.Sprintf("/admin/providers/%s/models", url.PathEscape(providerName))
	}

	resp, err := c.HTTPClient.Request("GET", endPoint, "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list models: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list models: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to list models: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

func (c *MultiRAGClient) ListSupportedModels(cmd *Command) (ResponseIf, error) {
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}
	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance_name not provided")
	}

	endpoint := fmt.Sprintf("/providers/%s/instances/%s/models?supported=true", providerName, instanceName)
	if c.ServerType == "admin" {
		endpoint = fmt.Sprintf("/admin/providers/%s/instances/%s/models?supported=true", providerName, instanceName)
	}
	authKind := "api"
	if c.ServerType == "admin" {
		authKind = "admin"
	}
	resp, err := c.HTTPClient.Request("GET", endpoint, authKind, nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list supported models: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("failed to list supported models: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}
	data, err := catalogResponseData(resp.Body)
	if err != nil {
		return nil, fmt.Errorf("invalid supported-model response: %w", err)
	}
	var rows []map[string]interface{}
	if err := json.Unmarshal(data, &rows); err != nil || rows == nil {
		return nil, fmt.Errorf("invalid supported-model list")
	}
	for _, row := range rows {
		if !validCatalogModel(row) {
			return nil, fmt.Errorf("supported model requires name")
		}
	}
	return &CommonResponse{Data: rows}, nil
}

func (c *MultiRAGClient) CommonShowProviderModelCommand(cmd *Command) (ResponseIf, error) {
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}
	modelName, ok := cmd.Params["model_name"].(string)
	if !ok {
		return nil, fmt.Errorf("model_name not provided")
	}

	endPoint := fmt.Sprintf("/providers/%s/models/%s", providerName, modelName)
	if c.ServerType == "admin" {
		endPoint = fmt.Sprintf("/admin/providers/%s/models/%s", url.PathEscape(providerName), url.PathEscape(modelName))
	}

	resp, err := c.HTTPClient.Request("GET", endPoint, "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to show model: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to show model: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonDataResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to show model: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

func (c *MultiRAGClient) SetDefaultModel(cmd *Command) (ResponseIf, error) {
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

func (c *MultiRAGClient) ListDefaultModels(cmd *Command) (ResponseIf, error) {
	resp, err := c.HTTPClient.Request("GET", "/models/default", "web", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list default models: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list default models: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result DefaultModelsResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to list default models: invalid JSON (%w)", err)
	}
	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

// ListAllModels reads static metadata, independent of tenant instances.
func (c *MultiRAGClient) ListAllModels(cmd *Command) (ResponseIf, error) {
	if c.ServerType == "admin" {
		payload := map[string]interface{}{}
		resp, err := c.HTTPClient.Request("GET", "/admin/all-models", "admin", nil, payload)
		if err != nil {
			return nil, err
		}
		if err = checkResponse("catalog", resp, true); err != nil {
			return nil, err
		}
		result, err := decodeAdminRows(cmd, resp, err)
		if err != nil {
			return nil, err
		}
		for _, row := range result.(*CommonResponse).Data {
			if !validCatalogModel(row) {
				return nil, fmt.Errorf("invalid catalog model")
			}
		}
		return result, nil
	}

	body, err := c.catalogRequest("/all-models")
	if err != nil {
		return nil, err
	}
	data, err := catalogResponseData(body)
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
	return &CommonResponse{Data: rows}, nil
}

func (c *MultiRAGClient) CommonShowModel(cmd *Command) (ResponseIf, error) {
	if c.ServerType == "admin" {
		name, ok := cmd.Params["model_name"].(string)
		if !ok || strings.TrimSpace(name) == "" {
			return nil, fmt.Errorf("model_name required")
		}
		payload := map[string]interface{}{"model_name": name}
		resp, err := c.HTTPClient.Request("GET", "/admin/all-models", "admin", nil, payload)
		if err != nil {
			return nil, err
		}
		if err = checkResponse("catalog", resp, true); err != nil {
			return nil, err
		}
		result, err := decodeAdminObject(cmd, resp, err)
		if err != nil {
			return nil, err
		}
		if !validCatalogModel(result.(*CommonDataResponse).Data) {
			return nil, fmt.Errorf("invalid catalog detail")
		}
		return result, nil
	}

	name, ok := cmd.Params["model_name"].(string)
	if !ok || strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("model_name required")
	}
	body, err := c.catalogRequest("/all-models/detail?" + url.Values{"model_name": {name}}.Encode())
	if err != nil {
		return nil, err
	}
	data, err := catalogResponseData(body)
	if err != nil {
		return nil, err
	}
	var row map[string]interface{}
	if err := json.Unmarshal(data, &row); err != nil || !validCatalogModel(row) {
		return nil, fmt.Errorf("invalid catalog detail")
	}
	return &CommonDataResponse{Data: row}, nil
}

func (c *MultiRAGClient) catalogRequest(endpoint string) ([]byte, error) {
	auth := "web"
	if c.ServerType == "admin" {
		endpoint = "/admin" + endpoint
		auth = "admin"
	}
	response, err := c.HTTPClient.Request("GET", endpoint, auth, nil, nil)
	if err != nil {
		return nil, fmt.Errorf("catalog request failed: %w", err)
	}
	if response.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("catalog request failed: HTTP %d", response.StatusCode)
	}
	return response.Body, nil
}

// catalogResponseData requires an explicit business status and payload. Missing
// fields and JSON null must never become successful zero-value responses.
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
