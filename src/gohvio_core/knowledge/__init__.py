"""
What Lumi knows about ops best practice, with its sources
=========================================================

v99.23. Emily, 4 Nov 2026: "build and train lumi from resources from my
materials, articles and job descriptions for marketing ops, sales ops, finance
ops, rev ops and business in general. what matters to them. conversion rates,
product lines, marketing leads, top of the funnel, mid funnel, bottom funnel,
quality vs quantity. lumi should continuously learn from legit resources".
Her answers the same day: learned lessons may change Lumi's words, add
questions and set default thresholds, "it just needs to be logical. you can
cite, quote benchmarks, and note the sources"; lessons ship as one weekly pull
request that agents check, and she merges.

So "training" Lumi is not a model change. It is this file, `ops_knowledge.yaml`:
definitions, benchmarks and questions, each with where it came from. Code
reads it (summaries/insights.py) and hands what applies to the file on screen
to Lumi as fixed sentences (lumi/insights_context.py). The weekly learning lane
(01 Company/Agents/_learning) proposes new entries; a pull request adds them.

THE RULES AN ENTRY MUST PASS (validate(); tests/test_ops_knowledge.py)
- A benchmark or definition names its source: an https URL, title, publisher,
  date (or "undated"), and a verbatim quote of 15 words or fewer that holds the
  figure. A host outside the approved learning list (host_status
  "outside_list") is never used until Emily approves it (`approved_by_emily`).
- A benchmark is always shown as the industry's figure, beside the customer's
  own, never as theirs, and says whose survey and when (`population`).
- A threshold an insight uses (`threshold`) must come from an entry with a
  source, and the item names it and Gohvio's own factor (Emily allowed default
  thresholds, "it just needs to be logical"); the customer can change it.
- `quote_figure` is the number as the quote says it, and must appear in the
  quote; `value` low and high must be its numbers (times `value.convert`, for
  19 weeks shown as 133 days), so a figure cannot be mistyped behind a valid
  quote (Vision, Prof Xavier).
- Hosts: `approved` only for a host in `approved_hosts`, `job_description` only
  for one in `career_hosts` (Hulk); every link must be https.
- A question names who it is for (`roles`), when it applies (`when`), its
  options, and its source (Emily's own file or a job description counts).
- Same file, same answer: the file is read once, entries are used in file
  order, and nothing here calls a model.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import yaml

KNOWLEDGE_FILE = Path(__file__).resolve().parent / "ops_knowledge.yaml"
KINDS = ("benchmark", "definition", "question")
ROLES = ("marketing_ops", "sales_ops", "revops", "finance_ops", "exec")
QUOTE_MAX_WORDS = 15
HOST_STATUS = ("approved", "outside_list", "emily_file", "job_description")


def _words(s: Any) -> int:
    return len(str(s or "").split())


def validate(data: Dict[str, Any]) -> List[str]:
    """Every reason an entry cannot be used, as plain sentences. [] = all good."""
    errs: List[str] = []
    seen = set()
    approved_hosts = set(data.get("approved_hosts") or [])
    career_hosts = set(data.get("career_hosts") or [])
    from gohvio_core.guardrails import list_diagnostics as ld   # the column keys and list types `when` may name
    for i, e in enumerate(data.get("entries") or []):
        if not isinstance(e, dict):
            errs.append(f"entry {i + 1}: not a mapping")
            continue
        eid = e.get("id") or f"entry {i + 1}"
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,60}", str(e.get("id") or "")):
            errs.append(f"{eid}: id must be lower-case words joined by hyphens")
        if eid in seen:
            errs.append(f"{eid}: id used twice")
        seen.add(eid)
        kind = e.get("kind")
        if kind not in KINDS:
            errs.append(f"{eid}: kind must be one of {', '.join(KINDS)}")
        roles = e.get("roles") or []
        if not roles or any(r not in ROLES for r in roles):
            errs.append(f"{eid}: roles must be some of {', '.join(ROLES)}")
        src = e.get("source") or {}
        status = src.get("host_status")
        if status not in HOST_STATUS:
            errs.append(f"{eid}: source.host_status must be one of {', '.join(HOST_STATUS)}")
        if src.get("url") is not None or status in ("approved", "outside_list", "job_description"):
            u = urlparse(str(src.get("url") or ""))
            if u.scheme != "https" or not u.netloc:
                errs.append(f"{eid}: source.url must be an https link")
            elif status == "approved" and u.netloc not in approved_hosts:
                errs.append(f"{eid}: {u.netloc} is not in approved_hosts; mark it outside_list")
            elif status == "job_description" and u.netloc not in career_hosts:
                errs.append(f"{eid}: {u.netloc} is not in career_hosts")
            for k in ("title", "publisher", "published"):
                if not str(src.get(k) or "").strip() or str(src.get(k)).strip().upper() == "TBC":
                    # TBC is what the Saturday lane writes; Monday must fill it in (Hulk).
                    errs.append(f"{eid}: source.{k} is missing")
        if status == "emily_file" and not str(src.get("file") or "").strip():
            errs.append(f"{eid}: source.file (the path in Emily's Gohvio folder) is missing")
        if kind in ("benchmark", "definition"):
            q = str(src.get("quote") or "").strip()
            if not q:
                errs.append(f"{eid}: a {kind} needs a verbatim quote from its source")
            elif _words(q) > QUOTE_MAX_WORDS:
                errs.append(f"{eid}: the quote is {_words(q)} words; {QUOTE_MAX_WORDS} at most")
        if kind == "benchmark":
            if status not in ("approved", "outside_list"):
                errs.append(f"{eid}: a benchmark needs a public source (approved or outside_list)")
            if not str(e.get("topic") or "").strip():
                errs.append(f"{eid}: topic is missing")
            th = e.get("threshold")
            if th is not None and not (isinstance(th, dict) and isinstance(th.get("factor"), (int, float))
                                       and th["factor"] > 0):
                errs.append(f"{eid}: threshold.factor must be a number above 0")
            v = e.get("value") or {}
            lo, hi = v.get("low"), v.get("high")
            if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)) or lo > hi:
                errs.append(f"{eid}: value needs numbers low <= high")
            if not str(v.get("unit") or "").strip():
                errs.append(f"{eid}: value.unit is missing")
            if not str(e.get("population") or "").strip():
                errs.append(f"{eid}: population (whose figure, which year) is missing")
            if not str(e.get("metric") or "").strip():
                errs.append(f"{eid}: metric (the key an insight looks up) is missing")
            qf = str(e.get("quote_figure") or "").strip()
            if not qf or qf not in str(src.get("quote") or ""):
                errs.append(f"{eid}: quote_figure must be the number exactly as the quote says it")
            elif isinstance(v.get("low"), (int, float)) and isinstance(v.get("high"), (int, float)):
                # The shown figure must be the quoted one, or the quoted one times
                # an explicit `convert` (19 weeks x 7 = 133 days) (Prof Xavier).
                nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", qf)]
                k = v.get("convert", 1)
                if not isinstance(k, (int, float)) or k <= 0:
                    errs.append(f"{eid}: value.convert must be a number above 0")
                elif not nums or any(not any(abs(x - n * k) < 1e-9 for n in nums) for x in (v["low"], v["high"])):
                    errs.append(f"{eid}: value low/high must be the numbers in quote_figure"
                                + (" times value.convert" if k != 1 else ""))
            if v.get("bound") not in (None, "max", "min"):
                errs.append(f"{eid}: value.bound must be max or min")
        if kind == "question":
            if not str(e.get("text") or "").strip().endswith("?"):
                errs.append(f"{eid}: a question's text must end with '?'")
            opts = e.get("options") or []
            vals = [str(o.get("value") or "") for o in opts if isinstance(o, dict)]
            if (len(opts) < 2 or len(vals) != len(opts) or len(set(vals)) != len(vals)
                    or any(not re.fullmatch(r"[a-z0-9_]{1,30}", v) for v in vals)
                    or any(not str(o.get("label") or "").strip() for o in opts)):
                # Fixed values, so a stored answer keeps its meaning when the
                # wording or order changes (Prof Xavier).
                errs.append(f"{eid}: a question needs two or more options, each {{value, label}} with a unique value")
            when = e.get("when")
            if not isinstance(when, dict) or not when:
                errs.append(f"{eid}: a question needs `when` (which files it applies to)")
            else:
                if set(when) - {"list_type", "columns_any"}:
                    errs.append(f"{eid}: `when` may only use list_type and columns_any")
                if any(k not in ld.COLS for k in when.get("columns_any") or []):
                    errs.append(f"{eid}: `when.columns_any` names a column key Gohvio does not know")
                if any(k not in ld.LIST_TYPES for k in when.get("list_type") or []):
                    errs.append(f"{eid}: `when.list_type` names a list type Gohvio does not know")
        if e.get("threshold") is not None and kind != "benchmark":
            errs.append(f"{eid}: only a benchmark may carry a threshold")
    return errs


@lru_cache(maxsize=1)
def load() -> Dict[str, Any]:
    """The knowledge file, validated once. A bad file is never half-used: any
    error and Lumi runs without it (and the test suite fails)."""
    try:
        data = yaml.safe_load(KNOWLEDGE_FILE.read_text()) or {}
        if not isinstance(data, dict):
            raise yaml.YAMLError("not a mapping")
    except (OSError, yaml.YAMLError):
        return {"entries": [], "funnel": {}, "errors": ["the knowledge file could not be read"]}
    errs = validate(data)
    if errs:
        return {"entries": [], "funnel": {}, "errors": errs}
    data["errors"] = []
    return data


def fingerprint() -> str:
    """Changes whenever the knowledge file or the common-sense library does
    (v117.00), for caches built on them."""
    import hashlib
    h = hashlib.sha256()
    for f in (KNOWLEDGE_FILE, KNOWLEDGE_FILE.parent / "common_sense_library.yaml"):
        try:
            h.update(f.read_bytes())
        except OSError:
            return ""
    return h.hexdigest()[:16]


def usable(e: Dict[str, Any]) -> bool:
    src = e.get("source") or {}
    return src.get("host_status") != "outside_list" or bool(e.get("approved_by_emily"))


def benchmark(metric: str) -> Optional[Dict[str, Any]]:
    """The first usable benchmark for a metric key, in file order."""
    for e in load()["entries"]:
        if e.get("kind") == "benchmark" and e.get("metric") == metric and usable(e):
            return e
    return None


def questions() -> List[Dict[str, Any]]:
    return [e for e in load()["entries"] if e.get("kind") == "question" and usable(e)]


def funnel() -> Dict[str, List[str]]:
    """{TOFU/MOFU/BOFU: [lifecycle stage keys]}, from the file's `funnel` block."""
    return {k: list(v.get("stages") or []) for k, v in (load().get("funnel") or {}).items()}


def _num(x: float) -> str:
    return f"{x:g}"


def figure(e: Dict[str, Any]) -> str:
    """'20-30%', '28%', 'under 18 months': a point is never called a range."""
    v = e["value"]
    unit = v["unit"] if v["unit"] == "%" else " " + v["unit"]
    body = _num(v["low"]) if v["low"] == v["high"] else f"{_num(v['low'])}-{_num(v['high'])}"
    prefix = {"max": "under ", "min": "over "}.get(v.get("bound"), "")
    return f"{prefix}{body}{unit}"


def citation(e: Dict[str, Any]) -> Dict[str, Any]:
    """What the screen and Lumi show for an entry: one sentence, the caveat and
    the source link. Never an internal file path (Hulk); a link only when https."""
    src = e.get("source") or {}
    if e.get("kind") == "benchmark":
        text = (f"Industry view, not your data: {e['topic']} is {figure(e)}, published by "
                f"{src.get('publisher')} ({src.get('published')}; {e['population']}).")
    else:
        text = str(e.get("summary") or e.get("topic") or "")
    url = str(src.get("url") or "")
    return {"id": e["id"], "text": text, "url": url if urlparse(url).scheme == "https" else None,
            "publisher": src.get("publisher"), "caveat": e.get("caveat")}
