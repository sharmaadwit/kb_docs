#!/usr/bin/env python3
"""Offline accuracy eval for the KB answer skill (verbatim queries, no SuperAgent).

Subcommands:
  build     Freeze an eval set from the Langfuse trace cache:
              target  = real IDK queries, up to N per topic cluster
              control = queries that are already answered (regression guard)
  run       Run kb_answer from a given skill directory over the frozen set.
  compare   Diff two run files: IDK->answered gains and answered->IDK regressions.

Usage (from repo root, so kb/kb_chunks.jsonl resolves):
  python3 local/scripts/eval_kb_accuracy.py build
  python3 local/scripts/eval_kb_accuracy.py run --skill-dir <dir containing kb_answer.py> --tag baseline
  python3 local/scripts/eval_kb_accuracy.py compare local/reports/kb_eval/run_baseline.json local/reports/kb_eval/run_after.json

Notes:
  - Runs with context=None: no Langfuse telemetry, no DemoForge calls.
  - Network calls are blocked in-process so chunk loading falls back to the
    local kb/kb_chunks.jsonl immediately instead of waiting on timeouts.
  - The offline result is NOT a proxy for production. Production queries are
    SuperAgent-rewritten. Use this to catch regressions and measure skill-side
    changes, then confirm in production.
"""
import argparse
import collections
import json
import os
import random
import re
import sys
import time

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CACHE = os.path.join(REPO, "local", "cache", "langfuse_traces_cache.json")
OUT_DIR = os.path.join(REPO, "local", "reports", "kb_eval")
SET_PATH = os.path.join(OUT_DIR, "eval_set.json")
SEED = 11
PER_CLUSTER = 12
N_CONTROL = 40

CLUSTERS = {
    "Bot Studio API / database / variables": r"api node|api request|post request|database|webhook|request body|response|json|header|variable|save (the )?(user )?input|capture",
    "Journey Builder design / loops / patterns": r"journey|loop|flow builder|node",
    "WhatsApp templates / HSM": r"template|hsm|plantilla",
    "Account / WABA / registration setup": r"waba|register|registration|sign ?up|onboard|create app|account setup|app api|sender",
    "SMS / DLT / RCS / channel setup": r"\bsms\b|\bdlt\b|\brcs\b|sender id|tsp",
    "Pricing / billing / invoices": r"pric|billing|charg|invoice|factur|nota fiscal|recarga|wallet|cost|cobr|tarifa",
    "SSO / Azure AD / SAML / auth": r"\bsso\b|azure|saml|active directory|certificate|authentication|credential|api key|auth",
    "Integrations / CRM": r"crm|hubspot|salesforce|zoho|shopify|integrat|bloomreach",
    "Coexistence / Business App": r"coexist|business app",
    "Agent Assist / assignment / units": r"agent assist|assign|unidad|santana|inbox|chat management|transcript",
    "Campaigns / case studies / decks": r"campaign|seasonal|success stor|case stud|deck|ppt|customer research",
}
NOISE = r"who are you|quantum|demo of the product|show me a demo|unrelated|what is bizai|tell me a joke|weather"
IDK_RE = re.compile(r"^I don't know based", re.I)


def _load_traces():
    with open(CACHE, encoding="utf-8") as f:
        c = json.load(f)
    traces = c if isinstance(c, list) else c.get("traces", c)
    if isinstance(traces, dict):
        traces = list(traces.values())
    return traces


def _query(t):
    inp = t.get("input") or {}
    return (inp.get("query") if isinstance(inp, dict) else "") or ""


def _norm(s):
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


def cmd_build(_args):
    rnd = random.Random(SEED)
    traces = _load_traces()
    idk, ok = {}, {}
    for t in traces:
        q = _query(t)
        if not q:
            continue
        m = t.get("metadata") or {}
        if m.get("answered") is True:
            ok.setdefault(q.strip().lower(), q)
        elif m.get("answered") is False:
            idk.setdefault(_norm(q), q)
    clustered = collections.defaultdict(list)
    for q in idk.values():
        if re.search(NOISE, q, re.I):
            continue
        for name, pat in CLUSTERS.items():
            if re.search(pat, q, re.I):
                clustered[name].append(q)
                break
    rows = []
    for name in CLUSTERS:
        pool = sorted(clustered.get(name, []))
        for q in rnd.sample(pool, min(PER_CLUSTER, len(pool))):
            rows.append({"set": "target", "cluster": name, "query": q})
    control_pool = sorted(ok.values())
    for q in rnd.sample(control_pool, min(N_CONTROL, len(control_pool))):
        rows.append({"set": "control", "cluster": "control", "query": q})
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(SET_PATH, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    n_t = sum(1 for r in rows if r["set"] == "target")
    print(f"frozen eval set: target={n_t} control={len(rows) - n_t} -> {SET_PATH}")


def cmd_run(args):
    skill_dir = os.path.abspath(args.skill_dir)
    sys.path.insert(0, skill_dir)
    import requests as _rq  # noqa: E402

    def _offline(*a, **k):
        raise _rq.ConnectionError("offline eval harness")

    _rq.get = _offline
    _rq.post = _offline
    import kb_answer as A  # noqa: E402

    # Test-only: the skill no longer reads files (platform restriction). Feed it the
    # same local index the old fallback used, so the eval stays comparable.
    _index = os.path.join(os.getcwd(), "kb", "kb_chunks.jsonl")

    def _index_load_chunks(context):
        items = []
        with open(_index, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        items.append(obj)
        return items

    A._load_chunks = _index_load_chunks

    if os.path.dirname(os.path.abspath(A.__file__)) != skill_dir:
        raise SystemExit(f"imported kb_answer from {A.__file__}, expected {skill_dir}")

    # Instrumentation only (no change to skill behaviour): record what the
    # evidence selector returned and what the explicit-support gate decided.
    trace = {}

    def _rec_select(query, scored, intent, explicit_module):
        out = _orig_select(query, scored, intent, explicit_module)
        trace["module_detected"] = explicit_module
        trace["intent"] = intent
        trace["evidence"] = [
            {"source": e.get("source"), "heading": e.get("heading"), "score": round(float(e.get("score", 0)), 2)}
            for e in out[:4]
        ]
        top = scored[0] if scored else {}
        trace["top_scored_source"] = top.get("source")
        trace["top_scored_score"] = round(float(top.get("score", 0)), 2) if top else None
        return out

    def _rec_gate(query, intent, evidence, lines, entities=None, explicit_module="General"):
        res = _orig_gate(query, intent, evidence, lines, entities, explicit_module)
        trace["gate_passed"] = bool(res)
        trace["gate_top_overlap"] = round(A._query_overlap_score(query, evidence[0]), 2) if evidence else None
        return res

    _orig_select = A._select_evidence
    _orig_gate = A._has_explicit_support
    A._select_evidence = _rec_select
    A._has_explicit_support = _rec_gate

    with open(SET_PATH, encoding="utf-8") as f:
        ev = json.load(f)
    rows, t0 = [], time.time()
    for e in ev:
        trace.clear()
        try:
            r = A.kb_answer({"query": e["query"]}, context=None)
            ans = r.get("answer") or ""
            res = {
                "answered": not IDK_RE.search(ans.strip()),
                "answer_head": ans[:300],
                "cites": [c.get("source") if isinstance(c, dict) else str(c) for c in (r.get("citations") or [])][:3],
            }
        except Exception as ex:  # record and continue; an error counts as not answered
            res = {"answered": False, "answer_head": f"ERROR {ex}", "cites": []}
        rows.append({**e, **res, "trace": dict(trace)})
    out = os.path.join(OUT_DIR, f"run_{args.tag}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    tg = [r for r in rows if r["set"] == "target"]
    ct = [r for r in rows if r["set"] == "control"]
    a_t = sum(r["answered"] for r in tg)
    a_c = sum(r["answered"] for r in ct)
    print(f"[{args.tag}] target answered {a_t}/{len(tg)} = {a_t / max(len(tg), 1):.1%} | "
          f"control answered {a_c}/{len(ct)} = {a_c / max(len(ct), 1):.1%} | {time.time() - t0:.0f}s")
    print(f"wrote {out}")


def cmd_compare(args):
    with open(args.before, encoding="utf-8") as f:
        b = {r["query"]: r for r in json.load(f)}
    with open(args.after, encoding="utf-8") as f:
        a = {r["query"]: r for r in json.load(f)}
    gains = [q for q in a if q in b and a[q]["answered"] and not b[q]["answered"]]
    losses = [q for q in a if q in b and b[q]["answered"] and not a[q]["answered"]]
    print(f"IDK->answered: {len(gains)}   answered->IDK (regressions): {len(losses)}")
    for q in gains:
        print("  + " + q[:120])
    for q in losses:
        print("  - " + q[:120])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build")
    r = sub.add_parser("run")
    r.add_argument("--skill-dir", required=True)
    r.add_argument("--tag", required=True)
    c = sub.add_parser("compare")
    c.add_argument("before")
    c.add_argument("after")
    args = p.parse_args()
    {"build": cmd_build, "run": cmd_run, "compare": cmd_compare}[args.cmd](args)


if __name__ == "__main__":
    main()
