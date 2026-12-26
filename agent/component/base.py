#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import asyncio
import builtins
import json
import logging
import os
import re
import time
from abc import ABC
from collections.abc import Iterable, Iterator
from typing import Any

import pandas as pd

from agent import settings
from common.connection_utils import timeout
from common.misc_utils import thread_pool_exec

_logger = logging.getLogger(__name__)

_FEEDED_DEPRECATED_PARAMS = "_feeded_deprecated_params"
_DEPRECATED_PARAMS = "_deprecated_params"
_USER_FEEDED_PARAMS = "_user_feeded_params"
_IS_RAW_CONF = "_is_raw_conf"


class ComponentParamBase(ABC):
    def __init__(self):
        self.message_history_window_size = 13
        self.inputs = {}
        self.outputs = {}
        self.description = ""
        self.max_retries = 0
        self.delay_after_error = 2.0
        self.exception_method = None
        self.exception_default_value = None
        self.exception_goto = None
        self.debug_inputs = {}

    def set_name(self, name: str):
        self._name = name
        return self

    def check(self):
        raise NotImplementedError("Parameter Object should be checked.")

    @classmethod
    def _get_or_init_deprecated_params_set(cls):
        if not hasattr(cls, _DEPRECATED_PARAMS):
            setattr(cls, _DEPRECATED_PARAMS, set())
        return getattr(cls, _DEPRECATED_PARAMS)

    def _get_or_init_feeded_deprecated_params_set(self, conf=None):
        if not hasattr(self, _FEEDED_DEPRECATED_PARAMS):
            if conf is None:
                setattr(self, _FEEDED_DEPRECATED_PARAMS, set())
            else:
                setattr(
                    self,
                    _FEEDED_DEPRECATED_PARAMS,
                    set(conf[_FEEDED_DEPRECATED_PARAMS]),
                )
        return getattr(self, _FEEDED_DEPRECATED_PARAMS)

    def _get_or_init_user_feeded_params_set(self, conf=None):
        if not hasattr(self, _USER_FEEDED_PARAMS):
            if conf is None:
                setattr(self, _USER_FEEDED_PARAMS, set())
            else:
                setattr(self, _USER_FEEDED_PARAMS, set(conf[_USER_FEEDED_PARAMS]))
        return getattr(self, _USER_FEEDED_PARAMS)

    def get_user_feeded(self):
        return self._get_or_init_user_feeded_params_set()

    def get_feeded_deprecated_params(self):
        return self._get_or_init_feeded_deprecated_params_set()

    @property
    def _deprecated_params_set(self):
        return dict.fromkeys(self.get_feeded_deprecated_params(), True)

    def __str__(self) -> str:
        def _serialize_default(value: Any) -> str | None:
            return None if callable(value) else str(value)

        return json.dumps(self.as_dict(), ensure_ascii=False, default=_serialize_default)

    def as_dict(self) -> dict[str, Any]:
        def _recursive_convert_obj_to_dict(obj: Any) -> Any:
            if callable(obj):
                return None
            if isinstance(obj, pd.DataFrame):
                return obj.to_dict()
            if isinstance(obj, dict):
                return {key: _recursive_convert_obj_to_dict(value) for key, value in obj.items()}
            if not hasattr(obj, "__dict__"):
                return obj
            return {name: _recursive_convert_obj_to_dict(value) for name, value in vars(obj).items() if name not in (_FEEDED_DEPRECATED_PARAMS, _DEPRECATED_PARAMS, _USER_FEEDED_PARAMS, _IS_RAW_CONF)}

        return _recursive_convert_obj_to_dict(self)

    def update(self, conf, allow_redundant=False):
        update_from_raw_conf = conf.get(_IS_RAW_CONF, True)
        if update_from_raw_conf:
            deprecated_params_set = self._get_or_init_deprecated_params_set()
            feeded_deprecated_params_set = self._get_or_init_feeded_deprecated_params_set()
            user_feeded_params_set = self._get_or_init_user_feeded_params_set()
            setattr(self, _IS_RAW_CONF, False)
        else:
            feeded_deprecated_params_set = self._get_or_init_feeded_deprecated_params_set(conf)
            user_feeded_params_set = self._get_or_init_user_feeded_params_set(conf)

        def _recursive_update_param(param, config, depth, prefix):
            if depth > settings.PARAM_MAXDEPTH:
                raise ValueError("Param define nesting too deep!!!, can not parse it")

            inst_variables = param.__dict__
            redundant_attrs = []
            for config_key, config_value in config.items():
                # redundant attr
                if config_key not in inst_variables:
                    if not update_from_raw_conf and config_key.startswith("_"):
                        setattr(param, config_key, config_value)
                    else:
                        setattr(param, config_key, config_value)
                        # redundant_attrs.append(config_key)
                    continue

                full_config_key = f"{prefix}{config_key}"

                if update_from_raw_conf:
                    # add user feeded params
                    user_feeded_params_set.add(full_config_key)

                    # update user feeded deprecated param set
                    if full_config_key in deprecated_params_set:
                        feeded_deprecated_params_set.add(full_config_key)

                # supported attr
                attr = getattr(param, config_key)
                if type(attr).__name__ in dir(builtins) or attr is None:
                    setattr(param, config_key, config_value)

                else:
                    # recursive set obj attr
                    sub_params = _recursive_update_param(attr, config_value, depth + 1, prefix=f"{prefix}{config_key}.")
                    setattr(param, config_key, sub_params)

            if not allow_redundant and redundant_attrs:
                raise ValueError(f"cpn `{getattr(self, '_name', type(self))}` has redundant parameters: `{[redundant_attrs]}`")

            return param

        return _recursive_update_param(param=self, config=conf, depth=0, prefix="")

    def extract_not_builtin(self):
        def _get_not_builtin_types(obj):
            ret_dict = {}
            for variable in obj.__dict__:
                attr = getattr(obj, variable)
                if attr and type(attr).__name__ not in dir(builtins):
                    ret_dict[variable] = _get_not_builtin_types(attr)

            return ret_dict

        return _get_not_builtin_types(self)

    def validate(self):
        self.builtin_types = dir(builtins)
        self.func = {
            "ge": self._greater_equal_than,
            "le": self._less_equal_than,
            "in": self._in,
            "not_in": self._not_in,
            "range": self._range,
        }
        home_dir = os.path.abspath(os.path.dirname(os.path.realpath(__file__)))
        param_validation_path_prefix = home_dir + "/param_validation/"

        param_name = type(self).__name__
        param_validation_path = "/".join([param_validation_path_prefix, param_name + ".json"])

        validation_json = None

        try:
            with open(param_validation_path) as fin:
                validation_json = json.loads(fin.read())
        except BaseException:
            return

        self._validate_param(self, validation_json)

    def _validate_param(self, param_obj, validation_json):
        default_section = type(param_obj).__name__
        var_list = param_obj.__dict__

        for variable in var_list:
            attr = getattr(param_obj, variable)

            if type(attr).__name__ in self.builtin_types or attr is None:
                if variable not in validation_json:
                    continue

                validation_dict = validation_json[default_section][variable]
                value = getattr(param_obj, variable)
                value_legal = False

                for op_type in validation_dict:
                    if self.func[op_type](value, validation_dict[op_type]):
                        value_legal = True
                        break

                if not value_legal:
                    raise ValueError(f"Please check runtime conf, {variable} = {value} does not match user-parameter restriction")

            elif variable in validation_json:
                self._validate_param(attr, validation_json)

    @staticmethod
    def check_string(param, description):
        if type(param).__name__ not in ["str"]:
            raise ValueError(description + f" {param} not supported, should be string type")

    @staticmethod
    def check_empty(param, description):
        if not param:
            raise ValueError(description + " does not support empty value.")

    @staticmethod
    def check_positive_integer(param, description):
        if type(param).__name__ not in ["int", "long"] or param <= 0:
            raise ValueError(description + f" {param} not supported, should be positive integer")

    @staticmethod
    def check_positive_number(param, description):
        if type(param).__name__ not in ["float", "int", "long"] or param <= 0:
            raise ValueError(description + f" {param} not supported, should be positive numeric")

    @staticmethod
    def check_nonnegative_number(param, description):
        if type(param).__name__ not in ["float", "int", "long"] or param < 0:
            raise ValueError(description + f" {param} not supported, should be non-negative numeric")

    @staticmethod
    def check_decimal_float(param, description):
        if type(param).__name__ not in ["float", "int"] or param < 0 or param > 1:
            raise ValueError(description + f" {param} not supported, should be a float number in range [0, 1]")

    @staticmethod
    def check_boolean(param, descr):
        if type(param).__name__ != "bool":
            raise ValueError(descr + f" {param} not supported, should be bool type")

    @staticmethod
    def check_open_unit_interval(param, description):
        if type(param).__name__ not in ["float"] or param <= 0 or param >= 1:
            raise ValueError(description + " should be a numeric number between 0 and 1 exclusively")

    @staticmethod
    def check_valid_value(param, description, valid_values):
        if param not in valid_values:
            raise ValueError(description + f" {param} is not supported, it should be in {valid_values}")

    @staticmethod
    def check_defined_type(param, description, types):
        if type(param).__name__ not in types:
            raise ValueError(description + f" {param} not supported, should be one of {types}")

    @staticmethod
    def check_and_change_lower(param, valid_list, description=""):
        if type(param).__name__ != "str":
            raise ValueError(description + f" {param} not supported, should be one of {valid_list}")

        lower_param = param.lower()
        if lower_param in valid_list:
            return lower_param
        else:
            raise ValueError(description + f" {param} not supported, should be one of {valid_list}")

    @staticmethod
    def _greater_equal_than(value, limit):
        return value >= limit - settings.FLOAT_ZERO

    @staticmethod
    def _less_equal_than(value, limit):
        return value <= limit + settings.FLOAT_ZERO

    @staticmethod
    def _range(value, ranges):
        in_range = False
        for left_limit, right_limit in ranges:
            if left_limit - settings.FLOAT_ZERO <= value <= right_limit + settings.FLOAT_ZERO:
                in_range = True
                break

        return in_range

    @staticmethod
    def _in(value, right_value_list):
        return value in right_value_list

    @staticmethod
    def _not_in(value, wrong_value_list):
        return value not in wrong_value_list

    def _warn_deprecated_param(self, param_name, description):
        if self._deprecated_params_set.get(param_name):
            logging.warning(f"{description} {param_name} is deprecated and ignored in this version.")

    def _warn_to_deprecate_param(self, param_name, description, new_param):
        if self._deprecated_params_set.get(param_name):
            logging.warning(f"{description} {param_name} will be deprecated in future release; please use {new_param} instead.")
            return True
        return False


class ComponentBase(ABC):
    component_name: str
    thread_limiter = asyncio.Semaphore(int(os.environ.get("MAX_CONCURRENT_CHATS", 10)))
    # Accept spacing inside the reference or between braces. Keep surrounding prose intact.
    variable_ref_patt = r"(?:\{+ *)?\{\s*([a-zA-Z_:0-9]+@[A-Za-z0-9_.-][A-Za-z0-9_@.-]*|sys\.[A-Za-z0-9_.]+|env\.[A-Za-z0-9_.]+)\s*\}(?: *\}+)?"
    iteration_alias_patt = r"(?:\{+ *)?\{\s*(item|index|result)\s*\}(?: *\}+)?"
    variable_ref_patt_re = re.compile(variable_ref_patt, flags=re.IGNORECASE | re.DOTALL)
    iteration_alias_patt_re = re.compile(iteration_alias_patt, flags=re.IGNORECASE | re.DOTALL)
    _input_ref_patt_re = re.compile(f"{variable_ref_patt}|{iteration_alias_patt}", flags=re.IGNORECASE | re.DOTALL)

    def __str__(self):
        """
        {
            "component_name": "Begin",
            "params": {}
        }
        """
        return f"""{{
            "component_name": "{self.component_name}",
            "params": {self._param}
        }}"""

    def __init__(self, canvas, id, param: ComponentParamBase):
        from agent.canvas import Graph  # Local import to avoid cyclic dependency

        assert isinstance(canvas, Graph), "canvas must be an instance of Canvas"
        self._canvas = canvas
        self._id = id
        self._param = param
        self._param.check()

    def is_canceled(self) -> bool:
        return self._canvas.is_canceled()

    def check_if_canceled(self, message: str = "") -> bool:
        if self.is_canceled():
            task_id = getattr(self._canvas, "task_id", "unknown")
            log_message = f"Task {task_id} has been canceled"
            if message:
                log_message += f" during {message}"
            logging.info(log_message)
            self.set_output("_ERROR", "Task has been canceled")
            return True
        return False

    def invoke(self, **kwargs) -> dict[str, Any]:
        self.set_output("_created_time", time.perf_counter())
        try:
            self._invoke(**kwargs)
        except Exception as e:
            if self.get_exception_default_value():
                self.set_exception_default_value()
            else:
                self.set_output("_ERROR", str(e))
            logging.error("Component failed type=%s kind=%s", type(self).__name__, type(e).__name__)
        self._param.debug_inputs = {}
        self.set_output("_elapsed_time", time.perf_counter() - self.output("_created_time"))
        return self.output()

    async def invoke_async(self, **kwargs) -> dict[str, Any]:
        """
        Async wrapper for component invocation.
        Prefers coroutine `_invoke_async` if present; otherwise falls back to `_invoke`.
        Handles timing and error recording consistently with `invoke`.
        """
        self.set_output("_created_time", time.perf_counter())
        try:
            if self.check_if_canceled("Component processing"):
                return

            fn_async = getattr(self, "_invoke_async", None)
            if fn_async and asyncio.iscoroutinefunction(fn_async):
                await fn_async(**kwargs)
            elif asyncio.iscoroutinefunction(self._invoke):
                await self._invoke(**kwargs)
            else:
                await thread_pool_exec(self._invoke, **kwargs)
        except Exception as e:
            if self.get_exception_default_value():
                self.set_exception_default_value()
            else:
                self.set_output("_ERROR", str(e))
            logging.error("Component failed type=%s kind=%s", type(self).__name__, type(e).__name__)
        self._param.debug_inputs = {}
        self.set_output("_elapsed_time", time.perf_counter() - self.output("_created_time"))
        return self.output()

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 10 * 60)))
    def _invoke(self, **kwargs):
        raise NotImplementedError()

    def output(self, var_nm: str | None = None) -> dict[str, Any] | Any:
        if var_nm:
            return self._param.outputs.get(var_nm, {}).get("value", "")
        return {k: o.get("value") for k, o in self._param.outputs.items()}

    def set_output(self, key: str, value: Any):
        if key not in self._param.outputs:
            self._param.outputs[key] = {"value": None, "type": str(type(value))}
        self._param.outputs[key]["value"] = value

    def error(self):
        return self._param.outputs.get("_ERROR", {}).get("value")

    def reset(self, only_output=False):
        outputs: dict = self._param.outputs  # for better performance
        for k in outputs.keys():
            outputs[k]["value"] = None
        if only_output:
            return

        inputs: dict = self._param.inputs  # for better performance
        for k in inputs.keys():
            inputs[k]["value"] = None
        self._param.debug_inputs = {}

    def get_input(self, key: str | None = None) -> Any | dict[str, Any]:
        if key:
            return self._param.inputs.get(key, {}).get("value")

        res = {}
        input_elements = self.get_input_elements()
        _logger.debug("Resolving inputs: type=%s count=%d", type(self).__name__, len(input_elements))
        for var in input_elements:
            v = self.get_param(var)
            if v is None:
                _logger.debug("Skipping unset input")
                continue
            # Graph.is_reff also accepts bare references and only checks the
            # component before '@'. Check mixed templates first so a suffix
            # cannot accidentally become part of the output field name.
            if isinstance(v, str) and (elements := self.get_input_elements_from_text(v)):
                match = self.variable_ref_patt_re.fullmatch(v) or self.iteration_alias_patt_re.fullmatch(v)
                if match and v == v.strip():
                    _logger.debug("Resolving variable reference")
                    # A reference is a value, whereas a mixed template is text.
                    self.set_input_value(var, elements[match.group(1)]["value"])
                else:
                    _logger.debug("Resolving text template: references=%d", len(elements))
                    self.set_input_value(var, self.string_format(v, {k: e["value"] for k, e in elements.items()}))
            elif isinstance(v, str) and self._canvas.is_reff(v):
                _logger.debug("Resolving bare reference")
                self.set_input_value(var, self._canvas.get_variable_value(v))
            else:
                _logger.debug("Using literal input: type=%s", type(v).__name__)
                self.set_input_value(var, v)
            res[var] = self.get_input_value(var)
        return res

    def get_input_values(self) -> Any | dict[str, Any]:
        if self._param.debug_inputs:
            return self._param.debug_inputs

        return {var: self.get_input_value(var) for var, o in self.get_input_elements().items()}

    def _resolve_iteration_alias_ref(self, exp: str) -> str | None:
        if exp not in {"item", "index", "result"}:
            return None
        parent = self.get_parent()
        if not parent or parent.component_name.lower() != "iteration":
            return None
        # Use the same start node as the scheduler, always in this direct scope.
        start = parent.get_start()
        return f"{start}@{exp}" if start else None

    def _iter_input_references(self, txt: str) -> Iterator[tuple[re.Match[str], str]]:
        for match in self._input_ref_patt_re.finditer(txt):
            ref = match.group(1) or self._resolve_iteration_alias_ref(match.group(2))
            if ref:
                yield match, ref

    def _reference_input_form(self, references: Iterable[tuple[str, str]]) -> dict[str, dict[str, str]]:
        """Describe saved references without trying to read any runtime values."""
        form: dict[str, dict[str, str]] = {}
        for key, ref in references:
            if key in form or ref in {"sys.user_id", "sys.tenant_id"}:
                continue
            owner, sep, field = ref.partition("@")
            name = f"{self._canvas.get_component_name(owner) or owner}@{field}" if sep else ref
            form[key] = {"name": name, "type": "line"}
        return form

    def get_input_elements_from_text(self, txt: str) -> dict[str, dict[str, Any]]:
        res = {}
        for match, ref in self._iter_input_references(txt):
            exp = match.group(1) or match.group(2)
            cpn_id, var_nm = ref.split("@", 1) if "@" in ref else ("", ref)
            res[exp] = {
                "name": (self._canvas.get_component_name(cpn_id) + f"@{var_nm}") if cpn_id else exp,
                "value": self._canvas.get_variable_value(ref),
                "_retrieval": self._canvas.get_variable_value(f"{cpn_id}@_references") if cpn_id else None,
                "_cpn_id": cpn_id,
            }
        return res

    def iter_variable_references(self) -> Iterator[str]:
        """References to check before resolving inputs. Never read outputs or render templates here."""
        return iter(())

    def get_input_elements(self) -> dict[str, Any]:
        return self._param.inputs

    def get_input_form(self) -> dict[str, dict]:
        return self._param.get_input_form()

    def set_input_value(self, key: str, value: Any) -> None:
        if key not in self._param.inputs:
            self._param.inputs[key] = {"value": None}
        self._param.inputs[key]["value"] = value

    def get_input_value(self, key: str) -> Any:
        if key not in self._param.inputs:
            return None
        return self._param.inputs[key].get("value")

    @staticmethod
    def be_output(v: Any) -> pd.DataFrame:
        return pd.DataFrame([{"content": v}])

    def get_component_name(self, cpn_id) -> str:
        return self._canvas.get_component(cpn_id)["obj"].component_name.lower()

    def get_param(self, name):
        if hasattr(self._param, name):
            return getattr(self._param, name)
        return None

    def debug(self, **kwargs):
        return self._invoke(**kwargs)

    def get_parent(self) -> object | None:
        pid = self._canvas.get_component(self._id).get("parent_id")
        if not pid:
            return None
        return self._canvas.get_component(pid)["obj"]

    def get_upstream(self) -> list[str]:
        cpn_nms = self._canvas.get_component(self._id)["upstream"]
        return cpn_nms

    def get_downstream(self) -> list[str]:
        cpn_nms = self._canvas.get_component(self._id)["downstream"]
        return cpn_nms

    @classmethod
    def string_format(cls, content: str, kv: dict[str, Any]) -> str:
        # A value may itself contain braces. Replace each source reference once.
        def repl(match: re.Match[str]) -> str:
            key = match.group(1) or match.group(2)
            if key not in kv:
                return match.group(0)
            value = kv[key]
            return str(value) if value is not None else ""

        return cls._input_ref_patt_re.sub(repl, content)

    def exception_handler(self):
        if not self._param.exception_method:
            return None
        return {"goto": self._param.exception_goto, "default_value": self._param.exception_default_value}

    def get_exception_default_value(self):
        if self._param.exception_method != "comment":
            return ""
        return self._param.exception_default_value

    def set_exception_default_value(self):
        self.set_output("result", self.get_exception_default_value())

    def thoughts(self) -> str:
        raise NotImplementedError()
