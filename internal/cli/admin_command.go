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
	"encoding/json"
	"fmt"
	"net/url"
)

// ListDatasets lists datasets for a specific user (admin mode)
func (c *MultiRAGClient) ListDatasets(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	// Check for benchmark iterations
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode - return raw result for benchmark stats
		return c.HTTPClient.RequestWithIterations("GET", fmt.Sprintf("/admin/users/%s/datasets", userName), "admin", nil, nil, iterations)
	}

	resp, err := c.HTTPClient.Request("GET", fmt.Sprintf("/admin/users/%s/datasets", userName), "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list datasets: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list datasets: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	data, ok := resJSON["data"].([]interface{})
	if !ok {
		return nil, fmt.Errorf("invalid response format")
	}

	// Convert to slice of maps and remove avatar
	tableData := make([]map[string]interface{}, 0, len(data))
	for _, item := range data {
		if itemMap, ok := item.(map[string]interface{}); ok {
			delete(itemMap, "avatar")
			tableData = append(tableData, itemMap)
		}
	}

	return &CommonResponse{Code: 0, Data: tableData}, nil
}

// GrantAdmin grants admin privileges to a user (admin mode only)
func (c *MultiRAGClient) GrantAdmin(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/admin", userName), "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to grant admin: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to grant admin: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to grant admin: %s", msg)
	}

	return &SimpleResponse{Code: 0, Message: fmt.Sprintf("Admin role granted to user: %s", userName)}, nil
}

// RevokeAdmin revokes admin privileges from a user (admin mode only)
func (c *MultiRAGClient) RevokeAdmin(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	resp, err := c.HTTPClient.Request("DELETE", fmt.Sprintf("/admin/users/%s/admin", userName), "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to revoke admin: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to revoke admin: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to revoke admin: %s", msg)
	}

	return &SimpleResponse{Code: 0, Message: fmt.Sprintf("Admin role revoked from user: %s", userName)}, nil
}

// CreateUser creates a new user (admin mode only)
func (c *MultiRAGClient) CreateUser(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	password, ok := cmd.Params["password"].(string)
	if !ok {
		return nil, fmt.Errorf("password not provided")
	}

	// Encrypt password using RSA
	encryptedPassword, err := c.encryptPassword(password)
	if err != nil {
		return nil, fmt.Errorf("failed to encrypt password: %w", err)
	}

	payload := map[string]interface{}{
		"username": userName,
		"password": encryptedPassword,
		"role":     "user",
	}

	resp, err := c.HTTPClient.Request("POST", "/admin/users", "admin", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to create user: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to create user: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to create user: %s", msg)
	}

	return &SimpleResponse{Code: 0, Message: fmt.Sprintf("User created successfully: %s", userName)}, nil
}

// ActivateUser activates or deactivates a user (admin mode only)
func (c *MultiRAGClient) ActivateUser(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	activateStatus, ok := cmd.Params["activate_status"].(string)
	if !ok {
		return nil, fmt.Errorf("activate_status not provided")
	}

	// Validate activate_status
	if activateStatus != "on" && activateStatus != "off" {
		return nil, fmt.Errorf("activate_status must be 'on' or 'off'")
	}

	payload := map[string]interface{}{
		"activate_status": activateStatus,
	}

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/activate", userName), "admin", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to update user activate status: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to update user activate status: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to update user activate status: %s", msg)
	}

	return &SimpleResponse{Code: 0, Message: fmt.Sprintf("User '%s' activate status set to '%s'", userName, activateStatus)}, nil
}

// AlterUserPassword changes a user's password (admin mode only)
func (c *MultiRAGClient) AlterUserPassword(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	password, ok := cmd.Params["password"].(string)
	if !ok {
		return nil, fmt.Errorf("password not provided")
	}

	// Encrypt password using RSA
	encryptedPassword, err := c.encryptPassword(password)
	if err != nil {
		return nil, fmt.Errorf("failed to encrypt password: %w", err)
	}

	payload := map[string]interface{}{
		"new_password": encryptedPassword,
	}

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/password", userName), "admin", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to change user password: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to change user password: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to change user password: %s", msg)
	}

	return &SimpleResponse{Code: 0, Message: fmt.Sprintf("Password changed for user: %s", userName)}, nil
}

// DropUser deletes a user (admin mode only)
func (c *MultiRAGClient) DropUser(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	resp, err := c.HTTPClient.Request("DELETE", fmt.Sprintf("/admin/users/%s", userName), "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to delete user: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to delete user: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}

	code, ok := resJSON["code"].(float64)
	if !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to delete user: %s", msg)
	}

	return &SimpleResponse{Code: 0, Message: fmt.Sprintf("User deleted: %s", userName)}, nil
}

// GenerateAdminToken generates an API token for a user (admin mode only)
func (c *MultiRAGClient) GenerateAdminToken(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	resp, err := c.HTTPClient.Request("POST", fmt.Sprintf("/admin/users/%s/keys", userName), "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to generate token: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to generate token: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}
	if code, ok := resJSON["code"].(float64); !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to generate token: %s", msg)
	}

	data, _ := resJSON["data"].(map[string]interface{})
	if data == nil {
		data = map[string]interface{}{}
	}
	delete(data, "create_time")
	delete(data, "update_time")
	delete(data, "update_date")
	return &CommonDataResponse{Code: 0, Data: data}, nil
}

// ListAdminTokens lists all API tokens for a user (admin mode only)
func (c *MultiRAGClient) ListAdminTokens(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	resp, err := c.HTTPClient.Request("GET", fmt.Sprintf("/admin/users/%s/keys", userName), "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list tokens: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list tokens: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}
	if code, ok := resJSON["code"].(float64); !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to list tokens: %s", msg)
	}

	tableData := make([]map[string]interface{}, 0)
	if data, ok := resJSON["data"].([]interface{}); ok {
		for _, item := range data {
			if m, ok := item.(map[string]interface{}); ok {
				delete(m, "dialog_id")
				delete(m, "source")
				delete(m, "create_time")
				delete(m, "update_time")
				delete(m, "update_date")
				tableData = append(tableData, m)
			}
		}
	}
	return &CommonResponse{Code: 0, Data: tableData}, nil
}

// DropAdminToken deletes an API token for a user (admin mode only)
func (c *MultiRAGClient) DropAdminToken(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	token, ok := cmd.Params["token"].(string)
	if !ok {
		return nil, fmt.Errorf("token not provided")
	}

	// URL encode the token to handle special characters
	encodedToken := url.QueryEscape(token)

	resp, err := c.HTTPClient.Request("DELETE", fmt.Sprintf("/admin/users/%s/keys/%s", userName, encodedToken), "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to drop token: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to drop token: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	resJSON, err := resp.JSON()
	if err != nil {
		return nil, fmt.Errorf("invalid JSON response: %w", err)
	}
	if code, ok := resJSON["code"].(float64); !ok || code != 0 {
		msg, _ := resJSON["message"].(string)
		return nil, fmt.Errorf("failed to drop token: %s", msg)
	}

	return &SimpleResponse{Code: 0, Message: "Token dropped successfully"}, nil
}

// ShowAdminVersion shows the admin server version (admin mode only).
// Aligned with the admin server /api/v1/admin/version endpoint.
func (c *MultiRAGClient) ShowAdminVersion(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	// Check for benchmark iterations
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode - return raw result for benchmark stats
		return c.HTTPClient.RequestWithIterations("GET", "/admin/version", "admin", nil, nil, iterations)
	}

	resp, err := c.HTTPClient.Request("GET", "/admin/version", "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to show admin version: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to show admin version: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonDataResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("show admin version failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}
	result.Duration = 0
	return &result, nil
}

// ListAdminTasks lists ingestion task summaries in admin mode.
func (c *MultiRAGClient) ListAdminTasks(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}
	resp, err := c.HTTPClient.Request("GET", "/admin/tasks", "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list ingestion tasks: %w", err)
	}
	if err := checkAuthResponse("list ingestion tasks", resp); err != nil {
		return nil, err
	}
	var result CommonResponse
	if err := json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("failed to list ingestion tasks: invalid JSON (%w)", err)
	}
	return &result, nil
}

func (c *MultiRAGClient) AdminShowUserInfoCommand(cmd *Command) (ResponseIf, error) {
	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s", url.PathEscape(userName))

	return c.adminObject(cmd, "GET", apiURL, nil)
}

func (c *MultiRAGClient) AdminShowUserActivityCommand(cmd *Command) (ResponseIf, error) {
	days, ok := cmd.Params["days"].(int)
	if !ok {
		return nil, fmt.Errorf("days not provided")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	payload := map[string]interface{}{
		"days":  days,
		"email": email,
	}

	apiURL := fmt.Sprintf("/admin/users/%s/activity", url.PathEscape(email))

	return c.adminObject(cmd, "GET", apiURL, payload)
}

func (c *MultiRAGClient) AdminShowUserSummaryCommand(cmd *Command) (ResponseIf, error) {
	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/summary", url.PathEscape(userName))

	return c.adminObject(cmd, "GET", apiURL, nil)
}

func (c *MultiRAGClient) AdminShowUserDatasetCommand(cmd *Command) (ResponseIf, error) {
	dataset, ok := cmd.Params["dataset_name"].(string)
	if !ok {
		return nil, fmt.Errorf("dataset_name not provided")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	payload := map[string]interface{}{
		"dataset": dataset,
	}

	apiURL := fmt.Sprintf("/admin/users/%s/dataset", url.PathEscape(email))

	return c.adminObject(cmd, "GET", apiURL, payload)
}

func (c *MultiRAGClient) AdminShowUserStorageCommand(cmd *Command) (ResponseIf, error) {
	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/storage", url.PathEscape(email))

	return c.adminObject(cmd, "GET", apiURL, nil)
}

func (c *MultiRAGClient) AdminShowUserQuotaCommand(cmd *Command) (ResponseIf, error) {
	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/quota", url.PathEscape(email))

	return c.adminObject(cmd, "GET", apiURL, nil)
}

func (c *MultiRAGClient) AdminShowUserIndexCommand(cmd *Command) (ResponseIf, error) {
	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/index", url.PathEscape(email))

	return c.adminObject(cmd, "GET", apiURL, nil)
}

func (c *MultiRAGClient) AdminShowUserPermissionCommand(cmd *Command) (ResponseIf, error) {
	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/permission", url.PathEscape(email))

	return c.adminObject(cmd, "GET", apiURL, nil)
}

func (c *MultiRAGClient) AdminShowUsersSummaryCommand(cmd *Command) (ResponseIf, error) {
	return c.adminObject(cmd, "GET", "/admin/users/summary", nil)
}

func (c *MultiRAGClient) AdminShowUsersActivityCommand(cmd *Command) (ResponseIf, error) {
	days, ok := cmd.Params["days"].(int)
	if !ok {
		return nil, fmt.Errorf("days not provided")
	}
	window, ok := cmd.Params["window"].(int)
	if !ok {
		return nil, fmt.Errorf("window not provided")
	}

	payload := map[string]interface{}{
		"days":   days,
		"window": window,
	}

	return c.adminObject(cmd, "GET", "/admin/users/activity", payload)
}

func (c *MultiRAGClient) AdminListUsersCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" || c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("an admin session is required")
	}

	// Check for benchmark iterations
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode - return raw result for benchmark stats
		return c.HTTPClient.RequestWithIterations("GET", "/admin/users", "admin", nil, nil, iterations)
	}

	return c.adminRows(cmd, "GET", "/admin/users", nil)
}

func (c *MultiRAGClient) AdminListUsersConditionCommand(cmd *Command) (ResponseIf, error) {
	payload := map[string]any{"enterprise": true}
	for _, key := range []string{"order_by", "user_status", "top", "plan", "quota", "days"} {
		payload[key] = cmd.Params[key]
	}

	return c.adminRows(cmd, "GET", "/admin/users", payload)
}

func (c *MultiRAGClient) AdminShowDataSummaryCommand(cmd *Command) (ResponseIf, error) {
	return c.adminObject(cmd, "GET", "/admin/data/summary", nil)
}

func (c *MultiRAGClient) AdminShowDataOrphanCommand(cmd *Command) (ResponseIf, error) {
	return c.adminObject(cmd, "GET", "/admin/data/orphan", nil)
}

func (c *MultiRAGClient) AdminShowDataStorageCommand(cmd *Command) (ResponseIf, error) {
	return c.adminObject(cmd, "GET", "/admin/data/storage", nil)
}

func (c *MultiRAGClient) AdminShowDataIndexCommand(cmd *Command) (ResponseIf, error) {
	return c.adminObject(cmd, "GET", "/admin/data/index", nil)
}

func (c *MultiRAGClient) AdminShowQuotaSummaryCommand(cmd *Command) (ResponseIf, error) {
	return c.adminObject(cmd, "GET", "/admin/users/quota/summary", nil)
}

func (c *MultiRAGClient) AdminPurgeOrphanCommand(cmd *Command) (ResponseIf, error) {
	preview, ok := cmd.Params["preview"].(bool)
	if !ok {
		return nil, fmt.Errorf("preview not provided")
	}

	payload := map[string]interface{}{
		"preview": preview,
	}

	return c.adminObject(cmd, "DELETE", "/admin/data/orphan", payload)
}

func (c *MultiRAGClient) AdminPurgeUserCommand(cmd *Command) (ResponseIf, error) {
	preview, ok := cmd.Params["preview"].(bool)
	if !ok {
		return nil, fmt.Errorf("preview not provided")
	}
	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	payload := map[string]interface{}{
		"preview": preview,
	}

	apiURL := fmt.Sprintf("/admin/users/%s/data", url.PathEscape(userName))

	return c.adminObject(cmd, "DELETE", apiURL, payload)
}

func (c *MultiRAGClient) AdminPurgeUsersCommand(cmd *Command) (ResponseIf, error) {
	preview, ok := cmd.Params["preview"].(bool)
	if !ok {
		return nil, fmt.Errorf("preview not provided")
	}
	days, _ := cmd.Params["days"].(int)
	payload := map[string]any{"preview": preview, "days": days, "plan": cmd.Params["plan_name"], "user_status": cmd.Params["user_status"]}

	return c.adminObject(cmd, "DELETE", "/admin/users/data", payload)
}

// adminRequest validates the common HTTP envelope before decoding the expected data shape.
func (c *MultiRAGClient) adminRequest(cmd *Command, method, path string, body map[string]any) (*Response, error) {
	if c.ServerType != "admin" || c.HTTPClient.LoginToken == "" {
		return nil, fmt.Errorf("an admin session is required")
	}
	resp, err := c.HTTPClient.Request(method, path, "admin", nil, body)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode == 501 {
		return nil, fmt.Errorf("%s: not implemented in the open-source edition", cmd.Type)
	}
	if err = checkAuthResponse(cmd.Type, resp); err != nil {
		return nil, err
	}
	return resp, nil
}
func (c *MultiRAGClient) adminObject(cmd *Command, method, path string, body map[string]any) (ResponseIf, error) {
	resp, err := c.adminRequest(cmd, method, path, body)
	if err != nil {
		return nil, err
	}
	var result CommonDataResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, err
	}
	if result.Data == nil {
		return nil, fmt.Errorf("missing data for %s", cmd.Type)
	}
	if notice, ok := result.Data["error"].(string); ok {
		return nil, fmt.Errorf("%s", notice)
	}
	return &result, nil
}
func (c *MultiRAGClient) adminRows(cmd *Command, method, path string, body map[string]any) (ResponseIf, error) {
	resp, err := c.adminRequest(cmd, method, path, body)
	if err != nil {
		return nil, err
	}
	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, err
	}
	if result.Data == nil {
		return nil, fmt.Errorf("missing data for %s", cmd.Type)
	}
	for _, item := range result.Data {
		if notice, ok := item["error"].(string); ok {
			return nil, fmt.Errorf("%s", notice)
		}
	}
	return &result, nil
}

func (c *MultiRAGClient) ListRoles(cmd *Command) (ResponseIf, error) {
	return c.adminObject(cmd, "GET", "/admin/roles", nil)
}

func (c *MultiRAGClient) ShowRole(cmd *Command) (ResponseIf, error) {
	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	return c.adminObject(cmd, "GET", fmt.Sprintf("/admin/roles/%s", url.PathEscape(name)), nil)
}

func (c *MultiRAGClient) CreateRole(cmd *Command) (ResponseIf, error) {
	return c.adminObject(cmd, "POST", "/admin/roles", map[string]any{"role_name": cmd.Params["role_name"], "description": cmd.Params["description"]})
}

func (c *MultiRAGClient) DropRole(cmd *Command) (ResponseIf, error) {
	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	return c.adminObject(cmd, "DELETE", fmt.Sprintf("/admin/roles/%s", url.PathEscape(name)), nil)
}

func (c *MultiRAGClient) AlterRole(cmd *Command) (ResponseIf, error) {
	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	return c.adminObject(cmd, "PUT", fmt.Sprintf("/admin/roles/%s", url.PathEscape(name)), map[string]any{"description": cmd.Params["description"]})
}

func (c *MultiRAGClient) GrantPermission(cmd *Command) (ResponseIf, error) {
	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	return c.adminObject(cmd, "POST", fmt.Sprintf("/admin/roles/%s/permission", url.PathEscape(name)), map[string]any{"actions": cmd.Params["actions"], "resource": cmd.Params["resource"]})
}

func (c *MultiRAGClient) RevokePermission(cmd *Command) (ResponseIf, error) {
	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	return c.adminObject(cmd, "DELETE", fmt.Sprintf("/admin/roles/%s/permission", url.PathEscape(name)), map[string]any{"actions": cmd.Params["actions"], "resource": cmd.Params["resource"]})
}

func (c *MultiRAGClient) AlterUserRole(cmd *Command) (ResponseIf, error) {
	name, ok := cmd.Params["user_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing user_name")
	}
	return c.adminObject(cmd, "PUT", fmt.Sprintf("/admin/users/%s/role", url.PathEscape(name)), map[string]any{"role_name": cmd.Params["role_name"]})
}

func (c *MultiRAGClient) AdminShowTasksSummaryCommand(cmd *Command) (ResponseIf, error) {

	apiURL := "/admin/ingestion/tasks/summary"

	return c.adminObject(cmd, "GET", apiURL, nil)
}

func (c *MultiRAGClient) ListAdminIngestionTasks(cmd *Command) (ResponseIf, error) {

	return c.adminRows(cmd, "GET", "/admin/ingestion/tasks", nil)
}

func (c *MultiRAGClient) AdminStopIngestionCommand(cmd *Command) (ResponseIf, error) {

	tasks, ok := cmd.Params["tasks"].([]string)
	if !ok {
		return nil, fmt.Errorf("task IDs are required")
	}
	payload := map[string]interface{}{
		"tasks": tasks,
	}

	return c.adminRows(cmd, "PUT", "/admin/ingestion/tasks", payload)
}

func (c *MultiRAGClient) AdminRemoveIngestionCommand(cmd *Command) (ResponseIf, error) {

	tasks, ok := cmd.Params["tasks"].([]string)
	if !ok {
		return nil, fmt.Errorf("task IDs are required")
	}
	payload := map[string]interface{}{
		"tasks": tasks,
	}

	return c.adminRows(cmd, "DELETE", "/admin/ingestion/tasks", payload)
}

func (c *MultiRAGClient) AdminListUserIngestionTasksCommand(cmd *Command) (ResponseIf, error) {

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	payload := map[string]interface{}{
		"email": userName,
	}

	status, ok := cmd.Params["status"].(string)
	if ok {
		payload["status"] = status
	}

	apiURL := "/admin/ingestion/tasks"

	return c.adminRows(cmd, "GET", apiURL, payload)
}

func (c *MultiRAGClient) AdminStopUserIngestionTasksCommand(cmd *Command) (ResponseIf, error) {

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	payload := map[string]interface{}{
		"email": userName,
	}

	status, ok := cmd.Params["status"].(string)
	if ok {
		payload["status"] = status
	}

	apiURL := "/admin/ingestion/tasks"

	return c.adminRows(cmd, "PUT", apiURL, payload)
}

func (c *MultiRAGClient) AdminRemoveUserIngestionTasksCommand(cmd *Command) (ResponseIf, error) {

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	payload := map[string]interface{}{
		"email": userName,
	}

	status, ok := cmd.Params["status"].(string)
	if ok {
		payload["status"] = status
	}

	apiURL := "/admin/ingestion/tasks"

	return c.adminRows(cmd, "DELETE", apiURL, payload)
}
