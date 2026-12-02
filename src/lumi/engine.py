"""Lumi runtime (layer 3): the eight v0.1 operations, independent of any MCP SDK
or AI client. Every operation returns a `Result`, writes one audit line and
never writes to a source system.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from gohvio_core.dictionary import core as dict_core
from gohvio_core.guardrails.rules_engine import RulesEngine
from gohvio_connectors.base import ConnectorError

from . import audit, discrepancies as disc, metrics, workflows
from .contracts import (Action, Approval, Certainty, DefinitionApplied, ErrorInfo, Finding, Period, Result,
                        SourceRef, SourceUsed, Versions, WorkflowInput)
from .instance import Instance, InstanceError
from .knowledge import Knowledge, KnowledgeError, load as load_knowledge
from .safety import SAFETY_RULES, clip, scan_untrusted

VERSION = "0.1.0"
_CORE_COMMIT_FILE = Path(__file__).resolve().parent.parent / "gohvio_core" / "SOURCE_COMMIT"

ACTION_FOR_CAUSE = {
    "missing_in_source": "Decide whether the record should exist in both systems, and fix the sync or entry process.",
    "format_mismatch": "Agree one format for this field and standardise it at entry.",
    "duplicate_key": "Merge or retire the duplicate records before reconciling this one.",
    "stale_value": "Confirm the newer value with its owner; check the sync direction for this field.",
    "definition_mismatch": "Map the field to the business definition in both systems.",
    "genuine_conflict": "Ask the field's owner which value is right, then correct the other system.",
}


class LumiEngine:
    def __init__(self, home: Path, connector_factory: Optional[Callable[[str], Any]] = None):
        self.inst = Instance(home, connector_factory)
        self.kn: Knowledge = load_knowledge(self.inst.home)

    def reload(self) -> None:
        self.kn = load_knowledge(self.inst.home)

    # ---------- plumbing ----------
    def versions(self, terms: Optional[Dict[str, int]] = None) -> Versions:
        core = _CORE_COMMIT_FILE.read_text().strip()[:12] if _CORE_COMMIT_FILE.exists() else "unknown"
        return Versions(lumi_mcp=VERSION, community=self.kn.community["release"], core_commit=core,
                        business_rules=f"v{self.kn.definitions.version}/{self.kn.guardrails.version}#{self.kn.fingerprint}",
                        terms=terms or {})

    def _run(self, tool: str, args: Dict[str, Any], fn: Callable[[], Result]) -> Result:
        t0 = time.monotonic()
        try:
            res = fn()
        except (ConnectorError, metrics.MetricError) as e:
            res = self._error(tool, e.code, e.message, e.next_step)
        except (KnowledgeError, InstanceError) as e:
            res = self._error(tool, "CONFIG", e.message, e.next_step)
        if res.versions is None:
            res.versions = self.versions()
        res.audit_id = audit.write(self.inst.home, tool, args, res.model_dump(mode="json"),
                                   int((time.monotonic() - t0) * 1000))
        return res

    def _error(self, tool: str, code: str, message: str, next_step: str = "") -> Result:
        return Result(status="error", tool=tool, tenant=self.inst.tenant, summary=message,
                      error=ErrorInfo(code=code, message=message, next_step=next_step),
                      approval=Approval(required=False, note="Nothing was changed in any system."))

    def _base(self, tool: str, status: str, summary: str, **kw: Any) -> Result:
        return Result(status=status, tool=tool, tenant=self.inst.tenant, summary=summary, **kw)

    @staticmethod
    def _used(t: Any) -> SourceUsed:
        return SourceUsed(name=t.name, system=t.system, object=t.object, records=int(len(t.frame)),
                          pulled_at=t.pulled_at, notes=list(t.notes))

    def _applied(self, names: List[str]) -> List[DefinitionApplied]:
        out = []
        for n in names:
            r = self.kn.term(n)
            if r:
                out.append(DefinitionApplied(term=r.term.term, version=r.term.version, status=r.term.status,
                                             layer=r.layer))
        return out

    # ---------- 1. business context ----------
    def get_business_context(self, topic: Optional[str] = None) -> Result:
        def go() -> Result:
            terms = [t for t in self.kn.definitions.terms
                     if not topic or dict_core.mentions(t.term, topic) or dict_core.mentions(t.definition, topic)
                     or dict_core.term_key(topic) == dict_core.term_key(t.term)]
            rules = [r for r in self.kn.guardrails.rules
                     if not topic or dict_core.mentions(f"{r.name} {r.description} {r.term or ''}", topic)]
            methods = {k: {"title": m["title"], "summary": m["summary"], "version": m["version"]}
                       for k, m in self.kn.community["methods"].items()}
            data = {
                "precedence": ["core safety rules (cannot be overridden)", "business definitions and guardrails",
                               "approved community methods and starter playbooks"],
                "safety_rules": SAFETY_RULES,
                "definitions": [t.model_dump(exclude_defaults=True) for t in terms],
                "guardrails": [r.model_dump(exclude_none=True) for r in rules],
                "business_playbooks": sorted(self.kn.playbooks),
                "community_methods": methods,
                "starter_playbooks": sorted(self.kn.community["playbooks"]),
            }
            q = self.kn.conflicts()
            n = len(terms)
            return self._base("get_business_context", "ok" if (terms or rules or not topic) else "no_data",
                              f"{n} business definition(s) and {len(rules)} guardrail(s)"
                              + (f" about '{topic}'" if topic else "") + (f"; {len(q)} open question(s)." if q else "."),
                              definitions_applied=self._applied([t.term for t in terms]), data=data, questions=q,
                              approval=Approval(required=False, note="Read only."))
        return self._run("get_business_context", {"topic": topic}, go)

    # ---------- 2. data dictionary ----------
    def get_data_dictionary(self, term: Optional[str] = None) -> Result:
        def go() -> Result:
            if term:
                r = self.kn.term(term)
                if not r:
                    return self._base("get_data_dictionary", "no_data",
                                      f'"{term}" is not defined by this business or the community defaults.',
                                      questions=[f'How does your business define "{term}"? Add it to definitions.yaml.'],
                                      approval=Approval(required=False, note="Read only."))
                entries = [{"layer": r.layer, **r.term.model_dump(exclude_defaults=True)}]
            else:
                biz = {dict_core.term_key(t.term) for t in self.kn.definitions.terms}
                entries = [{"layer": "business", **t.model_dump(exclude_defaults=True)} for t in self.kn.definitions.terms]
                entries += [{"layer": "community_default", **t.model_dump(exclude_defaults=True)}
                            for k, t in sorted(self.kn.community["default_terms"].items()) if k not in biz]
            return self._base("get_data_dictionary", "ok", f"{len(entries)} term(s).",
                              definitions_applied=self._applied([e["term"] for e in entries]),
                              data={"terms": entries}, questions=self.kn.conflicts(),
                              approval=Approval(required=False, note="Read only."))
        return self._run("get_data_dictionary", {"term": term}, go)

    # ---------- 3. connected sources ----------
    def get_connected_sources(self) -> Result:
        def go() -> Result:
            c = self.inst.connected()
            ready = [x["system"] for x in c if x.get("credential_found")]
            return self._base("get_connected_sources", "ok",
                              f"CRM connections ready: {', '.join(ready) or 'none'}. Files and handed-in records "
                              "are always available.", data={"sources": c},
                              approval=Approval(required=False, note="Read only."))
        return self._run("get_connected_sources", {}, go)

    # ---------- 4. identify discrepancies ----------
    def identify_discrepancies(self, source_a: SourceRef, source_b: SourceRef, offset: int = 0) -> Result:
        def go() -> Result:
            ta, tb = self.inst.load(source_a), self.inst.load(source_b)
            c = disc.compare(self.kn, source_a, source_b, ta, tb)
            flags = scan_untrusted(ta.frame, ta.name) + scan_untrusted(tb.frame, tb.name)
            page = c.items[offset:offset + disc.RESULT_CAP]
            status = "ok" if c.pair.get("key") else "no_data"
            q = [] if c.pair.get("key") else ["Which field identifies the same record in both systems?"]
            not_covered = [f"{x['field']}: {x['reason']}" for x in c.pair.get("fields_skipped", [])]
            if c.pair.get("too_large"):
                status, not_covered = "partial", not_covered + [c.pair["too_large_reason"]]
            return self._base(
                "identify_discrepancies", status, disc.summary(c), sources=[self._used(ta), self._used(tb)],
                findings=[disc.to_finding(c, d) for d in page], root_causes=disc.root_causes(c.items),
                certainty=Certainty(key=c.pair.get("key"), matched_records=c.pair.get("matched"), not_covered=not_covered),
                truncated=len(c.items) > offset + len(page), questions=q, untrusted_content=flags,
                data={"total_discrepancies": len(c.items), "offset": offset,
                      "repeated_keys": {ta.name: c.pair.get("repeats_a"), tb.name: c.pair.get("repeats_b")},
                      "fields_compared": c.pair.get("fields_compared"),
                      "money_gaps": [{"field": m["field"], "gap": m["dollar_gap"]}
                                     for m in c.pair.get("field_mismatches", []) if m.get("is_money")]},
                recommended_actions=[Action(action="Investigate the largest root cause first with investigate_discrepancy.",
                                            requires_approval=False)] if c.items else [],
                approval=Approval(required=False, note="Read only. Nothing was changed in any system."))
        return self._run("identify_discrepancies", {"source_a": source_a.model_dump(), "source_b": source_b.model_dump(),
                                                    "offset": offset}, go)

    # ---------- 5. reconcile metrics ----------
    def reconcile_metrics(self, term: str, sources: List[SourceRef], period: Optional[Period] = None) -> Result:
        def go() -> Result:
            r = self.kn.term(term)
            if r is None or r.layer != "business":
                return self._base("reconcile_metrics", "needs_clarification",
                                  f'This business has not defined "{term}", so it cannot be reconciled.',
                                  questions=[f'How does your business define "{term}"? Add it, with a compute block, '
                                             "to definitions.yaml."],
                                  definitions_applied=self._applied([term]),
                                  approval=Approval(required=False, note="Read only."))
            t = r.term
            if t.status != "active" or t.compute is None:
                why = "is not approved" if t.status != "active" else "has no compute block"
                return self._base("reconcile_metrics", "needs_clarification", f'"{t.term}" {why}; nothing was guessed.',
                                  questions=[f'Approve "{t.term}" and give it a compute block (object, aggregate, '
                                             "measure, filters, date_field)."], definitions_applied=self._applied([term]),
                                  approval=Approval(required=False, note="Read only."))
            if any(s.object != t.compute.object for s in sources):
                return self._error("reconcile_metrics", "INVALID_INPUT",
                                   f'"{t.term}" is computed on {t.compute.object} records; pass {t.compute.object} sources.')
            tables = [self.inst.load(s) for s in sources]
            calcs, notes, subs = [], [], []
            for tb in tables:
                calc, n, sub = metrics.compute(tb, t.compute, period, t.term)
                calcs.append(calc); notes += n; subs.append(sub)
            findings: List[Finding] = []
            causes = []
            gap = None
            if len(calcs) >= 2 and None not in (calcs[0].value, calcs[1].value):
                gap = round(calcs[1].value - calcs[0].value, 2)
                if len(subs[0].frame) and len(subs[1].frame):
                    c = disc.compare(self.kn, sources[0], sources[1], subs[0], subs[1])
                    findings = [disc.to_finding(c, d) for d in c.items
                                if d["kind"] != "field_conflict" or d["field"] == t.compute.measure][:disc.RESULT_CAP]
                    causes = disc.root_causes([d for d in c.items if d["kind"] != "field_conflict"
                                               or d["field"] == t.compute.measure])
            summary = "; ".join(f"{c.source}: {c.value:,.2f} from {c.records} records" for c in calcs)
            if gap is not None:
                summary += f". Gap {gap:+,.2f} ({calcs[1].source} minus {calcs[0].source})."
            return self._base("reconcile_metrics", "partial" if notes else "ok", f'{t.term} ({metrics.describe(t.compute)}): '
                              + summary, sources=[self._used(x) for x in tables], period=period,
                              definitions_applied=self._applied([term]), calculations=calcs, findings=findings,
                              root_causes=causes, certainty=Certainty(not_covered=notes), data={"gap": gap},
                              versions=self.versions({t.term: t.version}),
                              approval=Approval(required=False, note="Read only."))
        return self._run("reconcile_metrics", {"term": term, "sources": [s.model_dump() for s in sources],
                                               "period": period.model_dump() if period else None}, go)

    # ---------- 6. investigate ----------
    def _find(self, discrepancy_id: str, a: SourceRef, b: SourceRef):
        ta, tb = self.inst.load(a), self.inst.load(b)
        c = disc.compare(self.kn, a, b, ta, tb)
        hit = next((d for d in c.items if d["id"] == discrepancy_id), None)
        if hit is None:
            raise ConnectorError("NOT_FOUND", f"No discrepancy {discrepancy_id} between these sources now.",
                                 "Run identify_discrepancies again: the data may have changed or been fixed.")
        return c, hit

    def _related_rules(self, t: Any, idx: Any) -> List[Dict[str, Any]]:
        if idx is None:
            return []
        out = []
        for rule in self.kn.rules_for(t.object):
            eng = RulesEngine()
            dq = eng.add_rule_from_dict(rule.model_dump(exclude_none=True, exclude={"object", "term"}))
            res = eng.execute_rule(t.frame.loc[[idx]], dq)
            if res.get("evaluated", True) and not res.get("passed", True):
                out.append({"rule_id": rule.rule_id, "name": rule.name, "source": t.name})
        return out

    def investigate_discrepancy(self, discrepancy_id: str, source_a: SourceRef, source_b: SourceRef) -> Result:
        def go() -> Result:
            c, d = self._find(discrepancy_id, source_a, source_b)
            f = disc.to_finding(c, d)
            rec = lambda t, i: None if i is None else {k: clip(v) for k, v in t.frame.loc[i].items()
                                                       if v is not None and str(v) != "nan"}
            terms = self.kn.terms_for_field(d["field"]) if d["field"] else []
            sor = self.kn.system_of_record(d["field"]) if d["field"] else None
            q = []
            if d["field"] and not sor:
                q.append(f'Which system owns "{d["field"]}": {c.ta.system} or {c.tb.system}? Add system_of_record to '
                         "its definition.")
            rules = self._related_rules(c.ta, d["idx_a"]) + self._related_rules(c.tb, d["idx_b"])
            return self._base(
                "investigate_discrepancy", "ok", f"{f.title} (key {f.key}). Likely cause: {d['cause']}. {d['cause_evidence']}",
                sources=[self._used(c.ta), self._used(c.tb)], findings=[f],
                root_causes=disc.root_causes([d]), definitions_applied=self._applied([t.term for t in terms]),
                questions=q, untrusted_content=scan_untrusted(c.ta.frame.loc[[d["idx_a"]]] if d["idx_a"] is not None
                                                              else c.ta.frame.iloc[0:0], c.ta.name),
                data={"record_a": rec(c.ta, d["idx_a"]), "record_b": rec(c.tb, d["idx_b"]),
                      "system_of_record": sor, "related_guardrail_failures": rules,
                      "method": self.kn.community["methods"].get("discrepancy_investigation", {}).get("steps", [])},
                recommended_actions=[Action(action=ACTION_FOR_CAUSE[d["cause"]],
                                            owner=(terms[0].owner if terms and terms[0].owner else None))],
                approval=Approval(required=False, note="Read only. Nothing was changed in any system."))
        return self._run("investigate_discrepancy", {"discrepancy_id": discrepancy_id, "source_a": source_a.model_dump(),
                                                     "source_b": source_b.model_dump()}, go)

    # ---------- 7. propose resolution ----------
    def propose_resolution(self, discrepancy_id: str, source_a: SourceRef, source_b: SourceRef) -> Result:
        def go() -> Result:
            c, d = self._find(discrepancy_id, source_a, source_b)
            f = disc.to_finding(c, d)
            terms = self.kn.terms_for_field(d["field"]) if d["field"] else []
            owner = next((t.owner for t in terms if t.owner), None) or "the business owner of this field"
            q: List[str] = []
            if d["kind"] == "field_conflict":
                sor = self.kn.system_of_record(d["field"])
                if not sor or sor not in (c.ta.system, c.tb.system):
                    q.append(f'Which system owns "{d["field"]}"? Without a system of record, no value is proposed.')
                    proposal = {"discrepancy_id": d["id"], "type": "decide_owner", "options": [
                        {"keep": c.ta.name, "value": d["values"].get(c.ta.name)},
                        {"keep": c.tb.name, "value": d["values"].get(c.tb.name)}]}
                else:
                    src, dst = (c.ta, c.tb) if sor == c.ta.system else (c.tb, c.ta)
                    dst_idx = d["idx_b"] if dst is c.tb else d["idx_a"]
                    proposal = {"discrepancy_id": d["id"], "type": "update_field", "system": dst.system,
                                "object": dst.object, "record": disc._meta(dst, dst_idx, "source_id"),
                                "field": d["field"], "from": d["values"].get(dst.name), "to": d["values"].get(src.name),
                                "because": f"{src.system} is the system of record for {d['field']} "
                                           f"({', '.join(t.term + ' v' + str(t.version) for t in terms)})."}
                    if d["cause"] == "format_mismatch":
                        proposal["note"] = "Values differ only in format; standardising the format is enough."
            else:
                missing_in = c.tb if d["kind"] == "missing_in_b" else c.ta
                proposal = {"discrepancy_id": d["id"], "type": "review_missing_record", "missing_in": missing_in.name,
                            "key": d["key"], "options": ["create it in " + missing_in.system,
                                                         "retire it where it exists", "fix the sync rule"]}
            proposal.update({"executed": False, "approver": owner,
                             "how_to_apply": "Outside this server, by a person with write access, after approval."})
            return self._base("propose_resolution", "needs_clarification" if q else "ok",
                              f"Proposal for {f.title} (key {f.key}): {proposal['type']}. Not executed.",
                              sources=[self._used(c.ta), self._used(c.tb)], findings=[f], questions=q,
                              definitions_applied=self._applied([t.term for t in terms]), data={"proposal": proposal},
                              recommended_actions=[Action(action=ACTION_FOR_CAUSE[d["cause"]], owner=owner)],
                              approval=Approval(required=True,
                                                note=f"Proposal only. Requires approval by {owner}. Nothing was changed."))
        return self._run("propose_resolution", {"discrepancy_id": discrepancy_id, "source_a": source_a.model_dump(),
                                                "source_b": source_b.model_dump()}, go)

    # ---------- 8. draft workflow ----------
    def draft_workflow(self, wf: WorkflowInput) -> Result:
        def go() -> Result:
            spec, checks = workflows.draft(wf, self.kn, self.inst.connected())
            return self._base("draft_workflow", "needs_clarification" if checks else "ok",
                              f"Draft workflow '{spec.name}' ({wf.kind}): {len(checks)} validation issue(s). "
                              "Draft only; not scheduled or activated.",
                              findings=checks, questions=[c.title for c in checks],
                              definitions_applied=self._applied(list(wf.terms)), data={"workflow": spec.model_dump()},
                              approval=Approval(required=True, note="Draft only. Activation needs human approval "
                                                                    "and is not possible in v0.1."))
        return self._run("draft_workflow", {"workflow": wf.model_dump()}, go)
