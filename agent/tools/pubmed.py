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
import xml.etree.ElementTree as ET
from abc import ABC
from contextlib import closing
from typing import Any

from Bio import Entrez

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout


class PubMedParam(ToolParamBase):
    """
    Define the PubMed component parameters.
    """

    def __init__(self):
        self.meta: ToolMeta = {
            "name": "pubmed_search",
            "description": """
PubMed is an openly accessible, free database which includes primarily the MEDLINE database of references and abstracts on life sciences and biomedical topics.
In addition to MEDLINE, PubMed provides access to:
 - older references from the print version of Index Medicus, back to 1951 and earlier
 - references to some journals before they were indexed in Index Medicus and MEDLINE, for instance Science, BMJ, and Annals of Surgery
 - very recent entries to records for an article before it is indexed with Medical Subject Headings (MeSH) and added to MEDLINE
 - a collection of books available full-text and other subsets of NLM records[4]
 - PMC citations
 - NCBI Bookshelf
            """,
            "parameters": {
                "query": {
                    "type": "string",
                    "description": "The search keywords to execute with PubMed. The keywords should be the most important words/terms(includes synonyms) from the original request.",
                    "default": "{sys.query}",
                    "required": True,
                }
            },
        }
        super().__init__()
        self.top_n = 12
        self.email = "A.N.Other@example.com"

    def check(self):
        self.check_positive_integer(self.top_n, "Top N")

    def get_input_form(self) -> dict[str, dict]:
        return {"query": {"name": "Query", "type": "line"}}


class PubMed(ToolBase, ABC):
    component_name = "PubMed"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 12)))
    def _invoke(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("PubMed processing"):
            return

        self.set_output("json", [])
        self.set_output("formalized_content", "")
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return ""

        for attempt in range(self._param.max_retries + 1):
            if self.check_if_canceled("PubMed processing"):
                return

            try:
                # Entrez.email is process-global and cannot carry a per-node identity.
                email = self._param.email or "A.N.Other@example.com"
                with closing(Entrez.esearch(db="pubmed", retmax=self._param.top_n, term=query, email=email)) as search:
                    pubmedids = Entrez.read(search)["IdList"]
                if self.check_if_canceled("PubMed processing"):
                    return
                if not pubmedids:
                    return ""
                with Entrez.efetch(db="pubmed", id=",".join(pubmedids), retmode="xml", email=email) as response:
                    pubmedcnt = ET.fromstring(response.read())
                if self.check_if_canceled("PubMed processing"):
                    return
                if pubmedcnt.tag != "PubmedArticleSet" or pubmedcnt.find("ERROR") is not None:
                    raise ValueError("Invalid PubMed search response")
                results = []
                for article in pubmedcnt.findall("PubmedArticle"):
                    pmid = article.findtext("MedlineCitation/PMID")
                    if not pmid:
                        raise ValueError("PubMed article has no PMID")
                    title = article.find("MedlineCitation/Article/ArticleTitle")
                    results.append(
                        {
                            "title": ("".join(title.itertext()).strip() if title is not None else "") or "No title",
                            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid.strip()}",
                            "content": self._format_pubmed_content(article),
                        }
                    )
                self._retrieve_chunks(results, get_title=lambda r: r["title"], get_url=lambda r: r["url"], get_content=lambda r: r["content"])
                self.set_output("json", results)
                return self.output("formalized_content")
            except Exception:
                if self.check_if_canceled("PubMed processing"):
                    return

                if attempt == self._param.max_retries:
                    raise
                time.sleep(self._param.delay_after_error)

        raise RuntimeError("Search retries exhausted")

    def _format_pubmed_content(self, child: ET.Element) -> str:
        """Extract structured reference info from PubMed XML"""

        def safe_find(path: str, base: ET.Element | None = None) -> str | None:
            node = child if base is None else base
            for p in path.split("/"):
                if node is None:
                    return None
                node = node.find(p)
            return "".join(node.itertext()).strip() if node is not None else None

        title = safe_find("MedlineCitation/Article/ArticleTitle") or "No title"
        abstract = " ".join("".join(section.itertext()).strip() for section in child.findall("MedlineCitation/Article/Abstract/AbstractText")).strip() or "No abstract available"
        journal = safe_find("MedlineCitation/Article/Journal/Title") or "Unknown Journal"
        volume = safe_find("MedlineCitation/Article/Journal/JournalIssue/Volume") or "-"
        issue = safe_find("MedlineCitation/Article/Journal/JournalIssue/Issue") or "-"
        pages = safe_find("MedlineCitation/Article/Pagination/MedlinePgn") or "-"

        # Authors
        authors = []
        for author in child.findall(".//AuthorList/Author"):
            lastname = safe_find("LastName", author) or ""
            forename = safe_find("ForeName", author) or ""
            fullname = f"{forename} {lastname}".strip()
            if fullname:
                authors.append(fullname)
        authors_str = ", ".join(authors) if authors else "Unknown Authors"

        # DOI
        doi = None
        for eid in child.findall(".//ArticleId"):
            if eid.attrib.get("IdType") == "doi":
                doi = eid.text
                break

        return f"Title: {title}\nAuthors: {authors_str}\nJournal: {journal}\nVolume: {volume}\nIssue: {issue}\nPages: {pages}\nDOI: {doi or '-'}\nAbstract: {abstract.strip()}"

    def thoughts(self) -> str:
        return "Looking for scholarly papers on `{}`,” prioritising reputable sources.".format(self.get_input().get("query", "-_-!"))
