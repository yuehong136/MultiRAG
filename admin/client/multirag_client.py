import base64
import json
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any

from http_client import HttpClient, response_object
from lark import Tree
from requests import RequestException, Response
from user import encrypt_password

try:
    from requests_toolbelt import MultipartEncoder
except Exception:
    MultipartEncoder = None

_MODEL_CAPABILITIES = {
    "llm_id": "chat",
    "img2txt_id": "image2text",
    "embd_id": "embedding",
    "rerank_id": "rerank",
    "asr_id": "speech2text",
    "tts_id": "tts",
}


def _command_result(response: Response, *, allow_conflict: bool = False) -> dict[str, Any]:
    """Present transport failures to command-specific error handlers without printing a response body."""
    try:
        payload = response_object(response, extra_status=409 if allow_conflict else None)
    except ValueError as exc:
        return {"code": -1, "message": str(exc)}
    if response.status_code == 409:
        # Provider registration uses a documented conflict to resume instance creation.
        message = payload.get("message")
        return {"code": 409, "message": message if isinstance(message, str) else "HTTP 409"}
    codes = [payload[key] for key in ("code", "retcode") if key in payload]
    if not codes or any(type(code) is not int or code != codes[0] for code in codes):
        return {"code": -1, "message": "Invalid response code"}
    return payload


def _acknowledged(result: dict[str, Any]) -> bool:
    return result.get("code", result.get("retcode")) == 0


def _failure_details(result: dict[str, Any]) -> str:
    code = result.get("code", result.get("retcode"))
    message = result.get("message") or result.get("retmsg") or "Unknown error"
    return f"code: {code}, message: {message}"


def _variable_text(value: Any) -> str:
    while isinstance(value, Tree):
        if len(value.children) != 1:
            raise ValueError("Invalid variable argument")
        value = value.children[0]
    result = str(value)
    if len(result) >= 2 and result[0] == result[-1] and result[0] in {"'", '"'}:
        return result[1:-1]
    return result


def _variable_response(response: Any) -> dict[str, Any]:
    data = _command_result(response)
    if response.status_code != 200 or not isinstance(data, dict):
        raise RuntimeError("Variable request failed")
    codes = [data[key] for key in ("code", "retcode") if key in data]
    if not codes or any(type(code) is not int or code != 0 for code in codes):
        raise RuntimeError(str(data.get("message") or data.get("retmsg") or "Variable request was not acknowledged"))
    return data


def _variable_rows(response: Any) -> list[dict[str, Any]]:
    rows = _variable_response(response).get("data")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("Invalid variable list response")
    return rows


def show_help():
    """Help info"""
    help_text = """
Commands:
LIST SERVICES
SHOW SERVICE <service>
STARTUP SERVICE <service>
SHUTDOWN SERVICE <service>
RESTART SERVICE <service>
LIST USERS
LIST USER 'name' LOGS [days] (enterprise)
STATS USER 'name' [FROM 'date'] [TO 'date'] [HOUR|DAY|MONTH] (enterprise)
STATS USERS [TOP n] [FROM 'date'] [TO 'date'] (enterprise)
STATS SUMMARY [FROM 'date'] [TO 'date'] (enterprise)
SHOW USERS PLAN SUMMARY (enterprise)
SHOW USERS PLAN QUOTA <0-100> (enterprise)
SHOW USER <user>
DROP USER <user>
CREATE USER <user> <password>
ALTER USER PASSWORD <user> <new_password>
ALTER USER ACTIVE <user> <on/off>
LIST DATASETS OF <user>
LIST AGENTS OF <user>
CREATE ROLE <role>
DROP ROLE <role>
ALTER ROLE <role> SET DESCRIPTION <description>
LIST ROLES
SHOW ROLE <role>
GRANT <action_list> ON <function> TO ROLE <role>
REVOKE <action_list> ON <function> TO ROLE <role>
ALTER USER <user> SET ROLE <role>
SHOW USER PERMISSION <user>
SHOW VERSION
GRANT ADMIN <user>
REVOKE ADMIN <user>
GENERATE KEY FOR USER <user>
LIST KEYS OF <user>
DROP KEY <key> OF <user>
LIST DATASETS
LIST AGENTS
LIST CHATS
LIST MODEL PROVIDERS
LIST DEFAULT MODELS
PING
LIVE
HEALTH
PING STORE | ENGINE | CACHE | MQ
LIST BUCKET '<id>' OBJECTS
SHOW CURRENT USER
REGISTER USER <email> AS <nickname> PASSWORD <password>
CREATE MODEL PROVIDER <provider_name> <api_key>
DROP MODEL PROVIDER <provider_name>
SET DEFAULT LLM <model_id>
SET DEFAULT VLM <model_id>
SET DEFAULT EMBEDDING <model_id>
SET DEFAULT RERANKER <model_id>
SET DEFAULT ASR <model_id>
SET DEFAULT TTS <model_id>
RESET DEFAULT LLM
RESET DEFAULT VLM
RESET DEFAULT EMBEDDING
RESET DEFAULT RERANKER
RESET DEFAULT ASR
RESET DEFAULT TTS
CREATE DATASET <name> WITH EMBEDDING <embd_id> PARSER <parser_type>
CREATE DATASET <name> WITH EMBEDDING <embd_id> PIPELINE <pipeline_id>
DROP DATASET <name>
LIST FILES OF DATASET <name>
LIST DOCUMENTS OF DATASET <name>
LIST METADATA OF DATASETS <dataset_name>[, <dataset_name>]*
LIST METADATA SUMMARY OF DATASET <dataset_name> [DOCUMENTS <doc_id>[, <doc_id>]*]
CREATE CHAT <name>
DROP CHAT <name>
CREATE CHAT <name> SESSION
DROP CHAT <name> SESSION <session_id>
LIST CHAT <name> SESSIONS
CHAT <message> ON <chat_name> SESSION <session_id>
IMPORT <doc_paths> INTO DATASET <dataset_name>
SEARCH <question> ON DATASETS <dataset_names>
PARSE <doc_names> OF DATASET <dataset_name>
PARSE DATASET <name> SYNC
PARSE DATASET <name> ASYNC
BENCHMARK <concurrency> <iterations> <command>
SET VAR <name> <value>
SHOW VAR <name>
LIST VARS
LIST CONFIGS
LIST ENVS

Meta Commands:
\\?, \\h, \\help     Show this help
\\q, \\quit, \\exit   Quit the CLI
    """
    print(help_text)


class MultiRAGClient:
    def __init__(self, http_client: HttpClient, server_type: str):
        self.http_client = http_client
        self.server_type = server_type

    def _format_service_detail_table(self, data):
        # If data is a list, return directly
        if isinstance(data, list):
            return data
        # If data is not a dict, return directly
        if not isinstance(data, dict):
            return data

        # Check if all values are lists (task_executor heartbeats format)
        if not all(isinstance(v, list) for v in data.values()):
            # Not heartbeats format, return original data
            return data

        # Handle task_executor heartbeats map
        # heartbeats format: {'name': [{'done': 2, 'now': timestamp1}, ...]}
        task_executor_list = []
        for k, v in data.items():
            heartbeats = v
            if heartbeats and isinstance(heartbeats[0], dict) and "now" in heartbeats[0]:
                # display latest status
                heartbeats = sorted(heartbeats, key=lambda x: x["now"], reverse=True)
            task_executor_list.append(
                {
                    "task_executor_name": k,
                    **heartbeats[0],
                }
                if heartbeats
                else {"task_executor_name": k}
            )
        return task_executor_list

    def _print_table_simple(self, data):
        if not data:
            print("No data to print")
            return
        if isinstance(data, dict):
            # handle single row data
            data = [data]

        columns = list(set().union(*(d.keys() for d in data)))
        columns.sort()
        col_widths = {}

        def get_string_width(text):
            half_width_chars = " !\"#$%&'()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]^_`abcdefghijklmnopqrstuvwxyz{|}~\t\n\r"
            width = 0
            for char in text:
                if char in half_width_chars:
                    width += 1
                else:
                    width += 2
            return width

        for col in columns:
            max_width = get_string_width(str(col))
            for item in data:
                value_len = get_string_width(str(item.get(col, "")))
                if value_len > max_width:
                    max_width = value_len
            col_widths[col] = max(2, max_width)

        # Generate delimiter
        separator = "+" + "+".join(["-" * (col_widths[col] + 2) for col in columns]) + "+"

        # Print header
        print(separator)
        header = "|" + "|".join([f" {col:<{col_widths[col]}} " for col in columns]) + "|"
        print(header)
        print(separator)

        # Print data
        for item in data:
            row = "|"
            for col in columns:
                value = str(item.get(col, ""))
                if get_string_width(value) > col_widths[col]:
                    value = value[: col_widths[col] - 3] + "..."
                row += f" {value:<{col_widths[col] - (get_string_width(value) - len(value))}} |"
            print(row)

        print(separator)

    def list_services(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        print("Listing all services")
        response = self.http_client.request("GET", "admin/services", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                data = res_json.get("data")
                if data is not None:
                    self._print_table_simple(data)
                else:
                    print("No service data available")
            else:
                print(f"Failed to get services: {res_json.get('message')}")
        else:
            print(f"Fail to get all services, {_failure_details(res_json)}")

    def show_service(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        service_id: int = command["number"]
        print(f"Showing service details for ID: {service_id}")
        response = self.http_client.request("GET", f"admin/services/{service_id}", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json):
            res_data = res_json.get("data")
            if not isinstance(res_data, dict) or not res_data:
                print("Failed to get service details: no data returned")
                return

            service_name = res_data.get("service_name") or res_data.get("name", "Unknown")
            status = res_data.get("status", "unknown")

            if status == "alive":
                print(f"Service {service_name} is alive")
                # Print extra info
                if "extra" in res_data:
                    extra_info = res_data["extra"]
                    if "message" in extra_info:
                        if isinstance(extra_info["message"], str):
                            print(extra_info["message"])
                        else:
                            data = self._format_service_detail_table(extra_info["message"])
                            self._print_table_simple(data)
            else:
                print(f"Service {service_name} is {status}")
                if "extra" in res_data and "message" in res_data["extra"]:
                    print(f"Message: {res_data['extra']['message']}")
        else:
            print(f"Fail to show service, {_failure_details(res_json)}")

    def restart_service(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        service_id: int = command["number"]
        print(f"Restarting service {service_id}...")
        response = self.http_client.request("PUT", f"admin/services/{service_id}", use_api_base=True, auth_kind="admin")
        if response.status_code == 200:
            res_json = _command_result(response)
            if res_json.get("code") == 0:
                print(f"Service {service_id} restarted successfully")
            else:
                print(f"Failed to restart service: {res_json.get('message')}")
        else:
            print(f"Request failed with status code: {response.status_code}")

    def shutdown_service(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        service_id: int = command["number"]
        print(f"Shutting down service {service_id}...")
        response = self.http_client.request("DELETE", f"admin/services/{service_id}", use_api_base=True, auth_kind="admin")
        if response.status_code == 200:
            res_json = _command_result(response)
            if res_json.get("code") == 0:
                print(f"Service {service_id} shut down successfully")
            else:
                print(f"Failed to shut down service: {res_json.get('message')}")
        else:
            print(f"Request failed with status code: {response.status_code}")

    def startup_service(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        service_id: int = command["number"]
        print(f"Starting up service {service_id}...")
        print("Note: STARTUP SERVICE is not yet implemented on the server side")

    def ingestion_tasks(self, command: dict[str, Any]) -> None:
        if self.server_type != "admin" or not self.http_client.login_token:
            raise RuntimeError("This command requires an admin login")
        body = {"tasks": command["tasks"]} if "tasks" in command else None
        response = self.http_client.request(command["method"], "admin/ingestion/tasks", auth_kind="admin", json_body=body)
        if response.status_code == 409:
            raise RuntimeError("Operation conflicts with the current ingestion task state (HTTP 409)")
        payload = _command_result(response)
        if response.status_code != 200 or payload.get("code") != 0 or not isinstance(payload.get("data"), list):
            raise RuntimeError(payload.get("message") or "Ingestion task operation failed")
        print(json.dumps(payload["data"], ensure_ascii=False))

    def list_users(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        print("Listing all users")
        response = self.http_client.request("GET", "admin/users", use_api_base=True, auth_kind="admin")
        if response.status_code == 200:
            res_json = _command_result(response)
            if res_json.get("code") == 0:
                data = res_json.get("data")
                if data is not None:
                    self._print_table_simple(data)
                else:
                    print("No user data available")
            else:
                print(f"Failed to get users: {res_json.get('message')}")
        else:
            print(f"Request failed with status code: {response.status_code}")

    def show_user(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        username_tree: Tree = command["user_name"]
        user_name: str = username_tree.children[0].strip("'\"")
        print(f"Showing user details for: {user_name}")
        response = self.http_client.request("GET", f"admin/users/{user_name}", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                data = res_json.get("data")
                if data is not None:
                    data.pop("avatar", None)
                    self._print_table_simple(data)
                else:
                    print(f"No data available for user {user_name}")
            else:
                print(f"Fail to get user {user_name}, code: {res_json.get('code', -1)}, message: {res_json.get('message', 'Unknown error')}")
        else:
            print(f"HTTP error, status: {response.status_code}")

    def drop_user(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        username_tree: Tree = command["user_name"]
        user_name: str = username_tree.children[0].strip("'\"")
        print(f"Dropping user: {user_name}")
        response = self.http_client.request("DELETE", f"admin/users/{user_name}", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                print(res_json.get("message", "User dropped successfully"))
            else:
                print(f"Fail to drop user, code: {res_json.get('code', -1)}, message: {res_json.get('message', 'Unknown error')}")
        else:
            print(f"HTTP error, status: {response.status_code}")

    def alter_user(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        user_name_tree: Tree = command["user_name"]
        user_name: str = user_name_tree.children[0].strip("'\"")
        password_tree: Tree = command["password"]
        password: str = password_tree.children[0].strip("'\"")
        print(f"Alter user: {user_name}, password: ******")
        from user import encrypt_password as encrypt

        response = self.http_client.request("PUT", f"admin/users/{user_name}/password", json_body={"new_password": encrypt(password)}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                print(res_json.get("message", "Password changed successfully"))
            else:
                print(f"Fail to alter password, code: {res_json.get('code', -1)}, message: {res_json.get('message', 'Unknown error')}")
        else:
            print(f"HTTP error, status: {response.status_code}")

    def create_user(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        user_name_tree: Tree = command["user_name"]
        user_name: str = user_name_tree.children[0].strip("'\"")
        password_tree: Tree = command["password"]
        password: str = password_tree.children[0].strip("'\"")
        role: str = command["role"]
        print(f"Create user: {user_name}, password: ******, role: {role}")
        from user import encrypt_password as encrypt

        response = self.http_client.request("POST", "admin/users", json_body={"user_name": user_name, "password": encrypt(password), "role": role}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                data = res_json.get("data")
                if data is not None:
                    self._print_table_simple(data)
                else:
                    print(f"User {user_name} created successfully (no data returned)")
            else:
                print(f"Fail to create user {user_name}, code: {res_json.get('code', -1)}, message: {res_json.get('message', 'Unknown error')}")
        else:
            print(f"HTTP error when creating user {user_name}, status: {response.status_code}")

    def activate_user(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        user_name_tree: Tree = command["user_name"]
        user_name: str = user_name_tree.children[0].strip("'\"")
        activate_tree: Tree = command["activate_status"]
        activate_status: str = activate_tree.children[0].strip("'\"")
        if activate_status.lower() in ["on", "off"]:
            print(f"Alter user {user_name} activate status, turn {activate_status.lower()}.")
            response = self.http_client.request("PUT", f"admin/users/{user_name}/activate", json_body={"activate_status": activate_status}, use_api_base=True, auth_kind="admin")
            res_json = _command_result(response)
            if response.status_code == 200:
                if res_json.get("code") == 0:
                    print(res_json.get("message", "Activate status changed successfully"))
                else:
                    print(f"Fail to alter activate status, code: {res_json.get('code', -1)}, message: {res_json.get('message', 'Unknown error')}")
            else:
                print(f"HTTP error, status: {response.status_code}")
        else:
            print(f"Unknown activate status: {activate_status}.")

    def grant_admin(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        user_name_tree: Tree = command["user_name"]
        user_name: str = user_name_tree.children[0].strip("'\"")
        response = self.http_client.request("PUT", f"admin/users/{user_name}/admin", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                print(res_json.get("message", "Grant successfully!"))
            else:
                print(f"Fail to grant {user_name} admin authorization, {_failure_details(res_json)}")
        else:
            print(f"HTTP error, status: {response.status_code}")

    def revoke_admin(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        user_name_tree: Tree = command["user_name"]
        user_name: str = user_name_tree.children[0].strip("'\"")
        response = self.http_client.request("DELETE", f"admin/users/{user_name}/admin", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                print(res_json.get("message", "Revoke successfully!"))
            else:
                print(f"Fail to revoke {user_name} admin authorization, {_failure_details(res_json)}")
        else:
            print(f"HTTP error, status: {response.status_code}")

    def list_datasets(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        user_name_tree: Tree = command["user_name"]
        user_name: str = user_name_tree.children[0].strip("'\"")
        print(f"Listing all datasets of user: {user_name}")
        response = self.http_client.request("GET", f"admin/users/{user_name}/datasets", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                data = res_json.get("data")
                if data is not None:
                    for t in data:
                        t.pop("avatar", None)
                    self._print_table_simple(data)
                else:
                    print(f"No datasets available for user {user_name}")
            else:
                print(f"Fail to get all datasets of {user_name}, code: {res_json.get('code', -1)}, message: {res_json.get('message', 'Unknown error')}")
        else:
            print(f"HTTP error, status: {response.status_code}")

    def list_agents(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        user_name_tree: Tree = command["user_name"]
        user_name: str = user_name_tree.children[0].strip("'\"")
        print(f"Listing all agents of user: {user_name}")
        response = self.http_client.request("GET", f"admin/users/{user_name}/agents", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                data = res_json.get("data")
                if data is not None:
                    for t in data:
                        t.pop("avatar", None)
                    self._print_table_simple(data)
                else:
                    print(f"No agents available for user {user_name}")
            else:
                print(f"Fail to get all agents of {user_name}, {_failure_details(res_json)}")
        else:
            print(f"HTTP error, status: {response.status_code}")

    def create_role(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        role_name_tree: Tree = command["role_name"]
        role_name: str = role_name_tree.children[0].strip("'\"")
        desc_str: str = ""
        if "description" in command:
            desc_tree: Tree = command["description"]
            desc_str = desc_tree.children[0].strip("'\"")
        print(f"create role name: {role_name}, description: {desc_str}")
        response = self.http_client.request("POST", "admin/roles", json_body={"role_name": role_name, "description": desc_str}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to create role {role_name}, {_failure_details(res_json)}")

    def drop_role(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        role_name_tree: Tree = command["role_name"]
        role_name: str = role_name_tree.children[0].strip("'\"")
        print(f"drop role name: {role_name}")
        response = self.http_client.request("DELETE", f"admin/roles/{role_name}", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to drop role {role_name}, {_failure_details(res_json)}")

    def alter_role(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        role_name_tree: Tree = command["role_name"]
        role_name: str = role_name_tree.children[0].strip("'\"")
        desc_tree: Tree = command["description"]
        desc_str: str = desc_tree.children[0].strip("'\"")
        print(f"alter role name: {role_name}, description: {desc_str}")
        response = self.http_client.request("PUT", f"admin/roles/{role_name}", json_body={"description": desc_str}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to update role {role_name} with description: {desc_str}, {_failure_details(res_json)}")

    def list_roles(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        print("Listing all roles")
        response = self.http_client.request("GET", "admin/roles", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to list roles, {_failure_details(res_json)}")

    def show_role(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        role_name_tree: Tree = command["role_name"]
        role_name: str = role_name_tree.children[0].strip("'\"")
        print(f"show role: {role_name}")
        response = self.http_client.request("GET", f"admin/roles/{role_name}/permission", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to list roles, {_failure_details(res_json)}")

    def grant_permission(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        role_name_tree: Tree = command["role_name"]
        role_name_str: str = role_name_tree.children[0].strip("'\"")
        resource_tree: Tree = command["resource"]
        resource_str: str = resource_tree.children[0].strip("'\"")
        action_tree_list: list = command["actions"]
        actions: list = []
        for action_tree in action_tree_list:
            action_str: str = action_tree.children[0].strip("'\"")
            actions.append(action_str)
        print(f"grant role_name: {role_name_str}, resource: {resource_str}, actions: {actions}")
        response = self.http_client.request("POST", f"admin/roles/{role_name_str}/permission", json_body={"actions": actions, "resource": resource_str}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to grant role {role_name_str} with {actions} on {resource_str}, {_failure_details(res_json)}")

    def revoke_permission(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        role_name_tree: Tree = command["role_name"]
        role_name_str: str = role_name_tree.children[0].strip("'\"")
        resource_tree: Tree = command["resource"]
        resource_str: str = resource_tree.children[0].strip("'\"")
        action_tree_list: list = command["actions"]
        actions: list = []
        for action_tree in action_tree_list:
            action_str: str = action_tree.children[0].strip("'\"")
            actions.append(action_str)
        print(f"revoke role_name: {role_name_str}, resource: {resource_str}, actions: {actions}")
        response = self.http_client.request("DELETE", f"admin/roles/{role_name_str}/permission", json_body={"actions": actions, "resource": resource_str}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to revoke role {role_name_str} with {actions} on {resource_str}, {_failure_details(res_json)}")

    def alter_user_role(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        role_name_tree: Tree = command["role_name"]
        role_name_str: str = role_name_tree.children[0].strip("'\"")
        user_name_tree: Tree = command["user_name"]
        user_name_str: str = user_name_tree.children[0].strip("'\"")
        print(f"alter_user_role user_name: {user_name_str}, role_name: {role_name_str}")
        response = self.http_client.request("PUT", f"admin/users/{user_name_str}/role", json_body={"role_name": role_name_str}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to alter user: {user_name_str} to role {role_name_str}, {_failure_details(res_json)}")

    def show_user_permission(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        user_name_tree: Tree = command["user_name"]
        user_name_str: str = user_name_tree.children[0].strip("'\"")
        print(f"show_user_permission user_name: {user_name_str}")
        response = self.http_client.request("GET", f"admin/users/{user_name_str}/permission", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to show user: {user_name_str} permission, {_failure_details(res_json)}")

    def show_version(self, command: dict):
        if self.server_type == "admin":
            response = self.http_client.request("GET", "admin/version", use_api_base=True, auth_kind="admin")
        else:
            response = self.http_client.request("GET", "system/version", use_api_base=True, auth_kind="web")

        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            if self.server_type == "admin":
                self._print_table_simple(res_json["data"])
            else:
                self._print_table_simple({"version": res_json.get("data")})
        else:
            print(f"Fail to show version, {_failure_details(res_json)}")

    def set_variable(self, command: dict[str, Any]) -> None:
        if self.server_type != "admin":
            raise RuntimeError("This command is only allowed in ADMIN mode")
        var_name = _variable_text(command["var_name"])
        var_value = _variable_text(command["var_value"])
        response = self.http_client.request("PUT", "admin/variables", json_body={"var_name": var_name, "var_value": var_value}, use_api_base=True, auth_kind="admin")
        result = _variable_response(response)
        print(result.get("message") or "Set variable successfully")

    def show_variable(self, command: dict[str, Any]) -> None:
        if self.server_type != "admin":
            raise RuntimeError("This command is only allowed in ADMIN mode")
        var_name = _variable_text(command["var_name"])
        encoded = urllib.parse.quote(base64.b64encode(var_name.encode()).decode("ascii"), safe="")
        response = self.http_client.request("GET", f"admin/variables/{encoded}", use_api_base=True, auth_kind="admin")
        self._print_table_simple(_variable_rows(response))

    def list_variables(self, command: dict[str, Any]) -> None:
        if self.server_type != "admin":
            raise RuntimeError("This command is only allowed in ADMIN mode")
        response = self.http_client.request("GET", "admin/variables", use_api_base=True, auth_kind="admin")
        self._print_table_simple(_variable_rows(response))

    def list_configs(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        response = self.http_client.request("GET", "admin/configs", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200 and res_json.get("code") == 0:
            self._print_table_simple(res_json.get("data"))
        else:
            print(f"Fail to list configs, {_failure_details(res_json)}")

    def list_environments(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        response = self.http_client.request("GET", "admin/environments", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if response.status_code == 200 and res_json.get("code") == 0:
            self._print_table_simple(res_json.get("data"))
        else:
            print(f"Fail to list environments, {_failure_details(res_json)}")

    def show_fingerprint(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        response = self.http_client.request("GET", "admin/fingerprint", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to show fingerprint, {_failure_details(res_json)}")

    def set_license(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        license = command["license"]
        response = self.http_client.request("POST", "admin/license", json_body={"license": license}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json):
            print("Set license successfully")
        else:
            print(f"Fail to set license, {_failure_details(res_json)}")

    def set_license_config(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        value1 = command["value1"]
        value2 = command["value2"]
        response = self.http_client.request("POST", "admin/license/config", json_body={"value1": value1, "value2": value2}, use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json):
            print("Set license config successfully")
        else:
            print(f"Fail to set license config, {_failure_details(res_json)}")

    def show_license(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        response = self.http_client.request("GET", "admin/license", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Fail to show license, {_failure_details(res_json)}")

    def check_license(self, command: dict):
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        response = self.http_client.request("GET", "admin/license?check=true", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            print(res_json["data"])
        else:
            print(f"Fail to check license, {_failure_details(res_json)}")

    def generate_key(self, command: dict[str, Any]) -> None:
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        username_tree: Tree = command["user_name"]
        user_name: str = username_tree.children[0].strip("'\"")
        print(f"Generating API key for user: {user_name}")
        response = self.http_client.request("POST", f"admin/users/{user_name}/keys", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Failed to generate key for user {user_name}, {_failure_details(res_json)}")

    def list_keys(self, command: dict[str, Any]) -> None:
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        username_tree: Tree = command["user_name"]
        user_name: str = username_tree.children[0].strip("'\"")
        print(f"Listing API keys for user: {user_name}")
        response = self.http_client.request("GET", f"admin/users/{user_name}/keys", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Failed to list keys for user {user_name}, {_failure_details(res_json)}")

    def drop_key(self, command: dict[str, Any]) -> None:
        if self.server_type != "admin":
            print("This command is only allowed in ADMIN mode")
            return
        key_tree: Tree = command["key"]
        key: str = key_tree.children[0].strip("'\"")
        username_tree: Tree = command["user_name"]
        user_name: str = username_tree.children[0].strip("'\"")
        print(f"Dropping API key for user: {user_name}")
        encoded_key: str = urllib.parse.quote(key, safe="")
        response = self.http_client.request("DELETE", f"admin/users/{user_name}/keys/{encoded_key}", use_api_base=True, auth_kind="admin")
        res_json = _command_result(response)
        if _acknowledged(res_json):
            print(res_json.get("message") or "Key dropped successfully")
        else:
            print(f"Failed to drop key for user {user_name}, {_failure_details(res_json)}")

    def create_token(self, command: dict[str, Any]) -> None:
        """USER 模式：为当前登录用户创建一个 API token。对接主 API POST /api/v1/system/tokens。"""
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        name_tree: Tree = command["name"]
        name: str = name_tree.children[0].strip("'\"")
        response = self.http_client.request("POST", "system/tokens", use_api_base=True, auth_kind="web", json_body={"name": name})
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Failed to create token, {_failure_details(res_json)}")

    def list_tokens(self, command: dict[str, Any]) -> None:
        """USER 模式：列出当前登录用户的所有 API token。对接主 API GET /api/v1/system/tokens。"""
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        response = self.http_client.request("GET", "system/tokens", use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        if _acknowledged(res_json) and "data" in res_json:
            self._print_table_simple(res_json["data"])
        else:
            print(f"Failed to list tokens, {_failure_details(res_json)}")

    def drop_token(self, command: dict[str, Any]) -> None:
        """USER 模式：删除当前登录用户的某个 API token。对接主 API DELETE /api/v1/system/tokens/{token}。"""
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        token_tree: Tree = command["token"]
        token: str = token_tree.children[0].strip("'\"")
        encoded_token: str = urllib.parse.quote(token, safe="")
        response = self.http_client.request("DELETE", f"system/tokens/{encoded_token}", use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        if _acknowledged(res_json):
            print("Token dropped successfully")
        else:
            print(f"Failed to drop token, {_failure_details(res_json)}")

    def _print_key_value(self, data: dict) -> None:
        """Print data as key-value pairs (one per line)."""
        if not data:
            print("No data to print")
            return
        for key, value in data.items():
            print(f"{key}: {value}")

    def get_chunk(self, command: dict[str, Any]) -> None:
        """USER 模式：按 ID 获取单个 chunk。对接 Go server GET /v1/chunk/get。"""
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        chunk_id_tree: Tree = command["chunk_id"]
        chunk_id: str = chunk_id_tree.children[0].strip("'\"")
        response = self.http_client.request("GET", f"chunk/get?chunk_id={chunk_id}", use_api_base=False, auth_kind="web")
        res_json = _command_result(response)
        if response.status_code == 200 and res_json.get("code") == 0 and isinstance(res_json.get("data"), dict):
            self._print_key_value(res_json["data"])
        else:
            print(f"Fail to get chunk, {_failure_details(res_json)}")

    def list_chunks(self, command: dict[str, Any]) -> None:
        """USER 模式：列出某文档的所有 chunk。对接 Go server POST /v1/chunk/list。"""
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        doc_id_tree: Tree = command["doc_id"]
        payload: dict[str, Any] = {"doc_id": doc_id_tree.children[0].strip("'\"")}
        if "page" in command:
            payload["page"] = command["page"]
        if "size" in command:
            payload["size"] = command["size"]
        if "keywords" in command:
            payload["keywords"] = command["keywords"].children[0].strip("'\"")
        if "available_int" in command:
            payload["available_int"] = command["available_int"]
        response = self.http_client.request("POST", "chunk/list", use_api_base=False, auth_kind="web", json_body=payload)
        res_json = _command_result(response)
        if response.status_code == 200 and res_json.get("code") == 0 and isinstance(res_json.get("data"), dict) and isinstance(res_json["data"].get("chunks"), list):
            chunks = res_json["data"]["chunks"]
            if chunks:
                for i, chunk in enumerate(chunks):
                    print(f"\n--- Chunk {i + 1} ---")
                    for key, value in chunk.items():
                        print(f"  {key}: {value}")
            else:
                print("No chunks found")
        else:
            print(f"Fail to list chunks, {_failure_details(res_json)}")

    def list_user_datasets(self, command: dict) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        datasets: list[dict[str, Any]] = []
        seen: set[str] = set()
        page = 1
        expected_total: int | None = None
        while True:
            response = self.http_client.request("GET", f"datasets?page={page}&page_size=100", use_api_base=True, auth_kind="web")
            payload = _command_result(response)
            if response.status_code != 200 or payload.get("code", payload.get("retcode")) != 0:
                print(f"Fail to list datasets, code: {payload.get('code', payload.get('retcode'))}, message: {payload.get('message', payload.get('retmsg'))}")
                return
            data = payload.get("data")
            rows = data.get("kbs") if isinstance(data, dict) else data
            if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] for row in rows):
                raise ValueError("Invalid dataset list response")
            previous = len(seen)
            for row in rows:
                if row["id"] not in seen:
                    datasets.append(row)
                    seen.add(row["id"])
            totals = [payload[key] for key in ("total_datasets", "total") if key in payload]
            if isinstance(data, dict) and "total" in data:
                totals.append(data["total"])
            if totals and (any(type(value) is not int or value < len(seen) for value in totals) or len(set(totals)) != 1):
                raise ValueError("Invalid dataset total")
            if totals:
                declared_total = totals[0]
                if expected_total is not None and declared_total != expected_total:
                    raise ValueError("Dataset total changed between pages")
                expected_total = declared_total
            total = expected_total
            if total is not None and len(seen) == total:
                break
            if total is None and len(rows) < 100:
                break
            if not rows or len(seen) == previous:
                raise ValueError("Dataset pagination stopped before the declared total")
            page += 1
        self._print_table_simple(datasets)

    def list_user_agents(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        response = self.http_client.request("GET", "canvas/list", use_api_base=False, auth_kind="web")
        res_json = _command_result(response)
        if _acknowledged(res_json):
            self._print_table_simple(res_json.get("data", []))
        else:
            print(f"Fail to list agents, {_failure_details(res_json)}")

    def list_user_chats(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        response = self.http_client.request("GET", "chats", use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        if _acknowledged(res_json):
            data = res_json.get("data", {})
            self._print_table_simple(data.get("chats", []) if isinstance(data, dict) else data)
        else:
            print(f"Fail to list chats, {_failure_details(res_json)}")

    def list_user_model_providers(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        page_number = 1
        rows: list[dict[str, Any]] = []
        while True:
            response = self.http_client.request("GET", "models", params={"page": page_number, "page_size": 100}, use_api_base=True, auth_kind="web")
            result = _command_result(response)
            if response.status_code != 200 or result.get("code") != 0:
                print(f"Could not list model providers. {result.get('message', '')}")
                return
            data = result["data"]
            if isinstance(data, list):
                # The Go model inventory is returned as one list, including catalog-only entries.
                self._print_table_simple(data)
                return
            rows.extend(
                {
                    "model_provider": model["provider_name"],
                    "model_instance": model["instance_name"],
                    "model_name": model["name"],
                    "model_id": model["id"],
                    "model_types": ", ".join(model["model_types"]),
                    "status": model["effective_status"],
                }
                for model in data["items"]
            )
            if not data["items"] or page_number * 100 >= data["total"]:
                break
            page_number += 1
        self._print_table_simple(rows)

    def list_user_default_models(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        models = self._get_default_models()
        if models is not None:
            self._print_table_simple(models)

    def _get_default_models(self) -> list[dict[str, Any]] | None:
        response = self.http_client.request("GET", "models/default", use_api_base=True, auth_kind="web")
        result = _command_result(response)
        data = result.get("data")
        if result.get("code") == 0 and isinstance(data, dict) and isinstance(data.get("models"), list):
            return data["models"]
        print(f"Could not list default models. {result.get('message', '')}")
        return None

    def _ping_ok(self, response: Response) -> bool:
        if response.status_code != 200:
            return False
        if self.server_type == "user":
            return response.content == b"pong"
        try:
            result = response_object(response)
        except ValueError:
            return False
        return isinstance(result, dict) and result.get("code") == 0 and result.get("message") == "pong"

    def login_user(self, command: dict[str, Any]) -> None:
        """Re-login as a different user during interactive session."""
        path = "admin/ping" if self.server_type == "admin" else "system/ping"
        try:
            if not self._ping_ok(self.http_client.request("GET", path, use_api_base=True, auth_kind=None)):
                print("Server is down")
                return
        except Exception as e:
            print(str(e))
            print("Can't access server for login (connection failed)")
            return

        from user import login_user as do_login

        email: str = command["email"]
        import getpass

        password = getpass.getpass(f"password for {email}: ").strip()
        try:
            token = do_login(self.http_client, self.server_type, email, password)
            if not token.startswith("Bearer "):
                token = f"Bearer {token}"
            self.http_client.login_token = token
            print(f"Logged in as {email}")
        except Exception as e:
            print(f"Login failed: {e}")

    def storage_command(self, command: dict[str, Any]) -> dict[str, Any] | None:
        if self.server_type != "admin":
            raise RuntimeError("This command is only allowed in ADMIN mode")
        listing = command["type"] == "list_bucket_objects"
        if listing:
            bucket = command["bucket"]
            if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,254}", bucket):
                raise ValueError("Invalid bucket identifier")
            path = f"admin/bucket/{bucket}/objects"
        else:
            target = {"store": "store", "cache": "cache", "engine": "engine", "mq": "queue"}[command["target"]]
            path = f"admin/{target}"
        if "iterations" in command:
            return self.http_client.request("GET", path, use_api_base=True, auth_kind="admin", iterations=command["iterations"])
        response = self.http_client.request("GET", path, use_api_base=True, auth_kind="admin")
        if response.status_code == 503:
            raise RuntimeError("Admin service unavailable (HTTP 503)")
        payload = _command_result(response)
        data = payload.get("data")
        if response.status_code != 200 or payload.get("code") != 0:
            raise RuntimeError(payload.get("message") or "Admin request failed")
        if listing:
            if not isinstance(data, list) or not all(isinstance(key, str) for key in data):
                raise RuntimeError("Invalid object listing")
            print(json.dumps(data, ensure_ascii=False))
        elif data == "SUCCESS":
            print(data)
        else:
            raise RuntimeError("Invalid health check response")
        return None

    def server_probe(self, command: dict[str, Any]) -> dict[str, Any] | None:
        if self.server_type != "admin":
            raise RuntimeError("This command is only allowed in ADMIN mode")
        path = "live" if command["type"] == "live_server" else "healthz"
        if "iterations" in command:
            return self.http_client.request("GET", path, use_api_base=None, auth_kind=None, iterations=command["iterations"])
        response = self.http_client.request("GET", path, use_api_base=None, auth_kind=None)
        if path == "healthz" and response.status_code == 500:
            # The health contract includes public component states on failure.
            try:
                states = response_object(response, extra_status=500).get("data")
            except ValueError:
                states = None
            if isinstance(states, dict):
                public = {key: states[key] for key in ("db", "redis", "message_queue", "doc_engine", "storage", "status") if states.get(key) in ("ok", "nok")}
                if public:
                    print(json.dumps(public, sort_keys=True))
            raise RuntimeError("Admin server unavailable (HTTP 500)")
        payload = _command_result(response)
        data = payload.get("data")
        if response.status_code != 200 or payload.get("code") != 0:
            raise RuntimeError(payload.get("message") or "Admin server unavailable")
        if path == "healthz" and isinstance(data, dict):
            print(json.dumps(data, sort_keys=True))
        if path == "live":
            print("Server is alive")
        elif not isinstance(data, dict) or data.get("status") != "ok":
            raise RuntimeError("Invalid health check response")
        return None

    def _admin_report(self, path: str, params: dict[str, Any], label: str, *, summary: bool = False) -> None:
        if self.server_type != "admin" or not self.http_client.login_token:
            raise RuntimeError("This command requires an admin login")
        try:
            response = self.http_client.request("GET", path, auth_kind="admin", params=params)
            if response.status_code == 501:
                raise RuntimeError(f"{label} are not supported")
            if response.status_code != 200:
                raise RuntimeError(f"{label} request failed (HTTP {response.status_code})")
            payload = response.json()
        except (RequestException, ValueError):
            raise RuntimeError(f"{label} request failed") from None
        if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 0 or "retcode" in payload:
            raise RuntimeError(f"{label} request failed")
        data = payload.get("data")
        rows = [data] if summary else data
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not row for row in rows):
            raise RuntimeError(f"Invalid {label.lower()} response")
        for row in rows:
            if "error" in row:
                if "not supported" in str(row["error"]):
                    raise RuntimeError(f"{label} are not supported")
                raise RuntimeError(f"{label} request failed")
        print(json.dumps(data, ensure_ascii=False))

    def token_stats(self, command: dict[str, Any]) -> None:
        suffix = {"stats_user": "", "stats_users": "/users", "stats_summary": "/summary"}[command["type"]]
        params = {key: value for key, value in command.items() if key != "type"}
        self._admin_report("admin/stats/token" + suffix, params, "API token statistics", summary=command["type"] == "stats_summary")

    def list_user_operation_logs(self, command: dict[str, Any]) -> None:
        name, days = command.get("user_name"), command.get("days", 7)
        if not isinstance(name, str) or not name.strip() or type(days) is not int or not 0 < days <= 2**63 - 1:
            raise ValueError("Invalid user name or days")
        self._admin_report("admin/logs", {"user_name": name, "days": days}, "Operation logs")

    def show_users_plan(self, command: dict[str, Any]) -> None:
        if self.server_type != "admin" or not self.http_client.login_token:
            raise RuntimeError("This command requires an admin login")
        quota = command.get("quota")
        path = "admin/users/plan/summary" if quota is None else "admin/users/plan"
        response = self.http_client.request("GET", path, auth_kind="admin", params={"quota": quota} if quota is not None else None)
        if response.status_code == 501:
            raise RuntimeError("User plans are not supported (HTTP 501)")
        payload = _command_result(response)
        if response.status_code != 200 or payload.get("code") != 0 or "data" not in payload:
            raise RuntimeError(payload.get("message") or "User plan unavailable")
        print(json.dumps(payload["data"], ensure_ascii=False))

    def ping_server(self, command: dict[str, Any]) -> dict[str, Any] | None:
        path = "admin/ping" if self.server_type == "admin" else "system/ping"
        if "iterations" in command:
            return self.http_client.request("GET", path, use_api_base=True, auth_kind=None, iterations=command["iterations"])
        response = self.http_client.request("GET", path, use_api_base=True, auth_kind=None)
        print("Server is alive" if self._ping_ok(response) else "Server is down")
        return None

    def register_user(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        user_name: str = command["user_name"]
        nickname: str = command["nickname"]
        password: str = command["password"]
        print(f"Register user: {nickname}, email: {user_name}, password: ******")
        payload = {"email": user_name, "nickname": nickname, "password": encrypt_password(password)}
        response = self.http_client.request("POST", "users", json_body=payload, use_api_base=True, auth_kind=None)
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            print(f"Success to register user: {user_name}")
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to register user {user_name}: {msg}")

    def show_current_user(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        response = self.http_client.request("GET", "users/me", use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            data = res_json.get("data", {})
            if isinstance(data, list) and data:
                data = data[0]
            if isinstance(data, dict):
                data.pop("avatar", None)
            self._print_table_simple(data)
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to get current user: {msg}")

    def create_model_provider(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        llm_factory: str = command["provider_name"]
        api_key: str = command["provider_key"]
        provider = urllib.parse.quote(llm_factory, safe="")
        response = self.http_client.request("PUT", "providers", json_body={"provider_name": llm_factory}, use_api_base=True, auth_kind="web")
        result = _command_result(response, allow_conflict=True)
        duplicate = str(result.get("message", "")).lower()
        if not (response.status_code == 200 and result.get("code") == 0) and not (
            response.status_code in (200, 409) and ("provider already exists" in duplicate or "duplicated key" in duplicate or "duplicate key" in duplicate)
        ):
            print(f"Could not add model provider {llm_factory}. {result.get('message', '')}")
            return
        payload = {"api_key": api_key, "instance_name": "default", "region": "default", "base_url": ""}
        response = self.http_client.request("POST", f"providers/{provider}/instances", json_body=payload, use_api_base=True, auth_kind="web")
        result = _command_result(response, allow_conflict=True)
        if response.status_code == 200 and result.get("code") == 0:
            print(f"Success to add model provider {llm_factory}")
        elif response.status_code in (200, 409) and "instance already exists" in str(result.get("message", "")).lower():
            print(f"Provider {llm_factory} already has a default instance.")
        else:
            print(f"Provider {llm_factory} is registered. Could not add its default instance. {result.get('message', '')}")

    def drop_model_provider(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        llm_factory: str = command["provider_name"]
        provider = urllib.parse.quote(llm_factory, safe="")
        response = self.http_client.request("DELETE", f"providers/{provider}", use_api_base=True, auth_kind="web")
        result = _command_result(response)
        if response.status_code == 200 and result.get("code") == 0:
            print(f"Success to drop model provider {llm_factory}")
        else:
            print(f"Could not drop model provider {llm_factory}. {result.get('message', '')}")

    def set_default_model(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        model_type: str = command["model_type"]
        model_id: str = command["model_id"]
        if not model_id:
            print("Specify a registered model ID or a qualified model name.")
            return
        self._set_default_models(model_type, model_id)

    def reset_default_model(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        model_type: str = command["model_type"]
        self._set_default_models(model_type, "")

    def create_user_dataset(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        # 迁移至 RESTful：POST /api/v1/datasets（字段对齐新接口：embedding_model / chunk_method）
        payload = {
            "name": command["dataset_name"],
            "embedding_model": command["embedding"],
        }
        if "parser_type" in command:
            payload["chunk_method"] = command["parser_type"]
        if "pipeline" in command:
            # CreateDatasetRequest 暂无 pipeline_id 字段，经 ext 透传（ext 会并入 create_with_name）
            payload["ext"] = {"pipeline_id": command["pipeline"]}
        response = self.http_client.request("POST", "datasets", json_body=payload, use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            self._print_table_simple(res_json.get("data", {}))
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to create dataset: {msg}")

    def drop_user_dataset(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        dataset_name = command["dataset_name"]
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            return
        # 迁移至 RESTful：DELETE /api/v1/datasets（入参由 {kb_id} 改为 {ids:[...]}）
        payload = {"ids": [dataset_id]}
        response = self.http_client.request("DELETE", "datasets", json_body=payload, use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            print(f"Drop dataset {dataset_name} successfully")
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to drop dataset {dataset_name}: {msg}")

    def list_user_dataset_files(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        dataset_name = command["dataset_name"]
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            return
        docs = self._list_documents(dataset_name, dataset_id)
        if docs is not None:
            self._print_table_simple(docs)

    def list_user_dataset_documents(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        dataset_name = command["dataset_name"]
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            return
        docs = self._list_documents(dataset_name, dataset_id)
        if docs is None:
            return
        if not docs:
            print(f"No documents found in dataset {dataset_name}")
            return

        display_docs = []
        for doc in docs:
            display_doc = {
                "name": doc.get("name", ""),
                "id": doc.get("id", ""),
                "size": doc.get("size", 0),
                "status": doc.get("status", ""),
                "created_at": doc.get("created_at", doc.get("create_time", "")),
            }
            meta_fields = doc.get("meta_fields") or {}
            if meta_fields:
                display_doc["meta_fields"] = json.dumps(meta_fields, ensure_ascii=False)
            display_docs.append(display_doc)
        self._print_table_simple(display_docs)

    def list_user_datasets_metadata(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return

        dataset_ids = []
        for dataset_name in command["dataset_names"]:
            dataset_id = self._get_dataset_id(dataset_name)
            if dataset_id is None:
                continue
            dataset_ids.append(dataset_id)

        if not dataset_ids:
            print("No valid datasets found")
            return

        kb_ids = ",".join(dataset_ids)
        response = self.http_client.request("GET", f"kb/get_meta?kb_ids={kb_ids}", use_api_base=False, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code != 200 or code != 0:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to get metadata: {msg}")
            return

        meta = res_json.get("data") or {}
        if not meta:
            print("No metadata found")
            return

        rows = []
        for field_name, values in meta.items():
            if not isinstance(values, dict):
                continue
            for value, doc_ids in values.items():
                if isinstance(doc_ids, list):
                    doc_id_text = ", ".join(str(doc_id) for doc_id in doc_ids)
                else:
                    doc_id_text = str(doc_ids)
                rows.append({"field": field_name, "value": value, "doc_ids": doc_id_text})
        self._print_table_simple(rows)

    def list_user_documents_metadata_summary(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return

        dataset_name = command["dataset_name"]
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            return

        params = {}
        doc_ids = command.get("document_ids") or []
        if doc_ids:
            params["doc_ids"] = ",".join(doc_ids)

        response = self.http_client.request("GET", f"datasets/{dataset_id}/metadata/summary", params=params or None, use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code != 200 or code != 0:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to get metadata summary: {msg}")
            return

        summary = (res_json.get("data") or {}).get("summary") or {}
        if not summary:
            print("No metadata summary found")
            return

        rows = []
        for field_name, field_info in summary.items():
            field_type = ""
            values = []
            if isinstance(field_info, dict):
                field_type = field_info.get("type", "")
                values = field_info.get("values", [])
            elif isinstance(field_info, list):
                values = field_info
            for item in values:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    value, count = item[0], item[1]
                else:
                    value, count = item, ""
                rows.append({"field": field_name, "type": field_type, "value": value, "count": count})
        self._print_table_simple(rows)

    def create_user_chat(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        chat_name = command["chat_name"]
        defaults = self._get_default_models()
        if defaults is None:
            return
        payload = {
            "name": chat_name,
            "description": "",
            "icon": "",
            "dataset_ids": [],
            "llm_setting": {},
            "prompt_config": {
                "empty_response": "",
                "prologue": "Hi! I'm your assistant. What can I do for you?",
                "quote": True,
                "keyword": False,
                "tts": False,
                "system": ("You are an intelligent assistant. Please answer questions based on the provided knowledge base.\n{knowledge}"),
                "refine_multiturn": False,
                "use_kg": False,
                "reasoning": False,
                "parameters": [{"key": "knowledge", "optional": False}],
                "toc_enhance": False,
            },
            "similarity_threshold": 0.2,
            "top_n": 8,
            "top_k": 1024,
            "vector_similarity_weight": 0.3,
        }
        for model in defaults:
            field = {"chat": "llm_id", "llm": "llm_id", "rerank": "rerank_id"}.get(model["model_type"])
            if field and model.get("enable"):
                if model.get("model_id"):
                    payload[field] = model["model_id"]
                elif model.get("model_name") and model.get("model_instance") and model.get("model_provider"):
                    payload[field] = "@".join(model[key] for key in ("model_name", "model_instance", "model_provider"))
        response = self.http_client.request("POST", "chats", json_body=payload, use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            print(f"Success to create chat: {chat_name}")
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to create chat {chat_name}: {msg}")

    def drop_user_chat(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        chat_name = command["chat_name"]
        chats = self._list_chats()
        if chats is None:
            return
        to_drop_ids = [c["id"] for c in chats if c.get("name") == chat_name]
        if not to_drop_ids:
            print(f"Chat '{chat_name}' not found")
            return
        payload = {"ids": to_drop_ids}
        response = self.http_client.request("DELETE", "chats", json_body=payload, use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            print(f"Success to drop chat: {chat_name}")
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to drop chat {chat_name}: {msg}")

    def update_chunk(self, command_dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return

        chunk_id = command_dict["chunk_id"]
        dataset_name = command_dict["dataset_name"]
        json_body_str = command_dict["json_body"]

        # Get dataset_id from dataset_name
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            return

        # Get doc_id from chunk_id via GET chunk/get
        response = self.http_client.request("GET", f"chunk/get?chunk_id={chunk_id}", use_api_base=False, auth_kind="web")
        res_json = _command_result(response)
        if response.status_code != 200:
            print(f"Fail to get chunk info, {_failure_details(res_json)}")
            return

        doc_id = None
        if res_json.get("code") == 0 and res_json.get("data"):
            doc_id = res_json["data"].get("doc_id")

        if not doc_id:
            print(f"Could not find document_id for chunk {chunk_id}")
            return

        # Parse json_body
        try:
            payload = json.loads(json_body_str)
        except json.JSONDecodeError as e:
            print(f"Invalid JSON body: {e}")
            return

        # Add IDs to payload
        payload["dataset_id"] = dataset_id
        payload["document_id"] = doc_id
        payload["chunk_id"] = chunk_id

        # Call POST /v1/chunk/update
        response = self.http_client.request("POST", "chunk/update", json_body=payload, use_api_base=False, auth_kind="web")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                print(f"Success to update chunk: {chunk_id}")
            else:
                print(f"Fail to update chunk, {_failure_details(res_json)}")
        else:
            print(f"Fail to update chunk, HTTP {response.status_code}")

    def _get_documents_by_ids(self, ids: list[str]):
        response = self.http_client.request("POST", "document/infos", json_body=ids, use_api_base=False, auth_kind="web")

        if response.status_code != 200:
            return f"Fail to get document info, HTTP {response.status_code}", None

        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if code != 0:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            return f"Fail to get document info: {msg}", None

        docs = res_json.get("data", [])
        if not isinstance(docs, list) or not docs or not all(isinstance(doc, dict) for doc in docs):
            return f"Document not found: {ids}", None

        return None, docs

    def set_metadata(self, command_dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return

        doc_id = command_dict["doc_id"]
        meta_json_str = command_dict["meta"]

        try:
            meta_fields = json.loads(meta_json_str)
        except json.JSONDecodeError as e:
            print(f"Invalid JSON format: {e}")
            return

        # Step 1: Get document info to find kb_id (dataset_id)
        doc_error_msg, docs = self._get_documents_by_ids([doc_id])
        if doc_error_msg:
            print(doc_error_msg)
            return

        dataset_id = docs[0].get("dataset_id") or docs[0].get("kb_id")
        if not isinstance(dataset_id, str) or not dataset_id.strip():
            print(f"Dataset ID not found for document: {doc_id}")
            return

        payload = {
            "meta_fields": meta_fields,
        }

        response = self.http_client.request("PATCH", f"datasets/{dataset_id}/documents/{doc_id}", json_body=payload, use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                print(f"Success to set metadata for document: {doc_id}")
            else:
                print(f"Fail to set metadata, {_failure_details(res_json)}")
        else:
            print(f"Fail to set metadata, HTTP {response.status_code}: {res_json.get('message', 'no message')}")

    def remove_tags(self, command_dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return

        dataset_name = command_dict["dataset_name"]
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            print(f"Dataset not found: {dataset_name}")
            return

        tags = command_dict["tags"]

        payload = {
            "tags": tags,
        }

        response = self.http_client.request("POST", f"kb/{dataset_id}/rm_tags", json_body=payload, use_api_base=False, auth_kind="web")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                print(f"Success to remove tags from dataset: {dataset_name}")
            else:
                print(f"Fail to remove tags, {_failure_details(res_json)}")
        else:
            print(f"Fail to remove tags, HTTP {response.status_code}")

    def remove_chunks(self, command_dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return

        doc_id = command_dict["doc_id"]
        payload = {"doc_id": doc_id}

        if command_dict.get("delete_all"):
            payload["delete_all"] = True
        elif command_dict.get("chunk_ids"):
            payload["chunk_ids"] = command_dict["chunk_ids"]

        response = self.http_client.request("POST", "chunk/rm", json_body=payload, use_api_base=False, auth_kind="web")
        res_json = _command_result(response)
        if response.status_code == 200:
            if res_json.get("code") == 0:
                deleted_count = res_json.get("data", 0)
                print(f"Success to remove chunks from document {doc_id}: {deleted_count} chunks deleted")
            else:
                print(f"Fail to remove chunks, {_failure_details(res_json)}")
        else:
            print(f"Fail to remove chunks, HTTP {response.status_code}")

    def create_chat_session(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        chat_name = command["chat_name"]
        dialog_id = self._get_chat_id_by_name(chat_name)
        if dialog_id is None:
            return
        payload = {"name": "New session"}
        response = self.http_client.request(
            "POST",
            f"chats/{dialog_id}/sessions",
            json_body=payload,
            use_api_base=True,
            auth_kind="web",
        )
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            print(f"Success to create chat session for chat: {chat_name}")
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to create chat session for chat {chat_name}: {msg}")

    def drop_chat_session(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        chat_name = command["chat_name"]
        session_id = command["session_id"]
        dialog_id = self._get_chat_id_by_name(chat_name)
        if dialog_id is None:
            return
        sessions = self._list_chat_sessions(dialog_id)
        if sessions is None:
            return
        to_drop_session_ids = []
        for session in sessions:
            if session["id"] == session_id:
                to_drop_session_ids.append(session["id"])
        if not to_drop_session_ids:
            print(f"Chat session '{session_id}' not found in chat '{chat_name}'")
            return
        payload = {"ids": to_drop_session_ids}
        response = self.http_client.request(
            "DELETE",
            f"chats/{dialog_id}/sessions",
            json_body=payload,
            use_api_base=True,
            auth_kind="web",
        )
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            print(f"Success to drop chat session '{session_id}' from chat: {chat_name}")
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to drop chat session '{session_id}' from chat {chat_name}: {msg}")

    def list_chat_sessions(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        chat_name = command["chat_name"]
        dialog_id = self._get_chat_id_by_name(chat_name)
        if dialog_id is None:
            return
        sessions = self._list_chat_sessions(dialog_id)
        if sessions is None:
            return
        for session in sessions:
            session["chat_name"] = chat_name
        if "iterations" in command:
            return sessions
        self._print_table_simple(sessions)

    def chat_on_session(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        message = command["message"]
        session_id = command["session_id"]
        chat_name = command["chat_name"]
        dialog_id = self._get_chat_id_by_name(chat_name)
        if dialog_id is None:
            return
        payload = {
            "chat_id": dialog_id,
            "session_id": session_id,
            "messages": [{"role": "user", "content": message}],
        }
        response = self.http_client.request(
            "POST",
            "chat/completions",
            json_body=payload,
            use_api_base=True,
            auth_kind="web",
            stream=True,
        )
        if response.status_code != 200:
            print(f"Fail to chat on session, status code: {response.status_code}")
            return
        print("Assistant: ", end="", flush=True)
        streamed_answer = ""
        for line in response.iter_lines():
            if not line:
                continue
            line_str = line.decode("utf-8")
            if not line_str.startswith("data:"):
                continue
            data_str = line_str[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                data_json = json.loads(data_str)
                if data_json.get("data") is True:
                    break
                chunk = data_json.get("data", {})
                answer = chunk.get("answer", "")
                if not answer:
                    continue
                if chunk.get("final"):
                    # A final snapshot can revise text already printed to the terminal.
                    if answer.startswith(streamed_answer):
                        print(answer[len(streamed_answer) :], end="", flush=True)
                else:
                    streamed_answer += answer
                    print(answer, end="", flush=True)
            except json.JSONDecodeError:
                continue
        print()

    def import_docs_into_dataset(self, command: dict):
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        if MultipartEncoder is None:
            print("requests-toolbelt is required. Install with: uv add requests-toolbelt")
            return
        dataset_name = command["dataset_name"]
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            return
        document_paths = command["document_paths"]
        paths = [Path(p) for p in document_paths]
        fields = []
        file_handles = []
        try:
            for path in paths:
                fh = path.open("rb")
                fields.append(("file", (path.name, fh)))
                file_handles.append(fh)
            encoder = MultipartEncoder(fields=fields)
            headers = {"Content-Type": encoder.content_type}
            response = self.http_client.request(
                "POST", f"datasets/{dataset_id}/documents", headers=headers, data=encoder, json_body=None, params={"return_raw_files": "true"}, use_api_base=True, auth_kind="web"
            )
            res_json = _command_result(response)
            code = res_json.get("code", res_json.get("retcode", -1))
            if response.status_code == 200 and code == 0:
                print(f"Success to import documents into dataset {dataset_name}")
            else:
                msg = res_json.get("message", res_json.get("retmsg", ""))
                print(f"Fail to import documents, code: {code}, message: {msg}")
        except Exception as exc:
            print(f"Fail to import documents into dataset {dataset_name}: {exc}")
        finally:
            for fh in file_handles:
                fh.close()

    def search_on_datasets(self, command: dict[str, Any]) -> dict[str, Any] | None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        dataset_names = command["datasets"]
        dataset_ids = []
        for name in dataset_names:
            did = self._get_dataset_id(name)
            if did is None:
                return
            dataset_ids.append(did)
        if not dataset_ids:
            print("Please select at least one dataset")
            return
        payload = {
            "question": command["question"],
            "dataset_ids": dataset_ids,
            "similarity_threshold": 0.2,
            "vector_similarity_weight": 0.3,
        }
        if "iterations" in command:
            return self.http_client.request("POST", "retrieval", json_body=payload, use_api_base=True, auth_kind="web", iterations=command["iterations"])
        response = self.http_client.request("POST", "retrieval", json_body=payload, use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            self._print_table_simple(res_json.get("data", {}).get("chunks", []))
        else:
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to search datasets {dataset_names}: {msg}")

    def _submit_document_ingestion(self, document_ids: list[str]) -> bool:
        """Only a complete, confirmed ingest response acknowledges submission."""
        try:
            response = self.http_client.request("POST", "documents/ingest", json_body={"doc_ids": document_ids, "run": 1}, use_api_base=True, auth_kind="web")
            result = _command_result(response)
        except Exception:
            print("Fail to submit parsing: response could not be confirmed")
            return False
        if response.status_code != 200 or not isinstance(result, dict) or type(result.get("code")) is not int or result["code"] != 0 or result.get("data") is not True:
            print("Fail to submit parsing: request was not fully acknowledged")
            return False
        return True

    def parse_dataset_docs(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        dataset_name = command["dataset_name"]
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            return
        docs = self._list_documents(dataset_name, dataset_id)
        if docs is None:
            return
        document_names = list(command["document_names"])
        document_ids = []
        to_parse = []
        for doc in docs:
            if doc["name"] in document_names:
                document_ids.append(doc["id"])
                to_parse.append(doc["name"])
                document_names.remove(doc["name"])
        if not document_ids:
            print(f"No matching documents found in {dataset_name}")
            return
        if document_names:
            print(f"Documents not found: {document_names}")
        if self._submit_document_ingestion(document_ids):
            print(f"Parsing submitted for {to_parse} of {dataset_name}")

    def parse_dataset(self, command: dict[str, Any]) -> None:
        if self.server_type != "user":
            print("This command is only allowed in USER mode")
            return
        dataset_name = command["dataset_name"]
        method = command["method"]
        dataset_id = self._get_dataset_id(dataset_name)
        if dataset_id is None:
            return
        docs = self._list_documents(dataset_name, dataset_id)
        if docs is None:
            return
        document_ids = [doc["id"] for doc in docs]
        if not document_ids:
            print(f"No documents found in {dataset_name}")
            return
        if not self._submit_document_ingestion(document_ids):
            return
        if method == "async":
            print(f"Parsing submitted for dataset {dataset_name}")
        else:
            print(f"Start to parse dataset {dataset_name}, please wait...")
            if self._wait_parse_done(dataset_name, dataset_id, document_ids):
                print(f"Success to parse dataset {dataset_name}")
            else:
                print(f"Parsing completion could not be confirmed for dataset {dataset_name}")

    # Private helper methods

    def _get_dataset_id(self, dataset_name: str) -> str | None:
        # 迁移至 RESTful：GET /api/v1/datasets?name=<精确名>。
        # 用服务端 name 精确过滤而非"列全部再循环"，与数据集总数无关，避免分页漏查、也无需魔法上限。
        encoded_name = urllib.parse.quote(dataset_name, safe="")
        response = self.http_client.request("GET", f"datasets?name={encoded_name}", use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        if not _acknowledged(res_json):
            msg = res_json.get("message", res_json.get("retmsg", ""))
            print(f"Fail to list datasets: {msg}")
            return None
        data = res_json.get("data", [])
        # data 可能是 list，也可能是 {"kbs": [...]}（兼容旧形态）
        if isinstance(data, dict):
            data = data.get("kbs", [])
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            print("Fail to list datasets: invalid response")
            return None
        for dataset in data:
            if dataset.get("name") == dataset_name:
                return dataset.get("id")
        print(f"Dataset '{dataset_name}' not found")
        return None

    def _list_documents(self, dataset_name: str, dataset_id: str, document_ids: list[str] | None = None) -> list[dict[str, Any]] | None:
        documents: list[dict[str, Any]] = []
        seen: set[str] = set()
        expected: int | None = None
        page = 1
        while True:
            params: dict[str, Any] = {"page": page, "page_size": 100, "orderby": "create_time", "desc": False}
            if document_ids is not None:
                params["ids"] = document_ids
            try:
                response = self.http_client.request("GET", f"datasets/{dataset_id}/documents", params=params, use_api_base=True, auth_kind="web")
                result = _command_result(response)
                if response.status_code != 200 or not isinstance(result, dict) or type(result.get("code")) is not int or result["code"] != 0:
                    raise ValueError("Document list was not acknowledged.")
                data = result.get("data")
                if not isinstance(data, dict) or type(data.get("total")) is not int or data["total"] < 0 or not isinstance(data.get("docs"), list):
                    raise ValueError("Document list shape is unavailable.")
                total, rows = data["total"], data["docs"]
                if expected is not None and total != expected:
                    raise ValueError("Document selection changed during pagination.")
                expected = total
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"] in seen:
                        raise ValueError("Document list contains invalid or duplicate IDs.")
                    seen.add(row["id"])
                documents.extend(rows)
                if len(documents) > total or (not rows and len(documents) < total):
                    raise ValueError("Document list is incomplete.")
                if len(documents) == total:
                    return documents
                page += 1
            except Exception:
                print(f"Fail to list documents from dataset {dataset_name}: response could not be confirmed")
                return None

    def _get_chat_id_by_name(self, chat_name: str) -> str | None:
        chats = self._list_chats()
        if chats is None:
            return None
        for chat in chats:
            if chat.get("name") == chat_name:
                return chat.get("id")
        print(f"Chat '{chat_name}' not found")
        return None

    def _list_chat_sessions(self, dialog_id: str) -> list[dict[str, Any]] | None:
        sessions: list[dict[str, Any]] = []
        seen: set[str] = set()
        page = 1
        while True:
            try:
                response = self.http_client.request(
                    "GET", f"chats/{dialog_id}/sessions", params={"page": page, "page_size": 100, "orderby": "create_time", "desc": False}, use_api_base=True, auth_kind="web"
                )
                result = _command_result(response)
                if response.status_code != 200 or not isinstance(result, dict) or type(result.get("code")) is not int or result["code"] != 0:
                    raise ValueError("Session list was not acknowledged.")
                rows = result.get("data")
                if not isinstance(rows, list) or len(rows) > 100:
                    raise ValueError("Session list shape is unavailable.")
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"] in seen:
                        raise ValueError("Session list contains invalid or duplicate IDs.")
                    seen.add(row["id"])
                sessions.extend(rows)
                if len(rows) < 100:
                    return sessions
                page += 1
            except Exception:
                print("Fail to list chat sessions: response could not be confirmed")
                return None

    def _list_chats(self) -> list | None:
        response = self.http_client.request("GET", "chats", use_api_base=True, auth_kind="web")
        res_json = _command_result(response)
        code = res_json.get("code", res_json.get("retcode", -1))
        if response.status_code == 200 and code == 0:
            data = res_json.get("data", {})
            if isinstance(data, dict):
                return data.get("chats", [])
            return data
        msg = res_json.get("message", res_json.get("retmsg", ""))
        print(f"Fail to list chats: {msg}")
        return None

    def _set_default_models(self, model_type: str, model_id: str) -> None:
        capability = _MODEL_CAPABILITIES.get(model_type)
        if capability is None:
            print(f"Unknown model type: {model_type}")
            return
        payload = {"model_type": capability}
        if model_id:
            if re.fullmatch(r"[0-9a-f]{32}", model_id):
                payload["model_id"] = model_id
            else:
                parts = model_id.split("@")
                if len(parts) not in (2, 3) or any(not part or part != part.strip() for part in parts):
                    print("Specify a registered ID, name@provider or name@instance@provider.")
                    return
                payload.update(model_name=parts[0], model_instance=parts[1] if len(parts) == 3 else "default", model_provider=parts[-1])
        response = self.http_client.request("PATCH", "models/default", json_body=payload, use_api_base=True, auth_kind="web")
        result = _command_result(response)
        if response.status_code == 200 and result.get("code") == 0:
            print(f"Success to set {model_type} to '{model_id}'")
        else:
            print(f"Could not set {model_type}. {result.get('message', '')}")

    def _wait_parse_done(self, dataset_name: str, dataset_id: str, document_ids: list[str]) -> bool:
        required = set(document_ids)
        if not required:
            return False
        start = time.monotonic()
        while True:
            docs = self._list_documents(dataset_name, dataset_id, document_ids)
            if docs is None:
                return False
            if {doc["id"] for doc in docs} != required or any(not isinstance(doc.get("run"), str) or doc["run"] not in {"UNSTART", "RUNNING", "CANCEL", "DONE", "FAIL", "SCHEDULE"} for doc in docs):
                print(f"Parsing status is unavailable for submitted documents in {dataset_name}")
                return False
            all_done = all(doc["run"] == "DONE" for doc in docs)
            if all_done:
                return True
            status_counts = ", ".join(f"{status}={sum(doc['run'] == status for doc in docs)}" for status in sorted({doc["run"] for doc in docs}))
            if any(doc["run"] in {"CANCEL", "FAIL"} for doc in docs):
                print(f"Parsing stopped for dataset {dataset_name}: {status_counts}")
                return False
            if time.monotonic() - start > 60:
                print(f"Parsing timed out after 60s for dataset {dataset_name}: {status_counts}")
                return False
            time.sleep(0.5)


def run_command(client: MultiRAGClient, command_dict: dict[str, Any]) -> dict[str, Any] | None:
    command_type = command_dict["type"]

    match command_type:
        case "list_services":
            client.list_services(command_dict)
        case "show_service":
            client.show_service(command_dict)
        case "restart_service":
            client.restart_service(command_dict)
        case "shutdown_service":
            client.shutdown_service(command_dict)
        case "startup_service":
            client.startup_service(command_dict)
        case "ingestion_tasks":
            client.ingestion_tasks(command_dict)
        case "list_users":
            client.list_users(command_dict)
        case "show_user":
            client.show_user(command_dict)
        case "drop_user":
            client.drop_user(command_dict)
        case "alter_user":
            client.alter_user(command_dict)
        case "create_user":
            client.create_user(command_dict)
        case "activate_user":
            client.activate_user(command_dict)
        case "list_datasets":
            client.list_datasets(command_dict)
        case "list_agents":
            client.list_agents(command_dict)
        case "create_role":
            client.create_role(command_dict)
        case "drop_role":
            client.drop_role(command_dict)
        case "alter_role":
            client.alter_role(command_dict)
        case "list_roles":
            client.list_roles(command_dict)
        case "show_role":
            client.show_role(command_dict)
        case "grant_permission":
            client.grant_permission(command_dict)
        case "revoke_permission":
            client.revoke_permission(command_dict)
        case "alter_user_role":
            client.alter_user_role(command_dict)
        case "show_user_permission":
            client.show_user_permission(command_dict)
        case "show_version":
            client.show_version(command_dict)
        case "grant_admin":
            client.grant_admin(command_dict)
        case "revoke_admin":
            client.revoke_admin(command_dict)
        case "set_variable":
            client.set_variable(command_dict)
        case "show_variable":
            client.show_variable(command_dict)
        case "list_variables":
            client.list_variables(command_dict)
        case "list_configs":
            client.list_configs(command_dict)
        case "list_environments":
            client.list_environments(command_dict)
        case "show_fingerprint":
            client.show_fingerprint(command_dict)
        case "set_license":
            client.set_license(command_dict)
        case "set_license_config":
            client.set_license_config(command_dict)
        case "show_license":
            client.show_license(command_dict)
        case "check_license":
            client.check_license(command_dict)
        case "generate_key":
            client.generate_key(command_dict)
        case "list_keys":
            client.list_keys(command_dict)
        case "drop_key":
            client.drop_key(command_dict)
        case "create_token":
            client.create_token(command_dict)
        case "list_tokens":
            client.list_tokens(command_dict)
        case "drop_token":
            client.drop_token(command_dict)
        case "get_chunk":
            client.get_chunk(command_dict)
        case "list_chunks":
            client.list_chunks(command_dict)
        case "list_user_datasets":
            client.list_user_datasets(command_dict)
        case "list_user_agents":
            client.list_user_agents(command_dict)
        case "list_user_chats":
            client.list_user_chats(command_dict)
        case "list_user_model_providers":
            client.list_user_model_providers(command_dict)
        case "list_user_default_models":
            client.list_user_default_models(command_dict)
        case "login_user":
            client.login_user(command_dict)
        case "ping_dependency" | "list_bucket_objects":
            return client.storage_command(command_dict)
        case "live_server" | "health_server":
            return client.server_probe(command_dict)
        case "list_user_operation_logs":
            client.list_user_operation_logs(command_dict)
        case "stats_user" | "stats_users" | "stats_summary":
            client.token_stats(command_dict)
        case "show_users_plan_summary" | "show_users_plan_quota":
            client.show_users_plan(command_dict)
        case "ping_server":
            return client.ping_server(command_dict)
        case "register_user":
            client.register_user(command_dict)
        case "show_current_user":
            client.show_current_user(command_dict)
        case "create_model_provider":
            client.create_model_provider(command_dict)
        case "drop_model_provider":
            client.drop_model_provider(command_dict)
        case "set_default_model":
            client.set_default_model(command_dict)
        case "reset_default_model":
            client.reset_default_model(command_dict)
        case "create_user_dataset":
            client.create_user_dataset(command_dict)
        case "drop_user_dataset":
            client.drop_user_dataset(command_dict)
        case "list_user_dataset_files":
            client.list_user_dataset_files(command_dict)
        case "list_user_dataset_documents":
            client.list_user_dataset_documents(command_dict)
        case "list_user_datasets_metadata":
            client.list_user_datasets_metadata(command_dict)
        case "list_user_documents_metadata_summary":
            client.list_user_documents_metadata_summary(command_dict)
        case "create_user_chat":
            client.create_user_chat(command_dict)
        case "drop_user_chat":
            client.drop_user_chat(command_dict)
        case "update_chunk":
            client.update_chunk(command_dict)
        case "set_metadata":
            client.set_metadata(command_dict)
        case "remove_tags":
            client.remove_tags(command_dict)
        case "remove_chunks":
            client.remove_chunks(command_dict)
        case "create_chat_session":
            client.create_chat_session(command_dict)
        case "drop_chat_session":
            client.drop_chat_session(command_dict)
        case "list_chat_sessions":
            client.list_chat_sessions(command_dict)
        case "chat_on_session":
            client.chat_on_session(command_dict)
        case "import_docs_into_dataset":
            client.import_docs_into_dataset(command_dict)
        case "search_on_datasets":
            return client.search_on_datasets(command_dict)
        case "parse_dataset_docs":
            client.parse_dataset_docs(command_dict)
        case "parse_dataset":
            client.parse_dataset(command_dict)
        case "benchmark":
            _run_benchmark(client, command_dict)
        case "meta":
            _handle_meta_command(command_dict)
        case _:
            print(f"Command '{command_type}' would be executed with API")


def _handle_meta_command(command: dict):
    meta_command = command["command"]
    args = command.get("args", [])

    if meta_command in ["?", "h", "help"]:
        show_help()
    elif meta_command in ["q", "quit", "exit"]:
        print("Goodbye!")
    else:
        print(f"Meta command '{meta_command}' with args {args}")


def _run_benchmark(client: MultiRAGClient, command_dict: dict[str, Any]) -> None:
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor, as_completed

    concurrency = command_dict.get("concurrency", 1)
    iterations = command_dict.get("iterations", 1)
    command = command_dict["command"]
    command["iterations"] = iterations
    command_type = command["type"]

    def _count_success(response_list: list[Response]) -> int:
        count = 0
        for resp in response_list:
            if command_type == "ping_server":
                ok = client._ping_ok(resp)
            else:
                result = _command_result(resp)
                ok = result.get("code", result.get("retcode")) == 0
            if ok:
                count += 1
        return count

    if concurrency == 1:
        result = run_command(client, command)
        if result and isinstance(result, dict) and "response_list" in result:
            success = _count_success(result["response_list"])
            total = iterations
            qps = total / result["duration"] if result["duration"] > 0 else None
            print(f"command: {command_type}, concurrency: {concurrency}, iterations: {iterations}")
            print(f"duration: {result['duration']:.4f}s, QPS: {qps:.2f}, SUCCESS: {success}, FAILURE: {total - success}")
    else:
        mp_context = mp.get_context("spawn")
        start_time = time.perf_counter()
        results = []
        with ProcessPoolExecutor(max_workers=concurrency, mp_context=mp_context) as executor:
            futures = [executor.submit(run_command, client, command) for _ in range(concurrency)]
            for f in as_completed(futures):
                results.append(f.result())
        total_duration = time.perf_counter() - start_time
        success = sum(_count_success(r["response_list"]) for r in results if r and "response_list" in r)
        total = iterations * concurrency
        qps = total / total_duration if total_duration > 0 else None
        print(f"command: {command_type}, concurrency: {concurrency}, iterations: {iterations}")
        print(f"duration: {total_duration:.4f}s, QPS: {qps:.2f}, SUCCESS: {success}, FAILURE: {total - success}")
