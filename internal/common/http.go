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

package common

import (
	"fmt"
	"net/http"
	"strconv"
	"strings"

	"github.com/gin-gonic/gin"
)

const DefaultMaxMultipartRequestBodyBytes int64 = 1 << 30

// GetMaxMultipartRequestBodyBytes includes multipart boundaries and field data.
func GetMaxMultipartRequestBodyBytes() int64 {
	raw := strings.TrimSpace(GetEnv(EnvMaxMultipartContentLength))
	if raw == "" {
		raw = strings.TrimSpace(GetEnv(EnvMaxContentLength))
	}
	limit, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || limit <= 0 {
		return DefaultMaxMultipartRequestBodyBytes
	}
	return limit
}

type response struct {
	Total   *int64      `json:"total,omitempty"`
	Code    ErrorCode   `json:"code"`
	Data    interface{} `json:"data"`
	Message interface{} `json:"message"`
}

// errorResponse error response
type errorResponse struct {
	Code    ErrorCode   `json:"code"`
	Message interface{} `json:"message"`
}

// SuccessWithData returns success response with data
func SuccessWithData(c *gin.Context, data interface{}, message interface{}) {
	c.JSON(http.StatusOK, response{
		Code:    CodeSuccess,
		Data:    data,
		Message: message,
	})
}

// SuccessNoMessage returns success response without message
func SuccessNoMessage(c *gin.Context, data interface{}) {
	c.JSON(http.StatusOK, response{
		Code: CodeSuccess,
		Data: data,
	})
}

// SuccessNoData returns success response without data
func SuccessNoData(c *gin.Context, message interface{}) {
	c.JSON(http.StatusOK, response{
		Code:    CodeSuccess,
		Data:    nil,
		Message: message,
	})
}

// SuccessWithMessage returns success response with message only
func SuccessWithMessage(c *gin.Context, message string) {
	c.JSON(http.StatusOK, response{
		Code:    CodeSuccess,
		Message: message,
	})
}

// ErrorWithCode returns error response with code and message
func ErrorWithCode(c *gin.Context, code ErrorCode, message string) {
	c.JSON(http.StatusOK, errorResponse{
		Code:    code,
		Message: message,
	})
}

func ResponseWithCodeData(c *gin.Context, code ErrorCode, data interface{}, message string) {
	c.JSON(http.StatusOK, response{
		Code:    code,
		Data:    data,
		Message: message,
	})
}

func ResponseWithHttpCodeData(c *gin.Context, httpCode int, code ErrorCode, data interface{}, message string) {
	c.JSON(httpCode, response{
		Code:    code,
		Data:    data,
		Message: message,
	})
}

// NonnegativeQueryInt accepts one unsigned decimal integer. A present but
// empty value is an invalid filter, distinct from an omitted parameter.
func NonnegativeQueryInt(c *gin.Context, key string, fallback int) (int, error) {
	values := c.QueryArray(key)
	if len(values) == 0 {
		return fallback, nil
	}
	if len(values) == 1 {
		value, err := strconv.ParseUint(values[0], 10, strconv.IntSize-1)
		if err == nil {
			return int(value), nil
		}
	}
	return 0, fmt.Errorf("%s must be a nonnegative integer", key)
}

// SuccessList writes a paginated result. An empty page still has a count.
func SuccessList[T any](c *gin.Context, rows []T, total int64, message string) {
	if rows == nil {
		rows = []T{}
	}
	c.JSON(http.StatusOK, response{Code: CodeSuccess, Data: rows, Total: &total, Message: message})
}
