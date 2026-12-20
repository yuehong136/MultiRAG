/*
Copyright 2026 The InfiniFlow Authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package utility

import (
	"multirag/internal/common"

	"fmt"
	"os"
	"path/filepath"
	"runtime"
)

// GetProjectRoot returns the project root directory
func GetProjectRoot() string {
	// Try environment variable first
	if confDir := common.GetEnv(common.EnvMultiRAGConfDir); confDir != "" {
		return confDir
	}
	if d := common.GetEnv(common.EnvRAGProjectBaseURL); d != "" {
		return d
	}
	if d := common.GetEnv(common.EnvRAGDeployBaseURL); d != "" {
		return d
	}

	// Find project root by looking for go.mod from this source file.
	_, curFile, _, ok := runtime.Caller(0)
	if ok {
		dir := filepath.Dir(curFile)
		for {
			if _, err := os.Stat(filepath.Join(dir, "go.mod")); err == nil {
				return dir
			}
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
	}

	// Deployment binaries are normally at <project_root>/bin/.
	exe, err := os.Executable()
	if err != nil {
		return "."
	}
	return filepath.Dir(filepath.Dir(exe))
}

// FindConfFileInProject resolves packaged and source-tree configuration without relying on cwd.
func FindConfFileInProject(name string) (string, error) {
	if !filepath.IsLocal(name) || filepath.Base(name) != name || name == "." {
		return "", fmt.Errorf("invalid configuration filename %q", name)
	}
	candidates := []string{}
	if dir := common.GetEnv(common.EnvMultiRAGConfDir); dir != "" {
		candidates = append(candidates, dir, filepath.Join(dir, "configs"))
	}
	for _, key := range []string{"RAG_PROJECT_BASE", "RAG_DEPLOY_BASE"} {
		if root := common.GetEnv(key); root != "" {
			candidates = append(candidates, filepath.Join(root, "configs"))
		}
	}
	if exe, err := os.Executable(); err == nil {
		candidates = append(candidates, filepath.Join(filepath.Dir(filepath.Dir(exe)), "configs"))
	}
	candidates = append(candidates, filepath.Join(GetProjectRoot(), "configs"))
	for _, dir := range candidates {
		path := filepath.Join(dir, name)
		if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() {
			return path, nil
		} else if err != nil && !os.IsNotExist(err) {
			return "", err
		}
	}
	return "", fmt.Errorf("configuration file %q: %w", name, os.ErrNotExist)
}
