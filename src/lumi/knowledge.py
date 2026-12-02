"""Three knowledge layers and the precedence between them.

Layer 1 · Community: shipped in this package and versioned with it: reusable
  methods (src/lumi/community/methods), Gohvio's starter playbooks and catalogs,
  and the sourced ops knowledge base (all from gohvio_core). Changed only by a
  reviewed, tested release; a business adopts it by upgrading.
Layer 2 · Business: the installing business's own files under <home>/business/:
  definitions.yaml, guardrails.yaml, playbooks/. Only the business edits them.
Layer 3 · Runtime: `Knowledge.term()` resolves a term with the precedence
  business > community default; safety rules (lumi.safety) sit above both.

A community contribution can improve a METHOD (how to investigate pipeline
coverage). It cannot change a company's DEFINITION (what counts as qualified
pipeline): definitions are read only from layer 2, and community defaults are
used only where the business has none, always labelled as such.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gohvio_core.dictionary import core as dict_core
from gohvio_core.guardrails import department_playbooks as dp
from gohvio_core.guardrails.rules_engine import RulesEngine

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
    approved_by: str = ""
    effective_date: str = ""
    fields: List[str] = Field(default_factory=list, description="canonical columns this term governs")
    system_of_record: Optional[str] = Field(None, max_length=40)
    compute: Optional[Compute] = None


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
    except (OSError, yaml.YAMLError) as e:
        raise KnowledgeError(f"Could not read {path.name}: {type(e).__name__}.",
                             f"Fix the YAML in {path}.") from None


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

    # ---- runtime precedence ----
    def term(self, name: str) -> Optional[ResolvedTerm]:
        key = dict_core.term_key(name)
        biz = [t for t in self.definitions.terms if dict_core.term_key(t.term) == key]
        if biz:
            return ResolvedTerm(biz[0], "business")
        default = self.community["default_terms"].get(key)
        return ResolvedTerm(default, "community_default") if default else None

    def conflicts(self) -> List[str]:
        """Questions the business must answer; Lumi never picks one silently."""
        out: List[str] = []
        seen: Dict[str, str] = {}
        for t in self.definitions.terms:
            k = dict_core.term_key(t.term)
            if k in seen:
                out.append(f'"{t.term}" is defined twice in definitions.yaml. Which definition is approved?')
            seen[k] = t.term
            if t.status == "proposed":
                out.append(f'"{t.term}" is proposed, not approved. It is not applied until someone approves it.')
        owners: Dict[str, List[str]] = {}
        for t in self.definitions.terms:
            for f in t.fields:
                if t.system_of_record:
                    owners.setdefault(f, []).append(f"{t.term} ({t.system_of_record})")
        for f, who in owners.items():
            if len({w.split("(")[-1] for w in who}) > 1:
                out.append(f'Field "{f}" has more than one system of record: {", ".join(who)}. Which one wins?')
        return out + self.problems

    def terms_for_field(self, canonical_field: str) -> List[Term]:
        return [t for t in self.definitions.terms if canonical_field in t.fields and t.status == "active"]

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
        raise KnowledgeError(f"definitions.yaml is not valid: {_short(e)}",
                             "Fix the listed field; unknown keys are refused on purpose.") from None
    try:
        guardrails = Guardrails.model_validate(raw_rules)
        probe = RulesEngine()
        for r in guardrails.rules:  # every rule must load in Gohvio's engine
            probe.add_rule_from_dict(r.model_dump(exclude_none=True, exclude={"object", "term"}))
    except ValidationError as e:
        raise KnowledgeError(f"guardrails.yaml is not valid: {_short(e)}", "Fix the listed rule.") from None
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


def _short(e: Exception) -> str:
    if isinstance(e, ValidationError):
        err = e.errors()[0]
        return f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
    return str(e)[:200]


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
