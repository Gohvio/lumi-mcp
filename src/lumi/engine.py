"""Lumi runtime (layer 3): the eight v0.1 operations, independent of any MCP SDK
or AI client. Every operation returns a `Result`, writes one audit line and
never writes to a source system.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from gohvio_core.dictionary import core as dict_core
from gohvio_core.guardrails.rules_engine import RulesEngine
from gohvio_connectors.base import ConnectorError

from . import audit, discrepancies as disc, metrics, workflows
from .contracts import (Action, Approval, Certainty, DefinitionApplied, ErrorInfo, Finding, Period, Result,
                        RootCause, SourceRef, SourceUsed, Versions, WorkflowInput)
from .instance import Instance, InstanceError
from .knowledge import Knowledge, KnowledgeError, load as load_knowledge, _community
from .safety import NOTHING_CHANGED, SAFETY_RULES, clip, scan_untrusted

VERSION = "0.1.0"
_CORE_COMMIT_FILE = Path(__file__).resolve().parent.parent / "gohvio_core" / "SOURCE_COMMIT"

CAUSE_PLAIN = {
    "missing_in_source": "the record exists in one system only",
    "format_mismatch": "the values differ only in formatting",
    "duplicate_key": "more than one record shares this key",
    "stale_value": "one system was updated more recently",
    "definition_mismatch": "the field is not mapped to the business definition in both systems",
    "genuine_conflict": "the two systems disagree",
}
ACTION_FOR_CAUSE = {
    "missing_in_source": "Decide whether the record should exist in both systems, and fix the sync or entry process.",
    "format_mismatch": "Agree one format for this field and standardise it at entry.",
    "duplicate_key": "Merge or retire the duplicate records before reconciling this one.",
    "stale_value": "Confirm the newer value with its owner; check the sync direction for this field.",
    "definition_mismatch": "Map the field to the business definition in both systems.",
    "genuine_conflict": "Ask the field's owner which value is right, then correct the other system.",
}
PROPOSAL_PLAIN = {"update_field": "update one field", "decide_owner": "decide which system owns this field",
                  "review_missing_record": "review a record that exists in one system only"}
READ_ONLY = Approval(required=False, note=NOTHING_CHANGED)


class LumiEngine:
    def __init__(self, home: Path, connector_factory: Optional[Callable[[str], Any]] = None):
        self.inst = Instance(home, connector_factory)
        self._kn: Optional[Knowledge] = None
        self.config_error: Optional[KnowledgeError] = None
        self._stamp: Tuple = ()
        self._refresh()

    # ---------- business rules: reloaded when the files change ----------
    def _business_stamp(self) -> Tuple:
        biz = self.inst.home / "business"
        return tuple(sorted((str(p), p.stat().st_mtime_ns) for p in biz.rglob("*") if p.is_file())) \
            if biz.is_dir() else ()

    def _refresh(self) -> None:
        stamp = self._business_stamp()
        if stamp == self._stamp and (self._kn or self.config_error):
            return
        self._stamp = stamp
        try:
            self._kn, self.config_error = load_knowledge(self.inst.home), None
        except KnowledgeError as e:
            self._kn, self.config_error = None, e

    @property
    def kn(self) -> Knowledge:
        self._refresh()
        if self._kn is None:
            raise self.config_error  # type: ignore[misc]
        return self._kn

    # ---------- plumbing ----------
    def versions(self, terms: Optional[Dict[str, int]] = None) -> Versions:
        core = _CORE_COMMIT_FILE.read_text().strip()[:12] if _CORE_COMMIT_FILE.exists() else "unknown"
        if self._kn is None:
            return Versions(lumi_mcp=VERSION, community=_community()["release"], core_commit=core,
                            business_rules="invalid", terms={})
        k = self._kn
        return Versions(lumi_mcp=VERSION, community=k.community["release"], core_commit=core,
                        business_rules=f"v{k.definitions.version}/{k.guardrails.version}#{k.fingerprint}",
                        terms=terms or {})

    def _run(self, tool: str, args: Dict[str, Any], fn: Callable[[], Result]) -> Result:
        t0 = time.monotonic()
        try:
            res = fn()
        except (ConnectorError, metrics.MetricError) as e:
            res = self._error(tool, e.code, e.message, e.next_step)
        except KnowledgeError as e:
            res = self._error(tool, "CONFIG_INVALID", e.message, e.next_step)
        except InstanceError as e:
            res = self._error(tool, "CONFIG_INVALID", e.message, e.next_step)
        except Exception as e:  # never crash the client or skip the audit line
            res = self._error(tool, "INTERNAL", f"Unexpected error ({type(e).__name__}). {NOTHING_CHANGED}",
                              "Report it with the audit_id; the input data may have an unusual format.")
        if res.versions is None:
            res.versions = self.versions()
        res.audit_id = audit.write(self.inst.home, tool, args, res.model_dump(mode="json"),
                                   int((time.monotonic() - t0) * 1000))
        return res

    def _error(self, tool: str, code: str, message: str, next_step: str = "") -> Result:
        return Result(status="error", tool=tool, tenant=self.inst.tenant, summary=message,
                      error=ErrorInfo(code=code, message=message, next_step=next_step), approval=READ_ONLY)

    def _base(self, tool: str, status: str, summary: str, **kw: Any) -> Result:
        kw.setdefault("approval", READ_ONLY)
        return Result(status=status, tool=tool, tenant=self.inst.tenant, summary=summary, **kw)

    @staticmethod
    def _used(t: Any) -> SourceUsed:
        return SourceUsed(name=t.name, system=t.system, object=t.object, records=int(len(t.frame)),
                          pulled_at=t.pulled_at, notes=list(t.notes))

    def _applied(self, names: List[str], business_only: bool = False) -> List[DefinitionApplied]:
        out, seen = [], set()
        for n in names:
            key = dict_core.term_key(n)
            if key in seen or self.kn.term_conflict(n):  # equals: nothing is applied, so nothing is listed
                continue
            seen.add(key)
            r = self.kn.term(n)
            if r and r.layer == "business" and not r.term.approved:  # not approved: not applied
                continue
            if r and not (business_only and r.layer != "business"):
                out.append(DefinitionApplied(term=r.term.term, version=r.term.version, status=r.term.status,
                                             approved=r.layer == "business" and r.term.approved, layer=r.layer))
        return out

    def _pair(self, a: SourceRef, b: SourceRef):
        if a.object != b.object:
            raise ConnectorError("INVALID_INPUT", f"Both sources must be the same object (got {a.object} and {b.object}).",
                                 "Pass two sources of the same object, for example account and account.")
        return self.inst.load(a), self.inst.load(b)

    # ---------- 1. business context ----------
    def get_business_context(self, topic: Optional[str] = None) -> Result:
        def go() -> Result:
            kn = self.kn
            terms = [t for t in kn.definitions.terms
                     if not topic or dict_core.mentions(t.term, topic) or dict_core.mentions(t.definition, topic)
                     or dict_core.term_key(topic) == dict_core.term_key(t.term)]
            rules = [r for r in kn.guardrails.rules
                     if not topic or dict_core.mentions(f"{r.name} {r.description} {r.term or ''}", topic)]
            methods = {k: {"title": m["title"], "summary": m["summary"], "version": m["version"]}
                       for k, m in kn.community["methods"].items()}
            q = kn.conflicts()
            if not kn.definitions.terms:
                q.append("This business has no definitions yet. Add its terms (ARR, Customer, ...) to "
                         "business/definitions.yaml; the demo installation shows the format.")
            elif topic and not terms and (s := kn.suggest(topic)):
                q.append(f'No definition matches "{topic}". Did you mean "{s}"?')
            data = {
                "precedence": ["core safety rules (cannot be overridden)",
                               "business definitions with a named approver, and business guardrails",
                               "Gohvio defaults: community methods and starter playbooks"],
                "precedence_conflicts": kn.precedence_conflicts(),
                "safety_rules": SAFETY_RULES,
                "definitions": [t.model_dump(exclude_defaults=True) for t in terms],
                "guardrails": [r.model_dump(exclude_none=True) for r in rules],
                "business_playbooks": sorted(kn.playbooks),
                "community_methods": methods,
                "starter_playbooks": sorted(kn.community["playbooks"]),
            }
            return self._base("get_business_context", "ok" if (terms or rules or not topic) else "no_data",
                              f"{len(terms)} business definition(s) and {len(rules)} guardrail(s)"
                              + (f" about '{topic}'" if topic else "") + (f"; {len(q)} open question(s)." if q else "."),
                              definitions_applied=self._applied([t.term for t in terms]), data=data, questions=q)
        return self._run("get_business_context", {"topic": topic}, go)

    # ---------- 2. data dictionary ----------
    def get_data_dictionary(self, term: Optional[str] = None) -> Result:
        def go() -> Result:
            kn = self.kn
            if term:
                r = kn.term(term)
                if not r:
                    s = kn.suggest(term)
                    return self._base("get_data_dictionary", "no_data",
                                      f'"{term}" is not defined by this business or the community defaults.',
                                      questions=[f'Did you mean "{s}"?' if s else
                                                 f'How does your business define "{term}"? Add it to definitions.yaml.'])
                shown = [t for t in kn.business_entries(term) if t.approved] if kn.term_conflict(term) else [r.term]
                entries = [{"layer": r.layer, "approved": r.layer == "business" and t.approved,
                            **t.model_dump(exclude_defaults=True)} for t in shown]
            else:
                biz = {dict_core.term_key(t.term) for t in kn.definitions.terms if t.approved}
                entries = [{"layer": "business", "approved": t.approved, **t.model_dump(exclude_defaults=True)}
                           for t in kn.definitions.terms]
                entries += [{"layer": "community_default", "approved": False, **t.model_dump(exclude_defaults=True)}
                            for k, t in sorted(kn.community["default_terms"].items()) if k not in biz]
            return self._base("get_data_dictionary", "ok", f"{len(entries)} term(s).",
                              definitions_applied=self._applied([e["term"] for e in entries]),
                              data={"terms": entries, "precedence_conflicts": kn.precedence_conflicts()},
                              questions=kn.conflicts())
        return self._run("get_data_dictionary", {"term": term}, go)

    # ---------- 3. connected sources ----------
    def get_connected_sources(self) -> Result:
        def go() -> Result:
            c = self.inst.connected()
            ready = [x["system"] for x in c if x.get("credential_found")]
            return self._base("get_connected_sources", "ok",
                              f"CRM connections ready: {', '.join(ready) or 'none'}. Files in the allowed folders and "
                              "records you pass in are always available.", data={"sources": c})
        return self._run("get_connected_sources", {}, go)

    # ---------- 4. identify discrepancies ----------
    def identify_discrepancies(self, source_a: SourceRef, source_b: SourceRef, offset: int = 0) -> Result:
        def go() -> Result:
            ta, tb = self._pair(source_a, source_b)
            c = disc.compare(self.kn, source_a, source_b, ta, tb)
            flags = scan_untrusted(ta.frame, c.name_a) + scan_untrusted(tb.frame, c.name_b)
            page = c.items[offset:offset + disc.RESULT_CAP]
            key = c.pair.get("key")
            not_covered = [f"{x['field']}: {x['reason']}" for x in c.pair.get("fields_skipped", [])]
            only_a, only_b = sorted(set(ta.frame.columns) - set(tb.frame.columns)), \
                sorted(set(tb.frame.columns) - set(ta.frame.columns))
            if only_a:
                not_covered.append(f"Not compared, only in {c.name_a}: {', '.join(only_a)}.")
            if only_b:
                not_covered.append(f"Not compared, only in {c.name_b}: {', '.join(only_b)}.")
            status = "ok" if key else "no_data"
            if c.pair.get("too_large"):
                status, not_covered = "partial", not_covered + [c.pair["too_large_reason"]]
            return self._base(
                "identify_discrepancies", status, disc.summary(c), sources=[self._used(ta), self._used(tb)],
                findings=[disc.to_finding(c, d) for d in page], root_causes=disc.root_causes(c.items),
                certainty=Certainty(key=key, matched_records=c.pair.get("matched"), not_covered=not_covered),
                truncated=len(c.items) > offset + len(page), untrusted_content=flags,
                questions=[] if key else ["Which field identifies the same record in both systems?"],
                data={"total_discrepancies": len(c.items), "offset": offset,
                      "repeated_keys": {c.name_a: c.pair.get("repeats_a"), c.name_b: c.pair.get("repeats_b")},
                      "fields_compared": c.pair.get("fields_compared"),
                      "money_gaps": [{"field": m["field"], "gap": m["dollar_gap"]}
                                     for m in c.pair.get("field_mismatches", []) if m.get("is_money")]},
                recommended_actions=[Action(action="Investigate the largest group first with investigate_discrepancy.",
                                            requires_approval=False)] if c.items else [])
        return self._run("identify_discrepancies", {"source_a": source_a.model_dump(), "source_b": source_b.model_dump(),
                                                    "offset": offset}, go)

    # ---------- 5. reconcile metrics ----------
    def reconcile_metrics(self, term: str, sources: List[SourceRef], period: Optional[Period] = None) -> Result:
        def go() -> Result:
            kn = self.kn
            if len(sources) not in (1, 2):
                raise ConnectorError("INVALID_INPUT", f"Pass one or two sources (got {len(sources)}).",
                                     "Reconcile two sources at a time; run again for a third.")
            r = kn.term(term)
            if (r is None or r.layer != "business") and kn.business_entries(term):
                return self._base("reconcile_metrics", "needs_clarification",
                                  f'"{term}" has no approved definition in this business; nothing was calculated.',
                                  questions=[f'Name the approver of "{term}" in approved_by to calculate it.'])
            if r is None or r.layer != "business":
                s = kn.suggest(term)
                return self._base("reconcile_metrics", "needs_clarification",
                                  f'This business has not defined "{term}", so it cannot be reconciled.',
                                  questions=[f'Did you mean "{s}"?' if s else f'How does your business define "{term}"? '
                                             "Add it, with a compute block, to definitions.yaml."])
            t = r.term
            conflict = kn.term_conflict(t.term)
            if conflict or not t.approved or t.compute is None:
                why = "has conflicting definitions" if conflict else \
                    "is not approved (no approver)" if not t.approved else "has no compute block"
                return self._base("reconcile_metrics", "needs_clarification", f'"{t.term}" {why}; nothing was calculated.',
                                  questions=[conflict or (f'Name the approver of "{t.term}" in approved_by to calculate it.'
                                                          if not t.approved else '') or f'Give "{t.term}" a compute block (object, '
                                             "aggregate, measure, filters, date_field)."])
            if any(s.object != t.compute.object for s in sources):
                raise ConnectorError("INVALID_INPUT", f'"{t.term}" is computed on {t.compute.object} records.',
                                     f"Pass {t.compute.object} sources.")
            tables = [self.inst.load(s) for s in sources]
            calcs, notes, subs = [], [], []
            for tb in tables:
                calc, n, sub = metrics.compute(tb, t.compute, period, t.term)
                calcs.append(calc); notes += n; subs.append(sub)
            findings: List[Finding] = []
            causes: List[Any] = []
            gap = None
            if len(calcs) == 2 and None not in (calcs[0].value, calcs[1].value):
                gap = round(calcs[1].value - calcs[0].value, 2)
                findings, causes, extra = self._explain_gap(t, sources, tables, subs, period)
                notes += extra
            summary = "; ".join(f"{c.source}: " + (f"{c.value:,.2f}" if c.value is not None else "no total")
                                + f" from {c.records} records" for c in calcs)
            if gap is not None:
                summary += f". Gap {gap:+,.2f} ({calcs[1].source} minus {calcs[0].source})."
            q = [n for n in notes if "currenc" in n]
            return self._base("reconcile_metrics", "needs_clarification" if q else "partial" if notes else "ok",
                              f"{t.term} ({metrics.describe(t.compute)}): {summary}", questions=q + kn.term_questions(t.term),
                              untrusted_content=[f for x in tables for f in scan_untrusted(x.frame, x.name)],
                              sources=[self._used(x) for x in tables], period=period,
                              definitions_applied=self._applied([term], business_only=True), calculations=calcs,
                              findings=findings, root_causes=causes, certainty=Certainty(not_covered=notes),
                              data={"gap": gap}, versions=self.versions({t.term: t.version}))
        return self._run("reconcile_metrics", {"term": term, "sources": [s.model_dump() for s in sources],
                                               "period": period.model_dump() if period else None}, go)

    def _explain_gap(self, t: Any, sources: List[SourceRef], tables: List[Any], subs: List[Any],
                     period: Optional[Period] = None):
        """Explain a metric gap with discrepancies from the FULL comparison, so every
        finding's ID can be investigated, and a record the definition counts on one
        side only is explained by the field that excluded it (never called missing)."""
        c = disc.compare(self.kn, sources[0], sources[1], tables[0], tables[1])
        key = c.pair.get("key")
        if not key:
            return [], [], ["No shared key between the sources, so the gap is not explained record by record."]
        norm = disc.xf._norm_value
        inc_a = {norm(v) for v in subs[0].frame[key["column_a"]]} - {None}
        inc_b = {norm(v) for v in subs[1].frame[key["column_b"]]} - {None}
        measure = t.compute.measure
        picked: List[Dict[str, Any]] = []
        excluded: set = set()
        failing: Dict[str, List[str]] = {}
        for d in c.items:
            k = norm(d["key"])
            if d["kind"] == "missing_in_b" and k in inc_a or d["kind"] == "missing_in_a" and k in inc_b:
                picked.append(d)
            elif d["kind"] == "field_conflict" and k in inc_a and k in inc_b and d["field"] == measure:
                picked.append(d)
            elif d["kind"] == "field_conflict" and (k in inc_a) != (k in inc_b):
                if k not in failing:  # which of the definition's filters exclude the other side's record
                    tbl, idx = (tables[1], d["idx_b"]) if k in inc_a else (tables[0], d["idx_a"])
                    failing[k] = metrics.failing_fields(tbl, idx, t.compute, period)
                if d["field"] not in failing[k]:
                    continue
                counted, left = (c.name_a, c.name_b) if k in inc_a else (c.name_b, c.name_a)
                picked.append({**d, "cause_evidence": f"Counted in {counted}'s {t.term} but not in {left}'s, because "
                                                      f"{d['field']} differs. " + d["cause_evidence"]})
                excluded.add(k)
        missing_keys = {norm(d["key"]) for d in picked if d["kind"] != "field_conflict"}
        unexplained = len((inc_a ^ inc_b) - missing_keys - excluded)
        notes = [f"{unexplained} record(s) counted on one side only for a reason not visible in shared fields."] \
            if unexplained else []
        causes = disc.root_causes(picked)
        if excluded:
            causes.append(RootCause(cause="excluded_by_definition", count=len(excluded),
                                    meaning="The record exists in both systems, but the definition's filters "
                                            "count it in one only."))
        return [disc.to_finding(c, d) for d in picked][:disc.RESULT_CAP], causes, notes

    # ---------- 6. investigate ----------
    def _find(self, discrepancy_id: str, a: SourceRef, b: SourceRef):
        ta, tb = self._pair(a, b)
        c = disc.compare(self.kn, a, b, ta, tb)
        hit = next((d for d in c.items if d["id"] == discrepancy_id), None)
        if hit is None:
            raise ConnectorError("NOT_FOUND", f"No discrepancy {discrepancy_id} between these sources now.",
                                 "Run identify_discrepancies again: the data may have changed or been fixed.")
        return c, hit

    @staticmethod
    def _scan_pair(c: Any, d: Dict[str, Any]) -> List[Dict[str, str]]:
        """Scan BOTH records behind a discrepancy for instruction-like text."""
        out: List[Dict[str, str]] = []
        for t, idx, name in ((c.ta, d["idx_a"], c.name_a), (c.tb, d["idx_b"], c.name_b)):
            if idx is not None:
                out += scan_untrusted(t.frame.loc[[idx]], name, keys={idx: str(d["key"])})
        return out

    def _related_rules(self, t: Any, idx: Any, name: str) -> List[Dict[str, Any]]:
        if idx is None:
            return []
        out = []
        for rule in self.kn.rules_for(t.object):
            eng = RulesEngine()
            dq = eng.add_rule_from_dict(rule.model_dump(exclude_none=True, exclude={"object", "term"}))
            res = eng.execute_rule(t.frame.loc[[idx]], dq)
            if res.get("evaluated", True) and not res.get("passed", True):
                out.append({"rule_id": rule.rule_id, "name": rule.name, "source": name})
        return out

    def _owner_of(self, c: Any, field: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        """(system of record if it is one of the two sources, a note otherwise)."""
        if not field:
            return None, None
        sor = self.kn.system_of_record(field)
        if sor and sor in (c.ta.system, c.tb.system):
            return sor, None
        if sor:
            return None, (f'{sor} owns "{field}", but neither source here is {sor}. Compare against {sor}, or say '
                          f"which of {c.ta.system} and {c.tb.system} should win.")
        return None, f'Which system owns "{field}": {c.ta.system} or {c.tb.system}? Add system_of_record to its definition.'

    def investigate_discrepancy(self, discrepancy_id: str, source_a: SourceRef, source_b: SourceRef) -> Result:
        def go() -> Result:
            c, d = self._find(discrepancy_id, source_a, source_b)
            f = disc.to_finding(c, d)
            rec = lambda t, i: None if i is None else {k: clip(v) for k, v in t.frame.loc[i].items()
                                                       if v is not None and str(v) != "nan"}
            terms = self.kn.terms_for_field(d["field"]) if d["field"] else []
            sor, question = self._owner_of(c, d["field"])
            rules = self._related_rules(c.ta, d["idx_a"], c.name_a) + self._related_rules(c.tb, d["idx_b"], c.name_b)
            return self._base(
                "investigate_discrepancy", "ok",
                f"{f.title} (key {f.key}). Likely cause: {CAUSE_PLAIN[d['cause']]}. {d['cause_evidence']}",
                sources=[self._used(c.ta), self._used(c.tb)], findings=[f], root_causes=disc.root_causes([d]),
                definitions_applied=self._applied([t.term for t in terms]), questions=[question] if question else [],
                untrusted_content=self._scan_pair(c, d),
                data={"record_a": rec(c.ta, d["idx_a"]), "record_b": rec(c.tb, d["idx_b"]),
                      "system_of_record": sor, "related_guardrail_failures": rules,
                      "method": self.kn.community["methods"].get("discrepancy_investigation", {}).get("steps", [])},
                recommended_actions=[Action(action=ACTION_FOR_CAUSE[d["cause"]],
                                            owner=(terms[0].owner if terms and terms[0].owner else None))])
        return self._run("investigate_discrepancy", {"discrepancy_id": discrepancy_id, "source_a": source_a.model_dump(),
                                                     "source_b": source_b.model_dump()}, go)

    # ---------- 7. propose resolution ----------
    def propose_resolution(self, discrepancy_id: str, source_a: SourceRef, source_b: SourceRef) -> Result:
        def go() -> Result:
            c, d = self._find(discrepancy_id, source_a, source_b)
            f = disc.to_finding(c, d)
            terms = self.kn.terms_for_field(d["field"]) if d["field"] else []
            flags = self._scan_pair(c, d)
            q: List[str] = []
            if d["kind"] == "field_conflict":
                owner = next((t.owner for t in terms if t.owner), None) or f'the owner of "{d["field"]}"'
                sor, question = self._owner_of(c, d["field"])
                if not sor:
                    q.append(question + " Without a system of record, no value is proposed.")
                    proposal: Dict[str, Any] = {"discrepancy_id": d["id"], "type": "decide_owner", "options": [
                        {"keep": c.name_a, "value": d["values"].get(c.name_a)},
                        {"keep": c.name_b, "value": d["values"].get(c.name_b)}]}
                else:
                    (src, sname), (dst, dname, dst_idx) = ((c.ta, c.name_a), (c.tb, c.name_b, d["idx_b"])) \
                        if sor == c.ta.system else ((c.tb, c.name_b), (c.ta, c.name_a, d["idx_a"]))
                    proposal = {"discrepancy_id": d["id"], "type": "update_field", "system": dst.system,
                                "object": dst.object, "record": disc._meta(dst, dst_idx, "source_id"),
                                "field": d["field"], "from": d["values"].get(dname), "to": d["values"].get(sname),
                                "because": f"{src.system} is the system of record for {d['field']} "
                                           f"({', '.join(t.term + ' v' + str(t.version) for t in terms)})."}
                    if d["cause"] == "format_mismatch":
                        proposal["note"] = "The values differ only in formatting; standardising the format is enough."
            else:
                missing_in, there = (c.tb, c.name_a) if d["kind"] == "missing_in_b" else (c.ta, c.name_b)
                owner = f"the owner of {missing_in.object} records in {missing_in.system}"
                proposal = {"discrepancy_id": d["id"], "type": "review_missing_record", "exists_in": there,
                            "missing_in": missing_in.system, "key": d["key"],
                            "options": [f"create it in {missing_in.system}", "retire it where it exists",
                                        "fix the sync or entry process"]}
            if flags:
                proposal["warning"] = ("A value in these records matches an instruction pattern. Review the values by "
                                       "hand; do not apply this proposal automatically.")
            proposal.update({"executed": False, "approver": owner,
                             "how_to_apply": "Outside this server, by a person with write access, after approval."})
            label = d["field"] or "missing record"
            return self._base("propose_resolution", "needs_clarification" if q else "ok",
                              f"Proposal for {label} on {f.key}: {PROPOSAL_PLAIN[proposal['type']]}. Not executed.",
                              sources=[self._used(c.ta), self._used(c.tb)], findings=[f], questions=q,
                              untrusted_content=flags, definitions_applied=self._applied([t.term for t in terms]),
                              data={"proposal": proposal},
                              recommended_actions=[Action(action=ACTION_FOR_CAUSE[d["cause"]], owner=owner)],
                              approval=Approval(required=True, note=f"Proposal only; needs approval by {owner}. "
                                                                    + NOTHING_CHANGED))
        return self._run("propose_resolution", {"discrepancy_id": discrepancy_id, "source_a": source_a.model_dump(),
                                                "source_b": source_b.model_dump()}, go)

    # ---------- 8. draft workflow ----------
    def draft_workflow(self, wf: WorkflowInput) -> Result:
        def go() -> Result:
            spec, checks = workflows.draft(wf, self.kn, self.inst.connected())
            blocking = [c for c in checks if c.cause != "CONFLICT_NOTE"]  # notes are shown, never block
            return self._base("draft_workflow", "needs_clarification" if blocking else "ok",
                              f"Draft workflow '{spec.name}': {len(blocking)} issue(s) to resolve. "
                              "Draft only; not scheduled or activated.",
                              findings=checks, questions=[c.title for c in checks],
                              definitions_applied=self._applied(list(wf.terms)), data={"workflow": spec.model_dump()},
                              approval=Approval(required=True, note="Draft only; activation needs human approval and "
                                                                    "is not possible in v0.1. " + NOTHING_CHANGED))
        return self._run("draft_workflow", {"workflow": wf.model_dump()}, go)
