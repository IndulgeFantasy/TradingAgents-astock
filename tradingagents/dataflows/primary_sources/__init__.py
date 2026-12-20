"""Direct official primary-source adapters (CNINFO announcements, gov.cn policy)."""

from .cninfo import SOURCE as CNINFO_SOURCE
from .cninfo import (
    fetch_company_announcements,
    normalize_full_text_mode,
    resolve_company_identity,
)
from .gov_policy import SOURCE as POLICY_SOURCE
from .gov_policy import fetch_policy_documents
from .official_news import SOURCE as OFFICIAL_NEWS_SOURCE
from .official_news import search_official_news
from .pdf import extract_pdf_text

__all__ = [
    "CNINFO_SOURCE",
    "OFFICIAL_NEWS_SOURCE",
    "POLICY_SOURCE",
    "extract_pdf_text",
    "fetch_company_announcements",
    "fetch_policy_documents",
    "normalize_full_text_mode",
    "resolve_company_identity",
    "search_official_news",
]
