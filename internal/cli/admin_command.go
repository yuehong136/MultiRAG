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
	"multirag/internal/common"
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
		return c.HTTPClient.RequestWithIterations("GET", fmt.Sprintf("/admin/users/%s/datasets", url.PathEscape(common.EncodeEmail(userName))), "admin", nil, nil, iterations)
	}

	resp, err := c.HTTPClient.Request("GET", fmt.Sprintf("/admin/users/%s/datasets", url.PathEscape(common.EncodeEmail(userName))), "admin", nil, nil)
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

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/admin", url.PathEscape(common.EncodeEmail(userName))), "admin", nil, nil)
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

	resp, err := c.HTTPClient.Request("DELETE", fmt.Sprintf("/admin/users/%s/admin", url.PathEscape(common.EncodeEmail(userName))), "admin", nil, nil)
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

// AdminCreateUserCommand creates a new user (admin mode only)
func (c *MultiRAGClient) AdminCreateUserCommand(cmd *Command) (ResponseIf, error) {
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

// AdminActivateUser activates or deactivates a user (admin mode only)
func (c *MultiRAGClient) AdminActivateUser(cmd *Command) (ResponseIf, error) {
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

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/activate", url.PathEscape(common.EncodeEmail(userName))), "admin", nil, payload)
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

// AdminAlterUserPassword changes a user's password (admin mode only)
func (c *MultiRAGClient) AdminAlterUserPassword(cmd *Command) (ResponseIf, error) {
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

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/password", url.PathEscape(common.EncodeEmail(userName))), "admin", nil, payload)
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

// AdminDropUserCommand deletes a user (admin mode only)
func (c *MultiRAGClient) AdminDropUserCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	resp, err := c.HTTPClient.Request("DELETE", fmt.Sprintf("/admin/users/%s", url.PathEscape(common.EncodeEmail(userName))), "admin", nil, nil)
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

	resp, err := c.HTTPClient.Request("POST", fmt.Sprintf("/admin/users/%s/tokens", url.PathEscape(common.EncodeEmail(userName))), "admin", nil, nil)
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

// AdminShowVersionCommand shows the admin server version (admin mode only).
// Aligned with the admin server /api/v1/admin/version endpoint.
func (c *CLI) AdminShowVersionCommand(cmd *Command) (ResponseIf, error) {
	if c.client == nil || c.client.ServerType != "admin" || c.AdminServerClient == nil {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	// Check for benchmark iterations
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode - return raw result for benchmark stats
		return c.AdminServerClient.RequestWithIterations("GET", "/admin/version", "admin", nil, nil, iterations)
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/version", "admin", nil, nil)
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
	result.Duration = resp.Duration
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

func (c *CLI) hasAdminSession() bool {
	return c.client != nil && c.client.ServerType == "admin" && c.AdminServerClient != nil && c.AdminServerClient.LoginToken != ""
}

func (c *CLI) AdminShowUserCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s", url.PathEscape(common.EncodeEmail(userName)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUserActivityCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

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

	apiURL := fmt.Sprintf("/admin/users/%s/activity", url.PathEscape(common.EncodeEmail(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUserSummaryCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/summary", url.PathEscape(common.EncodeEmail(userName)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUserDatasetCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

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

	apiURL := fmt.Sprintf("/admin/users/%s/dataset", url.PathEscape(common.EncodeEmail(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUserStorageCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/storage", url.PathEscape(common.EncodeEmail(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUserQuotaCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/quota", url.PathEscape(common.EncodeEmail(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUserIndexCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/index", url.PathEscape(common.EncodeEmail(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUserPermissionCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/permission", url.PathEscape(common.EncodeEmail(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUsersSummaryCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/users/summary", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUsersActivityCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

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

	resp, err := c.AdminServerClient.Request("GET", "/admin/users/activity", "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminListUsersCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	// Check for benchmark iterations
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	if iterations > 1 {
		// Benchmark mode - return raw result for benchmark stats
		return c.AdminServerClient.RequestWithIterations("GET", "/admin/users", "admin", nil, nil, iterations)
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/users", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUsersConditionCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	payload := map[string]any{"enterprise": true}
	for _, key := range []string{"order_by", "user_status", "top", "plan", "quota", "days"} {
		payload[key] = cmd.Params[key]
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/users", "admin", nil, payload)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminShowDataSummaryCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/data/summary", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowDataOrphanCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/data/orphan", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowDataStorageCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/data/storage", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowDataIndexCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/data/index", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowQuotaSummaryCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/users/quota/summary", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminPurgeOrphanCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	preview, ok := cmd.Params["preview"].(bool)
	if !ok {
		return nil, fmt.Errorf("preview not provided")
	}

	payload := map[string]interface{}{
		"preview": preview,
	}

	resp, err := c.AdminServerClient.Request("DELETE", "/admin/data/orphan", "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminPurgeUserCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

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

	apiURL := fmt.Sprintf("/admin/users/%s/data", url.PathEscape(common.EncodeEmail(userName)))

	resp, err := c.AdminServerClient.Request("DELETE", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminPurgeUsersCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	preview, ok := cmd.Params["preview"].(bool)
	if !ok {
		return nil, fmt.Errorf("preview not provided")
	}
	days, _ := cmd.Params["days"].(int)
	payload := map[string]any{"preview": preview, "days": days, "plan": cmd.Params["plan_name"], "user_status": cmd.Params["user_status"]}

	resp, err := c.AdminServerClient.Request("DELETE", "/admin/users/data", "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func decodeAdminObject(cmd *Command, resp *Response, err error) (ResponseIf, error) {
	if err != nil {
		return nil, err
	}
	if resp.StatusCode == 501 {
		return nil, fmt.Errorf("%s: not implemented in the open-source edition", cmd.Type)
	}
	if err = checkAuthResponse(cmd.Type, resp); err != nil {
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
	result.Duration = resp.Duration
	return &result, nil
}

func decodeAdminRows(cmd *Command, resp *Response, err error) (ResponseIf, error) {
	if err != nil {
		return nil, err
	}
	if resp.StatusCode == 501 {
		return nil, fmt.Errorf("%s: not implemented in the open-source edition", cmd.Type)
	}
	if err = checkAuthResponse(cmd.Type, resp); err != nil {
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
	result.Duration = resp.Duration
	return &result, nil
}

func (c *CLI) AdminListRolesCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/roles", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowRoleCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	resp, err := c.AdminServerClient.Request("GET", fmt.Sprintf("/admin/roles/%s", url.PathEscape(name)), "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminCreateRoleCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("POST", "/admin/roles", "admin", nil, map[string]any{"role_name": cmd.Params["role_name"], "description": cmd.Params["description"]})
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminDropRoleCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	resp, err := c.AdminServerClient.Request("DELETE", fmt.Sprintf("/admin/roles/%s", url.PathEscape(name)), "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminAlterRole(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	resp, err := c.AdminServerClient.Request("PUT", fmt.Sprintf("/admin/roles/%s", url.PathEscape(name)), "admin", nil, map[string]any{"description": cmd.Params["description"]})
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) GrantPermission(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	resp, err := c.AdminServerClient.Request("POST", fmt.Sprintf("/admin/roles/%s/permission", url.PathEscape(name)), "admin", nil, map[string]any{"actions": cmd.Params["actions"], "resource": cmd.Params["resource"]})
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) RevokePermission(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	resp, err := c.AdminServerClient.Request("DELETE", fmt.Sprintf("/admin/roles/%s/permission", url.PathEscape(name)), "admin", nil, map[string]any{"actions": cmd.Params["actions"], "resource": cmd.Params["resource"]})
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowTasksSummaryCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	apiURL := "/admin/ingestion/tasks/summary"

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) ListAdminIngestionTasks(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/ingestion/tasks", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminStopIngestionCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	tasks, ok := cmd.Params["tasks"].([]string)
	if !ok {
		return nil, fmt.Errorf("task IDs are required")
	}
	payload := map[string]interface{}{
		"tasks": tasks,
	}

	resp, err := c.AdminServerClient.Request("PUT", "/admin/ingestion/tasks", "admin", nil, payload)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminRemoveIngestionCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	tasks, ok := cmd.Params["tasks"].([]string)
	if !ok {
		return nil, fmt.Errorf("task IDs are required")
	}
	payload := map[string]interface{}{
		"tasks": tasks,
	}

	resp, err := c.AdminServerClient.Request("DELETE", "/admin/ingestion/tasks", "admin", nil, payload)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserIngestionTasksCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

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

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, payload)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminStopUserIngestionTasksCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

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

	resp, err := c.AdminServerClient.Request("PUT", apiURL, "admin", nil, payload)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminRemoveUserIngestionTasksCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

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

	resp, err := c.AdminServerClient.Request("DELETE", apiURL, "admin", nil, payload)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserDatasetsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	userName, ok := cmd.Params["user_name"].(string)
	if !ok || userName == "" {
		return nil, fmt.Errorf("user name required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeEmail(userName))+"/datasets", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserAgentsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	userName, ok := cmd.Params["user_name"].(string)
	if !ok || userName == "" {
		return nil, fmt.Errorf("user name required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeEmail(userName))+"/agents", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserChatsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	userName, ok := cmd.Params["user_name"].(string)
	if !ok || userName == "" {
		return nil, fmt.Errorf("user name required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeEmail(userName))+"/chats", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserSearchesCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	userName, ok := cmd.Params["user_name"].(string)
	if !ok || userName == "" {
		return nil, fmt.Errorf("user name required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeEmail(userName))+"/searches", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserModelsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	userName, ok := cmd.Params["user_name"].(string)
	if !ok || userName == "" {
		return nil, fmt.Errorf("user name required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeEmail(userName))+"/models", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserFilesCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	userName, ok := cmd.Params["user_name"].(string)
	if !ok || userName == "" {
		return nil, fmt.Errorf("user name required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeEmail(userName))+"/files", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListResourcesCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/roles/resource", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminCreateUserAPIKeyCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	encodedUserName := url.PathEscape(common.EncodeEmail(userName))

	apiURL := fmt.Sprintf("/admin/users/%s/keys", encodedUserName)

	resp, err := c.AdminServerClient.Request("POST", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminDropUserAPIKeyCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiKey, ok := cmd.Params["api_key"].(string)
	if !ok {
		return nil, fmt.Errorf("api_key not provided")
	}

	encodedUserName := url.PathEscape(common.EncodeEmail(userName))
	apiURL := fmt.Sprintf("/admin/users/%s/keys/%s", encodedUserName, url.PathEscape(apiKey))

	resp, err := c.AdminServerClient.Request("DELETE", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminCheckLicenseCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	apiURL := "/admin/system/license?check=true"

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowFingerprintCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	apiURL := "/admin/system/fingerprint"

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowLicenseCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	apiURL := "/admin/system/license"

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminListUserKeysCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	encodedUserName := url.PathEscape(common.EncodeEmail(userName))
	apiURL := fmt.Sprintf("/admin/users/%s/keys", encodedUserName)

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminSetLicenseConfigCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	value1, ok := cmd.Params["number1"].(int)
	if !ok {
		return nil, fmt.Errorf("number1 not provided")
	}
	value2, ok := cmd.Params["number2"].(int)
	if !ok {
		return nil, fmt.Errorf("number2 not provided")
	}

	payload := map[string]interface{}{
		"value1": value1,
		"value2": value2,
	}
	resp, err := c.AdminServerClient.Request("PUT", "/admin/system/license/config", "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminSetLicenseCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	license, ok := cmd.Params["license"].(string)
	if !ok {
		return nil, fmt.Errorf("license not provided")
	}

	payload := map[string]interface{}{
		"license": license,
	}
	resp, err := c.AdminServerClient.Request("POST", "/admin/system/license", "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) UserListMessageQueueCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	pending, ok := cmd.Params["pending"].(bool)
	if !ok {
		return nil, fmt.Errorf("pending not provided")
	}
	payload := map[string]interface{}{
		"pending": pending,
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/queue/messages", "admin", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to list tasks in message queue: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list tasks in message queue: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("list tasks in message queue failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = resp.Duration
	return &result, nil
}

func (c *CLI) UserPublishMessageCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	message, ok := cmd.Params["message"].(string)
	if !ok {
		return nil, fmt.Errorf("message not provided")
	}
	payload := map[string]interface{}{
		"message": message,
	}

	resp, err := c.AdminServerClient.Request("POST", "/admin/queue/messages", "admin", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to publish message: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to publish message: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result SimpleResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("publish message failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = resp.Duration
	return &result, nil
}

func (c *CLI) UserPullMessageCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	messageCount, ok := cmd.Params["message_count"].(int)
	if !ok {
		return nil, fmt.Errorf("message_count not provided")
	}
	ackPolicy, ok := cmd.Params["ack_policy"].(string)
	if !ok {
		return nil, fmt.Errorf("ack_policy not provided")
	}

	payload := map[string]interface{}{
		"message_count": messageCount,
		"ack_policy":    ackPolicy,
	}

	resp, err := c.AdminServerClient.Request("PUT", "/admin/queue/messages", "admin", nil, payload)
	if err != nil {
		return nil, fmt.Errorf("failed to pull message: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to pull message: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("pull message failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = resp.Duration
	return &result, nil
}

func (c *CLI) UserShowMessageQueueCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/queue/", "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to show message queue: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to show message queue: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonDataResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("show message queue failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = resp.Duration
	return &result, nil
}

func (c *CLI) ListAdminIngestors(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/ingestors", "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("failed to list ingestors: %w", err)
	}

	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("failed to list ingestors: HTTP %d, body: %s", resp.StatusCode, string(resp.Body))
	}

	var result CommonResponse
	if err = json.Unmarshal(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("list ingestors failed: invalid JSON (%w)", err)
	}

	if result.Code != 0 {
		return nil, fmt.Errorf("%s", result.Message)
	}

	result.Duration = resp.Duration
	return &result, nil
}

func (c *CLI) AdminListServicesCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/services", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminShowService(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	serviceIndex, ok := cmd.Params["number"].(int)
	if !ok {
		return nil, fmt.Errorf("service index required")
	}

	// Check for benchmark iterations
	iterations := 1
	if val, ok := cmd.Params["iterations"].(int); ok && val > 1 {
		iterations = val
	}

	endPoint := fmt.Sprintf("/admin/services/%d", serviceIndex)

	if iterations > 1 {
		// Benchmark mode - return raw result for benchmark stats
		return c.AdminServerClient.RequestWithIterations("GET", endPoint, "admin", nil, nil, iterations)
	}

	resp, err := c.AdminServerClient.Request("GET", endPoint, "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminListUserProvidersCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	encodedUserName := url.PathEscape(common.EncodeEmail(userName))
	apiURL := fmt.Sprintf("/admin/users/%s/providers", encodedUserName)

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserProviderInstancesCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	encodedUserName := url.PathEscape(common.EncodeEmail(userName))
	apiURL := fmt.Sprintf("/admin/users/%s/providers/%s/instances", encodedUserName, url.PathEscape(providerName))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserProviderInstanceModelsCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}
	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}
	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance_name not provided")
	}

	encodedUserName := url.PathEscape(common.EncodeEmail(userName))
	apiURL := fmt.Sprintf("/admin/users/%s/providers/%s/instances/%s/models", encodedUserName, url.PathEscape(providerName), url.PathEscape(instanceName))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListUserDefaultModelsCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	encodedUserName := url.PathEscape(common.EncodeEmail(userName))
	apiURL := fmt.Sprintf("/admin/users/%s/default-models", encodedUserName)

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListConfigsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/configs", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminListEnvironmentsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/environments", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}
