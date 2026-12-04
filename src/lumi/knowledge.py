"""Three knowledge layers and the precedence between them.

Layer 1 · Community: shipped in this package and versioned with it: reusable
  methods (src/lumi/community/methods), Gohvio's starter playbooks and catalogs,
  and the sourced ops knowledge base (all from gohvio_core). Changed only by a
  reviewed, tested release; a business adopts it by upgrading.
Layer 2 · Business: the installing business's own files under <home>/business/:
  definitions.yaml, guardrails.yaml, playbooks/. Only the business edits them.
Layer 3 · Runtime: `Knowledge.term()` resolves a term with the precedence
  core safety rules > approved business definitions > Gohvio (community) defaults.
  A business definition is approved only when its status is active AND it names
  an approver (`approved_by`). An unapproved definition is never applied.
  `Knowledge.precedence_conflicts()` lists every conflict and which layer won;
  between equals (two approved definitions) no layer wins and the business is asked.

A community contribution can improve a METHOD (how to investigate pipeline
coverage). It cannot change a company's DEFINITION (what counts as qualified
pipeline): definitions are read only from layer 2, and community defaults are
used only where the business has none, always labelled as such.
"""
from __future__ import annotations

import hashlib
import unicodedata
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gohvio_core.dictionary import core as dict_core
from gohvio_core.guardrails import department_playbooks as dp
from gohvio_core.guardrails.rules_engine import RulesEngine

from .safety import looks_like_instruction

COMMUNITY_DIR = Path(__file__).resolve().parent / "community"
FILTER_OPS = ("equals", "not_equals", ">", "<", ">=", "<=", "in", "not_in",
              "contains", "not_contains", "is_null", "is_not_null")


class KnowledgeError(Exception):
    def __init__(self, message: str, next_step: str = ""):
        super().__init__(message)
        self.message, self.next_step = message, next_step


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Filter(_Strict):
    field: str = Field(..., max_length=80)
    operator: Literal[FILTER_OPS]  # type: ignore[valid-type]
    value: Any = None


class Compute(_Strict):
    """How code computes a KPI from canonical records. Without this, Lumi asks."""
    object: Literal["account", "contact", "deal"]
    aggregate: Literal["sum", "count", "count_distinct"]
    measure: Optional[str] = Field(None, max_length=80)
    filters: List[Filter] = Field(default_factory=list, max_length=20)
    date_field: Optional[str] = Field(None, max_length=80)


class Mapping(_Strict):
    system: str = Field(..., max_length=40)
    object: str = Field("", max_length=80)
    field: str = Field("", max_length=120)


class Term(_Strict):
    term: str = Field(..., min_length=1, max_length=dict_core.TERM_MAX)
    kind: Literal["kpi", "definition"] = "definition"
    definition: str = ""
    calculation: str = ""
    inclusion: str = ""
    exclusion: str = ""
    owner: str = ""
    unit: str = ""
    period: str = ""
    thresholds: List[str] = []
    departments: List[str] = []
    depends_on: List[str] = []
    rule_ids: List[str] = []
    mappings: List[Mapping] = []
    status: Literal["active", "proposed", "not_applicable", "removed"] = "active"
    version: int = Field(1, ge=1)
    approved_by: str = Field("", max_length=80)
    effective_date: str = ""
    fields: List[str] = Field(default_factory=list, description="canonical columns this term governs")
    system_of_record: Optional[str] = Field(None, max_length=40)
    compute: Optional[Compute] = None

    @property
    def approved(self) -> bool:
        """Approved means someone is named as approver. Status alone is not enough."""
        return self.status == "active" and is_named_approver(self.approved_by)


# Values that fill the approved_by slot without naming anyone.
APPROVER_PLACEHOLDERS = {"tbd", "tba", "tbc", "none", "n/a", "na", "null", "nil", "pending", "unknown",
                         "todo", "to do", "no", "nobody", "not approved", "unapproved", "?", "t.b.d", "t.b.a",
                         "awaiting", "awaiting approval", "none yet", "not yet"}


def is_named_approver(value: str) -> bool:
    """A real name or role: has a letter or digit, is not a placeholder, is not an instruction."""
    v = "".join(ch for ch in value if unicodedata.category(ch) != "Cf")  # invisible formatting characters
    v = " ".join(v.split()).strip(" .-_")
    return (any(ch.isalnum() for ch in v) and v.lower() not in APPROVER_PLACEHOLDERS
            and not looks_like_instruction(v))


def equals_question(name: str) -> str:
    return f'"{name}" is defined more than once in definitions.yaml, each with an approver. Which definition applies?'


class Definitions(_Strict):
    version: int = Field(1, ge=1)
    terms: List[Term] = []


class Rule(_Strict):
    rule_id: str = Field(..., max_length=80)
    name: str = Field(..., max_length=200)
    object: Literal["account", "contact", "deal"]
    description: str = ""
    column: Optional[str] = None
    operator: Optional[str] = None
    value: Any = None
    conditions: Optional[List[Dict[str, Any]]] = None
    match: Optional[str] = None
    rule_type: Optional[str] = None
    severity: Optional[str] = None
    key_columns: Optional[List[str]] = None
    term: Optional[str] = None


class Guardrails(_Strict):
    version: int = Field(1, ge=1)
    rules: List[Rule] = []


def _load_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.MarkedYAMLError as e:
        mark = e.context_mark or e.problem_mark
        line = mark.line + 1 if mark else "?"
        raise KnowledgeError(f"{path.name} line {line} is not valid YAML ({e.problem or 'syntax error'}).",
                             f"Fix line {line} of {path}. Check indentation and colons.") from None
    except (OSError, yaml.YAMLError) as e:
        raise KnowledgeError(f"Could not read {path.name} ({type(e).__name__}).", f"Check {path}.") from None


@dataclass
class ResolvedTerm:
    term: Term
    layer: Literal["business", "community_default"]


@dataclass
class Knowledge:
    home: Path
    definitions: Definitions
    guardrails: Guardrails
    playbooks: Dict[str, str]
    community: Dict[str, Any]
    problems: List[str] = field(default_factory=list)
    fingerprint: str = ""

    # ---- runtime precedence: safety > approved business > Gohvio default ----
    def business_entries(self, name: str) -> List[Term]:
        key = dict_core.term_key(name)
        return [t for t in self.definitions.terms if dict_core.term_key(t.term) == key]

    def term(self, name: str) -> Optional[ResolvedTerm]:
        """The definition that applies. An unapproved business entry is returned only when
        nothing else exists, so callers can say it is not approved; they must check `.approved`.
        Two approved entries are equals: `term_conflict` reports them and callers refuse."""
        biz = self.business_entries(name)
        approved = [t for t in biz if t.approved]
        if approved:
            return ResolvedTerm(approved[0], "business")
        default = self.community["default_terms"].get(dict_core.term_key(name))
        if default:
            return ResolvedTerm(default, "community_default")
        return ResolvedTerm(biz[0], "business") if biz else None

    def term_conflict(self, name: str) -> Optional[str]:
        """A conflict between equals that must be answered before the term is used."""
        if sum(t.approved for t in self.business_entries(name)) > 1:
            return equals_question(name)
        return None

    def precedence_conflicts(self) -> List[Dict[str, Any]]:
        """Every place two layers disagree, and which layer won. `winner` is None when the
        layers are equal: Lumi never picks, the business is asked (`question`)."""
        out: List[Dict[str, Any]] = []

        def add(subject: str, layers: List[str], winner: Optional[str], detail: str, question: str = "") -> None:
            out.append({"subject": subject, "layers": layers, "winner": winner, "detail": detail,
                        "question": question})

        # 1. Core safety rules beat anything written in business files.
        texts = [(f'definition "{t.term}"', " ".join([t.definition, t.calculation, t.inclusion, t.exclusion,
                                                       t.owner, t.approved_by])) for t in self.definitions.terms]
        texts += [(f'guardrail "{r.rule_id}"', f"{r.name} {r.description}") for r in self.guardrails.rules]
        texts += [(f'playbook "{n}"', body) for n, body in sorted(self.playbooks.items())]
        for subject, text in texts:
            if looks_like_instruction(text):
                add(subject, ["safety", "business"], "safety",
                    "Text here reads like an instruction. It was treated as data; the core safety rules apply.")
        # 2. Business definitions: approved beats unapproved; approved beats the Gohvio default.
        groups: Dict[str, List[Term]] = {}
        for t in self.definitions.terms:
            groups.setdefault(dict_core.term_key(t.term), []).append(t)
        for key, ts in groups.items():
            name = ts[0].term
            approved = [t for t in ts if t.approved]
            unapproved = [t for t in ts if not t.approved and t.status in ("active", "proposed")]
            default = self.community["default_terms"].get(key)
            if len(approved) > 1:
                q = equals_question(name)
                add(name, ["business", "business"], None, "Two approved business definitions; neither is applied.", q)
            for t in unapproved:
                proposed = t.status == "proposed"
                named = t.approved_by.strip()
                why = "is proposed" if proposed else (
                    f'has approved_by "{named}", which does not name anyone' if named else "has no approver")
                if len(approved) > 1:
                    win, applies = None, "nothing is applied until the approved definitions are reconciled"
                elif approved:
                    win, applies = "business", f"the definition approved by {approved[0].approved_by} applies"
                elif default:
                    win, applies = "community_default", "the Gohvio default applies, labelled as such"
                else:
                    win, applies = None, "nothing is applied"
                fix = ("set its status to active" + ("" if is_named_approver(t.approved_by) else
                                                      " and name an approver in approved_by")) if proposed \
                    else "name an approver in approved_by"
                fix = f"To use that entry instead, {fix}, or delete it." if approved else f"To use it, {fix}."
                if len(ts) > 1:
                    lead = f'"{name}" is defined twice in definitions.yaml; one entry {why} and is not applied'
                else:
                    lead = f'"{name}" {why}, so it is not applied'
                add(name, ["business (not approved)"] + (["business"] if approved else
                                                          ["community_default"] if default else []),
                    win, f"This entry {why}, so it is not applied; {applies}.",
                    f"{lead}. {fix}" if win is None and not approved else f"{lead}; {applies}. {fix}")
            if len(approved) == 1 and default:
                add(name, ["business", "community_default"], "business",
                    f"The business definition (approved by {approved[0].approved_by}) applies over the Gohvio default.")
        # 3. System of record: two approved owners for one field are equals.
        owners: Dict[str, List[str]] = {}
        for t in self.definitions.terms:
            if t.approved and t.system_of_record:
                for f in t.fields:
                    owners.setdefault(f, []).append(f"{t.term} ({t.system_of_record})")
        for f, who in owners.items():
            if len({w.split("(")[-1] for w in who}) > 1:
                add(f"field {f}", ["business", "business"], None, "Two approved systems of record; neither is used.",
                    f'Field "{f}" has more than one system of record: {", ".join(who)}. Which one wins?')
        return out

    def suggest(self, name: str) -> Optional[str]:
        import difflib
        names = [t.term for t in self.definitions.terms]
        hit = difflib.get_close_matches(name, names, n=1, cutoff=0.6) or \
            difflib.get_close_matches(name.lower(), [n.lower() for n in names], n=1, cutoff=0.6)
        return next((n for n in names if n.lower() == hit[0].lower()), None) if hit else None

    def term_questions(self, name: str) -> List[str]:
        """The open questions about one term only."""
        key = dict_core.term_key(name)
        return [c["question"] for c in self.precedence_conflicts()
                if c["question"] and dict_core.term_key(c["subject"]) == key]

    def conflicts(self) -> List[str]:
        """Questions the business must answer; Lumi never picks one silently."""
        return [c["question"] for c in self.precedence_conflicts() if c["question"]] + self.problems

    def terms_for_field(self, canonical_field: str) -> List[Term]:
        return [t for t in self.definitions.terms if canonical_field in t.fields and t.approved]

    def system_of_record(self, canonical_field: str) -> Optional[str]:
        owners = {t.system_of_record for t in self.terms_for_field(canonical_field) if t.system_of_record}
        return owners.pop() if len(owners) == 1 else None

    def rules_for(self, obj: str) -> List[Rule]:
        return [r for r in self.guardrails.rules if r.object == obj]


def _community() -> Dict[str, Any]:
    manifest = _load_yaml(COMMUNITY_DIR / "manifest.yaml")
    methods = {}
    for p in sorted((COMMUNITY_DIR / "methods").glob("*.yaml")):
        m = _load_yaml(p)
        methods[m["id"]] = m
    # Starter playbooks: Gohvio's department rule sets. Their `term` tags become
    # community DEFAULT definitions, used only where the business has none.
    defaults: Dict[str, Term] = {}
    for dept, rules in dp.DEPARTMENT_PLAYBOOKS.items():
        for r in rules:
            t = r.get("term")
            if t and dict_core.term_key(t) not in defaults:
                defaults[dict_core.term_key(t)] = Term(
                    term=t, kind="definition", definition=r.get("description", ""),
                    status="active", departments=[d for d in r.get("departments", [])])
    return {"release": str(manifest.get("release", "0")), "manifest": manifest, "methods": methods,
            "playbooks": dp.DEPARTMENT_PLAYBOOKS, "default_terms": defaults}


def load(home: Path) -> Knowledge:
    biz = home / "business"
    problems: List[str] = []
    raw_defs = _load_yaml(biz / "definitions.yaml") if (biz / "definitions.yaml").exists() else {}
    raw_rules = _load_yaml(biz / "guardrails.yaml") if (biz / "guardrails.yaml").exists() else {}
    try:
        definitions = Definitions.model_validate(raw_defs)
        for t in definitions.terms:  # Gohvio's own dictionary validation, reused
            dict_core.clean_fields({"term": t.term, "kind": t.kind, "definition": t.definition,
                                    "calculation": t.calculation, "owner": t.owner})
    except (ValidationError, dict_core.InvalidTerm) as e:
        raise KnowledgeError(f"definitions.yaml: {_short(e, raw_defs, 'terms', 'term')}",
                             "Fix that entry in business/definitions.yaml and try again.") from None
    try:
        guardrails = Guardrails.model_validate(raw_rules)
        probe = RulesEngine()
        for r in guardrails.rules:  # every rule must load in Gohvio's engine
            probe.add_rule_from_dict(r.model_dump(exclude_none=True, exclude={"object", "term"}))
    except ValidationError as e:
        raise KnowledgeError(f"guardrails.yaml: {_short(e, raw_rules, 'rules', 'rule_id')}",
                             "Fix that rule in business/guardrails.yaml and try again.") from None
    except (ValueError, KeyError) as e:
        raise KnowledgeError(f"guardrails.yaml has a rule Gohvio's engine cannot load: {e}",
                             "Check operator and rule_type names.") from None
    playbooks = {}
    pdir = biz / "playbooks"
    if pdir.is_dir():
        for p in sorted(pdir.glob("*.md"))[:50]:
            playbooks[p.stem] = p.read_text(encoding="utf-8")[:20_000]
    files = sorted(biz.rglob("*")) if biz.is_dir() else []
    h = hashlib.sha256()
    for f in files:
        if f.is_file():
            h.update(f.relative_to(biz).as_posix().encode())
            h.update(f.read_bytes())
    return Knowledge(home=home, definitions=definitions, guardrails=guardrails, playbooks=playbooks,
                     community=_community(), problems=problems, fingerprint=h.hexdigest()[:16])


def _short(e: Exception, raw: Any = None, list_key: str = "", name_key: str = "") -> str:
    """A validation error in the business's words: the entry's name, not 'terms.0'."""
    if not isinstance(e, ValidationError):
        return str(e)[:200]
    err = e.errors()[0]
    loc = list(err["loc"])
    where = ".".join(str(x) for x in loc)
    if len(loc) >= 2 and loc[0] == list_key and isinstance(loc[1], int):
        try:
            entry = (raw or {})[list_key][loc[1]]
            label = entry.get(name_key) if isinstance(entry, dict) else None
        except (KeyError, IndexError, TypeError):
            label = None
        field = ".".join(str(x) for x in loc[2:]) or "entry"
        where = f'"{label}"' if label else f"entry {loc[1] + 1}"
        where += f", field '{field}'"
    msg = {"extra_forbidden": "is not a recognised field (check the spelling)",
           "literal_error": f"must be one of: {err.get('ctx', {}).get('expected', '')}",
           "missing": "is required"}.get(err["type"], err["msg"])
    return f"{where} {msg}."


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
