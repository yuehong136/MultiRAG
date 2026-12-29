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
	"bytes"
	"encoding/json"
	"fmt"
	"multirag/internal/common"
	"net/http"
	"net/url"
	"strconv"
	"strings"
)

// AdminGrantUserAdminCommand grants admin privileges to a user (admin mode only)
func (c *MultiRAGClient) AdminGrantUserAdminCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/admin", url.PathEscape(common.EncodeToBase64(userName))), "admin", nil, nil)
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

// AdminRevokeUserAdminCommand revokes admin privileges from a user (admin mode only)
func (c *MultiRAGClient) AdminRevokeUserAdminCommand(cmd *Command) (ResponseIf, error) {
	if c.ServerType != "admin" {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	resp, err := c.HTTPClient.Request("DELETE", fmt.Sprintf("/admin/users/%s/admin", url.PathEscape(common.EncodeToBase64(userName))), "admin", nil, nil)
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
		return nil, &authError{message: "user password request failed", cause: err}
	}
	if err := checkResponse("user password request", resp, true); err != nil {
		return nil, err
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

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/activate", url.PathEscape(common.EncodeToBase64(userName))), "admin", nil, payload)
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

	resp, err := c.HTTPClient.Request("PUT", fmt.Sprintf("/admin/users/%s/password", url.PathEscape(common.EncodeToBase64(userName))), "admin", nil, payload)
	if err != nil {
		return nil, &authError{message: "user password request failed", cause: err}
	}
	if err := checkResponse("user password request", resp, true); err != nil {
		return nil, err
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

	resp, err := c.HTTPClient.Request("DELETE", fmt.Sprintf("/admin/users/%s", url.PathEscape(common.EncodeToBase64(userName))), "admin", nil, nil)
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

	apiURL := fmt.Sprintf("/admin/users/%s", url.PathEscape(common.EncodeToBase64(userName)))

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

	apiURL := fmt.Sprintf("/admin/users/%s/activity", url.PathEscape(common.EncodeToBase64(email)))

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

	apiURL := fmt.Sprintf("/admin/users/%s/summary", url.PathEscape(common.EncodeToBase64(userName)))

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

	apiURL := fmt.Sprintf("/admin/users/%s/dataset", url.PathEscape(common.EncodeToBase64(email)))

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

	apiURL := fmt.Sprintf("/admin/users/%s/storage", url.PathEscape(common.EncodeToBase64(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	result, err := decodeUserUsage(cmd, resp, err, "files")
	if err != nil {
		return nil, err
	}
	return &UserStorageResponse{result}, nil
}

func (c *CLI) AdminShowUserQuotaCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/quota", url.PathEscape(common.EncodeToBase64(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	result, err := decodeUserUsage(cmd, resp, err, "rows")
	if err != nil {
		return nil, err
	}
	return &UserQuotaResponse{result}, nil
}

func (c *CLI) AdminShowUserIndexCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/index", url.PathEscape(common.EncodeToBase64(email)))

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	result, err := decodeUserUsage(cmd, resp, err, "indices")
	if err != nil {
		return nil, err
	}
	return &UserIndexResponse{result}, nil
}

func (c *CLI) AdminShowUserPermissionCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	email, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	apiURL := fmt.Sprintf("/admin/users/%s/permission", url.PathEscape(common.EncodeToBase64(email)))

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

	query := url.Values{}
	for name, key := range map[string]string{"order_by": "order", "user_status": "status", "top": "top", "plan": "plan", "quota": "quota", "days": "days"} {
		if value, ok := cmd.Params[name]; ok {
			query.Set(key, fmt.Sprint(value))
		}
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/users?"+query.Encode(), "admin", nil, nil)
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

	apiURL := fmt.Sprintf("/admin/users/%s/data", url.PathEscape(common.EncodeToBase64(userName)))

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
	return HandleCommonDataResponse(resp, cmd.Type)
}
func decodeAdminRows(cmd *Command, resp *Response, err error) (ResponseIf, error) {
	if err != nil {
		return nil, err
	}
	return HandleCommonResponse(resp, cmd.Type)
}

func (c *CLI) AdminListRolesCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/roles", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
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

func (c *CLI) AdminGrantRolePermissionCommand(cmd *Command) (ResponseIf, error) {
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

func (c *CLI) AdminRevokeRolePermissionCommand(cmd *Command) (ResponseIf, error) {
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
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeToBase64(userName))+"/datasets", "admin", nil, nil)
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
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeToBase64(userName))+"/agents", "admin", nil, nil)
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
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeToBase64(userName))+"/chats", "admin", nil, nil)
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
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeToBase64(userName))+"/searches", "admin", nil, nil)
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
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeToBase64(userName))+"/models", "admin", nil, nil)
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
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/"+url.PathEscape(common.EncodeToBase64(userName))+"/files", "admin", nil, nil)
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

	encodedUserName := url.PathEscape(common.EncodeToBase64(userName))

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

	encodedUserName := url.PathEscape(common.EncodeToBase64(userName))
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

	encodedUserName := url.PathEscape(common.EncodeToBase64(userName))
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

func validServiceStatus(row map[string]any) bool {
	if len(row) != 7 {
		return false
	}
	for _, key := range []string{"name", "type", "status", "message", "host", "elapsed"} {
		if _, ok := row[key].(string); !ok {
			return false
		}
	}
	port, ok := row["port"].(float64)
	if !ok || port < 0 || port > 65535 || port != float64(int(port)) {
		return false
	}
	_, err := strconv.ParseUint(row["elapsed"].(string), 10, 64)
	return err == nil && common.ValidServiceName(row["name"].(string))
}

func decodeServiceStatus(command string, resp *Response, name string) (ResponseIf, error) {
	if err := checkResponse(command, resp, true); err != nil {
		return nil, err
	}
	if name != "" {
		result := &CommonDataResponse{Duration: resp.Duration}
		if json.Unmarshal(resp.Body, result) != nil || !validServiceStatus(result.Data) || result.Data["name"] != name {
			return nil, fmt.Errorf("invalid service status")
		}
		return result, nil
	}
	result := &CommonResponse{Duration: resp.Duration}
	if json.Unmarshal(resp.Body, result) != nil || result.Data == nil {
		return nil, fmt.Errorf("invalid service list")
	}
	for _, row := range result.Data {
		if !validServiceStatus(row) {
			return nil, fmt.Errorf("invalid service status")
		}
	}
	return result, nil
}

func (c *CLI) AdminListServicesCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	resp, err := c.AdminServerClient.Request("GET", "/admin/services", "admin", nil, nil)
	if err != nil {
		return nil, err
	}
	return decodeServiceStatus(cmd.Type, resp, "")
}

func (c *CLI) adminServiceRequest(cmd *Command, method string) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	name, ok := cmd.Params["service_name"].(string)
	if !ok || !common.ValidServiceName(name) {
		return nil, fmt.Errorf("service name required")
	}
	resp, err := c.AdminServerClient.Request(method, "/admin/services/"+url.PathEscape(name), "admin", nil, nil)
	if err != nil {
		return nil, err
	}
	if method != "GET" {
		if resp != nil && resp.StatusCode == http.StatusNotImplemented {
			return nil, fmt.Errorf("%s is not supported", cmd.Type)
		}
		if err := checkResponse(cmd.Type, resp, true); err != nil {
			return nil, err
		}
		return nil, fmt.Errorf("unexpected response to unsupported service control")
	}
	return decodeServiceStatus(cmd.Type, resp, name)
}

func (c *CLI) AdminShowService(cmd *Command) (ResponseIf, error) {
	return c.adminServiceRequest(cmd, "GET")
}

func (c *CLI) AdminListUserProvidersCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	userName, ok := cmd.Params["user_name"].(string)
	if !ok {
		return nil, fmt.Errorf("user_name not provided")
	}

	encodedUserName := url.PathEscape(common.EncodeToBase64(userName))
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

	encodedUserName := url.PathEscape(common.EncodeToBase64(userName))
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

	encodedUserName := url.PathEscape(common.EncodeToBase64(userName))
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

	encodedUserName := url.PathEscape(common.EncodeToBase64(userName))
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

func (c *CLI) AdminSetLogLevelCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "PUT", "/config/log")
}

func (c *CLI) AdminShowLogLevelCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "GET", "/config/log")
}

func (c *CLI) AdminSetVariableCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "PUT", "/variables")
}

func (c *CLI) AdminShowVariable(cmd *Command) (ResponseIf, error) {
	name, _ := cmd.Params["var_name"].(string)
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("variable name required")
	}
	return c.systemCommand(cmd, "GET", "/variables/"+url.PathEscape(common.EncodeToBase64(name)))
}

func (c *CLI) AdminListVariablesCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "GET", "/variables")
}

func (c *CLI) AdminListEnvironmentsCommand(cmd *Command) (ResponseIf, error) {
	return c.systemCommand(cmd, "GET", "/environments")
}

func (c *CLI) AdminStartServiceCommand(cmd *Command) (ResponseIf, error) {
	return c.adminServiceRequest(cmd, "POST")
}

func (c *CLI) AdminRestartServiceCommand(cmd *Command) (ResponseIf, error) {
	return c.adminServiceRequest(cmd, "PUT")
}

func (c *CLI) AdminShutdownServiceCommand(cmd *Command) (ResponseIf, error) {
	return c.adminServiceRequest(cmd, "DELETE")
}

func (c *CLI) AdminShowRolePermissionCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	name, ok := cmd.Params["role_name"].(string)
	if !ok || name == "" {
		return nil, fmt.Errorf("missing role_name")
	}
	resp, err := c.AdminServerClient.Request("GET", fmt.Sprintf("/admin/roles/%s/permission", url.PathEscape(name)), "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShutdownIngestor(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("this command is only allowed in ADMIN mode or already login")
	}

	ingestorName, ok := cmd.Params["ingestor_name"].(string)
	if !ok {
		return nil, fmt.Errorf("ingestor_name not provided")
	}
	payload := map[string]interface{}{
		"ingestor_name": ingestorName,
	}

	resp, err := c.AdminServerClient.Request("DELETE", "/admin/ingestors", "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowRoleDefaultModelsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	role, ok := cmd.Params["role_name"].(string)
	if !ok || strings.TrimSpace(role) == "" {
		return nil, fmt.Errorf("role name required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/roles/"+url.PathEscape(role)+"/default-models", "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminSetRoleDefaultModelsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	role, ok := cmd.Params["role_name"].(string)
	if !ok || strings.TrimSpace(role) == "" {
		return nil, fmt.Errorf("role name required")
	}
	kind, ok := cmd.Params["model_type"].(string)
	if !ok || kind == "" {
		return nil, fmt.Errorf("model type required")
	}
	payload := map[string]any{"model_type": kind}
	if id, ok := cmd.Params["model_id"].(int64); ok && id > 0 {
		payload["model_id"] = id
	} else if name, ok := cmd.Params["composite_model_name"].(string); ok && name != "" {
		payload["model_name"] = name
	} else {
		return nil, fmt.Errorf("model required")
	}
	resp, err := c.AdminServerClient.Request("PATCH", "/admin/roles/"+url.PathEscape(role)+"/default-models", "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminResetRoleDefaultModelsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	role, ok := cmd.Params["role_name"].(string)
	if !ok || strings.TrimSpace(role) == "" {
		return nil, fmt.Errorf("role name required")
	}
	kind, ok := cmd.Params["model_type"].(string)
	if !ok || kind == "" {
		return nil, fmt.Errorf("model type required")
	}
	payload := map[string]any{"model_type": kind}
	resp, err := c.AdminServerClient.Request("DELETE", "/admin/roles/"+url.PathEscape(role)+"/default-models", "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminListProvidersCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	apiURL := "/admin/providers"

	resp, err := c.AdminServerClient.Request("GET", apiURL, "admin", nil, nil)
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminAddProviderCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	payload := map[string]interface{}{
		"provider_name": providerName,
	}

	apiURL := "/admin/providers"

	resp, err := c.AdminServerClient.Request("POST", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminAddModelInstanceCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance_name not provided")
	}

	payload := map[string]interface{}{
		"instance_name": instanceName,
	}

	apiURL := fmt.Sprintf("/admin/providers/%s/instances", url.PathEscape(providerName))

	resp, err := c.AdminServerClient.Request("POST", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminAddModelsCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance_name not provided")
	}

	modelNames, ok := cmd.Params["model_names"].([]string)
	if !ok {
		return nil, fmt.Errorf("model_names not provided")
	}

	payload := map[string]interface{}{
		"model_names": modelNames,
	}

	apiURL := fmt.Sprintf("/admin/providers/%s/instances/%s/models", url.PathEscape(providerName), url.PathEscape(instanceName))

	resp, err := c.AdminServerClient.Request("POST", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminDeleteProvidersCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	providerNames, ok := cmd.Params["provider_names"].([]string)
	if !ok {
		return nil, fmt.Errorf("provider_names not provided")
	}

	payload := map[string]interface{}{
		"provider_names": providerNames,
	}

	apiURL := "/admin/providers"

	resp, err := c.AdminServerClient.Request("DELETE", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminDeleteInstancesCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	instanceNames, ok := cmd.Params["instance_names"].([]string)
	if !ok {
		return nil, fmt.Errorf("instance_name not provided")
	}

	payload := map[string]interface{}{
		"instance_names": instanceNames,
	}

	apiURL := fmt.Sprintf("/admin/providers/%s/instances", url.PathEscape(providerName))

	resp, err := c.AdminServerClient.Request("DELETE", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminDeleteModelsCommand(cmd *Command) (ResponseIf, error) {

	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}

	providerName, ok := cmd.Params["provider_name"].(string)
	if !ok {
		return nil, fmt.Errorf("provider_name not provided")
	}

	instanceName, ok := cmd.Params["instance_name"].(string)
	if !ok {
		return nil, fmt.Errorf("instance_name not provided")
	}

	modelNames, ok := cmd.Params["model_names"].([]string)
	if !ok {
		return nil, fmt.Errorf("model_names not provided")
	}

	payload := map[string]interface{}{
		"model_names": modelNames,
	}

	apiURL := fmt.Sprintf("/admin/providers/%s/instances/%s/models", url.PathEscape(providerName), url.PathEscape(instanceName))

	resp, err := c.AdminServerClient.Request("DELETE", apiURL, "admin", nil, payload)
	return decodeAdminObject(cmd, resp, err)
}

// Preserve integer storage counts and quotas beyond the float64 precision limit.
func decodeUserUsage(cmd *Command, resp *Response, err error, key string) (CommonDataResponse, error) {
	var result CommonDataResponse
	if err != nil {
		return result, err
	}
	if err := checkResponse(cmd.Type, resp, true); err != nil {
		return result, err
	}
	decoder := json.NewDecoder(bytes.NewReader(resp.Body))
	decoder.UseNumber()
	if decoder.Decode(&result) != nil || result.Data == nil {
		return result, fmt.Errorf("invalid %s response", key)
	}
	if err := adminResultError(cmd.Type, result.Data, true); err != nil {
		return result, err
	}
	if raw, ok := result.Data[key]; ok {
		rows, ok := raw.([]any)
		if !ok {
			return result, fmt.Errorf("invalid %s list", key)
		}
		for _, row := range rows {
			fields, ok := row.(map[string]any)
			if !ok || len(fields) == 0 {
				return result, fmt.Errorf("invalid %s row", key)
			}
		}
	} else if key == "rows" || len(result.orderedMetricTable()) == 0 {
		return result, fmt.Errorf("missing %s data", key)
	}
	result.Duration = resp.Duration
	return result, nil
}

func (c *CLI) AdminListUserLogsCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	name, _ := cmd.Params["user_name"].(string)
	days, _ := cmd.Params["days"].(int)
	if strings.TrimSpace(name) == "" || days <= 0 {
		return nil, fmt.Errorf("invalid user or days")
	}
	query := url.Values{"user_name": {name}, "days": {fmt.Sprint(days)}}
	resp, err := c.AdminServerClient.Request("GET", "/admin/logs?"+query.Encode(), "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("operation log request failed")
	}
	return decodeAdminRows(cmd, resp, nil)
}

func (c *CLI) requestAdminStats(cmd *Command, suffix string, query url.Values) (*Response, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	for _, name := range []string{"from", "to"} {
		if raw, ok := cmd.Params[name]; ok {
			value, ok := raw.(string)
			if !ok || value == "" {
				return nil, fmt.Errorf("invalid statistics date")
			}
			query.Set(name, value)
		}
	}
	if _, _, err := common.TokenStatsRange(query.Get("from"), query.Get("to")); err != nil {
		return nil, err
	}
	path := "/admin/stats/token" + suffix
	if len(query) != 0 {
		path += "?" + query.Encode()
	}
	resp, err := c.AdminServerClient.Request("GET", path, "admin", nil, nil)
	if err != nil {
		return nil, fmt.Errorf("token statistics request failed")
	}
	return resp, nil
}

func (c *CLI) AdminStatsUserCommand(cmd *Command) (ResponseIf, error) {
	user, _ := cmd.Params["user_name"].(string)
	granularity, _ := cmd.Params["granularity"].(string)
	if strings.TrimSpace(user) == "" || (granularity != "HOUR" && granularity != "DAY" && granularity != "MONTH") {
		return nil, fmt.Errorf("invalid user or granularity")
	}
	resp, err := c.requestAdminStats(cmd, "", url.Values{"user_name": {user}, "granularity": {granularity}})
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminStatsUsersCommand(cmd *Command) (ResponseIf, error) {
	top, ok := cmd.Params["top"].(int)
	if !ok || top <= 0 {
		return nil, fmt.Errorf("invalid top")
	}
	resp, err := c.requestAdminStats(cmd, "/users", url.Values{"top": {fmt.Sprint(top)}})
	return decodeAdminRows(cmd, resp, err)
}

func (c *CLI) AdminStatsSummaryCommand(cmd *Command) (ResponseIf, error) {
	resp, err := c.requestAdminStats(cmd, "/summary", url.Values{})
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUsersPlanSummaryCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/users/plan/summary", "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminShowUsersPlanQuotaCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	quota, ok := cmd.Params["quota"].(int)
	if !ok || quota < 0 || quota > 100 {
		return nil, fmt.Errorf("invalid quota")
	}
	resp, err := c.AdminServerClient.Request("GET", fmt.Sprintf("/admin/users/plan?quota=%d", quota), "admin", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}

func (c *CLI) AdminPingStoreCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/store", "admin", nil, nil)
	if err != nil {
		return nil, err
	}
	return HandleSimpleResponse(resp, cmd.Type)
}
func (c *CLI) AdminPingEngineCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/engine", "admin", nil, nil)
	if err != nil {
		return nil, err
	}
	return HandleSimpleResponse(resp, cmd.Type)
}
func (c *CLI) AdminPingCacheCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/cache", "admin", nil, nil)
	if err != nil {
		return nil, err
	}
	return HandleSimpleResponse(resp, cmd.Type)
}
func (c *CLI) AdminPingMQCommand(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/queue", "admin", nil, nil)
	if err != nil {
		return nil, err
	}
	return HandleSimpleResponse(resp, cmd.Type)
}
func (c *CLI) AdminListBucketObjects(cmd *Command) (ResponseIf, error) {
	if !c.hasAdminSession() {
		return nil, fmt.Errorf("an admin session is required")
	}
	id, _ := cmd.Params["bucket_id"].(string)
	if strings.TrimSpace(id) == "" || id == "." || id == ".." || strings.ContainsAny(id, "/\\\x00") {
		return nil, fmt.Errorf("invalid bucket ID")
	}
	resp, err := c.AdminServerClient.Request("GET", "/admin/bucket/"+url.PathEscape(id)+"/objects", "admin", nil, nil)
	if err != nil {
		return nil, err
	}
	if err = checkAuthResponse(cmd.Type, resp); err != nil {
		return nil, err
	}
	var payload struct {
		Data []string `json:"data"`
	}
	if json.Unmarshal(resp.Body, &payload) != nil || payload.Data == nil {
		return nil, fmt.Errorf("invalid object list")
	}
	result := &CommonResponse{Data: make([]map[string]any, len(payload.Data)), Duration: resp.Duration}
	for i, key := range payload.Data {
		if key == "" {
			return nil, fmt.Errorf("empty object key")
		}
		result.Data[i] = map[string]any{"object": key}
	}
	return result, nil
}

func (c *CLI) AdminLiveServerCommand(cmd *Command) (ResponseIf, error) {
	resp, err := c.AdminServerClient.Request("GET", "/live", "none", nil, nil)
	if err != nil {
		return nil, err
	}
	return HandleSimpleResponse(resp, cmd.Type)
}

func (c *CLI) AdminHealthServerCommand(cmd *Command) (ResponseIf, error) {
	resp, err := c.AdminServerClient.Request("GET", "/healthz", "none", nil, nil)
	return decodeAdminObject(cmd, resp, err)
}
