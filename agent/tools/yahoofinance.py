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
import os
import time
from abc import ABC
from typing import Any

import pandas as pd
import yfinance as yf

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout
from common.exceptions import TaskCanceledException

_SECTIONS = {
    "info": ("Fetch stock information.", True),
    "history": ("Fetch historical market data.", False),
    "count": ("Fetch share count data.", False),
    "financials": ("Fetch financial calendar data.", False),
    "income_stmt": ("Fetch income statement data.", False),
    "balance_sheet": ("Fetch balance sheet data.", False),
    "cash_flow_statement": ("Fetch cash flow statement data.", False),
    "news": ("Fetch related financial news.", True),
}


class YahooFinanceParam(ToolParamBase):
    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "yahoo_finance",
            "displayName": "Yahoo Finance",
            "description": "Get stock information, historical market data, company financial statements and news from Yahoo Finance.",
            "displayDescription": "Stock information, financial statements and news.",
            "parameters": {"stock_code": {"type": "string", "description": "The stock code or company name.", "default": "{sys.query}", "required": True}},
        }
        for name, (description, default) in _SECTIONS.items():
            self.meta["parameters"][name] = {"type": "boolean", "description": description, "default": default, "required": False}
        super().__init__()

    def check(self) -> None:
        for name in _SECTIONS:
            self.check_boolean(getattr(self, name), name)

    def get_input_form(self) -> dict[str, dict[str, str]]:
        return {"stock_code": {"name": "Stock code/Company name", "type": "line"}}


class YahooFinance(ToolBase, ABC):
    component_name = "YahooFinance"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 60)))
    def _invoke(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("YahooFinance processing"):
            return None

        self.set_output("report", "")
        stock_code = kwargs.get("stock_code")
        if stock_code is None or (isinstance(stock_code, str) and not stock_code.strip()):
            stock_code = kwargs.get("query")
        if not isinstance(stock_code, str) or not stock_code.strip():
            raise ValueError("stock_code is required")

        sections = set()
        for name in _SECTIONS:
            value = kwargs.get(name)
            if value is None:
                value = getattr(self._param, name)
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be a boolean")
            if value:
                sections.add(name)
        if not sections:
            return ""

        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("YahooFinance processing"):
                return None
            try:
                report = self._fetch_report(stock_code.strip(), sections)
            except TaskCanceledException:
                raise
            except Exception:
                if self.check_if_canceled("YahooFinance processing"):
                    return None
                # Provider exceptions may contain URL parameters and credentials.
                if attempt >= self._param.max_retries:
                    raise RuntimeError("Yahoo Finance request failed") from None
                time.sleep(self._param.delay_after_error)
                continue
            if report is None or self.check_if_canceled("YahooFinance processing"):
                return None
            self.set_output("report", report)
            return report
        raise ValueError("max_retries must be non-negative")

    def _fetch_report(self, query: str, sections: set[str]) -> str | None:
        search = yf.Search(query, max_results=1, news_count=10, lists_count=0)
        if self.check_if_canceled("YahooFinance search"):
            return None
        quotes = search.quotes
        symbol = quotes[0].get("symbol") if quotes else None
        ticker = yf.Ticker(symbol.strip() if isinstance(symbol, str) and symbol.strip() else query)
        report: list[str] = []
        if "info" in sections or "count" in sections:
            info = ticker.info
            if "info" in sections:
                report.append("# Information:\n" + pd.Series(info).to_markdown())
        if "history" in sections:
            report.append("# History:\n" + ticker.history(period="1mo", interval="1d").to_markdown())
        if "news" in sections:
            report.append("# News:\n" + pd.DataFrame(search.news).to_markdown())
        if self.check_if_canceled("YahooFinance summary"):
            return None
        if "count" in sections:
            share_fields = ("sharesOutstanding", "floatShares", "impliedSharesOutstanding", "sharesShort")
            shares = {field: info[field] for field in share_fields if field in info}
            report.append("# Count:\n" + pd.Series(shares).to_markdown())
        if "financials" in sections:
            report.append("# Calendar:\n" + pd.Series(ticker.calendar).to_markdown())

        for section, label, attribute in (
            ("income_stmt", "Income statement", "income_stmt"),
            ("balance_sheet", "Balance sheet", "balance_sheet"),
            ("cash_flow_statement", "Cash flow statement", "cashflow"),
        ):
            if section not in sections:
                continue
            if self.check_if_canceled("YahooFinance statements"):
                return None
            report.append(f"# {label}:\n" + getattr(ticker, attribute).to_markdown())
            report.append(f"# Quarterly {label.lower()}:\n" + getattr(ticker, f"quarterly_{attribute}").to_markdown())
        return "\n\n".join(report)

    def thoughts(self) -> str:
        return "Pulling live financial data for `{}`.".format(self.get_input().get("stock_code", "-_-!"))
