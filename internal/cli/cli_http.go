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

// ExecuteCommand dispatches parsed filesystem, configuration and server commands.
func (c *CLI) ExecuteCommand(cmd *Command) (ResponseIf, error) {
	if cmd.Type == "file_system_command" {
		return c.ExecuteFilesystemCommand(cmd)
	}
	if result, handled, err := c.executeCommon(cmd); handled {
		return result, err
	}
	return c.client.ExecuteCommand(cmd)
}
