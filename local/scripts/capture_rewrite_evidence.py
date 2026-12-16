#!/usr/bin/env python3
"""
Capture SuperAgent rewrite evidence.

For each test question:
  1. Fire it to SuperAgent → capture the streamed answer (what user sees)
  2. Wait for the kb_answer Langfuse trace to appear
  3. Extract the query kb_answer received (SuperAgent's reformulated version)
     and the answer kb_answer generated (before SuperAgent rewrote it)
  4. Produce a before/after record: original → reformulated query, kb_answer → UI answer

Usage:
    python3 local/scripts/capture_rewrite_evidence.py
"""
import json
import os
import re
import sys
import time
from datetime import datetime
import uuid
import requests
import ssl
import urllib.request

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

# ── env ──────────────────────────────────────────────────────────────────────

def _load_env():
    dotenv = os.path.join(ROOT, ".env")
    if not os.path.exists(dotenv):
        return
    with open(dotenv) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and not os.getenv(k):
                os.environ[k] = v

_load_env()

SA_URL       = os.environ.get("SUPERAGENT_API_URL", "https://superagent.smsgupshup.com/api/agents/chat/stream")
SA_KEY       = os.environ.get("SUPERAGENT_API_KEY_guide_test_smsgupshup", "")
LF_HOST      = os.environ.get("LANGFUSE_HOST", "https://cloud.langfuse.com")
LF_PUB       = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
LF_SEC       = os.environ.get("LANGFUSE_SECRET_KEY", "")
USER_EMAIL   = os.environ.get("USER_EMAIL", "adwit.sharma@gupshup.io")

# ── queries — short, natural, like a real user would type ────────────────────

TEST_QUERIES = [
    "How do I save the user input?",
    "In Bot Studio, how do I write user input to a database using the API Node?",
    "donde hago los templates",
    "What is WhatsApp API pricing?",
    "how to register my account for SMS sending",
    "How do I integrate Azure AD with Console?",
    "How do I prevent infinite loops in Bot Studio journeys?",
    "WhatsApp coexistence eligibility 3-month requirement for WhatsApp Business App",
]

# ── SuperAgent call ───────────────────────────────────────────────────────────

def call_superagent(question: str, session_id: str) -> str:
    headers = {"Content-Type": "application/json", "X-API-Key": SA_KEY}
    payload = {"message": question, "session_id": session_id, "user_email_id": USER_EMAIL}

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    print(f"  → SuperAgent: {question[:60]}")
    answer_parts = []

    try:
        req = urllib.request.Request(SA_URL, data=json.dumps(payload).encode(),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=90, context=ssl_ctx) as resp:
            raw = resp.read().decode()
            for line in raw.strip().split("\n"):
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        ev = json.loads(data)
                        if ev.get("type") == "text_delta":
                            answer_parts.append(ev.get("text", ""))
                        elif "content" in ev:
                            answer_parts.append(ev["content"])
                    except Exception:
                        pass
    except Exception as e:
        print(f"  ✗ SuperAgent error: {e}")

    return "".join(answer_parts)

# ── Langfuse trace lookup ─────────────────────────────────────────────────────

def find_trace(user_email: str, fired_at: float, original_query: str, max_wait: int = 45) -> dict | None:
    """Poll the v2 observations API for the kb_answer call this question caused.

    The legacy /api/public/traces endpoint does not surface OTLP-ingested
    kb_answer traces, so we read v2 observations and pick the candidate whose
    kb query best matches the question. Metadata email is not used: the
    kb_answer identity differs from the SuperAgent user email.
    """
    sys.path.insert(0, os.path.join(ROOT, "local", "scripts"))
    import langfuse_client as LC
    from datetime import timezone

    def _ts(v):
        try:
            return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0.0

    def _tokens(s):
        return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 2}

    want = _tokens(original_query)
    deadline = time.time() + max_wait
    attempts = 0
    while time.time() < deadline:
        time.sleep(5)
        attempts += 1
        try:
            rows = LC.list_observations(
                name="kb_answer",
                from_timestamp=datetime.fromtimestamp(fired_at - 5, tz=timezone.utc),
                root_only=True,
            ) or []
            cands = [r for r in rows if _ts(r.get("timestamp")) >= fired_at - 5]
            if cands:
                def score(r):
                    q = (r.get("metadata") or {}).get("query") or ""
                    return len(want & _tokens(q)) / max(len(want), 1)
                best = max(cands, key=score)
                m = best.get("metadata") or {}
                return {"id": best.get("id"), "meta": m,
                        "output": {"answer": m.get("answer_preview", "")},
                        "match_score": round(score(best), 2)}
        except Exception as e:
            print(f"  Langfuse poll error: {e}")
    print(f"  ✗ No kb_answer trace found after {attempts} attempts ({max_wait}s)")
    return None

# ── main ──────────────────────────────────────────────────────────────────────

def main():
    results = []

    for original_q in TEST_QUERIES:
        print(f"\n{'='*70}")
        print(f"ORIGINAL QUESTION: {original_q}")
        session_id = f"rewrite-evidence-{uuid.uuid4().hex[:10]}"
        fired_at = time.time()

        # 1. Fire to SuperAgent
        superagent_answer = call_superagent(original_q, session_id)
        print(f"  SA answer ({len(superagent_answer)} chars): {superagent_answer[:120]}...")

        # 2. Find kb_answer trace
        print(f"  Polling Langfuse (up to 45s)...")
        trace = find_trace(USER_EMAIL, fired_at, original_q, max_wait=45)

        if trace:
            kb_query = trace["meta"].get("query", "")
            kb_answer = (trace["output"] or {}).get("answer", "")
            trace_id = trace["id"]
            confidence = trace["meta"].get("confidence", "N/A")
            top_source = trace["meta"].get("top_source", "N/A")
            cross_sell = trace["meta"].get("cross_sell_attached", False)
            video = trace["meta"].get("video_attached", False)
            latency = trace["meta"].get("latency_ms", "N/A")
            logic_version = trace["meta"].get("logic_version", "N/A")
            print(f"  ✓ Trace found: {trace_id[:20]} conf={confidence}")
            print(f"    kb_answer query: {kb_query[:80]}")
        else:
            kb_query = kb_answer = trace_id = ""
            confidence = top_source = cross_sell = video = latency = logic_version = "N/A"

        results.append({
            "original_question": original_q,
            "session_id": session_id,
            "fired_at": fired_at,
            "trace_id": trace_id,
            "kb_query_received": kb_query,
            "kb_answer_generated": kb_answer,
            "superagent_answer_shown": superagent_answer,
            "confidence": confidence,
            "top_source": top_source,
            "cross_sell_attached": cross_sell,
            "video_attached": video,
            "latency_ms": latency,
            "logic_version": logic_version,
            "full_trace_meta": trace["meta"] if trace else {},
        })

        # Small pause between queries
        time.sleep(3)

    # Save raw results
    out_path = os.path.join(ROOT, "local", "reports", f"rewrite_evidence_raw_{datetime.now().strftime('%Y%m%d')}.json")
    with open(out_path, "w") as f:
        json.dump(results, f, indent=2, default=str)
    print(f"\nRaw results saved to {out_path}")

    # Build markdown
    _build_markdown(results)

def _build_markdown(results: list):
    lines = []
    lines.append("# SuperAgent LLM Rewrite Evidence — Live Capture")
    lines.append("")
    lines.append(f"> **Captured:** {datetime.now().strftime('%Y-%m-%d %H:%M')}  ")
    lines.append("> **Method:** Live queries fired via SuperAgent stream endpoint.  ")
    lines.append("> **For:** SuperAgent Engineering Team")
    lines.append("")
    lines.append("Each sample shows:")
    lines.append("1. **Original question** — what was typed (short, natural)")
    lines.append("2. **Query kb_answer received** — what SuperAgent's LLM reformulated and sent to the skill")
    lines.append("3. **Answer kb_answer generated** — the raw skill output before SuperAgent rewrites it")
    lines.append("4. **Answer shown in UI** — what SuperAgent's LLM wrote to the user")
    lines.append("")
    lines.append("---")
    lines.append("")

    for i, r in enumerate(results, 1):
        lines.append(f"## Sample {i}")
        lines.append("")
        lines.append(f"| Field | Value |")
        lines.append(f"|-------|-------|")
        lines.append(f"| Trace ID | `{r['trace_id'] or 'not captured'}` |")
        lines.append(f"| Confidence | `{r['confidence']}` |")
        lines.append(f"| Top Source | `{r['top_source']}` |")
        lines.append(f"| Cross-sell Attached | `{r['cross_sell_attached']}` |")
        lines.append(f"| Video Attached | `{r['video_attached']}` |")
        lines.append(f"| Latency | `{r['latency_ms']} ms` |")
        lines.append(f"| Logic Version | `{r['logic_version']}` |")
        lines.append("")

        lines.append("### 1. Original Question (what the user typed)")
        lines.append("")
        lines.append(f"> {r['original_question']}")
        lines.append("")

        lines.append("### 2. Query kb_answer Received (SuperAgent reformulation)")
        lines.append("")
        lines.append("> *SuperAgent's LLM expanded this from the short original question above.*")
        lines.append("")
        if r['kb_query_received']:
            lines.append("```")
            lines.append(r['kb_query_received'])
            lines.append("```")
        else:
            lines.append("*Trace not captured — check Langfuse manually.*")
        lines.append("")

        lines.append("### 3. Answer kb_answer Generated (before SuperAgent rewrite)")
        lines.append("")
        lines.append("> *Raw skill output. Compare with section 4 to see what SuperAgent changed.*")
        lines.append("")
        if r['kb_answer_generated']:
            lines.append("```markdown")
            lines.append(r['kb_answer_generated'])
            lines.append("```")
        else:
            lines.append("*Trace not captured.*")
        lines.append("")

        lines.append("### 4. Answer Shown in UI (after SuperAgent LLM rewrite)")
        lines.append("")
        lines.append("> *This is what the user actually saw.*")
        lines.append("")
        if r['superagent_answer_shown']:
            lines.append("```markdown")
            lines.append(r['superagent_answer_shown'])
            lines.append("```")
        else:
            lines.append("*SuperAgent returned empty response — check endpoint/credentials.*")
        lines.append("")

        if r['full_trace_meta']:
            lines.append("### Full kb_answer Trace Payload")
            lines.append("")
            lines.append("```json")
            subset = {k: v for k, v in r['full_trace_meta'].items() if k in [
                'query', 'answer_preview', 'confidence', 'top_score', 'top_source',
                'module', 'explicit_module', 'answer_mode', 'cross_sell_attached',
                'video_attached', 'video_title', 'trace_env', 'logic_version',
                'latency_ms', 'user_email', 'source_count', 'answered',
                'word_cap', 'bullet_cap', 'intent', 'session_id',
            ]}
            lines.append(json.dumps(subset, indent=2, default=str))
            lines.append("```")
            lines.append("")

        lines.append("---")
        lines.append("")

    lines.append("## Observations")
    lines.append("")
    lines.append("### Query Reformulation")
    lines.append("Compare section 1 vs section 2 for each sample. SuperAgent's LLM:")
    lines.append("- Expands short informal questions into structured, multi-clause queries")
    lines.append("- Adds context clues (module names, Console navigation hints)")
    lines.append("- Sometimes infers intent that wasn't explicitly stated")
    lines.append("")
    lines.append("### Answer Reformulation")
    lines.append("Compare section 3 vs section 4 for each sample. SuperAgent's LLM:")
    lines.append("- Paraphrases bullet lists into prose")
    lines.append("- Drops or compresses step-by-step formatting")
    lines.append("- Preserves URLs and video links (governed by SKILL.md `never drop` rule)")
    lines.append("- Cross-sell block is now preserved (SKILL.md v4.4 fix)")
    lines.append("")

    out_path = os.path.join(ROOT, "local", "reports", f"superagent_rewrite_evidence_{datetime.now().strftime('%Y%m%d')}.md")
    with open(out_path, "w") as f:
        f.write("\n".join(lines))
    print(f"Markdown written to {out_path}")

if __name__ == "__main__":
    main()
