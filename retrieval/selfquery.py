"""Self-query (LangChain-style, own code, rule-based): derive metadata filters
from the question itself instead of requiring the caller to pass them.
Patterns handled, all explicit and returned alongside the results:
- years: "after 2023", "before 2020", "in 2024" -> date_from/date_to (ISO, year boundaries)
- section: "in the <name> section" / "section <name>" -> section substring filter
- format: a mentioned extension (pdf, docx, csv, md, txt, xlsx) -> format filter
Filters are ANDed with any caller-supplied filters; the remaining question
(the question with the filter phrases stripped) is what gets retrieved."""
from __future__ import annotations
import re

def parse_self_query(question):
    filters = {}; q = question
    m = re.search(r"\bafter\s+(19|20)\d{2}\b", q, re.I)
    if m: filters["date_from"] = f"{m.group(0).split()[-1]}-01-01T00:00:00Z"; q = q.replace(m.group(0), "")
    m = re.search(r"\bbefore\s+(19|20)\d{2}\b", q, re.I)
    if m: filters["date_to"] = f"{m.group(0).split()[-1]}-12-31T23:59:59Z"; q = q.replace(m.group(0), "")
    m = re.search(r"\bin\s+(19|20)\d{2}\b", q, re.I)
    if m and "date_from" not in filters:
        y = m.group(0).split()[-1]; filters["date_from"] = f"{y}-01-01T00:00:00Z"; filters["date_to"] = f"{y}-12-31T23:59:59Z"; q = q.replace(m.group(0), "")
    m = re.search(r"(?:in the|section)\s+([A-Za-z][A-Za-z ]{2,40}?)(?:\s+section)?\b", q, re.I)
    if m and "section" not in filters:
        # Only accept a section phrase when the word 'section' is present, to
        # avoid turning ordinary phrases into section filters.
        if "section" in q.lower(): filters["section"] = m.group(1).strip(); q = q.replace(m.group(0), "")
    m = re.search(r"\b(pdf|docx|csv|md|txt|xlsx)\b", q, re.I)
    if m: filters["format"] = m.group(1).lower(); q = q.replace(m.group(0), "")
    return {"filters": filters, "remaining_question": re.sub(r"\s+", " ", q).strip() or question}
