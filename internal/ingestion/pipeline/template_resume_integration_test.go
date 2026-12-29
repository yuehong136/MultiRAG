//go:build integration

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

package pipeline

import (
	"os"
	"testing"

	"multirag/internal/common"
)

// This test may incur provider fees. The default suite exercises the same
// extractor against a controlled HTTP endpoint.
func TestPipelineRun_TemplateResume_RealComponents(t *testing.T) {
	if os.Getenv("MULTIRAG_GO_LIVE_RESUME") != "1" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("set MULTIRAG_GO_LIVE_RESUME=1 to allow a paid resume extraction")
		}
		t.Skip("live resume extraction requires an explicit opt-in")
	}
	apiKey := common.GetEnv(common.EnvOpenAIAPIKey)
	baseURL := common.GetEnv(common.EnvOpenAIBaseURL)
	model := common.GetEnv(common.EnvOpenAIModel)
	if apiKey == "" || baseURL == "" || model == "" {
		t.Fatal("live resume extraction requires OPENAI_API_KEY, OPENAI_BASE_URL and OPENAI_MODEL")
	}

	requireTokenizerPool(t)
	exerciseResumeTemplate(t, apiKey, baseURL, model)
}
