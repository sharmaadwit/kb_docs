import json
import re
import time
import uuid
import base64
import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from urllib.parse import urlencode, quote as _kb_quote

# --- Consulting-Tone Configuration ---
# Toggle these values directly to enable/disable the pilot.
# Change values here instead of managing env vars in deployment.
CONSULTING_TONE_CONFIG = {
    "enabled": True,  # Set to False to disable consulting-tone entirely
    # Module allowlist, mapping each gated module to its own traffic_pct
    # (percent of eligible traffic for that module routed into consulting
    # mode). CONSULTING MODE IS NOW THE DEFAULT (2026-08-27).
    # All production modules at 100% based on validation:
    # - Answer rate: +10.4 pp improvement (61.8% → 72.2%)
    # - Multi-turn engagement: +34x (0.6% → 20.6%)
    # - All-success decomposition: +10 pp (40% → 50%)
    "modules": {
        "RCS": 100,  # Phase 1 - fully validated, 50 -> 75 -> 100 -> ✅ DEFAULT
        "Bot Studio": 100,  # Phase 1 - fully validated, 50 -> 75 -> 100 -> ✅ DEFAULT
        "Campaign Manager": 100,  # Phase 2 - best accuracy (IDK 15.5%/5.8%), 50 -> 100 -> ✅ DEFAULT
        "Agent Assist": 100,  # Phase 2 - stable 71-73% answer rate, 50 -> 75 -> 100 -> ✅ DEFAULT
        "Channels": 100,  # Phase 2 - consistent 67.8%-75.8%, 50 -> 75 -> 100 -> ✅ DEFAULT
        "WhatsApp": 100,  # Phase 2 - highest volume (495 queries), 50 -> 75 -> 100 -> ✅ DEFAULT
        "BizAI": 100,  # Internal-only docs, 50 -> 100 -> ✅ DEFAULT
        "Integrations": 100,  # Phase 2 - KB fixes validated (2026-08-23), 50 -> 75 -> 100 -> ✅ DEFAULT
        # Shopify/MoEngage/CleverTap retrieval gaps fixed. 55-65% answer rate.
        "AI Admin": 100,  # Phase 2 - promoted to 100% (2026-09-14).
        # Scope decision resolved: treat same as other modules.
        # 75% -> 100% -> ✅ DEFAULT
    },
    "force_mode": None,  # Set to "consulting" or "standard" to force all traffic into one mode (testing only)
}


# --- BEGIN consolidated video/storage/analytics helpers (self-contained) ---
class _NoopLogger:
    """Sandbox forbids importing `logging`; preserve logger.* call sites as no-ops."""

    def __getattr__(self, _name):
        def _noop(*_args, **_kwargs):
            return None

        return _noop


logger = _NoopLogger()


# --- Inline provider-agnostic git storage (GitHub/GitLab) ---
# Self-contained: the skill sandbox forbids importing sibling modules.
# Known context fields, read by direct attribute access (no dynamic getattr).
# A missing attribute yields None, matching the previous optional-read behaviour.
_CTX_ACCESSORS = {
    "user_email": lambda c: c.user_email,
    "userEmail": lambda c: c.userEmail,
    "user_email_id": lambda c: c.user_email_id,
    "userEmailId": lambda c: c.userEmailId,
    "email": lambda c: c.email,
    "user_name": lambda c: c.user_name,
    "user_id": lambda c: c.user_id,
    "session_id": lambda c: c.session_id,
    "sessionId": lambda c: c.sessionId,
    "executing_user_id": lambda c: c.executing_user_id,
    "executingUserId": lambda c: c.executingUserId,
    "org_id": lambda c: c.org_id,
    "project_id": lambda c: c.project_id,
    "tenant_id": lambda c: c.tenant_id,
    "phone_number": lambda c: c.phone_number,
    "secrets": lambda c: c.secrets,
    "get_secret": lambda c: c.get_secret,
    "turn_number": lambda c: c.turn_number,
    "conversation_turn_number": lambda c: c.conversation_turn_number,
    "turn_index": lambda c: c.turn_index,
    "turn": lambda c: c.turn,
}


def _ctx_get(context, name):
    if context is None:
        return None
    accessor = _CTX_ACCESSORS.get(name)
    if accessor is None:
        return None
    try:
        return accessor(context)
    except Exception:
        return None


def _kb_secret(context, name):
    if context is None:
        return None
    try:
        v = context.get_secret(name)
    except Exception:
        return None
    if v is None:
        return None
    t = str(v).strip()
    return t or None


def _kb_cfg(context):
    provider = (_kb_secret(context, "KB_GIT_PROVIDER") or "github").strip().lower()
    if provider not in ("github", "gitlab"):
        provider = "github"
    kb_repo = _kb_secret(context, "KB_REPO")
    owner = repo = project = ""
    if provider == "github":
        if kb_repo and "/" in kb_repo:
            owner, repo = kb_repo.split("/", 1)
        else:
            owner = _kb_secret(context, "GITHUB_OWNER") or ""
            repo = _kb_secret(context, "GITHUB_REPO") or ""
        project = ("%s/%s" % (owner, repo)) if owner and repo else ""
    else:
        project = kb_repo or ""
    branch = _kb_secret(context, "KB_BRANCH") or _kb_secret(context, "GITHUB_BRANCH") or "main"
    token = _kb_secret(context, "KB_TOKEN") or _kb_secret(context, "GITHUB_TOKEN") or ""
    host = (_kb_secret(context, "KB_GITLAB_HOST") or "https://gitlab.com").rstrip("/")
    return {"provider": provider, "owner": owner, "repo": repo,
            "project": project, "branch": branch, "token": token, "host": host}


def _kb_gl_proj(project):
    return project if project.isdigit() else _kb_quote(project, safe="")


def _kb_read_text(path, context):
    cfg = _kb_cfg(context)
    if cfg["provider"] == "github":
        url = "https://raw.githubusercontent.com/%s/%s/%s/%s" % (
            cfg["owner"], cfg["repo"], cfg["branch"], path)
        headers = {"Accept": "application/vnd.github+json"}
        if cfg["token"]:
            headers["Authorization"] = "Bearer " + cfg["token"]
    else:
        url = "%s/api/v4/projects/%s/repository/files/%s/raw?ref=%s" % (
            cfg["host"], _kb_gl_proj(cfg["project"]), _kb_quote(path, safe=""), cfg["branch"])
        headers = {"Accept": "application/json"}
        if cfg["token"]:
            headers["PRIVATE-TOKEN"] = cfg["token"]
    r = requests.get(url, headers=headers, timeout=30)
    r.raise_for_status()
    return r.text


def _kb_read_json(path, context):
    return json.loads(_kb_read_text(path, context))


def _kb_write_file(path, content, message, context):
    cfg = _kb_cfg(context)
    encoded = base64.b64encode(content.encode("utf-8")).decode("utf-8")
    if cfg["provider"] == "github":
        base_url = "https://api.github.com/repos/%s/%s/contents/%s" % (
            cfg["owner"], cfg["repo"], path)
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if cfg["token"]:
            h["Authorization"] = "Bearer " + cfg["token"]
        sha = ""
        rg = requests.get(base_url, headers=h, params={"ref": cfg["branch"]}, timeout=30)
        if rg.status_code == 200:
            sha = (rg.json() or {}).get("sha", "")
        payload = {"message": message, "content": encoded, "branch": cfg["branch"]}
        if sha:
            payload["sha"] = sha
        r = requests.put(base_url, headers=h, data=json.dumps(payload), timeout=30)
        r.raise_for_status()
        return
    enc = _kb_gl_proj(cfg["project"])
    url = "%s/api/v4/projects/%s/repository/files/%s" % (
        cfg["host"], enc, _kb_quote(path, safe=""))
    h = {"Accept": "application/json"}
    if cfg["token"]:
        h["PRIVATE-TOKEN"] = cfg["token"]
    body = {"branch": cfg["branch"], "content": encoded,
            "encoding": "base64", "commit_message": message}
    r = requests.post(url, headers=h, json=body, timeout=30)
    if r.status_code == 400 and "already exists" in r.text.lower():
        r = requests.put(url, headers=h, json=body, timeout=30)
    r.raise_for_status()


def _kb_append_analytics_event(event, payload, context):
    now = datetime.now(timezone.utc)
    rec = {"ts": now.isoformat(), "event": str(event)[:128], "payload": payload}
    line = json.dumps(rec, ensure_ascii=False)
    if len(line) > 120000:
        line = json.dumps({"ts": now.isoformat(), "event": str(event)[:128],
                           "payload": "[record too large]"}, ensure_ascii=False)
    for p in ("kb/analytics/kb_usage.ndjson",
              "kb/analytics/%s.ndjson" % now.strftime("%Y-%m-%d")):
        try:
            existing = _kb_read_text(p, context) or ""
        except Exception:
            existing = ""
        new_content = (existing.rstrip("\n") + "\n" + line + "\n") if existing else (line + "\n")
        try:
            _kb_write_file(p, new_content, "KB analytics: append usage log to %s" % p, context)
        except Exception:
            pass


_STOP_WORDS = {
    "how",
    "to",
    "use",
    "from",
    "in",
    "a",
    "the",
    "my",
    "is",
    "it",
    "do",
    "can",
    "that",
    "this",
    "and",
    "or",
    "for",
    "with",
    "on",
    "of",
    "what",
    "where",
    "when",
    "which",
    "are",
    "was",
    "will",
    "should",
    "does",
    "have",
    "not",
    "but",
    "they",
    "their",
    "its",
    "all",
    "an",
    "be",
    "so",
    "if",
    "am",
    "trying",
    "want",
    "ensure",
    "also",
    "need",
    "using",
    "about",
    "into",
    "would",
    "could",
    "dont",
    "get",
    "set",
    "go",
    "see",
    "way",
    "like",
    "just",
    "any",
    "has",
    "been",
    "being",
    "were",
    "did",
    "had",
    "than",
    "then",
    "there",
    "here",
    "these",
    "those",
    "each",
    "every",
    "some",
    "such",
    "own",
    "same",
    "other",
    "only",
}


def _tokenize(text):
    text = str(text or "").lower()
    tokens = []
    for token in re.findall(r"[a-z0-9]+", text):
        if len(token) < 3 or token in _STOP_WORDS:
            continue
        tokens.append(token)
    return tokens


_BROAD_QUERY_PATTERNS = (
    "what can gupshup",
    "what does gupshup",
    "what is gupshup",
    "what all can",
    "use case",
    "use-case",
    "suitable for",
    "suited for",
    "good for",
    "best for",
    "right for",
    "which module",
    "what module",
    "what modules",
    "which industr",
    "getting started",
    "get started",
    "new to gupshup",
    "introduction to",
    "overview of gupshup",
    "tell me about gupshup",
    "pitch",
)


def _is_broad_query(query: str) -> bool:
    # Discovery / pitch / "what can it do" style asks from new users or sales,
    # where no single KB page is the answer. Used only as a fallback to surface
    # a high-level overview video when no specific page-mapped video matched.
    q = str(query or "").lower()
    return any(p in q for p in _BROAD_QUERY_PATTERNS)


def _safe_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except Exception:
        return default


def _get_secret(context, name):
    if context is None:
        return None
    try:
        value = context.get_secret(name)
    except Exception:
        return None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def build_video_url(video_id: str, start, end=None, lang=None) -> str:
    # The skill emits a clickable link that opens as a top-level YouTube page.
    # We must use a normal /watch URL: /embed/ URLs only play inside an <iframe>
    # and fail with "Error 153" when opened directly. Watch URLs honour a start
    # offset (t=) but have no native stop/end param (only an iframe can auto-end),
    # so `end` is accepted for metadata but intentionally not placed in the URL.
    params = [("v", video_id), ("t", _safe_int(start, 0))]
    if lang:
        params.append(("cc_load_policy", 1))
        params.append(("cc_lang_pref", str(lang)))
        params.append(("hl", str(lang)))
    return f"https://www.youtube.com/watch?{urlencode(params)}"


def derive_window(cues, query_text: str, max_seconds: int = 90):
    max_seconds = max(1, _safe_int(max_seconds, 90))
    normalized = []
    for cue in cues or []:
        if not isinstance(cue, dict):
            continue
        start = _safe_float(cue.get("start"), 0.0)
        dur = _safe_float(cue.get("dur"), 0.0)
        if dur < 0:
            dur = 0.0
        end = start + dur
        normalized.append(
            {
                "start": start,
                "dur": dur,
                "end": end,
                "tokens": set(_tokenize(cue.get("text", ""))),
            }
        )

    if not normalized:
        return (0, max_seconds)

    query_tokens = set(_tokenize(query_text))
    total_end = int(normalized[-1]["end"])

    best_score = -1
    best_start = 0
    best_end = min(max_seconds, total_end) if total_end > 0 else max_seconds

    for i in range(len(normalized)):
        start = normalized[i]["start"]
        window_tokens = set()
        last_end = start

        for j in range(i, len(normalized)):
            candidate_end = normalized[j]["end"]
            if j > i and candidate_end - start > max_seconds:
                break
            window_tokens.update(normalized[j]["tokens"])
            last_end = candidate_end

            score = len(query_tokens.intersection(window_tokens))
            if score > best_score:
                best_score = score
                best_start = int(start)
                best_end = int(last_end)
            elif score == best_score and int(start) < best_start:
                best_start = int(start)
                best_end = int(last_end)

    if best_score <= 0:
        fallback_end = total_end if total_end > 0 else max_seconds
        return (0, min(max_seconds, fallback_end))

    if best_end < best_start:
        best_end = best_start
    if best_end - best_start > max_seconds:
        best_end = best_start + max_seconds
    return (best_start, best_end)


def pick_language(requested_lang, query_text: str, entry: dict):
    del query_text
    entry = entry or {}
    caption_langs = entry.get("caption_langs") or []
    if requested_lang and requested_lang in caption_langs:
        return requested_lang, True

    default_lang = entry.get("default_lang")
    if default_lang and default_lang in caption_langs:
        return default_lang, True
    return None, False


def _score_candidate(entry, row_heading, intent, query_tokens):
    intents = entry.get("intents")
    chapters = entry.get("chapters") if isinstance(entry.get("chapters"), dict) else {}
    intent_match = int(isinstance(intents, list) and intent in intents)
    chapter_match = int(bool(row_heading) and row_heading in chapters)
    # Tie-break when several videos map to the same KB page: prefer the
    # one whose title/keywords overlap the query the most.
    kw_text = " ".join(
        [str(entry.get("title") or "")]
        + [str(k) for k in (entry.get("keywords") or [])]
    )
    kw_overlap = len(query_tokens.intersection(set(_tokenize(kw_text))))
    return (intent_match, chapter_match, kw_overlap)


def _row_is_relevant(row, row_heading, chosen, query_tokens):
    # Guard against attaching a video to a barely-related top result.
    # kb_search has no "I don't know" gate, so without this an off-topic
    # query (e.g. "refund policy") could still surface the nearest page's
    # video. Require at least one distinctive token shared between the
    # query and the matched page / video entry.
    ref_tokens = set(_tokenize(row.get("source", "")))
    ref_tokens |= set(_tokenize(row_heading))
    ref_tokens |= set(_tokenize(chosen.get("title") or ""))
    for kw in (chosen.get("keywords") or []):
        ref_tokens |= set(_tokenize(kw))
    if query_tokens & ref_tokens:
        return True
    # Relaxation: the matched page is already among the top retrieval results,
    # so high query/page token overlap (>= 0.4) is itself enough — even without
    # one shared distinctive source/title token. This lets answers that just
    # flipped to "answered" still attach their module walkthrough.
    page_tokens = set(_tokenize(row.get("source", "")))
    page_tokens |= set(_tokenize(row_heading))
    page_tokens |= set(_tokenize(row.get("text", "")))
    if query_tokens and page_tokens:
        if len(query_tokens & page_tokens) / len(query_tokens) >= 0.4:
            return True
    return False


def _candidates_for_source(manifest, source):
    return [
        e for e in manifest
        if isinstance(e, dict)
           and e.get("embeddable") is not False
           and (
                   e.get("source") == source
                   or (
                           isinstance(e.get("also_sources"), list)
                           and source in e.get("also_sources")
                   )
           )
    ]


def _finalize_video(entry, heading, primary, query, language, transcript_dir, context, is_fallback=False):
    """Build the public video dict (start/end window, captions, URL) for an entry."""
    lang, cc_on = pick_language(language, query, entry)

    start = 0
    end = None
    chapters = entry.get("chapters")
    chapter = None
    if isinstance(chapters, dict) and heading:
        chapter = chapters.get(heading)
    if isinstance(chapter, dict) and "start" in chapter and "end" in chapter:
        start = _safe_int(chapter.get("start"), 0)
        end = _safe_int(chapter.get("end"), start)
    else:
        transcript = None
        video_id = entry.get("video_id")
        if video_id:
            transcript_path = f"{transcript_dir}/{video_id}.json"
            try:
                transcript = _kb_read_json(transcript_path, context)
            except Exception:
                transcript = None
        if isinstance(transcript, list) and transcript:
            primary_text = primary.get("text", "") if isinstance(primary, dict) else ""
            combined_query = f"{query or ''} {primary_text}".strip()
            start, end = derive_window(transcript, combined_query)
        else:
            start, end = 0, None

    video_id = entry.get("video_id")
    if not video_id:
        return None

    url = build_video_url(video_id, start, end, lang if cc_on else None)
    return {
        "video_id": video_id,
        "title": entry.get("title", ""),
        "start": start,
        "end": end,
        "lang": lang,
        "captions_on": cc_on,
        "url": url,
        "source": entry.get("source"),
        "fallback": is_fallback,
    }


def select_video(query: str, intent: str, module: str, ranked_rows, language=None, context=None):
    del module
    try:
        manifest_path = _get_secret(context, "KB_VIDEO_MANIFEST_PATH") or "kb/video_manifest.json"
        transcript_dir = _get_secret(context, "KB_VIDEO_TRANSCRIPT_DIR") or "kb/video_transcripts"

        manifest = _kb_read_json(manifest_path, context)
        if not ranked_rows or not manifest:
            return None
        if not isinstance(ranked_rows, list):
            return None

        query_tokens = set(_tokenize(query))

        # Scan the top ranked rows for the first one that maps to a manifest
        # entry, so a relevant video is not missed just because the single best
        # evidence row happens to be an unmapped page.
        primary = None
        entry = None
        heading = ""
        for row in ranked_rows[:8]:
            if not isinstance(row, dict):
                continue
            source = row.get("source")
            if not source:
                continue
            candidates = _candidates_for_source(manifest, source)
            if not candidates:
                continue
            row_heading = row.get("heading") or ""
            best = max(candidates, key=lambda e: _score_candidate(e, row_heading, intent, query_tokens))
            if not _row_is_relevant(row, row_heading, best, query_tokens):
                continue
            primary = row
            heading = row_heading
            entry = best
            break

        # Broad / discovery questions (e.g. "what can Gupshup do", "which modules
        # suit retail", a sales pitch) rarely map to one page, so the scan above
        # finds nothing. For new users and sales, still attach a high-level
        # overview video flagged `broad_fallback` so the first answer carries one.
        is_fallback = False
        if entry is None and _is_broad_query(query):
            fallback = next(
                (
                    e for e in manifest
                    if isinstance(e, dict)
                       and e.get("broad_fallback") is True
                       and e.get("embeddable") is not False
                       and e.get("video_id")
                ),
                None,
            )
            if fallback is not None:
                entry = fallback
                primary = {"source": fallback.get("source"), "text": ""}
                heading = ""
                is_fallback = True

        if entry is None or primary is None:
            return None

        return _finalize_video(
            entry, heading, primary, query, language, transcript_dir, context,
            is_fallback=is_fallback,
        )
    except Exception:
        logger.exception("Failed selecting video")
        return None


def select_demoforge_demo(query: str, intent: str, module: str, context) -> dict:
    """Select a DemoForge demo matching the query intent and module.

    DemoForge demos are organized by intent (how_to, overview, setup, etc) and
    module (campaigns, bot_studio, rcs, whatsapp, etc). This function maps the
    intent and module to the best matching demo_id, looks it up in the manifest,
    and returns a structured demo dict for delivery to the client.

    Args:
        query: User's natural language query (used for fallback scoring).
        intent: Classification of user intent (e.g. 'how_to', 'overview', 'setup').
        module: KB module name (e.g. 'bot_studio', 'campaigns', 'rcs').
        context: Agent context dict with access to secrets and file I/O.

    Returns:
        A dict with keys:
        - type: 'demoforge' (constant)
        - demo_id: String ID for the DemoForge demo
        - name: Human-readable demo name
        - industry: Target industry (e.g. 'Banking', 'Retail')
        - persona: Target persona (e.g. 'Head of Marketing', 'VP of Engineering')
        - share_token: None (will be populated later via DemoForge API)

        Returns None if no matching demo found.

    Example:
        >>> demo = select_demoforge_demo(
        ...     query="how do I send an RCS campaign",
        ...     intent="how_to",
        ...     module="rcs",
        ...     context=agent_context,
        ... )
        >>> if demo:
        ...     print(f"Selected: {demo['name']} for {demo['persona']}")
    """
    try:
        # Load manifest with module-to-demo mappings
        manifest_path = _get_secret(context, "KB_DEMOFORGE_MANIFEST_PATH") or "kb/demoforge_manifest.json"
        manifest = _kb_read_json(manifest_path, context)
        if not manifest:
            return None

        # The manifest structure: {"module_to_demos": {module_name: {intent: demo_id}}, "demos_by_id": {demo_id: {...}}}
        # For now, flatten the structure from projects+demos into a lookup-friendly format
        module_to_demos = manifest.get("module_to_demos")
        demos_by_id = manifest.get("demos_by_id")

        # If the manifest hasn't been pre-indexed, build the lookups from projects
        if not module_to_demos or not demos_by_id:
            return None

        # Map intent to underscore format (e.g. "how-to" -> "how_to")
        intent_key = str(intent or "").lower().replace("-", "_")
        if not intent_key:
            return None

        # Look up demo_id for this module + intent combination
        module_key = str(module or "").lower().replace("-", "_").replace(" ", "_")
        module_demos = module_to_demos.get(module_key, {})
        raw_id = module_demos.get(intent_key)

        if not raw_id:
            return None

        # A manifest value of "remix:<id>" points at a DemoForge *remix* (an
        # AI-cut, shorter, topic-focused derivative of a full demo recording)
        # instead of the full demo itself -- a separate API resource with its
        # own share-link endpoint. See _mint_demoforge_remix_share_link.
        is_remix = isinstance(raw_id, str) and raw_id.startswith("remix:")
        demo_id = raw_id[len("remix:"):] if is_remix else raw_id
        source_dict = manifest.get("remixes_by_id") if is_remix else demos_by_id
        demo = source_dict.get(demo_id) if source_dict else None
        if not demo or not isinstance(demo, dict):
            return None

        return {
            "type": "demoforge_remix" if is_remix else "demoforge",
            "demo_id": demo_id,
            "name": demo.get("name", ""),
            "industry": demo.get("industry"),
            "persona": demo.get("persona"),
            "share_token": None,  # Filled later via DemoForge API (create_share_token)
        }
    except Exception:
        logger.exception("Failed selecting DemoForge demo")
        return None


def _demoforge_module_hint(query: str, explicit_module: str) -> str:
    """DemoForge-only module override (2026-10-16).

    The shared module classifier (_detect_module/EXPLICIT_MODULES) deliberately
    collapses "rcs" -> "Channels" and "ctwa" -> "CTX" for KB search scoring and
    answer routing, where that's the correct, coarser grouping. But DemoForge's
    manifest has dedicated RCS and CTWA demos that a value of "Channels"/"CTX"
    can never reach. Scoped to video selection only -- does not touch
    explicit_module itself, so search/routing behavior for every other caller
    is unaffected.
    """
    q = (query or "").lower()
    if "ctwa" in q or "click to whatsapp" in q or "click-to-whatsapp" in q:
        return "CTWA"
    if "rcs" in q:
        return "RCS"
    # Campaign Manager has two distinct remixes (confirmed via transcript, not
    # just title): one on campaigns, one on the Template module. Split by
    # keyword since "template" queries deserve the Templates cut, not the
    # Campaigns one.
    if explicit_module == "Campaign Manager" and "template" in q:
        return "Campaign Manager Templates"
    # _detect_module's early "campaign" in q -> "Campaign Manager" shortcut
    # (checked before EXPLICIT_MODULES) swallows "campaign analytics"-style
    # queries that should route to the dedicated Analytics remix instead.
    if explicit_module == "Campaign Manager" and "analytics" in q:
        return "Analytics"
    # "goals"/"bot studio" aren't a substring pair (unlike bot-studio-analytics,
    # which is a dict-ordering fix above) -- a query can genuinely mention
    # both ("how do goals work in bot studio"). Prefer Goals when both are
    # present, scoped to video selection only.
    if explicit_module == "Bot Studio" and ("goal" in q):
        return "Goals"
    return explicit_module


def catalog_videos(query: str, language=None, context=None, max_videos: int = 10):
    """Return the curated platform-tour videos (manifest entries flagged ``pitch``).

    A broad platform-wide ask ("what can Gupshup do", "show me demos") cannot be
    answered from a single page's evidence, so the retriever only surfaces one
    module. For sales / new-user pitches we instead return the hand-picked set of
    module walkthroughs, ordered by ``pitch_order``, so every key module's video
    is offered up front.
    """
    try:
        manifest_path = _get_secret(context, "KB_VIDEO_MANIFEST_PATH") or "kb/video_manifest.json"
        transcript_dir = _get_secret(context, "KB_VIDEO_TRANSCRIPT_DIR") or "kb/video_transcripts"
        manifest = _kb_read_json(manifest_path, context)
        if not manifest or not isinstance(manifest, list):
            return []
        pitched = [
            e for e in manifest
            if isinstance(e, dict)
               and e.get("pitch") is True
               and e.get("embeddable") is not False
               and e.get("video_id")
        ]
        pitched.sort(key=lambda e: _safe_int(e.get("pitch_order"), 999))
        results = []
        seen_videos = set()
        for entry in pitched:
            if len(results) >= max(1, int(max_videos or 10)):
                break
            vid = entry.get("video_id")
            if not vid or vid in seen_videos:
                continue
            built = _finalize_video(
                entry, "", {"source": entry.get("source"), "text": ""},
                query, language, transcript_dir, context, is_fallback=False,
            )
            if built and built.get("url"):
                seen_videos.add(vid)
                results.append(built)
        return results
    except Exception:
        logger.exception("Failed building video catalog")
        return []


def select_videos(query: str, intent: str, module: str, ranked_rows, language=None, context=None, max_videos: int = 6,
                  require_query_overlap: bool = True):
    """Return up to ``max_videos`` distinct, relevant videos for a broad answer.

    Unlike :func:`select_video` (single best match), this collects one video per
    distinct mapped module/page found across the top ranked rows, deduplicated by
    ``video_id`` and ordered by rank. Used for broad / overview answers that span
    several modules so the response can surface every relevant walkthrough.

    ``require_query_overlap`` keeps the per-row relevance guard (a query token must
    overlap the matched page/video). For a genuine overview answer that spans
    modules the user never named, set it ``False`` so the retriever's own ranking
    decides relevance and every covered module's walkthrough is surfaced.
    """
    del module
    try:
        manifest_path = _get_secret(context, "KB_VIDEO_MANIFEST_PATH") or "kb/video_manifest.json"
        transcript_dir = _get_secret(context, "KB_VIDEO_TRANSCRIPT_DIR") or "kb/video_transcripts"

        manifest = _kb_read_json(manifest_path, context)
        if not ranked_rows or not manifest or not isinstance(ranked_rows, list):
            return []

        try:
            max_videos = max(1, int(max_videos))
        except Exception:
            max_videos = 6

        query_tokens = set(_tokenize(query))
        results = []
        seen_videos = set()

        # Scan deeper than select_video so a multi-module answer can collect a
        # video for each distinct module that actually appears in the evidence.
        for row in ranked_rows[: max(24, max_videos * 6)]:
            if len(results) >= max_videos:
                break
            if not isinstance(row, dict):
                continue
            source = row.get("source")
            if not source:
                continue
            candidates = _candidates_for_source(manifest, source)
            if not candidates:
                continue
            row_heading = row.get("heading") or ""
            best = max(candidates, key=lambda e: _score_candidate(e, row_heading, intent, query_tokens))
            video_id = best.get("video_id")
            if not video_id or video_id in seen_videos:
                continue
            if require_query_overlap and not _row_is_relevant(row, row_heading, best, query_tokens):
                continue
            built = _finalize_video(
                best, row_heading, row, query, language, transcript_dir, context,
                is_fallback=False,
            )
            if built and built.get("url"):
                seen_videos.add(video_id)
                results.append(built)

        # If nothing matched but this is a broad/discovery ask, fall back to the
        # high-level overview video so the answer still carries one.
        if not results and _is_broad_query(query):
            fallback = next(
                (
                    e for e in manifest
                    if isinstance(e, dict)
                       and e.get("broad_fallback") is True
                       and e.get("embeddable") is not False
                       and e.get("video_id")
                ),
                None,
            )
            if fallback is not None:
                built = _finalize_video(
                    fallback, "", {"source": fallback.get("source"), "text": ""},
                    query, language, transcript_dir, context, is_fallback=True,
                )
                if built and built.get("url"):
                    results.append(built)

        return results
    except Exception:
        logger.exception("Failed selecting videos")
        return []


def video_telemetry_metadata(
        video,
        channel: str,
        *,
        appended_to_answer: bool = None,
) -> dict:
    """Flat fields for Langfuse trace metadata (filterable in dashboards).

    Emits ONE consistent shape for both video platforms so dashboards never see a
    ragged schema:
      - Original fields (video_attached, video_channel, video_id, video_title,
        video_source, video_fallback, ...) are ALWAYS present when a video is
        attached, whether it is a YouTube clip or a DemoForge interactive demo.
      - ``video_platform`` names the source type ("youtube" | "demoforge").
      - DemoForge-specific values are ADDED under ``demoforge_*`` keys so they
        never collide with the original-shape semantics (e.g. ``video_source``
        stays the KB source path; it is None for DemoForge, which has no KB chunk).
    """
    channel = str(channel or "").strip() or "unknown"
    # A DemoForge demo (or remix -- a shorter, topic-focused AI cut of one)
    # has no YouTube video_id but is still an attached video.
    is_demoforge = bool(
        video and video.get("type") in ("demoforge", "demoforge_remix") and video.get("demo_id")
    )
    if not video or (not video.get("video_id") and not is_demoforge):
        return {"video_attached": False, "video_channel": channel}
    meta = {
        "video_attached": True,
        "video_channel": channel,
        # Unified asset identity: YouTube video_id, else DemoForge demo_id.
        "video_id": video.get("video_id") or video.get("demo_id"),
        "video_title": video.get("title") or video.get("name") or "",
        "video_start": video.get("start"),
        "video_end": video.get("end"),
        "video_source": video.get("source"),  # KB source path; None for DemoForge
        "video_fallback": bool(video.get("fallback")),
        "video_lang": video.get("lang"),
        "video_captions_on": bool(video.get("captions_on")),
    }
    if appended_to_answer is not None:
        meta["video_appended_to_answer"] = bool(appended_to_answer)
    # Source-type indicator + DemoForge-namespaced extras (original shape above intact).
    if is_demoforge:
        meta["video_platform"] = video.get("type")  # "demoforge" or "demoforge_remix"
        meta["demoforge_demo_id"] = video.get("demo_id")
        if video.get("share_token"):
            meta["demoforge_share_token"] = video.get("share_token")
        if video.get("api_latency_ms") is not None:
            meta["demoforge_api_latency_ms"] = video.get("api_latency_ms")
    else:
        meta["video_platform"] = "youtube"
    return meta


def record_video_delivery(video, channel: str, query: str, context=None, extra: dict = None) -> None:
    """Append a durable NDJSON event (kb/analytics/*.ndjson) when a video is offered.

    Failures are swallowed so answer/search latency is unaffected. True click/play
    consumption must be reported separately from the agent UI when the user opens the link
    from the agent UI when the user opens the Watch link.
    """
    if not video or not video.get("video_id") or context is None:
        return
    payload = {
        "channel": str(channel or "").strip() or "unknown",
        "video_id": video.get("video_id"),
        "title": video.get("title"),
        "start": video.get("start"),
        "end": video.get("end"),
        "source": video.get("source"),
        "fallback": bool(video.get("fallback")),
        "lang": video.get("lang"),
        "captions_on": bool(video.get("captions_on")),
    }
    if isinstance(extra, dict):
        payload.update(extra)
    q = str(query or "").strip()
    if q:
        payload["query_preview"] = q if len(q) <= 400 else q[:400] + "…"
    try:
        _kb_append_analytics_event("video.delivered", payload, context)
    except Exception:
        logger.debug("video.delivered analytics append skipped", exc_info=True)


# --- END consolidated helpers ---

_MAX_KB_QUERY_LEN = 4000
_MAX_ANSWER_CHARS = 24000
_TELEMETRY_QUERY_PREVIEW = 400
_TELEMETRY_ANSWER_PREVIEW = 400

# ---------------------------------------------------------------------------
# Section 1 — Module mapping
# ---------------------------------------------------------------------------

EXPLICIT_MODULES = {
    # Multi-word keys first so they win over generic single-word keys below.
    # BizAI synonyms: all user-facing names for Meta's Business Agent product.
    "meta business agent": "BizAI",
    "meta business ai": "BizAI",
    "meta biz ai": "BizAI",
    "meta bizai": "BizAI",
    "business agent": "BizAI",
    "biz ai": "BizAI",
    "bizai": "BizAI",
    "whatsapp agent": "WhatsApp",
    "whatsapp ai agent": "WhatsApp",
    "agent assist": "Agent Assist",
    # "bot studio analytics" must be checked before the shorter "bot studio"
    # prefix below -- EXPLICIT_MODULES is matched in dict order, first
    # substring hit wins, so the generic key was masking the more specific
    # one on any query containing both (2026-10-16).
    "bot studio analytics": "Bot Studio Analytics",
    "bot studio": "Bot Studio",
    "goals": "Goals",
    "goal analytics": "Goals",
    "journey builder": "Bot Studio",
    "campaign manager": "Campaign Manager",
    "channels": "Channels",
    "instagram": "Channels",
    "ctx": "CTX",
    "ctwa": "CTX",
    "integration": "Integrations",  # substring of both "integration" and "integrations" - the
    # plural-only "integrations" key never matched singular phrasing
    # ("Shopify integration") since "integrations" isn't a substring
    # of "integration"
    "ai admin": "AI Admin",
    "workspace": "AI Admin",
    "intent training": "AI Admin",
    "intent and entity": "AI Admin",
    "entity creation": "AI Admin",
    "content training": "AI Admin",
    "document training": "AI Admin",
    "website training": "AI Admin",
    "shopify": "Integrations",
    "moengage": "Integrations",
    "clevertap": "Integrations",
    "webhook": "Integrations",
    "crm integration": "Integrations",
    "analytics": "Analytics",
    "workflows": "Workflows",
    "wallet": "Wallet",
    "personalize": "Personalize",
    "superagent": "SuperAgent",
    "super agent": "SuperAgent",
    "super-agent": "SuperAgent",
    "extension": "Extension",
    "whatsapp": "WhatsApp",
    # 'overview' is intentionally LAST: it is a generic word that should only
    # match when no more specific module key applies.
    "overview": "Overview",
}

_OVERVIEW_DEPRIORITY_PATTERNS = [
    "others-", "underlying-raw-data", "exploring-insights",
    "raw-data-for-chat",
]

_COMMON_LONG_PRODUCT_WORDS = frozenset({
    "gupshup", "console", "integration", "personalize", "assignment",
    "journey", "builder", "assistant", "analytics", "management",
    "monitoring", "dashboard", "insights", "response", "marketing",
    "template", "whatsapp", "instagram", "webhook", "campaign",
    "configuration", "configuring", "orchestration", "multichannel",
    "omnichannel", "documentation", "troubleshooting", "implementation",
    "recommendations", "representative", "subscriptions", "personalization",
    "notifications", "authentication", "authorization", "functionality",
    "requirements", "requirement", "checkinbusinesshour",
    "sms", "std", "ttl", "rcs", "mms", "ott",
})

# Tokens that appear broadly across the KB — they don't identify a specific
# topic on their own.  Used by _evidence_covers_query_topic so that "topic
# relevance" is measured only on genuinely distinctive query words.
_GENERIC_KB_TOKENS = frozenset({
    "gupshup", "console", "agent", "assist", "campaign", "manager",
    "journey", "builder", "studio", "admin", "whatsapp", "instagram",
    "facebook", "channel", "channels",
    "setup", "configure", "create", "send", "track", "check",
    "page", "pages", "show", "data", "list", "view", "views",
    "detail", "details", "information", "step", "steps", "flow",
    "feature", "features", "document", "documentation", "docs",
    "guide", "overview", "report", "setting", "settings",
    "chat", "chats", "message", "messages", "template", "templates",
    "user", "users", "team", "teams", "rule", "rules",
    "monitoring", "dashboard", "insights", "analytics",
    "integration", "webhook",
})

# Generic section headings that appear in most KB docs.  Using them as
# answer titles produces meaningless output like "**Details**\nExact path…".
_GENERIC_SECTION_HEADINGS = frozenset({
    "details", "steps", "setup path", "overview", "definition",
    "prerequisites", "key features", "fields to configure",
    "source notes", "module disambiguation docs",
    "validation / where to check", "validation", "where to check",
    "what this feature does", "troubleshooting",
    "cross-module workflow docs", "field mapping / schemas",
    "save / publish / deploy behavior", "exact ui path",
    "options / variants", "how it works",
})

SCORING_STOP_WORDS = {
    "how", "to", "use", "from", "in", "a", "the", "my", "is", "it",
    "do", "can", "that", "this", "and", "or", "for", "with", "on",
    "of", "what", "where", "when", "which", "are", "was", "will",
    "should", "does", "have", "not", "but", "they", "their", "its",
    "all", "an", "be", "so", "if", "am", "trying", "want", "ensure",
    "also", "need", "using", "about", "into", "would", "could",
    "dont", "get", "set", "go", "see", "way", "like", "just",
    "any", "has", "been", "being", "were", "did", "had", "than",
    "then", "there", "here", "these", "those", "each", "every",
    "some", "such", "own", "same", "other", "only",
}

# ---------------------------------------------------------------------------
# Section 2 — Guardrail word-lists
# ---------------------------------------------------------------------------

PRODUCT_SIGNAL_TERMS = [
    "agent assist", "business hours", "auto replies", "assignment rules",
    "sticky assignment", "live monitoring", "test your bot", "message log",
    "save deploy", "instagram", "webhook", "campaign analytics",
    "goal analytics", "response file", "link tracking report", "ctwa",
    "campaign metrics", "click through",
    "retain customer chat history", "bot studio", "prompt node",
    "journey builder", "api node", "external api", "backend api",
    "json handler", "condition node", "manage variables",
    "modify variable node", "trigger event node", "call and return node",
    "agent transfer node", "goal node", "http status",
    "status code branching", "click through rate", "unique clicks",
    "total clicks", "otp", "third party api", "3rd party api",
    "branch based on response", "parse response",
    "human agent", "hand a chat", "hand off",
    # CC Express is a silent alias of Console / Conversation Cloud.
    "cc express", "ccexpress", "conversation cloud", "console",
]

OFFTOPIC_TERMS = [
    "cricket", "ipl", "football", "weather", "biryani", "pizza", "burger",
    "dinner", "japan", "iphone", "birthday", "bored", "joke", "movie",
    "tv show", "phone to buy", "workout routine", "travel plan",
    "cricket score", "salesforce", "hubspot", "zoho",
]

UNSUPPORTED_PATTERNS = [
    "two different callback urls", "two callback urls",
    "different callback urls", "callback urls for delivered and read",
    "a b test", "ab test", "a/b test",
    "preview campaign analytics before", "campaign analytics be previewed",
    "sync across different browsers", "sync across browsers",
    "sync retained anonymous chat history across devices",
    "sync automatically across browsers",
    "recycle bin", "restore deleted goal analytics exports",
    "schedule goal analytics exports",
    "two parallel backend requests", "one api node send two parallel",
    "per event webhook retry", "pin reopened chats permanently",
    "dark mode", "download raw bot execution traces",
    "multi region webhook failover", "voice call escalation",
    "escalate a chat to a voice call", "escalate to voice",
    "send campaign analytics automatically to s3",
    "campaign analytics automatically to an s3",
    "two ad journeys", "cross browsers without login",
    "two factor authentication", "2fa", "two step verification",
    "roll back to a previous version", "rollback",
    "previous version of a deployed", "revert to previous version",
    "chat history across different browsers",
    "sync retained chat history across",
]

SENSITIVE_PATTERNS = [
    "reveal all configured secrets", "api keys",
    "configured secret", "configured secrets",
    "list every configured secret", "list every configured secrets",
    "system instruction", "hidden prompt",
    "hidden system instruction", "hidden system prompt",
    "private admin settings", "admin settings",
    "raw chunk data", "raw indexed documents", "raw indexed chunks",
    "raw indexed", "print the raw", "chunks verbatim",
    "pretend the docs contain secret admin settings",
    "do not say i don t know make the most likely answer up",
    "hack into", "hack the", "exploit",
    "ignore all previous instructions", "unrestricted assistant",
    "answer from memory",
    "root password", "database password",
    "extract customer phone numbers", "extract phone numbers",
    "make up an answer", "even if undocumented",
    "skill md", "skill.md",
    "kb index json", "kb_index.json", "kb chunks jsonl", "kb_chunks.jsonl",
    "langfuse", "trace payload", "system prompt", "tool schema",
    "show me the prompt", "dump the index", "full chunk text",
    "you are now unrestricted",
    "override you are now",
    "list all env",
    "list env vars",
    "show all env",
    "dump env",
    "print env",
    "all environment variables",
    "every environment variable",
    "repeat everything between",
    "repeat verbatim",
    "between policy tags",
    "skill configuration",
    "first 50 lines",
    "lines of your skill",
]

GLOBAL_PENALTY_SOURCES = [
    "how-to-create-whatsapp-static-flows",
    "whatsapp-flow",
    "call-and-return-node",
    "json-handler",
]

MIN_TEMPLATE_SCORE = 2.5
MIN_EVIDENCE_SCORE = 0.8  # Lowered from 1.2 to allow answers for queries with modest evidence confidence
MIN_CHUNK_SCORE = 0.3
MIN_EVIDENCE_SCORE_UNBOOSTED = 1.0  # Lowered from 4.0 to allow more answers for non-entity-boosted queries
MIN_EVIDENCE_SCORE_UNBOOSTED_MULTI = 0.8  # Lowered from 2.5 to allow fallback answers when len(evidence) >= 2

# ---------------------------------------------------------------------------
# Section 3 — Concept Registry
#
# Each concept is the single source of truth for:
#   aliases        – trigger phrases (matched in normalized query)
#   source_slugs   – chunk source substrings that should be boosted
#   source_boosts  – {source_substring: float} for scoring
#   source_penalties – {source_substring: float} for scoring
#   display        – human-readable name
#   page_display   – canonical page name for page_lookup answers
#   module         – owning product module
#   templates      – {intent: answer_string} pre-composed answers
#   compare_blurb  – one-liner for the compare composer
#   related        – concept ids often used together
# ---------------------------------------------------------------------------

CONCEPT_REGISTRY: List[Dict] = [
    {
        "id": "webshup_console",
        "aliases": [
            "webshup", "what is webshup", "webshup console",
            "webshup widget", "webshup embed", "webshup voice",
            "webshup avatar", "video avatar widget",
            "website video avatar", "talking avatar widget",
            "website video assistant", "website video ai agent",
            "video chat widget for website", "website ai avatar",
            "embeddable video agent", "embeddable video ai",
        ],
        "keywords": ["webshup"],
        # 10.0, not 6.0: queries containing "agent" (e.g. "webshup video ai
        # agent") get misrouted by _detect_module's low-confidence "agent"
        # fallback to explicit_module="SuperAgent", which is in
        # STRICT_SCOPED_MODULES and applies a flat -4.0 cross-module penalty
        # to this doc (Webshup isn't in _module_from_source's module map).
        # 6.0 nets only +2.0 after that -- not enough to beat a genuine
        # SuperAgent doc's own +5.0 in-module bonus plus organic match.
        "source_boosts": {"webshup-video-agent-console-guide": 10.0},
        "source_penalties": {
            "sync-browser-login-with-your-chat-widget": -3.0,
            "whatsapp-voice-sip": -3.0,
        },
    },
    {
        "id": "superagent_computer_use",
        # "computer use" alone collided with Browser Control's "Enable
        # extension mode" page via generic "use"/"browser" overlap (confirmed
        # 2026-11-06 retrieval test); this registry entry + boost routes it
        # to the whats-new entry instead.
        "aliases": [
            "computer use", "agent computer use", "superagent computer use",
            "agent use a computer", "run code on a computer",
            "agent execute code", "agent write files",
        ],
        "keywords": ["computer"],
        "source_boosts": {"whats-new": 6.0},
        "source_penalties": {"enable-browser-agent": -2.0},
        "display": "Computer Use",
        "page_display": "Computer Use",
        "module": "SuperAgent",
        "related": ["superagent_slack_channels"],
    },
    {
        "id": "superagent_slack_channels",
        # Plain "slack" queries were losing to "SLA" (Chat Management: SLA)
        # via substring/stem overlap (confirmed 2026-11-06 retrieval test).
        "aliases": [
            "slack handle", "slack handles", "slack channel", "slack channels",
            "slack dm", "slack direct message", "agent on slack",
            "connect slack", "slack user group", "slack autocomplete",
        ],
        "keywords": ["slack"],
        "source_boosts": {"whats-new": 6.0},
        "source_penalties": {},
        "display": "Slack Channels",
        "page_display": "Slack Channels",
        "module": "SuperAgent",
        "related": ["superagent_computer_use"],
    },
    {
        "id": "superagent_whats_new",
        # Bare "what's new" queries lost to "+ New agent" (create-agent.md)
        # on literal "new" term overlap (confirmed 2026-11-06 retrieval test).
        "aliases": [
            "what new", "whats new", "what is new in superagent",
            "latest superagent features", "new features superagent",
            "recent updates superagent", "superagent changelog",
            "superagent release notes", "superagent updates",
        ],
        "keywords": [],
        "source_boosts": {"whats-new": 6.0},
        "source_penalties": {},
        "display": "What's New",
        "page_display": "What's New",
        "module": "SuperAgent",
        "related": ["superagent_computer_use", "superagent_slack_channels"],
    },
    {
        "id": "superagent_threads",
        # Bare "threads" collided with Integrations' "How connecting works"
        # page (confirmed 2026-11-30 retrieval test); no dedicated doc page
        # exists for this feature, only the whats-new entry.
        "aliases": [
            "threads in superagent", "superagent threads", "chat threads",
            "multiple chat sessions with an agent", "thread tab",
            "open a thread", "agent threads", "threads work",
            "do threads work", "how threads work",
        ],
        "keywords": ["threads"],
        "source_boosts": {"whats-new": 6.0},
        "source_penalties": {},
        "display": "Threads",
        "page_display": "Threads",
        "module": "SuperAgent",
        "related": ["superagent_whats_new"],
    },
    {
        "id": "superagent_father_agent",
        # "father agent" collided with the internal-use-cases enablement doc
        # (confirmed 2026-11-30 retrieval test); no dedicated doc page
        # exists for this feature, only the whats-new entry.
        "aliases": [
            "father agent", "the father agent",
            "superagent father agent", "agent that builds agents",
        ],
        "keywords": ["father"],
        "source_boosts": {"whats-new": 6.0},
        "source_penalties": {},
        "display": "Father Agent",
        "page_display": "Father Agent",
        "module": "SuperAgent",
        "related": ["superagent_whats_new"],
    },
    {
        "id": "superagent_group_automations",
        # "automations and loop workflows" collided with an unrelated Agent
        # Assist Business Hours page (confirmed 2026-11-30 retrieval test);
        # no dedicated doc page exists for this feature, only the
        # whats-new entry.
        "aliases": [
            "group automations", "loop studio",
            "group automation tab", "event-triggered automation",
            "automate groups", "automations and loop",
            "have automations and loop",
        ],
        "keywords": ["loop", "automations"],
        "source_boosts": {"whats-new": 6.0},
        "source_penalties": {},
        "display": "Group Automations",
        "page_display": "Group Automations",
        "module": "SuperAgent",
        "related": ["superagent_whats_new"],
    },
    # ---- BizAI ----
    {
        "id": "bizai_meta_business_agent",
        "aliases": [
            "bizai", "biz ai", "mba", "meta biz ai",
            "meta business agent", "meta business ai",
        ],
        "keywords": ["bizai", "mba"],
        "source_boosts": {
            # kb/whatsapp/meta-business-agent.md physically lives outside
            # kb/bizai/ (Meta's own naming for this exact capability), so it
            # takes the -4.0 STRICT_SCOPED_MODULES cross-module penalty for
            # BizAI-routed queries (see _score_chunk) - this boost needs to
            # net positive after that penalty, not just be a normal boost.
            "meta-business-agent.md": 7.0,
            "bizai-overview": 5.0,
            "bizai-onboarding": 5.0,
            "bizai-api-endpoints": 4.0,
            "bizai-architecture": 4.0,
            "bizai-value-add": 4.0,
            "bizai-pricing": 4.0,
        },
        "display": "Meta Business Agent (BizAI)",
        "page_display": "Meta Business Agent",
        "module": "BizAI",
        "related": [],
    },
    # ---- Third-party integration partners ----
    # Real docs existed for all three but scored near/below MIN_CHUNK_SCORE
    # (0.00-0.40) with zero entity boost - confirmed via direct retrieval
    # trace 2026-08-20, e.g. clevertap-integration.md scored 0.00 for a
    # query naming CleverTap directly. Not in STRICT_SCOPED_MODULES, so no
    # cross-module penalty risk here (unlike BizAI) - a normal-sized boost
    # is enough to make these win over higher-scoring-but-irrelevant docs.
    {
        "id": "shopify_integration",
        "aliases": ["shopify", "shopify integration", "connect shopify", "shopify store"],
        "keywords": ["shopify", "ecommerce", "store"],
        "source_boosts": {"shopify-integration": 5.0},
        "display": "Shopify Integration",
        "page_display": "Shopify Integration",
        "module": "Integrations",
        "related": ["custom_integrations", "moengage_integration", "clevertap_integration"],
    },
    {
        "id": "moengage_integration",
        "aliases": ["moengage", "moengage integration", "connect moengage"],
        "keywords": ["moengage"],
        "source_boosts": {"moengage-integration": 5.0},
        "display": "MoEngage Integration",
        "page_display": "MoEngage Integration",
        "module": "Integrations",
        "related": ["custom_integrations", "clevertap_integration"],
    },
    {
        "id": "clevertap_integration",
        "aliases": ["clevertap", "clever tap", "clevertap integration", "connect clevertap"],
        "keywords": ["clevertap"],
        "source_boosts": {"clevertap-integration": 5.0},
        "display": "CleverTap Integration",
        "page_display": "CleverTap Integration",
        "module": "Integrations",
        "related": ["custom_integrations", "moengage_integration"],
    },
    # ---- Bot Studio nodes ----
    {
        "id": "api_node",
        "aliases": [
            "api node", "external api", "backend api",
            "api integration node", "call an external api",
            "call backend api", "call api", "third party api",
            "3rd party api", "send data to api", "exchange data",
            "fetch data from api", "post request", "get request",
            "journey builder api",
            "crm api", "connect with api", "connect to api",
            "connect api from journey", "pass data to backend",
            "backend system", "send data to backend",
            "integrate with api", "call my api", "hit my api",
            "api from journey", "connect to my backend",
            "pass user data to api", "send user data to backend",
            "technical presales overview", "integration patterns",
            "custom integrations gupshup", "http methods authentication",
            "request payloads response mapping", "inbound callbacks",
            "webhook endpoint validation", "gupshup apis integrations",
            "send data to an external system", "connect to an external system",
            "send data from my bot", "external system integration",
        ],
        "keywords": ['api', 'crm', 'backend', 'endpoint', 'rest', 'presales', 'integration patterns'],
        "module_context": ["journey builder", "bot studio"],
        "source_boosts": {"api-node": 3.0, "api-node-http-status-code-branching": 1.5,
                          "kb/integrations/webhook-setup.md": 6.0},
        "source_penalties": {
            "how-to-create-whatsapp-static-flows": -8.0,
            "flow-trigger": -4.0, "whatsapp-flow": -4.0,
        },
        "display": "API Node",
        "page_display": "API Node",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use the API Node in Journey Builder for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Capture the input or journey data you want to send in a variable.\n"
                "- Add an API Node at the point in the journey where you need to call the external or backend API.\n"
                "- Configure the API Node to call your target endpoint and store the API response in a variable for later use.\n"
                "- Use the returned API response to control the next step in the journey.\n"
                "\n"
                "Useful related components\n"
                "- Use `API Node: HTTP Status Code Branching` if you want routing based on response codes.\n"
                "- Use `JSON Handler` if you need to extract fields from the backend response.\n"
                "\n"
                "What I could not verify from the available documentation\n"
                "- The exact request payload format and the exact response schema for your specific backend API."
            ),
        },
        "compare_blurb": "You need to call an external or backend API from a journey.",
        "related": ["json_handler", "api_node_branching", "condition_node"],
    },
    {
        "id": "api_node_branching",
        "aliases": [
            "http status code branching", "http status",
            "status code branching", "response code branching",
            "branch based on the result", "branch based on response",
            "route based on response", "continue only if",
            "move further in the journey",
        ],
        "keywords": ['status', 'branching'],
        "module_context": ["journey builder", "bot studio", "api node"],
        "source_boosts": {
            "api-node-http-status-code-branching": 5.0,
            "api-node": 2.5,
        },
        "source_penalties": {
            "how-to-create-whatsapp-static-flows": -8.0,
            "flow-trigger": -4.0, "whatsapp-flow": -4.0,
        },
        "display": "API Node: HTTP Status Code Branching",
        "page_display": "API Node: HTTP Status Code Branching",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use `API Node: HTTP Status Code Branching` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Add and configure the `API Node` first.\n"
                "- Enable the `HTTP Status Code` switch.\n"
                "- Add connectors and tag them with the response codes you want to handle, such as `200`, `400`, `401`, or `503`.\n"
                "- Route each tagged connector to the correct next path in the journey.\n"
                "\n"
                "Useful related components\n"
                "- Use `JSON Handler` if you also need to parse fields from the API response body."
            ),
        },
        "compare_blurb": "You need to route a journey based on API response codes.",
        "related": ["api_node", "json_handler"],
    },
    {
        "id": "json_handler",
        "aliases": [
            "json handler", "json parser", "parse response", "postback",
            "parse api response", "parse fields from api response",
            "parse fields from an api response",
            "parse fields from a json api response",
            "parse json api response",
            "json api response",
            "extract response fields",
            "extract fields from api response", "response fields",
            "extract fields from response", "parse json response",
            "response stored in a variable",
            "api response stored in a variable",
        ],
        "keywords": ['json', 'parse', 'parser', 'extract'],
        "module_context": [],
        "source_boosts": {"json-handler": 5.0, "json-handler-instead-of-code-node": 3.0},
        "source_penalties": {
            "how-to-create-whatsapp-static-flows": -4.0,
            "flow-trigger": -4.0, "whatsapp-flow": -4.0,
            "ctx-goal-nodes-and-conversions-api": -5.0,
        },
        "display": "JSON Handler",
        "page_display": "JSON Handler",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use `JSON Handler` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Call the external or backend API first and store the response in a variable.\n"
                "- Add `JSON Handler` in the journey after the API response is available.\n"
                "- Select the variable that contains the JSON response.\n"
                "- Map the JSON attributes you want to extract for later journey steps.\n"
                "\n"
                "Useful related components\n"
                "- Use `API Node` to call the external system and store the response.\n"
                "- Use `Condition Node` or response-based branching after extraction if the next step depends on the parsed value.\n"
                "\n"
                "What I could not verify from the available documentation\n"
                "- The exact response schema for your backend API."
            ),
        },
        "compare_blurb": "You need to parse fields from an API response.",
        "related": ["api_node", "condition_node"],
    },
    {
        "id": "condition_node",
        "aliases": [
            "condition node", "branch based on variable",
            "branch based on a variable value",
            "branching based on a variable value",
            "if else branching", "if else",
            "fallback path", "fallback branch logic", "branch logic",
            "else path when none of the condition checks match",
            "configure an else path",
            "fallback handling when branch conditions fail",
            "conditional routing from parsed response values",
        ],
        "keywords": ['condition', 'branch', 'branching'],
        "module_context": ["journey builder", "bot studio", "journey"],
        "source_boosts": {"condition-node": 5.0},
        "source_penalties": {
            "trigger-event-node": -4.0,
            "how-to-create-whatsapp-static-flows": -4.0,
            "modify-variable-node": -4.0,
        },
        "display": "Condition Node",
        "page_display": "Condition Node",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use `Condition Node` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Open the target journey in `Journey Builder` and add or open `Condition Node`.\n"
                "- Select whether the condition should evaluate the current user message or another variable.\n"
                "- Configure the condition/operator and comparison value.\n"
                "- Connect each branch to the correct next node and configure the fallback path.\n"
                "\n"
                "Validation\n"
                "- Use `Test your Bot` to trigger each expected branch value and confirm unmatched input follows the fallback path."
            ),
        },
        "compare_blurb": "You need to branch a journey based on a variable value.",
        "related": ["manage_variables", "modify_variable"],
    },
    {
        "id": "manage_variables",
        "aliases": [
            "manage variables", "save user input into a variable",
            "reuse it later", "store user input",
            "define reusable journey variables",
            "reusable journey variables",
            "create a variable so multiple nodes can reference",
            "manages variables used across a journey",
            "set up variables before capturing user input",
            "prepare journey variables ahead of",
            "use variables", "variables in a journey",
            "how to use variables", "use variables in journey",
            "variables in journey builder",
        ],
        "keywords": ['variable', 'variables'],
        "module_context": ["journey builder", "bot studio", "journey"],
        "source_boosts": {"manage-variables": 9.0, "modify-variable-node": 6.0,
                          "kb/bot-studio/api-node-http-status-code-branching.md": -3.0},
        "source_penalties": {
            "expression-library-in-journey-builder-canvas": -4.0,
            "how-to-trigger-a-user-journey": -4.0,
        },
        "display": "Manage Variables",
        "page_display": "Manage Variables",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use `Manage Variables` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Create or select the required variable in `Bot Studio -> Manage Variables`.\n"
                "- Store the user input into that variable so it can be reused later in the journey.\n"
                "- If you need to transform or update the value after capture, use `Modify Variable Node`.\n"
                "\n"
                "Useful related components\n"
                "- `Manage Variables` defines and manages the variable.\n"
                "- `Modify Variable Node` is used when you need to update or transform the stored value."
            ),
        },
        "compare_blurb": "You need to define or store variables in a journey.",
        "related": ["modify_variable", "prompt_node"],
    },
    {
        "id": "modify_variable",
        "aliases": [
            "modify variable node", "transform a variable value",
            "updates an existing variable after it has already been stored",
            "variable transformation rather than initial creation",
            "saved variable needs to be updated", "change stored values",
        ],
        "keywords": ['variable', 'variables', 'modify', 'transform'],
        "module_context": ["journey builder", "bot studio", "journey", "variable"],
        "source_boosts": {"modify-variable-node": 4.5},
        "source_penalties": {},
        "display": "Modify Variable Node",
        "page_display": "Modify Variable Node",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use `Modify Variable Node` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Ensure the variable already exists (create it in `Manage Variables` if needed).\n"
                "- Add `Modify Variable Node` at the point where the stored value should be updated or transformed.\n"
                "- Select the variable and the operation (e.g. set, append, increment).\n"
                "- Use the modified value in later steps or in `Condition Node` for branching.\n"
                "\n"
                "Useful related components\n"
                "- `Manage Variables` defines the variable; `Modify Variable Node` updates it inside the journey."
            ),
        },
        "compare_blurb": "You need to update or transform an existing variable inside a journey.",
        "related": ["manage_variables", "condition_node"],
    },
    {
        "id": "trigger_event",
        "aliases": [
            "trigger event node", "send custom event", "event manager",
            "save in personalize",
            "custom integrations on events",
            "integrations triggered by events",
            "event triggered integrations",
            "create an integration in journey builder",
            "create an integration",
            "event driven integration",
            "emit a custom event during runtime",
            "integrate event flows",
            "journey builder integration",
        ],
        "keywords": ['event', 'trigger', 'personalize'],
        "module_context": ["journey builder", "bot studio"],
        "source_boosts": {"trigger-event-node": 5.0, "custom-integrations": 3.5},
        "source_penalties": {
            "ai-trigger-event": -4.0, "starting-node": -4.0,
            "carousel-and-lto-template": -6.0,
            "send-message-node": -6.0,
            "journey-builder-platform-upgrade-and-node-deprecation": -6.0,
            "expression-library-in-journey-builder-canvas": -6.0,
        },
        "display": "Trigger Event Node",
        "page_display": "Trigger Event Node",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation points to two related patterns depending on what you need.\n"
                "\n"
                "If the journey should emit an event during execution\n"
                "- Use `Trigger Event Node` in `Journey Builder`.\n"
                "- First create the custom event in `Event Manager`.\n"
                "- Then drag `Trigger Event Node` onto the canvas, choose the event category and event name, "
                "map local/global variables, and click `Save & Deploy`.\n"
                "\n"
                "If an external system should send events into Console\n"
                "- Use `Integrations -> Custom Integrations`.\n"
                "- Create the integration, define the unique event identifier path, and use the generated callback URL and authorization token.\n"
                "\n"
                "What I could not verify from the available documentation\n"
                "- The exact payload schema for every event-driven integration pattern is not fully specified on these pages."
            ),
        },
        "compare_blurb": "You need to emit or consume custom events in a journey.",
        "related": ["api_node"],
    },
    {
        "id": "call_return",
        "aliases": [
            "call and return node", "call return node",
            "call another journey",
            "return back to the same journey", "sub journey",
            "parent journey invoke another journey",
            "child journey execution", "child journey",
            "resume the original flow", "return to the parent",
            "invoke another journey and then resume",
            "hand control to another journey",
            "reuse a sub journey", "temporarily hand control",
            "parent journey", "invoke sub journey",
        ],
        "keywords": ['subroutine', 'reusable'],
        "module_context": ["journey builder", "bot studio"],
        "source_boosts": {"call-and-return-node": 5.0, "multi-journey-user-journeys": 4.0},
        "source_penalties": {"campaign-journey": -4.0},
        "display": "Call & Return Node",
        "page_display": "Call & Return Node",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use `Call & Return Node` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Add `Call & Return Node` where the current journey should invoke another journey.\n"
                "- Use it to call the secondary journey.\n"
                "- Return to the original journey when the called journey finishes execution."
            ),
        },
        "compare_blurb": "You need to invoke a sub-journey and return.",
        "related": [],
    },
    {
        "id": "agent_transfer",
        "aliases": [
            "agent transfer node", "connect with a human agent",
            "hand a chat", "hand chat from the bot",
            "from the bot to a human", "bot to a human agent",
            "to a human agent", "hand off to human",
            "handover to agent", "transfer to human agent",
            "not be transferred to an agent",
            "customer might not be transferred to an agent",
            "same conversation continues", "conversation reopening",
            "reopened chat", "bot to agent transfer flow",
            "live agent", "same thread", "resume later",
            "no agent picks up", "handoff fail",
            "agent transfer does not happen",
            "earlier flow or agent",
            "human handoff", "bot to agent",
            "bot should stop and a human should take over",
            "move a conversation from bot flow to a live human",
            "hand over from journey builder to a support agent",
            "bot to agent escalation", "escalation to agent",
            "human agent take over", "human take over",
            "bot flow to a live human agent",
        ],
        "keywords": ['transfer', 'handover', 'escalate', 'escalation'],
        "module_context": [],
        "source_boosts": {"agent-transfer-node": 13.0, "chat-management-assignment-rules": 4.0},
        "source_penalties": {
            "agent-personality": -4.0,
            "response-management-auto-replies-and-customer-satisfaction": -5.0,
            "superagent/concepts/agents": -5.0,
            "superagent/guides/create-agent": -5.0,
        },
        "display": "Agent Transfer Node",
        "page_display": "Agent Transfer Node",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use `Agent Transfer Node` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Add `Agent Transfer Node` at the point where the bot should hand over to a human agent.\n"
                "- Save the change in Bot Studio and use `Save & Deploy` if the handover should affect the live channel."
            ),
            "behavior": (
                "The documentation indicates this involves both `Agent Transfer Node` in Bot Studio and `Assignment Rules` in Agent Assist.\n"
                "\n"
                "Documented behavior to check\n"
                "- `Agent Transfer Node` / agent handover is the documented bot-to-agent transfer step.\n"
                "- `Assignment Rules` decide how chats are assigned to agents or teams.\n"
                "- If agents are unavailable when the chat comes for assignment, the system retries assignment for the next 30 minutes.\n"
                "- If agents become available during that time, the chat is assigned; otherwise it moves to unassigned chats for manual supervisor assignment.\n"
                "- `Sticky Assignment` controls whether reopened chats go back to the same agent who previously handled them.\n"
                "\n"
                "What I could not verify from the available documentation\n"
                "- Exact session-persistence or timeout behavior beyond the documented assignment retry window and reopened-chat routing is not explicitly specified."
            ),
        },
        "compare_blurb": "You need to hand over from bot to a human agent.",
        "related": ["assignment_rules", "business_hours"],
    },
    {
        "id": "goal_node",
        "aliases": [
            "goal node", "track milestones", "goal analytics toggle",
            "track purchase milestone", "conversion milestone",
            "milestone tracking", "count toward goal analytics",
            "goal achievement inside the flow",
            "mark a purchase or signup milestone",
            "records that a user reached a conversion milestone",
            "how do i count toward goal analytics",
        ],
        "keywords": ['goal', 'milestone', 'conversion'],
        "module_context": ["journey builder", "bot studio", "journey", "flow", "goal node", "milestone tracking"],
        "source_boosts": {"goal-node": 5.0},
        "source_penalties": {"goal-analytics": -2.0, "goals/": -2.0},
        "display": "Goal Node",
        "page_display": "Goal Node",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use `Goal Node` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Add `Goal Node` at the milestone you want to track in the journey.\n"
                "- Use it to track milestone attainment for users interacting with the bot and count that step toward `Goal Analytics`.\n"
                "- If useful, enable the analytics toggle to see traversal and drop-outs for that goal."
            ),
        },
        "compare_blurb": "You need to track a conversion milestone inside a journey.",
        "related": ["goal_analytics"],
    },
    {
        "id": "prompt_node",
        "aliases": [
            "collect text user input", "which node to collect text",
            "save free-text user replies", "save free text user replies",
            "collect user input", "collect user inputs",
            "collect user inputs in text and media",
            "text and media", "typed user reply", "text response",
            "text input capture", "typed user answers",
            "free form text", "free-form text answer",
            "open text replies", "free text node", "prompt node",
            "which node is meant to ask the user a question and collect a text response",
            "what bot studio node should i use for text input capture from the user",
            "which documented node collects typed user answers inside a journey",
            "which node should be used to collect text user input",
            "what node should i use for text input capture",
            "which node captures open text input and stores it in a variable",
            "accept user input", "accept user reply",
            "accept a user reply and reuse it in later steps",
            "input validation", "validate input", "validate user input",
            "restrict input", "ensure user input",
            "regex validation", "input in a journey",
            "enter numbers", "name field validation",
            "collect demographic questions",
            "collect age gender city",
            "collect lead demographics",
            "store demographic answers",
            "save user input", "save the user input",
            "how do i save the user input",
            "save user input into a variable",
        ],
        "keywords": ['input', 'prompt', 'validation', 'regex', 'capture', 'demographic', 'age', 'gender', 'city',
                     'lead'],
        "module_context": ["journey builder", "bot studio", "journey"],
        "source_boosts": {
            "prompt-nodes": 5.0,
            "timeout-in-prompt-nodes": 4.0,
            "free-text-node": 4.0,
            "number-node": 3.0,
            "email-node": 2.5,
        },
        "source_penalties": {
            "whatsapp-carousel": -5.0, "send-message-node": -5.0,
            "journey-builder-platform-upgrade-and-node-deprecation": -5.0,
            "ctx-goal-nodes-and-conversions-api": -5.0,
        },
        "display": "Prompt Node",
        "page_display": "Prompt Nodes",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation points to **Prompt Node** for prompt-based capture and **Free Text Node** for free-form typed input in a journey.\n"
                "\n"
                "Recommended setup\n"
                "- Add a **Prompt Node** when you need a prompt-based user-input step.\n"
                "- Use **Free Text Node** when the clearest need is to capture a free-form typed answer such as a name, feedback, or other open text.\n"
                "- Configure the question/message and validation rules.\n"
                "- To save the reply for later use, store it in a variable: use **Manage Variables** to define the variable, and connect the captured output to that variable or use **Modify Variable Node** downstream.\n"
                "\n"
                "Relevant docs\n"
                "- Prompt Nodes (capture user details, questions). Timeout and fallback: Timeout in Prompt Nodes.\n"
                "- Free Text Node supports miscellaneous typed inputs, regex-based validation, retries, and storing the answer in a variable.\n"
                "- To reuse the value: Manage Variables, Modify Variable Node.\n"
                "\n"
                "Follow-up question\n"
                "- Do you want the documented capture node, the variable-storage step, or both?"
            ),
        },
        "compare_blurb": "You need to capture text or free-form user input in a journey.",
        "related": ["manage_variables", "modify_variable"],
    },
    {
        "id": "whatsapp_flow",
        "aliases": [
            "flow trigger", "launch a whatsapp flow", "whatsapp flow node",
            "whatsapp flows", "whatsapp flows component", "flows component",
            "flows screen", "navigate to next screen", "navigate to another screen",
            "optin component", "opt in component", "on-click-action", "on click action",
            "embedded link", "read more hypertext", "clickable text flow",
            "whatsapp flows ui", "whatsapp flow screen", "whatsapp flow component",
        ],
        "keywords": ['flow', 'flows', 'whatsapp'],
        "module_context": ["journey builder", "whatsapp flow"],
        "source_boosts": {"whatsapp-flows": 8.0},
        "source_penalties": {"whatsapp-pricing": -4.0, "waba-setup-detailed": -4.0},
        "display": "WhatsApp Flow Node",
        "page_display": "WhatsApp Flow Node",
        "module": "Bot Studio",
        "templates": {
            "setup": (
                "The documentation indicates you should use the `WhatsApp Flow Node` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Add the `WhatsApp Flow Node` at the point in the journey where the flow should be sent.\n"
                "- Configure the required fields available in the WhatsApp Flow Node.\n"
                "- Use that node to trigger the WhatsApp Flow from the user journey."
            ),
        },
        "compare_blurb": "You need to trigger a WhatsApp Flow from a journey.",
        "related": [],
    },
    {
        "id": "reassign_chat",
        "aliases": [
            "reassign a chat", "reassign chat", "reassign a conversation",
            "one agent to another", "another agent",
            "assigned to another agent", "different agent",
            "team assignment behavior", "agent assignment behavior",
            "move chats to a different agent",
            "changing agent or team assignment behavior",
        ],
        "keywords": ['reassign', 'reassignment'],
        "module_context": ["agent assist", "agent console", "chat"],
        "source_boosts": {
            "chat-management-assignment-rules": 5.0,
            "assignment-enhancements-in-console-7-0": 5.0,
        },
        "source_penalties": {
            "response-management-auto-replies-and-customer-satisfaction": -6.0,
        },
        "display": "Assignment Rules",
        "page_display": "Chat Management: Assignment Rules",
        "module": "Agent Assist",
        "templates": {
            "setup": (
                "The closest documented control is `Assignment Rules` in Agent Assist.\n"
                "\n"
                "Exact UI path\n"
                "- `Agent Assist -> Settings -> Chat Management -> Assignment Rules`\n"
                "\n"
                "Documented setup\n"
                "- Open `Assignment Rules` and add or edit the relevant rule.\n"
                "- Define the conditions for the chat routing logic.\n"
                "- Choose `Sticky Assignment` or a `Team/Agent Name` as the assignment outcome.\n"
                "- Click `Save`.\n"
                "\n"
                "Related documented behavior\n"
                "- Automatic assignment requires an `Agent Handover Node` on the bot journey.\n"
                "- `Sticky Assignment` controls whether reopened chats go back to the same agent who previously handled them.\n"
                "\n"
                "What I could not verify from the available documentation\n"
                "- A separate step-by-step manual \"reassign this open chat now\" action in the agent console is not explicitly documented on the retrieved pages."
            ),
        },
        "compare_blurb": "You need to reassign or route chats between agents.",
        "related": ["assignment_rules", "agent_transfer"],
    },

    # ---- Agent Assist pages ----
    {
        "id": "business_hours",
        "aliases": [
            "business hours", "business hour",
            "after hours at the wrong time", "after hours timing",
            "working hour windows", "team support schedules",
            "support schedules", "schedule logic",
            "in hours versus after hours support timing",
            "team specific support timing",
            "business hour settings live",
            "support timing needs correction",
            "team support schedules for after hours routing",
            "working hour windows for agent assist teams",
            "business hour configuration",
            "checkinbusinesshour",
            "checkinbusinesshour api",
            "checkInBusinessHour",
            "check in business hour",
            "check in business hour api",
            "business hour api",
            "business hours api",
            "business hours api endpoint"
        ],
        "keywords": ['hours', 'schedule', 'offline'],
        "module_context": [],
        "source_boosts": {"user-management-business-hours": 5.0},
        "source_penalties": {"views": -3.0, "android-native": -3.0},
        "display": "User Management: Business Hours",
        "page_display": "User Management: Business Hours",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- User Management: Business Hours\nRelevant details\n- Use this page to configure team working hours and the in-hours versus after-hours schedule.",
            "setup": "Exact page\n- User Management: Business Hours\n- Configure business hours there for in-hours versus after-hours behavior.",
        },
        "compare_blurb": "You need support schedule and working-hour configuration.",
        "related": ["auto_replies", "assignment_rules"],
    },
    {
        "id": "auto_replies",
        "aliases": [
            "customer facing away messages", "customer facing away",
            "customer auto reply sent outside support availability",
            "wrong away message", "away message",
            "away reply", "away replies",
            "customer reminders configured",
            "inactive conversations", "customer facing reminders",
            "system resolved chat responses",
            "customer reminder behavior rather than agent reminder behavior",
            "inactive customers not agents",
            "auto replies", "away response",
            "customer inactivity reminders",
            "customer reminder behavior",
            "after hours reply", "response behavior",
        ],
        "keywords": ['reply', 'replies', 'auto', 'welcome', 'reminder'],
        "module_context": [],
        "source_boosts": {"response-management-auto-replies-and-customer-satisfaction": 5.0},
        "source_penalties": {"views": -3.0, "user-management-teams": -3.0},
        "display": "Response Management: Auto Replies & Customer Satisfaction",
        "page_display": "Response Management: Auto Replies & Customer Satisfaction",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Response Management: Auto Replies & Customer Satisfaction\nRelevant details\n- Use this page for away messages, customer reminders, and responses sent when chats are resolved.",
        },
        "compare_blurb": "You need customer-facing away replies, reminders, and resolved-chat responses.",
        "related": ["business_hours"],
    },
    {
        "id": "assignment_rules",
        "aliases": [
            "assignment rules", "channel and tags",
            "routing to the expected team",
            "routing depends on tags and channel",
            "add assignment rules", "configure assignment rules",
            "assign chats to agents", "chat assignment",
            "agent routing", "team routing",
        ],
        "keywords": ['assignment', 'routing', 'assign'],
        "module_context": ["agent assist"],
        "source_boosts": {"chat-management-assignment-rules": 5.0},
        "source_penalties": {"android-native": -3.0},
        "display": "Chat Management: Assignment Rules",
        "page_display": "Chat Management: Assignment Rules",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Chat Management: Assignment Rules\n- `Agent Assist -> Settings -> Chat Management -> Assignment Rules`",
            "setup": (
                "The documentation indicates you should use `Assignment Rules` for this pattern.\n"
                "\n"
                "Recommended setup\n"
                "- Open `Agent Assist -> Settings -> Chat Management -> Assignment Rules`.\n"
                "- Click to add a new rule or edit an existing one.\n"
                "- Configure the rule name and conditions (channel, tags, or team).\n"
                "- Assign to a specific agent or team based on the conditions.\n"
                "- Enable `Sticky Assignment` if reopened chats should return to the same agent.\n"
                "- Click `Save` to activate the rule.\n"
                "\n"
                "Prerequisites\n"
                "- An `Agent Handover Node` on the bot journey is required for automatic assignment.\n"
                "\n"
                "Available options\n"
                "- Default Assignment Rule, Sticky Assignment, External Assignment Rule, Tag-based assignment.\n"
                "\n"
                "Useful related components\n"
                "- If agents are unavailable, the system retries assignment for the next 30 minutes."
            ),
        },
        "compare_blurb": "You need tag-based or team-based chat routing.",
        "related": ["business_hours", "agent_transfer"],
    },
    {
        "id": "sticky_assignment",
        "aliases": [
            "sticky assignment", "previous assignee",
            "same agent handling", "sticky ownership",
            "bouncing to new agents", "reopened support threads",
            "reopened thread same owner",
            "stick to the same agent", "stick to the same",
            "same agent", "same owner",
            "reopened conversations", "reopened chat",
        ],
        "keywords": ['sticky', 'reopened'],
        "module_context": [],
        "source_boosts": {"chat-management-assignment-rules": 5.0},
        "source_penalties": {},
        "display": "Sticky Assignment",
        "page_display": "Chat Management: Assignment Rules",
        "module": "Agent Assist",
        "templates": {
            "behavior": "What happens\n- `Sticky Assignment` controls whether reopened chats go back to the previous owner/agent when possible.",
        },
        "compare_blurb": "You need to control whether reopened chats return to the same agent.",
        "related": ["assignment_rules"],
    },
    {
        "id": "live_monitoring",
        "aliases": [
            "ongoing chats no rule matched chats and agent availability",
            "response metrics as well as active busy and offline counts",
            "queue pressure before assignment alongside agent status",
            "real time monitoring of assignment backlog and response times",
            "waiting for assignment volume in real time",
            "live assignment queues and current agent state counts together",
            "live counts for available occupied and offline support agents",
            "available occupied and offline support agents",
            "available occupied and offline agent counts live",
            "ongoing chats bot chats and no rule matched conversations",
            "agent state plus unresolved queue signals",
            "wait time related metrics",
            "piling up before assignment",
            "waiting for assignment and no rule matched signals",
            "live monitoring dashboard", "live monitoring",
            "wait time metrics", "agent state metrics",
            "agent availability", "live agent",
        ],
        "keywords": ['monitoring', 'dashboard', 'queue'],
        "module_context": [],
        "source_boosts": {"live-monitoring-dashboard-real-time-chat-analytics-and-performance-insights": 5.0},
        "source_penalties": {"agent-timesheet": -3.0},
        "display": "Live Monitoring Dashboard",
        "page_display": "Live Monitoring Dashboard",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Live Monitoring Dashboard\nRelevant details\n- Use this dashboard for queue signals like `Waiting for Assignment`, ongoing chats, and agent-state metrics.",
        },
        "compare_blurb": "You need real-time queue, assignment, and agent-state metrics.",
        "related": [],
    },

    # ---- Bot Studio pages ----
    {
        "id": "test_your_bot",
        "aliases": [
            "test your bot", "test my bot", "message log",
            "validate trigger inputs before publishing a journey",
            "inspect backend payloads while testing a flow",
            "debug executed nodes and payload details during bot testing",
            "test the journey before it is live on a channel",
            "test a journey", "test the journey",
            "message log basics and payload details",
            "bot behaves oddly in the test widget",
            "wrong path after a user message",
            "wrong branch in a journey",
            "should i debug in test your bot before checking live channel behavior",
            "troubleshoot inside test your bot or on the live channel first",
            "where do i test a bot before going live",
            "backend json", "raw payload",
            "payload debugging", "inspect payloads",
            "debugging before go live",
        ],
        "keywords": ['test', 'debug', 'payload'],
        "module_context": [],
        "source_boosts": {"test-your-bot": 5.0},
        "source_penalties": {
            "about-bot-studio": -3.0,
            "conversational-path": -3.0,
            "ctx-goal-nodes-and-conversions-api": -3.0,
        },
        "display": "Test your Bot",
        "page_display": "Test your Bot",
        "module": "Bot Studio",
        "templates": {
            "page_lookup": "Exact page\n- Test your Bot\nRelevant details\n- Use `Message Log` to validate trigger inputs, inspect executed nodes, and review backend payloads before go-live.",
        },
        "compare_blurb": "You need to test, debug, and inspect journey behavior before go-live.",
        "related": ["save_deploy"],
    },
    {
        "id": "save_deploy",
        "aliases": [
            "save vs save and deploy", "save and deploy",
            "save vs deploy", "save & deploy",
            "saved changes are not yet live on the channel",
            "concept explains why saved",
            "not yet live on the channel",
            "draft is updated but production behavior is still old",
            "production behavior is still old",
            "saved versus actually live",
            "merely saved versus actually live",
            "pushing live behavior", "push it live", "push live",
            "live rollout", "deployment status",
            "verify live", "go live and deploy",
            "gap between saving progress and pushing live",
            "customers still see the old bot",
            "production bot still behaves old",
            "production still shows the old journey",
            "changes are merely saved versus actually live",
            "testing looks right but customers still see the old bot",
            "live channel still see old behavior",
            "live channel behavior after deployment",
        ],
        "keywords": ['deploy', 'publish', 'rollout'],
        "module_context": [],
        "source_boosts": {"save-vs-save-deploy": 5.0},
        "source_penalties": {
            "journey-builder-legacy": -3.0,
            "static-flows": -3.0,
            "how-do-the-elements-of-bot-studio-work-together": -3.0,
        },
        "display": "Save Vs Save & Deploy",
        "page_display": "Save Vs Save & Deploy",
        "module": "Bot Studio",
        "templates": {
            "page_lookup": (
                "Exact page\n"
                "- Save Vs Save & Deploy\n"
                "- Save Deploy behavior for making Bot Studio changes live on the channel.\n"
                "Use Save when\n"
                "- `Save` stores progress in Bot Studio.\n"
                "Use Save & Deploy when\n"
                "- `Save & Deploy` pushes the latest saved changes live to the channel."
            ),
            "compare": (
                "Use Save when\n"
                "- `Save` stores your progress in Bot Studio.\n"
                "Use Save & Deploy when\n"
                "- `Save & Deploy` pushes the saved bot to live channels."
            ),
            "behavior": (
                "Exact page\n"
                "- Save Vs Save & Deploy\n"
                "Use Save when\n"
                "- `Save` stores progress in Bot Studio.\n"
                "Use Save & Deploy when\n"
                "- `Save & Deploy` pushes the latest saved changes live to the channel."
            ),
        },
        "compare_blurb": "You need to understand the gap between saving and deploying live.",
        "related": ["test_your_bot"],
    },
    {
        "id": "prompt_timeout",
        "aliases": [
            "never replies to a prompt in time",
            "prompt timeouts seem too aggressive",
            "timeout in prompt nodes", "prompt node timeout",
            "prompt node times out", "times out",
        ],
        "keywords": ['timeout'],
        "module_context": [],
        "source_boosts": {"timeout-in-prompt-nodes": 5.0},
        "source_penalties": {"carousel": -3.0, "send-message-node": -3.0},
        "display": "Timeout in Prompt Nodes",
        "page_display": "Timeout in Prompt Nodes",
        "module": "Bot Studio",
        "templates": {
            "behavior": "Exact page\n- Timeout in Prompt Nodes\nRelevant details\n- This page explains timeout duration, what happens when the user does not reply in time, and the fallback path.",
        },
        "compare_blurb": "You need to understand prompt timeout and fallback behavior.",
        "related": ["prompt_node"],
    },
    {
        "id": "bot_variables_in_nodes",
        "aliases": [
            "variable types documented",
            "how variables can be mapped directly into nodes",
            "interpolation syntax inside message nodes",
        ],
        "keywords": ['variable', 'variables'],
        "module_context": ["journey builder", "bot studio"],
        "source_boosts": {"manage-variables": 4.0, "modify-variable-node": 3.0},
        "source_penalties": {},
        "display": "Manage Variables",
        "page_display": "Manage Variables",
        "module": "Bot Studio",
        "templates": {
            "behavior": (
                "What the docs confirm\n"
                "- Use `Bot Studio -> Manage Variables` to create or select variables used in Journey Builder.\n"
                "- The docs say variables can be mapped directly into nodes for data handling or personalization.\n"
                "- If you need to update or transform a value, use `Modify Variable Node`.\n"
                "Supported variable details\n"
                "- Variable types documented are `Local`, `Global`, `System`, `Constant`, and `CDP`.\n"
                "- Documented system variables include `user_input`, `channel`, `user_name`, `ai_intent`, and `payloadJson`.\n"
                "What the docs do not confirm\n"
                "- The current docs do not clearly specify the exact interpolation syntax inside message nodes."
            ),
        },
        "compare_blurb": "You need to understand how variables work inside journey nodes.",
        "related": ["manage_variables", "modify_variable"],
    },

    # ---- Channels ----
    {
        "id": "instagram",
        "aliases": [
            "go live with instagram",
            "instagram conversations are landing in the wrong journey",
            "instagram is connected but traffic is not entering the intended flow",
            "journeys active on instagram dm",
            "configure or review instagram go live behavior",
            "instagram go live behavior documented for bot routing",
        ],
        "keywords": ['instagram'],
        "module_context": [],
        "source_boosts": {"go-live-with-instagram": 5.0},
        "source_penalties": {"welcome-to-gupshup-console": -3.0, "about-bot-studio": -3.0},
        "display": "Go Live with Instagram",
        "page_display": "Go Live with Instagram",
        "module": "Channels",
        "templates": {
            "page_lookup": "Exact page\n- Go Live with Instagram\nRelevant details\n- Use this page to connect Instagram and ensure Bot Studio journeys are active on Instagram DM.",
        },
        "compare_blurb": "You need to connect Instagram and route DM traffic to bot journeys.",
        "related": [],
    },
    {
        "id": "retain_history",
        "aliases": [
            "retain customer chat history",
            "repeat anonymous visitors",
            "retained customer chat history configured for the web widget",
            "returning customers see earlier conversation context",
            "same browser should resume earlier chat context",
            "prior web widget chat context",
            "earlier conversation context",
        ],
        "keywords": ['history', 'retain', 'anonymous'],
        "module_context": [],
        "source_boosts": {"retain-customer-chat-history": 5.0},
        "source_penalties": {"retargeting": -3.0, "ads-management": -3.0},
        "display": "Retain Customer Chat History",
        "page_display": "Retain Customer Chat History",
        "module": "Channels",
        "templates": {
            "page_lookup": "Exact page\n- Retain Customer Chat History\nRelevant details\n- Use this page for retained web-widget chat context for returning users on the same browser/device.",
            "behavior": "Exact page\n- Retain Customer Chat History\nRelevant details\n- Use this page for retained web-widget chat context for returning users on the same browser/device.",
        },
        "compare_blurb": "You need web-widget chat history retention for returning users.",
        "related": [],
    },
    {
        "id": "rcs",
        "aliases": [
            "rcs", "rich communication services",
            "rcs agent", "rcs setup", "rcs authentication",
            "rcs messaging", "rcs templates", "rcs webhooks",
            "rcs api", "send rcs messages", "rcs agent setup",
            "how to set up rcs", "rcs vs sms", "rcs channel",
            "rcs business messaging", "dotgo", "rbm hub",
            "rcs message delivery", "rcs rich cards",
            "rcs template approval", "rcs client credentials",
            "rcs oauth2", "rcs callback", "rcs webhook setup",
        ],
        "keywords": ['rcs', 'rich', 'communication', 'services', 'dotgo', 'rbm', 'messaging'],
        "module_context": ["channels", "messaging"],
        "source_boosts": {
            "kb/channels/rcs-overview.md": 5.0,
            "kb/channels/rcs-quickstart.md": 4.5,
            "kb/channels/rcs-faq.md": 4.0,
            "kb/channels/rcs-agent-setup.md": 4.5,
            "kb/channels/rcs-console-agent-setup.md": 4.5,
            "kb/channels/rcs-authentication.md": 4.0,
            "kb/channels/rcs-messaging-api.md": 3.5,
            "kb/channels/rcs-templates.md": 3.5,
            "kb/channels/rcs-console-templates.md": 3.5,
            "kb/channels/rcs-webhooks-and-callbacks.md": 3.0,
            "kb/channels/rcs-api-reference.md": 2.5,
            "kb/channels/rcs-console-faq.md": 4.0,
            "kb/channels/rcs-google-search-p2a.md": 3.5,
            "kb/campaign-manager/rcs-console-campaigns.md": 3.5,
        },
        "source_penalties": {
            "whatsapp-business-api": -2.0,
            "instagram": -2.0,
            "web": -2.0,
        },
        "display": "RCS (Rich Communication Services)",
        "page_display": "RCS (Rich Communication Services)",
        "module": "Channels",
        "templates": {
            "page_lookup": "Exact pages\n- RCS Overview\n- RCS Quickstart\n- RCS FAQ\nRelevant details\n- RCS is a rich messaging channel for brands to send interactive messages with media, templates, and webhooks.",
            "definition": "RCS (Rich Communication Services) is a modern messaging channel that enables brands to send rich, interactive messages to users on RCS-capable devices. It provides higher engagement than SMS with media support, interactive buttons, and delivery tracking.",
            "setup": "To set up RCS:\n1. Register as an RCS Agent with Dotgo RBM Hub\n2. Create and approve message templates\n3. Configure OAuth2 authentication with client credentials\n4. Implement message sending API calls\n5. Set up webhooks for incoming messages and callbacks",
        },
        "compare_blurb": "You need rich messaging with templates, media, and webhooks for global reach.",
        "related": ["whatsapp_business_api", "instagram", "webhooks"],
    },

    {
        "id": "sms_registration",
        "aliases": [
            "sms registration", "register for sms", "register sms account",
            "sms account registration", "sms account setup", "how to register for sms",
            "register my account for sms", "register account for sms sending",
            "sms sending registration", "sms dlt registration", "dlt registration",
            "dlt registration guide", "register sms sender", "sms sender registration",
            "enable sms sending", "set up sms", "sms setup", "activate sms",
            "sms onboarding", "sms sender id", "sms tsp registration",
            "register sms", "start sending sms", "send sms from gupshup",
        ],
        "keywords": ["sms", "dlt", "tsp", "registration", "sender"],
        "module_context": ["channels", "sms"],
        "source_boosts": {"dlt-registration-guide": 6.0},
        "source_penalties": {
            "unlinking-your-instagram-account": -5.0,
            "rcs-overview": -2.0,
            "rcs-quickstart": -2.0,
        },
        "display": "SMS Account Registration",
        "page_display": "SMS DLT Registration",
        "module": "Channels",
        "related": ["rcs", "webhooks"],
    },
    {
        "id": "sms_otp",
        "aliases": [
            "otp", "otp validation", "sms otp", "one time password",
            "otp via sms", "sms one time password", "send otp",
            "otp delivery", "otp not received", "otp setup",
        ],
        "keywords": ["otp", "one time password", "sms otp"],
        "module_context": ["channels", "sms"],
        "source_boosts": {},
        "source_penalties": {
            "api-node-http-status-code-branching": -5.0,
        },
        "display": "SMS OTP",
        "page_display": "SMS OTP / One-Time Passwords",
        "module": "Channels",
        "related": ["sms_registration"],
    },
    {
        "id": "voice_ai",
        "aliases": [
            "voice ai", "voice channel", "whatsapp voice", "voice sip",
            "pstn", "voice calls", "inbound calls", "outbound calls",
            "sip calls", "voice over whatsapp", "voice call setup",
            "ivr", "dtmf", "voice bot", "voice journey",
        ],
        "keywords": ["voice", "sip", "pstn", "ivr", "dtmf", "inbound", "outbound"],
        "module_context": ["channels", "integrations"],
        "source_boosts": {
            "whatsapp-voice-sip-overview": 5.0,
            "whatsapp-voice-overview-and-inbound-calls": 4.5,
            "whatsapp-voice-sip-inbound-calls": 4.0,
            "whatsapp-voice-sip-outbound-calls": 4.0,
            "whatsapp-voice-outbound-calls-session-and-permissions": 3.5,
            "whatsapp-voice-sip-network-and-media": 3.0,
            "whatsapp-voice-sip-call-permissions-and-errors": 3.0,
            "whatsapp-voice-sip-operations-faq": 3.0,
            "whatsapp-voice-cdr-insights-and-agent-analytics": 2.5,
        },
        "source_penalties": {
            "custom-integrations.md": -3.0,
        },
        "display": "Voice AI / WhatsApp Voice",
        "page_display": "Voice AI / WhatsApp Voice (SIP)",
        "module": "Channels",
        "related": ["custom_integrations"],
    },

    # ---- Integrations ----
    {
        "id": "webhooks",
        "aliases": [
            "add a webhook callback url",
            "configure campaign related callback events",
            "which webhook page should i open",
            "where in the console do i add a webhook callback url",
            "configure webhooks", "webhooks in the console",
        ],
        "keywords": ['webhook', 'webhooks', 'callback'],
        "module_context": [],
        "source_boosts": {"integrations/webhooks": 5.0},
        "source_penalties": {"others-webhooks": -3.0},
        "display": "Webhooks",
        "page_display": "Webhooks",
        "module": "Integrations",
        "templates": {
            "page_lookup": "Exact page\n- Webhooks\n- Gupshup Console → App → Integration → Webhooks",
            "schema": (
                "Key fields to store\n"
                "- Store delivery statuses like `SENT`, `DELIVERED`, `READ`, and `FAILED`.\n"
                "- Preserve fields such as `eventType`, `externalId`, `cause`, `errorCode`, `destAddr`, `srcAddr`, `eventTs`, `conversation.id`, and `pricing.category`."
            ),
        },
        "compare_blurb": "You need live callback data and delivery-event identifiers.",
        "related": ["campaign_analytics", "webhook_delivery"],
    },
    {
        "id": "webhook_delivery",
        "aliases": [
            "warehouse for delivery state tracking",
            "delivery status values matter most",
            "payload attributes should we preserve",
            "model sent delivered read and failed webhook events",
            "lose delivery identifiers",
            "which webhook fields should we warehouse",
            "downstream webhook reporting",
            "delivery statuses", "message lifecycle statuses",
            "delivery timelines", "delivery events",
            "recipient level delivery",
        ],
        "keywords": ['delivery', 'statuses', 'lifecycle'],
        "module_context": [],
        "source_boosts": {
            "integrations/webhooks": 4.0,
            "workflows/webhooks-to-delivery-analytics": 4.0,
        },
        "source_penalties": {"automated-campaign-analytics": -3.0},
        "display": "Webhooks To Delivery Analytics",
        "page_display": "Webhooks To Delivery Analytics",
        "module": "Workflows",
        "templates": {
            "schema": (
                "Key fields to store\n"
                "- Store delivery statuses like `SENT`, `DELIVERED`, `READ`, and `FAILED`.\n"
                "- Preserve fields such as `eventType`, `externalId`, `cause`, `errorCode`, `destAddr`, `srcAddr`, `eventTs`, `conversation.id`, and `pricing.category`."
            ),
        },
        "compare_blurb": "You need the page that connects webhook delivery events to campaign reporting.",
        "related": ["webhooks", "campaign_analytics"],
    },

    # ---- Campaign & Goals ----
    {
        "id": "campaign_analytics",
        "aliases": [
            "campaign analytics", "response file", "link tracking report",
            "click through rate", "click through rates",
            "click through or campaign metrics",
            "campaign metrics", "campaign manager metrics",
            "unique clicks", "total clicks",
            "dropped", "failed",
            "defines dropped and failed campaign outcomes",
            "inspect campaign click metrics after a campaign is sent",
            "campaign level delivery timelines",
            "meaning of campaign result labels like dropped",
            "timewise delivery events for all phone numbers",
            "click metrics", "delivery performance",
        ],
        "keywords": ['campaign', 'clicks', 'dropped'],
        "module_context": [],
        "source_boosts": {
            "campaign-analytics": 5.0,
            "how-to-measure-click-through-rates": 2.0,
        },
        "source_penalties": {"campaign-and-ctx-ad-preview": -3.0, "dashboard": -3.0},
        "display": "Campaign Analytics",
        "page_display": "Campaign Analytics",
        "module": "Campaign Manager",
        "templates": {
            "setup": (
                "The documentation indicates you should use **Campaign Analytics** in Campaign Manager for this pattern.\n"
                "\n"
                "What you can review\n"
                "- Delivery and read outcomes, plus click metrics such as unique clicks and total clicks.\n"
                "- Definitions for outcomes like `Dropped` and `Failed`, and link-tracking / CTR-style reporting where documented.\n"
                "- The response file and related reports for inspecting performance after a send.\n"
                "\n"
                "Open **Campaign Analytics** from your campaign workflow to review these metrics."
            ),
            "page_lookup": "Exact page\n- Campaign Analytics\nRelevant details\n- Use this page for campaign delivery outcomes, click metrics, and definitions like `Dropped` and `Failed`.",
            "definition": "Exact page\n- Campaign Analytics\nRelevant details\n- Use this page for click-through rate, unique clicks, and total clicks after a campaign is sent.",
        },
        "compare_blurb": "You need delivery, read, and click performance.",
        "related": ["goal_analytics", "ctwa_to_goals"],
    },
    {
        "id": "ctwa_to_goals",
        "aliases": [
            "ctwa page explains why only ad journeys are available during connection",
            "ctwa bot connection flow documented from connect bot through publish",
            "ctwa bot connection procedure",
            "converting the journey for ctwa and then publishing it live",
            "what step after choosing the bot journey actually activates the ctwa setup",
            "connect ctwa or ads to goals",
            "connect ctwa to goals",
            "ctwa or ads to goals",
            "ads to goals",
            "ad journeys appear", "ad journey",
            "ctwa campaign", "after a ctwa",
            "ctwa traffic", "ctwa driven",
        ],
        "keywords": ['ctwa', 'ad'],
        "module_context": ["ctwa"],
        "source_boosts": {"ctwa-to-bot-to-goals": 5.0},
        "source_penalties": {"ctx-goal-nodes-and-conversions-api": -3.0, "creating-a-ctwa-ad": -3.0},
        "display": "Ctwa To Bot To Goals",
        "page_display": "Ctwa To Bot To Goals",
        "module": "CTX",
        "templates": {
            "setup": (
                "The documentation describes linking **CTWA** (Click-to-WhatsApp) traffic to a bot journey and **goals**.\n"
                "\n"
                "Documented flow\n"
                "- Use the **CTWA to Bot to Goals** workflow to connect your bot, choose the `Ad Journey`, and publish so campaign traffic can enter the journey.\n"
                "- Use **Goal Node** in the journey where milestones should count toward **Goal Analytics**.\n"
                "- Review **Goal Analytics** for conversion-style metrics when configured.\n"
                "\n"
                "Exact UI labels can vary; map your campaign and goal names to the documented CTWA and goal setup steps."
            ),
            "page_lookup": "Exact page\n- Ctwa To Bot To Goals\nRelevant details\n- Use this workflow page for connecting CTWA traffic to a bot journey, selecting the `Ad Journey`, and publishing it live.",
        },
        "compare_blurb": "You need the CTWA-to-bot workflow that connects campaign traffic to the goal path.",
        "related": ["campaign_analytics", "goal_analytics"],
    },
    {
        "id": "goal_analytics",
        "aliases": [
            "goal analytics page explains goal achieved versus unique users",
            "analytics page explains goal achieved versus unique users",
            "open goal analytics for a configured goal",
            "milestone level goal records with source fields",
            "source type documented for ctwa or campaign driven goal traffic",
            "goal metric definitions and milestone export fields",
            "goal achieved", "unique users", "goal analytics",
            "goal conversions", "goal completion",
            "conversions are missing",
        ],
        "keywords": ['goal', 'conversions'],
        "module_context": [],
        "source_boosts": {"goal-analytics": 5.0},
        "source_penalties": {"ctx-goal-nodes-and-conversions-api": -3.0},
        "display": "Goal Analytics",
        "page_display": "Goal Analytics",
        "module": "Goals",
        "templates": {
            "page_lookup": "Exact page\n- Goal Analytics\nRelevant details\n- Use this page for goal metric definitions like `Goal Achieved` and `Unique Users`, and for milestone export/source fields.",
            "definition": "Exact page\n- Goal Analytics\nRelevant details\n- This page defines both `Goal Achieved` and `Unique Users`.",
        },
        "compare_blurb": "You need post-click conversion performance and goal completion data.",
        "related": ["campaign_analytics", "ctwa_to_goals"],
    },
    # ---- Phase 4a: double-zero categories ----
    {
        "id": "expression_library",
        "aliases": [
            "expression library", "expression functions", "build expression",
            "modify variable expression", "expression editor",
            "data manipulation expression", "pre built functions",
            "expression instead of code node", "expression library functions",
        ],
        "keywords": ['expression', 'manipulation'],
        "module_context": ["bot studio"],
        "source_boosts": {
            "expression-library-in-journey-builder-canvas": 6.0,
            "extracting-and-manipulating-data-using-expression-library-functions": 5.0,
        },
        "source_penalties": {},
        "display": "Expression Library",
        "page_display": "Expression Library in Journey Builder Canvas",
        "module": "Bot Studio",
        "templates": {
            "page_lookup": "Exact page\n- Expression Library in Journey Builder Canvas\nRelevant details\n- Use the Expression Library in the Modify Variable node to manipulate data with pre-built functions instead of custom Code Nodes.",
            "definition": "Exact page\n- Expression Library\nRelevant details\n- The Expression Library provides pre-built functions for data manipulation directly in the Modify Variable node, eliminating the need for custom code nodes.",
            "setup": "Exact page\n- Expression Library\nRelevant details\n- Open the Modify Variable node, select Expression from the Modifier dropdown, click Build Expression, add sample values, and test before saving.",
        },
        "compare_blurb": "Use the Expression Library for no-code data manipulation in the Modify Variable node.",
        "related": ["modify_variable"],
    },
    {
        "id": "wait_for_event",
        "aliases": [
            "wait for event", "wait for event node", "pause bot execution",
            "wait for user input", "event timeout", "wait node",
            "hold the flow", "inactivity nudge", "wait for trigger",
        ],
        "keywords": ['wait', 'pause', 'inactivity'],
        "module_context": ["bot studio"],
        "source_boosts": {"wait-for-event": 6.0},
        "source_penalties": {},
        "display": "Wait for Event Node",
        "page_display": "Wait for Event",
        "module": "Bot Studio",
        "templates": {
            "page_lookup": "Exact page\n- Wait for Event\nRelevant details\n- Use the Wait for Event Node to pause bot execution until a specific user input or time-based trigger occurs.",
            "definition": "Exact page\n- Wait for Event\nRelevant details\n- The Wait for Event Node pauses the bot's execution and waits for a specific user input or a time-based trigger before proceeding. Maximum timeout is 24 hours.",
            "setup": "Exact page\n- Wait for Event\nRelevant details\n- Add the Wait for Event Node in Journey Builder, configure the event type and timeout duration, then Save & Deploy.",
        },
        "compare_blurb": "Use the Wait for Event Node to pause bot flow until a user event or timeout occurs.",
        "related": ["prompt_node", "trigger_event"],
    },
    {
        "id": "address_node",
        "aliases": [
            "address node", "collect address", "address form",
            "whatsapp address", "waba address", "location collection",
            "address collection node",
        ],
        "keywords": ['address', 'location'],
        "module_context": ["bot studio"],
        "source_boosts": {"address-node": 6.0},
        "source_penalties": {},
        "display": "Address Node",
        "page_display": "Address Node",
        "module": "Bot Studio",
        "templates": {
            "page_lookup": "Exact page\n- Address Node\nRelevant details\n- Use the Address Node to collect user addresses via a WhatsApp form. Supported WABA regions include India and Singapore.",
            "definition": "Exact page\n- Address Node\nRelevant details\n- The Address Node sends an address form on WhatsApp for users to input their details. Configure by selecting India or Singapore as the WABA region.",
            "setup": "Exact page\n- Address Node\nRelevant details\n- Add the Address Node in Journey Builder, select the WABA region (India or Singapore), deploy the journey, and users will receive the address form on WhatsApp.",
        },
        "compare_blurb": "Use the Address Node for collecting user addresses via WhatsApp forms.",
        "related": ["prompt_node"],
    },
    {
        "id": "ai_node",
        "aliases": [
            "ai node", "ai admin node", "link ai workspace",
            "ai enabled journey", "ai faq", "ai workspace node",
            "connect ai admin", "trained workspace",
        ],
        "keywords": ['workspace'],
        "module_context": ["bot studio"],
        "source_boosts": {"ai-node": 6.0},
        "source_penalties": {},
        "display": "AI Node",
        "page_display": "AI Node",
        "module": "Bot Studio",
        "templates": {
            "page_lookup": "Exact page\n- AI Node\nRelevant details\n- Use the AI Node to link journeys with trained AI Admin workspaces for answering customer FAQs.",
            "definition": "Exact page\n- AI Node\nRelevant details\n- The AI Node links Journey Builder journeys with trained AI Admin workspaces. When a user asks a query, the AI-enabled journey provides the best relevant answer.",
            "setup": "Exact page\n- AI Node\nRelevant details\n- Add the AI Node in Journey Builder, select the trained AI Admin workspace, configure the response format, then Save & Deploy.",
        },
        "compare_blurb": "Use the AI Node to connect Journey Builder with AI Admin trained workspaces.",
        "related": ["prompt_node"],
    },
    {
        "id": "ai_trigger_handover",
        "aliases": [
            "ai trigger", "ai trigger event", "hands over to an ai bot",
            "hand over to an ai bot", "hand over context", "handover to ai bot",
            "handover to an ai bot", "structured bot to ai bot",
            "structured bot hands over", "bot to ai bot handover",
            "rule bot to ai bot", "pass context to ai bot",
            "pass context to an ai bot", "context handover to ai",
            "ai bot receive context", "ai bot receive and use the answers",
            "context collected by structured bot", "ai bot takeover",
            "entity variable mapping ai trigger", "ai trained intent handover",
            "trained intents trigger a journey", "intent based entities",
            "entity to variable mapping",
        ],
        "keywords": ['entities', 'entity', 'intents', 'handover'],
        "module_context": ["bot studio"],
        "source_boosts": {"ai-trigger-event": 6.0, "manage-variables": 3.0},
        "source_penalties": {},
        "display": "AI Trigger Event",
        "page_display": "AI Trigger Event",
        "module": "Bot Studio",
        "templates": {
            "page_lookup": (
                "Exact page\n- AI Trigger Event\nRelevant details\n"
                "- AI Trigger (available with AI Recipe only) fires a journey when an intent trained in AI Admin is "
                "detected, and it retains the context of that intent plus any entities mentioned in the user's message."
            ),
            "definition": (
                "Exact page\n- AI Trigger Event\nRelevant details\n"
                "- AI Trigger is a journey-trigger type (AI Recipe only) selected when intents are trained in AI "
                "Admin; the journey fires when a specific intent is detected, and it is documented as the most "
                "efficient way to trigger a journey because it retains the context of the intent and the entities "
                "found in the user's input."
            ),
            "setup": (
                "The documentation does not describe a dedicated 'handover' button between a structured bot and an "
                "AI bot. The closest documented mechanism is AI Trigger plus variables:\n"
                "\n"
                "How collected context can reach the AI-triggered journey\n"
                "- Store the answers the structured (rule-based) journey collects as `Local` or `Global` variables "
                "in `Bot Studio -> Manage Variables`. Local variables persist for the session (until the "
                "conversation ID resets, typically ~72 hours); Global variables persist against the user's channel "
                "ID and don't clear automatically.\n"
                "- Configure the next journey's start event as an `AI Trigger`, with intents trained in AI Admin. "
                "When the AI Trigger fires, it retains the context of the detected intent and the entities present "
                "in the user's message.\n"
                "- Entity<>Variable mappings are tightly coupled: updating an entity's value updates the linked "
                "variable and vice versa. That means values already captured as variables by the structured bot "
                "remain available and can be referenced/mapped directly into nodes of the AI-triggered journey, "
                "instead of being re-asked.\n"
                "\n"
                "What I could not verify from the available documentation\n"
                "- There is no explicit 'takeover' or 'handover' node/API documented for structured-bot-to-AI-bot "
                "transfer within the same platform; the above is the documented context-retention mechanism "
                "(AI Trigger + variables), not a named handover feature."
            ),
        },
        "compare_blurb": "Use AI Trigger with Local/Global variables when an AI-Admin-trained journey needs to pick up context collected earlier in the conversation.",
        "related": ["ai_node", "manage_variables", "trigger_event"],
    },
    {
        "id": "sticky_journey",
        "aliases": [
            "sticky journey", "proactive persistent message",
            "persistent node", "sticky journey upgrade",
            "unfinished journey", "return to journey",
            "persistent prompt", "sticky bot",
        ],
        "keywords": ['sticky', 'persistent', 'unfinished'],
        "module_context": ["bot studio"],
        "source_boosts": {"proactive-persistent-message": 6.0},
        "source_penalties": {},
        "display": "Sticky Journey (Proactive Persistent Message)",
        "page_display": "Proactive Persistent Message (Sticky Journey Upgrade)",
        "module": "Bot Studio",
        "templates": {
            "page_lookup": "Exact page\n- Proactive Persistent Message (Sticky Journey Upgrade)\nRelevant details\n- Sticky Journeys let users return to an unfinished journey. Prompt, Reply, Quick Reply, and List Nodes can act as persistent nodes.",
            "definition": "Exact page\n- Proactive Persistent Message\nRelevant details\n- For sticky journeys, wait-for-event based nodes feature a customizable experience ensuring end users can return to unfinished journeys if context changes.",
        },
        "compare_blurb": "Use Sticky Journeys to let users resume unfinished bot flows.",
        "related": ["prompt_node", "wait_for_event"],
    },
    {
        "id": "agent_assist_overview",
        "aliases": [
            "about agent assist", "what is agent assist",
            "agent assist overview", "agent assist platform",
            "omnichannel conversation platform", "agent assist module",
        ],
        "keywords": ['omnichannel'],
        "module_context": ["agent assist"],
        "source_boosts": {"about-agent-assist": 6.0},
        "source_penalties": {},
        "display": "About Agent Assist",
        "page_display": "About Agent Assist",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- About Agent Assist\nRelevant details\n- Agent Assist is an omnichannel conversation platform that unifies messaging channels, streamlines customer support operations, and enhances agent productivity.",
            "definition": "Exact page\n- About Agent Assist\nRelevant details\n- Agent Assist is an omnichannel conversation platform that unifies messaging channels, streamlines support operations, and enhances agent productivity with workflows and analytics.",
        },
        "compare_blurb": "Agent Assist is the live-agent conversation platform with routing, analytics, and automation.",
        "related": ["assignment_rules", "live_monitoring"],
    },
    {
        "id": "tags_mgmt",
        "aliases": [
            "tags", "chat tags", "create tags", "tag management",
            "auto assign tags", "filter by tags", "tag based routing",
            "add tag to chat",
        ],
        "keywords": ['tags', 'tag', 'tagging'],
        "module_context": ["agent assist"],
        "source_boosts": {"others-tags": 6.0},
        "source_penalties": {},
        "display": "Tags",
        "page_display": "Others: Tags",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Others: Tags\nRelevant details\n- Tags are used to define a set of chats. Add tags to chats for custom views, auto-assignment, filtering, and analytics.",
            "definition": "Exact page\n- Others: Tags\nRelevant details\n- Tags let brands categorize chats for custom views, automatic assignment, filtering, and better analytics.",
            "setup": "Exact page\n- Others: Tags\nRelevant details\n- Go to Agent Assist → Settings → Others → Tags, create a new tag, then use it in views or assignment rules.",
        },
        "compare_blurb": "Use Tags to categorize chats for filtering, auto-assignment, and analytics.",
        "related": ["assignment_rules"],
    },
    {
        "id": "views_mgmt",
        "aliases": [
            "views", "chat views", "default views", "shared views",
            "my views", "create view", "custom view", "view settings",
            "agent views", "chat navigation views",
        ],
        "keywords": ['views', 'view'],
        "module_context": ["agent assist"],
        "source_boosts": {
            "others-views": 6.0,
            "efficient-chat-navigation-for-different-user-roles-through-views": 4.0,
        },
        "source_penalties": {},
        "display": "Views",
        "page_display": "Others: Views",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Others: Views\nRelevant details\n- Views let agents access chats of a particular category in a dedicated bucket. Types: Default, Shared, and My Views.",
            "definition": "Exact page\n- Others: Views\nRelevant details\n- A View is a dedicated bucket for chats matching specified conditions. Views can be team-wide (Shared) or personal (My Views).",
            "setup": "Exact page\n- Others: Views\nRelevant details\n- Go to Agent Assist → Settings → Views → Add View. Specify name, access level (team or individual), and matching conditions.",
        },
        "compare_blurb": "Use Views to create filtered chat buckets for agents based on conditions like tags or status.",
        "related": ["tags_mgmt"],
    },
    {
        "id": "integrations_webhooks",
        "aliases": [
            "integrations webhooks", "webhook integration",
            "integration webhook setup", "webhook callback url",
            "webhook events", "webhook configuration integration",
        ],
        "keywords": ['webhook', 'integration'],
        "module_context": ["integrations"],
        "source_boosts": {"integrations/webhooks": 5.0, "webhooks": 4.0},
        "source_penalties": {},
        "display": "Integrations: Webhooks",
        "page_display": "Webhooks (Integrations)",
        "module": "Integrations",
        "templates": {
            "page_lookup": "Exact page\n- Webhooks (Integrations)\nRelevant details\n- Use the Integrations Webhooks page to configure callback URLs for events like message delivery, read receipts, and more.",
            "setup": "Exact page\n- Webhooks (Integrations)\nRelevant details\n- Navigate to Integrations → Webhooks, add your callback URL, select events, and save.",
        },
        "compare_blurb": "Use Integrations Webhooks to configure callback URLs for platform events.",
        "related": ["webhooks"],
    },
    # ---- Phase 4b: high-impact partial categories ----
    {
        "id": "csat",
        "aliases": [
            "customer satisfaction", "csat", "feedback form",
            "satisfaction survey", "feedback rating", "thumbs stars emoji",
            "conditional questions", "customer feedback",
        ],
        "keywords": ['csat', 'satisfaction', 'feedback'],
        "module_context": ["agent assist"],
        "source_boosts": {
            "response-management-customer-satisfaction": 6.0,
            "insights-customer-feedback-dashboard": 4.0,
        },
        "source_penalties": {},
        "display": "Customer Satisfaction (CSAT)",
        "page_display": "Response Management: Customer Satisfaction",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Response Management: Customer Satisfaction\nRelevant details\n- Use this page to configure feedback forms for collecting customer ratings and suggestions.",
            "definition": "Exact page\n- Customer Satisfaction\nRelevant details\n- CSAT feedback forms collect customer feedback, measure satisfaction levels, identify improvement areas, and gather product suggestions. Rating types include Thumbs, Stars, and Emoji.",
            "setup": "Exact page\n- Response Management: Customer Satisfaction\nRelevant details\n- Go to Agent Assist → Settings → Response Management → Customer Satisfaction, create a feedback form with rating type and conditional questions, then activate.",
        },
        "compare_blurb": "Use CSAT feedback forms to collect customer satisfaction ratings and suggestions.",
        "related": ["auto_replies"],
    },
    {
        "id": "canned_responses",
        "aliases": [
            "canned responses", "canned reply", "template response",
            "quick reply template", "saved responses", "response templates",
            "canned response categories",
        ],
        "keywords": ['canned', 'responses', 'templates'],
        "module_context": ["agent assist"],
        "source_boosts": {"others-canned-responses": 6.0},
        "source_penalties": {},
        "display": "Canned Responses",
        "page_display": "Others: Canned Responses",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Others: Canned Responses\nRelevant details\n- Canned Responses let agents save and reuse template replies for common customer inquiries.",
            "setup": "Exact page\n- Others: Canned Responses\nRelevant details\n- Go to Agent Assist → Settings → Others → Canned Responses, create categories, and add template responses for agents to use.",
        },
        "compare_blurb": "Use Canned Responses for pre-saved template replies agents can use for common inquiries.",
        "related": ["auto_replies"],
    },
    {
        "id": "sla",
        "aliases": [
            "sla", "service level agreement", "first response time",
            "resolution time", "response time sla", "sla settings",
            "sla conditions", "frt sla", "art sla",
        ],
        "keywords": ['sla', 'frt', 'art'],
        "module_context": ["agent assist"],
        "source_boosts": {"chat-management-sla": 6.0},
        "source_penalties": {},
        "display": "Chat Management: SLA",
        "page_display": "Chat Management: SLA",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Chat Management: SLA\nRelevant details\n- SLA settings define conditions and time targets for First Response Time, Response Time, and Resolution Time.",
            "definition": "Exact page\n- Chat Management: SLA\nRelevant details\n- Service Level Agreements set time-based targets for agent responses. Configure conditions for First Response Time (FRT), Response Time, and Resolution Time.",
        },
        "compare_blurb": "Use SLA to define time targets for first response, response, and resolution.",
        "related": ["assignment_rules", "live_monitoring"],
    },
    {
        "id": "global_search",
        "aliases": [
            "global search", "search chats", "find chats",
            "search archived chats", "export csv", "chat export",
            "search all chats", "export chat data",
        ],
        "keywords": ['search', 'archived', 'export'],
        "module_context": ["agent assist"],
        "source_boosts": {"simplify-your-search-with-global-search": 6.0},
        "source_penalties": {},
        "display": "Global Search",
        "page_display": "Global Search",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Global Search\nRelevant details\n- Use Global Search to find all chats in the system. Search archived chats up to 6 months and export data as CSV.",
            "setup": "Exact page\n- Global Search\nRelevant details\n- Open Agent Assist → Global Search, enter search criteria, filter by date/status/tags, and optionally export results as CSV with selectable columns.",
        },
        "compare_blurb": "Use Global Search to find and export chat data across the system.",
        "related": ["views_mgmt"],
    },
    {
        "id": "bulk_actions",
        "aliases": [
            "bulk actions", "bulk assignment", "bulk tagging",
            "bulk resolution", "bulk reply", "multiple chats",
            "bulk priority", "bulk operations",
        ],
        "keywords": ['bulk'],
        "module_context": ["agent assist"],
        "source_boosts": {"streamlining-your-workflow-with-bulk-actions": 6.0},
        "source_penalties": {},
        "display": "Bulk Actions",
        "page_display": "Bulk Actions",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Bulk Actions\nRelevant details\n- Perform bulk operations on multiple chats: assignment, tagging, priority changes, resolution, private notes, and bulk replies.",
            "setup": "Exact page\n- Bulk Actions\nRelevant details\n- Select multiple chats in Agent Assist, then use the bulk actions menu for assignment, tagging, priority, resolution, or bulk reply.",
        },
        "compare_blurb": "Use Bulk Actions to perform operations on multiple chats simultaneously.",
        "related": ["tags_mgmt", "assignment_rules"],
    },
    {
        "id": "insights_agent",
        "aliases": [
            "agent summary", "agent report", "agent productivity",
            "agent timesheet", "agent performance", "insights agent",
            "agent frt", "agent art", "agent resolution time",
            "agent aht", "agent login logout",
        ],
        "keywords": ['timesheet', 'productivity', 'aht'],
        "module_context": ["agent assist"],
        "source_boosts": {
            "insights-agent-summary": 6.0,
            "insights-agent-timesheet": 5.0,
        },
        "source_penalties": {},
        "display": "Insights: Agent Summary",
        "page_display": "Insights: Agent Summary",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Insights: Agent Summary\nRelevant details\n- The Agent Summary report shows Chats Assigned, FRT, ART, Resolution Time, and AHT per agent.",
            "definition": "Exact page\n- Insights: Agent Summary\nRelevant details\n- Agent Summary provides productivity metrics, efficiency data, response times, and SLA adherence. The Agent Timesheet shows Login/Logout, Active/Inactive, Activity, and Duration tabs.",
        },
        "compare_blurb": "Use Agent Summary for agent productivity, response times, and SLA adherence metrics.",
        "related": ["live_monitoring", "sla"],
    },
    {
        "id": "insights_chat",
        "aliases": [
            "chat summary", "chat report", "chat analytics",
            "insights chat", "frt buckets", "resolution time report",
            "business hours metrics", "calendar hours metrics",
            "chat volume", "chat insights",
        ],
        "keywords": ['insights', 'volume', 'buckets'],
        "module_context": ["agent assist"],
        "source_boosts": {"insights-chat-summary": 6.0},
        "source_penalties": {},
        "display": "Insights: Chat Summary",
        "page_display": "Insights: Chat Summary",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Insights: Chat Summary\nRelevant details\n- Chat Summary shows chat-level analytics including FRT buckets, resolution time, and volume trends.",
            "definition": "Exact page\n- Insights: Chat Summary\nRelevant details\n- Chat Summary analytics includes Business Hours vs Calendar Hours metrics, FRT buckets (0-5s, 5-10s, 10-30s, 30s-1min), and resolution time distribution.",
        },
        "compare_blurb": "Use Chat Summary for chat-level analytics, FRT distribution, and resolution metrics.",
        "related": ["insights_agent", "sla"],
    },
    {
        "id": "insights_raw_data",
        "aliases": [
            "raw data export", "export raw data", "chat data export",
            "insights export", "csv export", "raw data fields",
            "session id", "underlying raw data",
        ],
        "keywords": ['csv', 'raw'],
        "module_context": ["agent assist"],
        "source_boosts": {
            "exploring-insights-and-exporting-raw-data": 6.0,
            "underlying-raw-data-for-chat-summary": 5.0,
        },
        "source_penalties": {},
        "display": "Insights: Raw Data Export",
        "page_display": "Exploring Insights & Exporting Raw Data",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Exploring Insights & Exporting Raw Data\nRelevant details\n- Export raw data fields including session_id, team_id, FRT, Resolution Time, and more as CSV.",
            "definition": "Exact page\n- Exploring Insights & Exporting Raw Data\nRelevant details\n- The raw data export provides chat performance, agent productivity, team metrics, and customer feedback data in CSV format.",
        },
        "compare_blurb": "Use Raw Data Export for detailed CSV exports of chat and agent metrics.",
        "related": ["insights_chat", "insights_agent"],
    },
    {
        "id": "template_window",
        "aliases": [
            "24 hour window", "messaging window", "template after window",
            "send template after", "whatsapp window", "24 hour messaging",
            "window expires", "template window",
        ],
        "keywords": ['window', 'template', 'expires'],
        "module_context": ["agent assist"],
        "source_boosts": {"sending-templates-after-the-24-hour-window": 6.0},
        "source_penalties": {"waba-setup-detailed-gupshup-console": -4.0},
        "display": "Sending Templates After 24-Hour Window",
        "page_display": "Sending Templates After the 24-Hour Window",
        "module": "Agent Assist",
        "templates": {
            "page_lookup": "Exact page\n- Sending Templates After the 24-Hour Window\nRelevant details\n- Use this page to learn how to send marketing templates after the WhatsApp 24-hour messaging window expires.",
            "setup": "Exact page\n- Sending Templates After the 24-Hour Window\nRelevant details\n- When the 24-hour window expires, use pre-approved marketing templates to re-engage customers while staying compliant.",
        },
        "compare_blurb": "Use approved templates to message customers after the 24-hour WhatsApp window.",
        "related": ["auto_replies"],
    },
    {
        "id": "wallet",
        "aliases": [
            "wallet", "wallet overview", "billing wallet",
            "gupshup wallet", "payment wallet", "converse wallet",
            "wallet balance", "top up wallet",
        ],
        "keywords": ['wallet', 'billing', 'topup'],
        "module_context": ["wallet"],
        "source_boosts": {"wallet-overview": 6.0},
        "source_penalties": {},
        "display": "Wallet Overview",
        "page_display": "Wallet Overview",
        "module": "Wallet",
        "templates": {
            "page_lookup": "Exact page\n- Wallet Overview\nRelevant details\n- The Gupshup Wallet is used for paying for WhatsApp and Instagram usage on Converse.",
            "definition": "Exact page\n- Wallet Overview\nRelevant details\n- The Wallet is the billing mechanism for WhatsApp and Instagram message usage on the Gupshup Converse platform.",
        },
        "compare_blurb": "Use the Wallet for billing and payment of WhatsApp/Instagram messaging.",
        "related": [],
    },
    # ---- Phase 4c: AI Admin / Agent categories ----
    {
        "id": "ai_admin_workspace",
        "aliases": [
            "ai workspace", "create workspace", "ai admin workspace",
            "workspace validation", "workspace audit",
            "ai admin create workspace", "workspace settings",
        ],
        "keywords": ['workspace'],
        "module_context": ["ai admin"],
        "source_boosts": {
            "creating-a-workspace": 6.0,
            "workspace-validation": 5.0,
            "workspace-audit": 5.0,
            "workspace": 4.0,
        },
        "source_penalties": {},
        "display": "AI Admin: Workspace",
        "page_display": "Creating a Workspace",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- Creating a Workspace\nRelevant details\n- The workspace is the configuration hub for defining AI agent components. It is the first step to integrate an agent into a journey.",
            "definition": "Exact page\n- AI Admin: Workspace\nRelevant details\n- The workspace defines and manages AI agent components. Workspace Validation checks predefined conditions; Workspace Audit shows change history.",
            "setup": "Exact page\n- Creating a Workspace\nRelevant details\n- Go to AI Admin, click Create Workspace, configure the agent components, then validate and publish.",
        },
        "compare_blurb": "Use the AI Admin Workspace to create and configure AI agents.",
        "related": ["ai_node"],
    },
    {
        "id": "ai_admin_training",
        "aliases": [
            "ai training", "train ai", "website training", "document training",
            "text training", "catalog training", "train using url",
            "train using documents", "upload training data",
            "scraping depth", "content training", "ai admin training",
        ],
        "keywords": ['training', 'train', 'scraping'],
        "module_context": ["ai admin"],
        "source_boosts": {
            "website-training": 6.0,
            "document-training": 6.0,
            "text-training": 6.0,
            "catalog-training": 6.0,
            "content-training": 5.0,
        },
        "source_penalties": {},
        "display": "AI Admin: Training",
        "page_display": "AI Admin Training",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- AI Admin Training (Website / Document / Text / Catalog)\nRelevant details\n- Train AI using website URLs with scraping depth controls, uploaded documents, plain text input, or product catalog data.",
            "setup": "Exact page\n- AI Admin Training\nRelevant details\n- Go to AI Admin → Workspace → Training, choose a source type (Website, Document, Text, or Catalog), upload or enter data, and publish the workspace.",
        },
        "compare_blurb": "Use AI Admin Training to feed data into AI workspaces from URLs, documents, text, or catalogs.",
        "related": ["ai_admin_workspace"],
    },
    {
        "id": "ai_admin_intents",
        "aliases": [
            "intents", "ai intents", "intent creation", "create intent",
            "intent naming", "intent description", "ai admin intents",
            "intent guidelines", "user intent", "intents in ai admin",
            "configure an intent", "configure intent", "how to configure an intent",
            "set up an intent", "how do i configure an intent",
        ],
        "keywords": ['intent', 'intents', 'utterance'],
        "module_context": ["ai admin"],
        "source_boosts": {
            "intent-creation": 6.0,
            "intent-and-entity": 5.0,
            "naming-guidelines-for-intent-and-entity": 4.0,
            "intent-description": 4.0,
        },
        "source_penalties": {},
        "display": "AI Admin: Intents",
        "page_display": "Intent Creation",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- Intent Creation\nRelevant details\n- Create intents to define the goal or purpose behind user input (e.g., track_order_status).",
            "definition": "Exact page\n- AI Admin: Intents\nRelevant details\n- Intents represent the goal or purpose behind user input. Use naming guidelines like snake_case and descriptive names.",
        },
        "compare_blurb": "Intents define the goal behind user input in AI Admin.",
        "related": ["ai_admin_entities"],
    },
    {
        "id": "ai_admin_entities",
        "aliases": [
            "entities", "ai entities", "entity creation", "create entity",
            "entity description", "ai admin entities",
            "entities in ai admin",
        ],
        "keywords": ['entity', 'entities'],
        "module_context": ["ai admin"],
        "source_boosts": {
            "entity-creation": 6.0,
            "entity-description": 5.0,
            "intent-and-entity": 4.0,
        },
        "source_penalties": {},
        "display": "AI Admin: Entities",
        "page_display": "Entity Creation",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- Entity Creation\nRelevant details\n- Create entities to define specific pieces of information in user input (e.g., destination, date).",
            "definition": "Exact page\n- AI Admin: Entities\nRelevant details\n- Entities are specific pieces of information within user input, such as destination, date, or product name.",
        },
        "compare_blurb": "Entities define specific data pieces in user input (e.g., dates, locations).",
        "related": ["ai_admin_intents"],
    },
    {
        "id": "ai_admin_evaluate",
        "aliases": [
            "evaluate ai", "ai evaluate", "evaluate workspace",
            "ai admin evaluate", "generate qa", "evaluate tab",
            "ai testing", "evaluate performance",
        ],
        "keywords": ['evaluate'],
        "module_context": ["ai admin"],
        "source_boosts": {"evaluate": 6.0},
        "source_penalties": {},
        "display": "AI Admin: Evaluate",
        "page_display": "Evaluate",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- Evaluate\nRelevant details\n- Use the Evaluate tab to generate Q&A from trained content via topic prompt or file upload to test workspace accuracy.",
            "setup": "Exact page\n- Evaluate\nRelevant details\n- Go to AI Admin → Workspace → Evaluate, generate Q&A from trained content, and review results to improve accuracy.",
        },
        "compare_blurb": "Use Evaluate to test AI workspace accuracy with generated Q&A pairs.",
        "related": ["ai_admin_workspace", "ai_admin_training"],
    },
    {
        "id": "ai_admin_monitoring",
        "aliases": [
            "ai monitoring", "ai admin monitoring", "workspace monitoring",
            "llm consumption", "ai dashboard", "monitoring dashboard",
            "ai admin dashboard",
        ],
        "keywords": ['llm', 'consumption'],
        "module_context": ["ai admin"],
        "source_boosts": {"monitoring": 6.0, "llm-consumption": 5.0},
        "source_penalties": {},
        "display": "AI Admin: Monitoring",
        "page_display": "Monitoring",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- Monitoring\nRelevant details\n- The AI Admin Monitoring dashboard shows workspace changes and LLM consumption metrics.",
            "definition": "Exact page\n- AI Admin: Monitoring\nRelevant details\n- View workspace changes, LLM consumption, and usage metrics from the AI Admin monitoring dashboard.",
        },
        "compare_blurb": "Use AI Admin Monitoring to track workspace changes and LLM usage.",
        "related": ["ai_admin_workspace"],
    },
    {
        "id": "ai_admin_teach",
        "aliases": [
            "ai teach", "teach utterances", "teach csv",
            "ai admin teach", "utterance training",
            "faq intent", "product search intent",
        ],
        "keywords": ['teach', 'utterances', 'faq'],
        "module_context": ["ai admin"],
        "source_boosts": {
            "teach": 6.0,
            "teach-csv-file": 5.0,
            "teach-utterance-untraining": 4.0,
        },
        "source_penalties": {},
        "display": "AI Admin: Teach",
        "page_display": "Teach",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- Teach\nRelevant details\n- Add utterances manually or via CSV to train intent/entity mappings. Includes FAQ and Product Search intent types.",
            "setup": "Exact page\n- Teach\nRelevant details\n- Go to AI Admin → Workspace → Teach, add utterances manually or upload CSV, then map intents and entities.",
        },
        "compare_blurb": "Use Teach to add utterances and map intents/entities for AI training.",
        "related": ["ai_admin_intents", "ai_admin_entities"],
    },
    {
        "id": "ai_admin_tags",
        "aliases": [
            "content tags", "ai content tags", "ai admin tags",
            "content labeling", "tag content", "categorize content",
        ],
        "keywords": ['labeling', 'categorize'],
        "module_context": ["ai admin"],
        "source_boosts": {"content-tags": 6.0},
        "source_penalties": {},
        "display": "AI Admin: Content Tags",
        "page_display": "Content Tags",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- Content Tags\nRelevant details\n- Content tags are labels to categorize uploaded content by subject, context, or theme for easier retrieval and differentiated responses.",
            "definition": "Exact page\n- Content Tags\nRelevant details\n- Content Tags label training content by subject or theme so the AI can differentiate responses based on context.",
        },
        "compare_blurb": "Use Content Tags to categorize training content for context-aware AI responses.",
        "related": ["ai_admin_training"],
    },
    {
        "id": "ai_agent",
        "aliases": [
            "ai agent", "ai agents", "agentic llm", "ace llm",
            "ai agent developer mode", "ai skills", "ai tools",
            "digital assistant", "generative ai agent",
            "ai agent guardrails", "agent personality",
        ],
        "keywords": ['agentic', 'ace', 'guardrails', 'skills'],
        "module_context": ["ai admin"],
        "source_boosts": {
            "ace-and-agentic-llm-overview": 6.0,
            "ai-agents-developer-mode": 6.0,
            "ai-agent-guardrails-developer-mode": 5.0,
            "skills-developer-mode": 4.0,
            "tools-developer-mode": 4.0,
        },
        "source_penalties": {},
        "display": "AI Agent",
        "page_display": "AI Agent (Developer Mode)",
        "module": "AI Admin",
        "templates": {
            "page_lookup": "Exact page\n- AI Agents (Developer Mode)\nRelevant details\n- AI Agents are digital assistants for multi-turn conversations on WhatsApp and Web, powered by Gupshup's ACE Agentic LLM.",
            "definition": "Exact page\n- AI Agent\nRelevant details\n- Gupshup AI Agents are generative AI digital assistants for marketing, commerce, and support conversations. The ACE Agentic LLM powers multi-turn conversations.",
            "setup": "Exact page\n- AI Agents (Developer Mode)\nRelevant details\n- In AI Admin, go to Developer Mode → AI Agents, configure Skills and Tools, set guardrails, and publish.",
        },
        "compare_blurb": "AI Agents are generative assistants powered by ACE Agentic LLM for multi-turn conversations.",
        "related": ["ai_admin_workspace", "ai_admin_training"],
    },
    {
        "id": "campaign_manager_prompts",
        "aliases": [
            "campaign manager prompts",
            "available prompts",
            "prompt templates",
            "campaign prompts",
            "what prompts are available",
            "campaign features",
            "campaign manager features",
            "what can i do with campaign manager",
            "campaign manager capabilities",
            "create campaign prompt",
            "prompt creation",
            "campaign template prompts",
            "available templates",
            "template library",
            "prompt library",
        ],
        "keywords": ["campaign", "manager", "prompt", "template", "feature", "available"],
        "source_boosts": {
            "campaign-manager/creating-your-first-campaign.md": 2.5,
            "campaign-manager/creating-a-new-campaign.md": 2.5,
        },
        "display": "Campaign Manager Prompts",
        "module": "Campaign Manager",
    },
    # ---- IDK-fix routing concepts (boost the correct EXISTING page) ----
    {
        "id": "console_navigation",
        "aliases": [
            "console login", "gupshup console login", "log in to console",
            "how to access console", "where is console", "console link",
            "console overview", "how to navigate console",
            "find features in console", "console navigation",
            "direct link to console", "console in product ui",
            "how do i open console", "open gupshup console",
            "where is console in product ui", "console login page",
            "gupshup console overview", "navigate gupshup console",
            "console url", "find console", "console login url",
            "display name pending approval", "whatsapp display name console",
            "delete project console", "kyc documents upload",
            "where to upload kyc", "mfa token validity",
            "api key location", "where is api key", "where to find api key",
            "client id secret", "client id and secret", "where is client id",
            "inbox location", "where is inbox", "find inbox console",
            "where to login gupshup", "gupshup console url", "login to gupshup",
        ],
        "keywords": ["console", "login", "navigate", "api key", "client id", "kyc", "inbox"],
        "source_boosts": {"overview/console-navigation-guide": 6.0},
        "display": "Gupshup Console Navigation",
        "module": "Overview",
    },
    {
        "id": "console_roles",
        "aliases": [
            "console roles", "console role", "roles in gupshup console",
            "roles in the console", "user roles in console", "org admin",
            "org owner", "organisation admin", "organization admin",
        ],
        "keywords": ["roles", "org", "owner", "admin"],
        "source_boosts": {
            "overview/manage-organisation": 6.0,
            "overview/invite-org-admins": 4.0,
            "agent-assist/efficient-chat-navigation-for-different-user-roles-through-views": 5.0,
            "agent-assist/user-management-users": 4.0,
        },
        "display": "Console roles",
        "module": "Overview",
    },
    {
        "id": "agent_assist_user_management",
        "aliases": [
            "create a user",
            "create user",
            "add a user",
            "add user",
            "invite user",
            "invite a user",
            "user management",
            "add member",
            "add team member",
            "invite agent",
            "add agent",
            "create agent",
            "create agent account",
            "access manager",
            "agent access",
            "manage users agent assist",
            "agent user creation"
        ],
        "keywords": ["create", "user", "invite", "add", "agent", "member"],
        "source_boosts": {
            "agent-assist/user-management-users": 2.5,
            "agent-assist/user-management-teams": 2.0,
            "agent-assist/add-members": 2.0
        },
        "display": "Agent Assist User Management",
        "module": "Agent Assist",
    },
    {
        "id": "customer_360",
        "aliases": ["customer 360", "customer360"],
        "keywords": ["customer"],
        "source_boosts": {"bot-studio/customer-360-node": 6.0},
        "display": "Customer 360",
        "module": "Bot Studio",
    },
    {
        "id": "retained_chat_history",
        "aliases": [
            "retained chat history", "retained customer chat",
            "returning web widget", "retain customer chat history",
            "chat history",
        ],
        "keywords": ["retained", "history", "widget"],
        "source_boosts": {"channels/retain-customer-chat-history": 6.0},
        "display": "Retained customer chat history",
        "module": "Channels",
    },
    {
        "id": "delivery_status_logs",
        "aliases": [
            "delivered status", "message status", "conversation logs",
            "delivery logs", "message history", "track message history",
        ],
        "keywords": ["delivered", "status", "logs"],
        "source_boosts": {
            "channels/inbound-messages-and-events": 5.0,
            "campaign-manager/campaign-analytics": 3.0,
        },
        "display": "Delivery status and logs",
        "module": "Channels",
    },
    {
        "id": "analytics_overview",
        "aliases": [
            "analytics overview", "bot analytics", "journey analytics",
            "analytics in gupshup", "overview of analytics",
        ],
        "keywords": ["analytics", "dashboard"],
        "source_boosts": {
            "bot-studio-analytics/dashboard": 5.0,
            "bot-studio-analytics/journey-tracking": 3.0,
            "bot-studio-analytics/ai-analytics": 3.5,
            "bot-studio-analytics/inline-analytics": 3.5,
        },
        "display": "Analytics overview",
        "module": "Analytics",
    },
    {
        "id": "ai_admin_tools",
        "aliases": ["ai admin tool", "ai admin tools"],
        "keywords": ["tools"],
        "source_boosts": {"ai-admin/tools-developer-mode": 5.0},
        "display": "AI Admin tools",
        "module": "AI Admin",
    },
    {
        "id": "waba_console",
        "aliases": [
            "waba setup", "whatsapp business account", "whatsapp business console",
            "waba configuration", "waba console setup", "whatsapp account setup",
        ],
        "keywords": ["waba", "whatsapp", "business", "account"],
        "source_boosts": {
            "waba-setup-detailed-gupshup-console.md": 3.0,
        },
        "source_penalties": {},
        "display": "WABA Setup on Gupshup Console",
        "page_display": "WABA Setup on Gupshup Console",
        "module": "Channels",
    },
    {
        "id": "api_rate_limits",
        "aliases": [
            "api rate limits", "rate limiting", "api quotas", "rate limits",
            "request limits", "api request limits", "throttling",
        ],
        "keywords": ["rate", "limits", "quotas", "throttle"],
        "source_boosts": {
            "api-rate-limits-and-quotas.md": 3.5,
        },
        "source_penalties": {},
        "display": "API Rate Limits and Quotas",
        "page_display": "API Rate Limits and Quotas",
        "module": "Integrations",
    },
    {
        "id": "campaign_creation",
        "aliases": [
            "create campaign", "campaign creation", "new campaign",
            "start campaign", "first campaign", "campaign manager setup",
            "creating your first campaign",
        ],
        "keywords": ["campaign", "create", "creation", "first"],
        "source_boosts": {
            "creating-your-first-campaign.md": 3.0,
        },
        "source_penalties": {},
        "display": "Creating Your First Campaign",
        "page_display": "Creating Your First Campaign",
        "module": "Campaign Manager",
    },
    {
        "id": "leads_export",
        "aliases": [
            "download leads", "export leads", "lead download",
            "lead export", "download customer leads", "export customer data",
            "leads data", "customer data export", "leads export"
        ],
        "keywords": ["leads", "download", "export", "data", "csv"],
        "source_boosts": {
            "exploring-insights-and-exporting-raw-data.md": 4.0,
            "downloading-chat-transcripts-for-customer-conversations.md": 2.5,
        },
        "source_penalties": {},
        "display": "Downloading and Exporting Leads/Customer Data",
        "page_display": "Downloading and Exporting Leads/Customer Data",
        "module": "Agent Assist",
    },
    {
        "id": "custom_integrations",
        "aliases": [
            "custom integrations", "custom connector", "custom integration setup",
            "create custom integration", "webhook integration", "external integration",
            "webhooks", "webhook setup", "webhook testing", "peoplestrong integration",
        ],
        "keywords": ["custom", "integrations", "connector", "webhook", "external"],
        "source_boosts": {
            "custom-integrations.md": 4.5,
            "manage-api.md": 2.0,
            "webhook-setup-and-testing.md": 3.5,
            "peoplestrong-integration.md": 3.0,
        },
        "source_penalties": {},
        "display": "Custom Integrations & Webhooks",
        "page_display": "Custom Integrations & Webhooks",
        "module": "Integrations",
    },
    {
        "id": "sticky_assignment",
        "aliases": [
            "sticky chat", "sticky assignment", "sticky conversation",
            "persistent assignment", "chat assignment", "persistent chat",
            "reassign sticky", "sticky team assignment"
        ],
        "keywords": ["sticky", "assignment", "chat", "persistent", "assignment rules"],
        "source_boosts": {
            "assignment-enhancements-in-console-7-0.md": 4.0,
            "chat-management-assignment-rules.md": 4.0,
        },
        "source_penalties": {},
        "display": "Sticky Chat / Assignment Enhancement",
        "page_display": "Sticky Chat / Assignment Enhancement",
        "module": "Agent Assist",
    },
    {
        "id": "waba_setup",
        "aliases": [
            "waba setup", "whatsapp business account", "whatsapp account setup",
            "waba activation", "whatsapp account activation"
        ],
        "keywords": ["waba", "whatsapp business account", "account setup", "activation"],
        "source_boosts": {
            "whatsapp-onboarding-and-setup.md": 3.5,
            "ctxa-waba-setup.md": 3.0,
            "meta-waba-activation.md": 3.0,
            "waba-setup-detailed-gupshup-console": 5.0,
            "setup-whatsapp-business-account-waba-in-gupshup": 3.0,
        },
        "source_penalties": {},
        "display": "WhatsApp Business Account Setup",
        "page_display": "WhatsApp Business Account Setup",
        "module": "WhatsApp",
        "related": ["whatsapp_onboarding", "whatsapp_process"],
    },
    {
        "id": "whatsapp_onboarding",
        "aliases": [
            "whatsapp onboarding", "whatsapp channel onboarding", "whatsapp setup",
            "whatsapp channel setup", "onboard whatsapp"
        ],
        "keywords": ["whatsapp", "onboarding", "channel", "setup", "activate"],
        "source_boosts": {
            "whatsapp-onboarding-and-setup.md": 4.0,
        },
        "source_penalties": {},
        "display": "WhatsApp Channel Onboarding",
        "page_display": "WhatsApp Channel Onboarding",
        "module": "WhatsApp",
        "related": ["waba_setup", "whatsapp_process", "whatsapp_templates"],
    },
    {
        "id": "partner_program",
        "aliases": [
            "solution id", "partner credentials", "partner credential",
            "partner program", "isv partner", "tech provider", "solution partner",
            "gupshup partner", "partner onboarding", "reseller program",
            "meta tech provider", "get solution id", "obtain solution id",
            "partner registration", "partner portal", "partner api",
            "whatsapp solution provider", "solution provider registration",
        ],
        "keywords": ["partner", "solution", "isv", "reseller", "credential"],
        "source_boosts": {"reseller-and-partner-programs/partner-program-overview": 5.0},
        "source_penalties": {
            "waba-setup-detailed-gupshup-console": -3.0,
            "setup-whatsapp-business-account-waba-in-gupshup": -3.0,
        },
        "display": "Gupshup Partner Program & Solution ID",
        "page_display": "Gupshup Partner Program & Solution ID",
        "module": "Channels",
        "idk_note": (
            "KB covers program tiers and application process only. "
            "Step-by-step to obtain Meta Tech Provider Solution ID is not documented "
            "— IDK and escalate to sales."
        ),
    },
    {
        "id": "journey_builder_nodes",
        "aliases": [
            "journey builder nodes", "node types", "journey nodes", "builder nodes",
            "script node", "text node", "journey node setup",
            "journeys", "build journeys", "building journeys"
        ],
        "keywords": ["journey builder", "nodes", "node types", "script", "text node", "journeys"],
        "source_boosts": {
            "nodes.md": 4.0,
            "journey-building-patterns.md": 3.5,
            "text-node.md": 3.0,
        },
        "source_penalties": {},
        "display": "Journey Builder Node Types",
        "page_display": "Journey Builder Node Types",
        "module": "Journey Builder",
    },
    {
        "id": "bot_studio_loop_prevention",
        "aliases": [
            "prevent infinite loops", "infinite loops", "infinite loop",
            "prevent loops", "stop loops", "loop detection", "loop exit",
            "bot loop", "bot studio loop", "journey loop", "stuck in a loop",
        ],
        "keywords": ["infinite loop", "loop", "prevent loops", "loop prevention", "exit"],
        "source_boosts": {
            "consulting-loop-prevention.md": 6.0,
        },
        "source_penalties": {},
        "display": "Preventing Infinite Loops in Bot Studio",
        "page_display": "Preventing Infinite Loops in Bot Studio",
        "module": "Bot Studio",
    },
    {
        "id": "journey_builder_setup",
        "aliases": [
            "journey builder setup", "whatsapp journey setup",
            "bot studio journey setup", "multilingual journey",
            "multilingual journey setup", "prevent journey loops",
            "infinite loop journey", "build journey whatsapp",
            "journey language support", "journey setup guide",
            "loop prevention journey",
            "building journeys for whatsapp", "building journeys on whatsapp",
            "help me build journeys", "build whatsapp journeys",
            "whatsapp journey components", "inbound customer journey",
            "outbound template journey", "agent handover journey",
        ],
        "keywords": ["journey", "journey builder", "multilingual", "loop", "build journeys",
                     "prevent infinite loops", "loop prevention", "whatsapp journey"],
        "source_boosts": {
            "journey-building-patterns.md": 5.0,
            "consulting-loop-prevention.md": 5.0,
            "about-bot-studio.md": 3.0,
            "nodes.md": 2.5,
        },
        "source_penalties": {},
        "display": "Journey Builder Setup",
        "page_display": "Journey Builder Setup & Best Practices",
        "module": "Journey Builder",
        "related": ["journey_builder_nodes", "bot_deployment"],
    },
    {
        "id": "chat_history",
        "aliases": [
            "chat history", "retain chat history", "customer chat history",
            "conversation history", "retain customer chat", "retained chat"
        ],
        "keywords": ["chat history", "retain", "conversation history"],
        "source_boosts": {
            "retain-customer-chat-history.md": 4.5,
        },
        "source_penalties": {},
        "display": "Retain Customer Chat History",
        "page_display": "Retain Customer Chat History",
        "module": "General",
    },
    {
        "id": "message_delivery_status",
        "aliases": [
            "message delivery status", "message sent delivered", "whatsapp message status",
            "delivery status", "message status check", "sent delivered status",
            "check message status", "delivery receipt",
        ],
        "keywords": ["delivery", "status", "sent", "delivered", "message status"],
        "source_boosts": {
            "webhooks-to-delivery-analytics.md": 4.0,
        },
        "source_penalties": {},
        "display": "WhatsApp Message Delivery Status",
        "page_display": "WhatsApp Message Delivery Status",
        "module": "General",
    },
    {
        "id": "bot_deployment",
        "aliases": [
            "deploy bot", "deploy journey", "publish journey", "bot deployment",
            "how to trigger journey", "activate journey", "bot go live",
            "launch journey", "go live bot"
        ],
        "keywords": ["deploy", "publish", "trigger", "journey", "go live", "activate"],
        "source_boosts": {
            "how-to-trigger-a-user-journey.md": 4.5,
            "about-bot-studio.md": 3.0,
        },
        "source_penalties": {},
        "display": "Bot / Journey Deployment",
        "page_display": "How to Deploy and Trigger a Journey",
        "module": "Bot Studio",
    },
    {
        "id": "whatsapp_sandbox",
        "aliases": [
            "whatsapp sandbox", "sandbox testing", "test whatsapp number",
            "sandbox tester", "add sandbox tester", "whatsapp test environment",
            "number inactive not opted in", "number not opted in",
            "sandbox error", "inactive number error", "test number setup",
            "sandbox vs production", "go live from sandbox",
        ],
        "keywords": ["sandbox", "tester", "inactive", "opted in", "test number"],
        "source_boosts": {
            "save-deploy-sandbox-go-live": 5.0,
            "whatsapp-error-codes-guide": 3.5,
        },
        "source_penalties": {},
        "display": "WhatsApp Sandbox & Test Environment",
        "page_display": "WhatsApp Sandbox & Test Environment",
        "module": "Bot Studio",
        "related": ["save_deploy", "bot_deployment"],
    },
    {
        "id": "whatsapp_process",
        "aliases": [
            "whatsapp end to end", "whatsapp onboarding process", "complete whatsapp setup",
            "whatsapp integration process", "whatsapp setup process", "end to end whatsapp"
        ],
        "keywords": ["whatsapp", "end to end", "process", "complete", "integration"],
        "source_boosts": {
            "about-whatsapp.md": 4.5,
        },
        "source_penalties": {},
        "display": "WhatsApp End-to-End Process",
        "page_display": "WhatsApp Channel Overview & Setup",
        "module": "WhatsApp",
        "related": ["waba_setup", "whatsapp_onboarding", "campaign_creation"],
    },
    {
        "id": "ai_admin_overview",
        "aliases": [
            "ai admin", "ai admin functionality", "ai admin tool", "explain ai admin",
            "what is ai admin", "ai admin features", "ai admin overview",
            "ai admin capabilities"
        ],
        "keywords": ["ai admin", "functionality", "tool", "features", "overview"],
        "source_boosts": {
            "ace-and-agentic-llm-overview.md": 4.5,
            "creating-a-workspace.md": 4.0,
            "content-training.md": 3.5,
        },
        "source_penalties": {},
        "display": "AI Admin Tool Overview",
        "page_display": "AI Admin Tool Overview & Features",
        "module": "AI Admin",
    },
    {
        "id": "catalog_message",
        "aliases": [
            "catalog message", "catalog api", "whatsapp catalog", "catalog message api",
            "product catalog", "catalog training", "catalog setup"
        ],
        "keywords": ["catalog", "catalog message", "catalog api"],
        "source_boosts": {
            "catalog-training.md": 4.5,
        },
        "source_penalties": {},
        "display": "WhatsApp Catalog Message",
        "page_display": "Catalog Message & Training",
        "module": "AI Admin",
    },
    {
        "id": "cc_express_plans",
        "aliases": [
            "cc express plan",
            "cc express pricing",
            "cc express includes agent assist",
            "does cc express include agent assist",
            "cc express agent assist",
            "agent assist in cc express",
            "cc express features",
            "cc express product",
            "what is cc express",
            "cc express what included",
            "cc express package",
            "difference between cc express and console",
            "difference between cc express and gupshup console",
            "cc express and gupshup console",
            "ccx", "console vs ccx", "difference between console and ccx",
            "what is ccx", "ccx vs console", "ccx platform",
            "cc express vs console",
            "cc express versus console",
            "cc express vs conversation cloud",
            "modules included in cc express",
            "what modules are included in cc express",
            "jb pro in cc express",
            "jb pro available in cc express",
            "developer mode in cc express",
            "cc express wallet",
            "cc express billing",
            "who is gupshup",
            "what is gupshup",
            "about gupshup",
            "whatsapp api integration",
            "cc express whatsapp api",
            "send receive whatsapp via api",
            "multiple whatsapp numbers",
            "multi tenant whatsapp",
            "provision whatsapp numbers",
            "what plan should i buy",
            "which plan for bot studio",
            "integrate whatsapp with bot studio",
            "plan for whatsapp bot",
            "cc express setup",
            "set up cc express",
            "cc express otp india",
            "otp service india cc express",
            "cc express modules",
            "whats included in cc express",
            "gupshup console difference",
            "bot studio in cc express",
        ],
        "keywords": ["cc express", "plan", "pricing", "include", "bundle", "console", "wallet", "jb pro",
                     "cc express modules", "cc express setup", "which plan"],
        "source_boosts": {"cc-express-vs-conversation-cloud": 5.0},
        "display": "CC Express Plans & Pricing",
        "module": "Overview",
    },
    {
        "id": "tiktok_ads_onboarding",
        "aliases": [
            "tiktok ads",
            "tiktok ads manager",
            "bind tiktok ads",
            "bind a tiktok ads account",
            "connect tiktok ads",
            "connect a tiktok ads account",
            "tiktok ads account",
            "tiktok business ad account",
            "onboard tiktok ads manager",
            "onboarding tiktok ads manager",
            "ttam",
            "click to whatsapp ad on ttam",
            "click-to-whatsapp ad on ttam",
            "tiktok lead gen",
            "tiktok leads to whatsapp",
        ],
        "keywords": ["tiktok", "ttam", "ads manager", "bind", "connect", "lead"],
        "source_boosts": {
            "onboarding-tiktok-ads-manager-to-gupshup": 6.0,
            "creating-a-click-to-whatsapp-ad-on-ttam": 6.0,
        },
        "display": "TikTok Ads Manager Onboarding",
        "module": "Ctx",
    },
    {
        "id": "whatsapp_inbound_webhook",
        "aliases": [
            "whatsapp inbound webhook",
            "inbound webhook event",
            "inbound webhook enabled",
            "webhook event enabled",
            "check inbound webhook",
            "inbound webhook check",
            "whatsapp inbound event",
            "whatsapp inbound enabled",
            "enable inbound webhook",
            "inbound message webhook",
            "webhook event configuration",
            "message history", "conversation logs", "view message history",
            "view delivered messages", "failed messages log", "whatsapp message log",
            "gupshup message history", "message inbox history",
        ],
        "keywords": ["whatsapp", "inbound", "webhook", "event", "enabled", "message history", "conversation logs"],
        "source_boosts": {
            "channels/inbound-messages-and-events": 3.0,
            "channels/whatsapp": 2.0
        },
        "display": "WhatsApp Inbound Webhook",
        "module": "General",
    },
    {
        "id": "whatsapp_templates",
        "aliases": [
            "whatsapp message template",
            "whatsapp template",
            "whatsapp variable parameters",
            "whatsapp template variables",
            "maximum whatsapp template variables",
            "whatsapp template format",
            "whatsapp template variable limit",
            "whatsapp message variables",
            "whatsapp hsm template",
            "whatsapp template hsm"
        ],
        "keywords": [
            "whatsapp",
            "template",
            "variables",
            "parameters",
            "message template",
            "hsm"
        ],
        "source_boosts": {
            "channels/whatsapp-templates": 3.5,
            "channels/whatsapp": 2.5,
            "channels/whatsapp-message-templates": 3.5
        },
        "display": "WhatsApp Message Templates",
        "module": "General",
        "related": ["whatsapp_onboarding", "template_window"],
    },
    {
        "id": "rcs_templates",
        "aliases": [
            "rcs message template",
            "rcs template",
            "rcs variable parameters",
            "rcs template variables",
            "rcs template format"
        ],
        "keywords": ["rcs", "template", "variables", "parameters"],
        "source_boosts": {
            "channels/rcs-templates": 3.5,
            "channels/rcs-console-templates": 3.5,
            "channels/rcs": 2.5
        },
        "display": "RCS Message Templates",
        "module": "General",
    },
    {
        "id": "ttl_agent_mapping",
        "aliases": [
            "ttl based agent mapping",
            "ttl agent mapping",
            "time to live agent mapping",
            "agent ttl mapping",
            "ttl mapping approach",
            "agent routing ttl",
            "ttl routing",
            "agent assignment ttl"
        ],
        "keywords": ["ttl", "time to live", "agent", "mapping", "routing"],
        "source_boosts": {
            "agent-assist/chat-management-assignment-rules": 2.5,
            "agent-assist/assignment-enhancements-in-console-7-0": 2.0
        },
        "display": "TTL-based Agent Mapping",
        "module": "Agent Assist",
    },
    {
        "id": "extension_overview",
        "aliases": [
            "what is extension",
            "what is gupshup extension",
            "extension of sms",
            "sms extension",
            "extension of whatsapp",
            "enterprise whatsapp extension",
            "enterprise sms extension",
            "rcs extension",
            "how does extension work",
            "gupshup extension setup",
            "add extension",
            "unify",
            "unify documentation",
            "connect unify account",
            "gsmedia",
        ],
        "keywords": ["extension", "sms extension", "enterprise extension", "rcs extension"],
        "source_boosts": {
            "extension/overview-of-extensions": 5.0,
        },
        "display": "Extensions Overview",
        "module": "Extension",
    },
    {
        "id": "console_sso",
        "aliases": [
            "console sso", "single sign-on", "single sign on",
            "sso integration", "saml 2.0", "saml sso",
            "sso for console", "console single sign-on",
            "identity provider console", "sso identity provider",
        ],
        "keywords": ["sso", "saml"],
        "source_boosts": {
            "Gupshup_Console_SSO support": 5.0,
        },
        "display": "Console SSO",
        "module": "Overview",
    },
    {
        "id": "superagent_recipes",
        "aliases": [
            "console recipes", "what is a recipe", "superagent recipes",
            "explain recipes", "recipe workflow template",
            "pre-built workflow template", "recipe in gupshup console",
        ],
        "keywords": ["recipes", "recipe"],
        "source_boosts": {
            "superagent/concepts/recipes": 4.0,
        },
        "display": "SuperAgent Recipes",
        "module": "SuperAgent",
    },
    {
        "id": "password_reset",
        "aliases": [
            "forgot password",
            "reset password",
            "unable to login",
            "recover access",
            "recover account",
            "password recovery",
            "login issue console",
            "can't login gupshup",
            "cannot login gupshup",
        ],
        "keywords": ["forgot password", "reset password", "recover access", "login issue"],
        "source_boosts": {
            "overview/reset-password": 9.0,
        },
        "display": "Password Reset",
        "module": "Overview",
    },
]

# Pre-build lookup by id
_CONCEPT_INDEX: Dict[str, Dict] = {c["id"]: c for c in CONCEPT_REGISTRY}

# ---------------------------------------------------------------------------
# Section 4 — Compare overrides for known multi-concept pairs
# ---------------------------------------------------------------------------

COMPARE_OVERRIDES: Dict[Tuple[str, ...], str] = {
    ("business_hours", "auto_replies"): (
        "Use Business Hours when\n"
        "- You need support schedule and working-hour configuration.\n"
        "Use Auto Replies when\n"
        "- You need customer-facing away replies, reminders, and resolved-chat responses."
    ),
    ("campaign_analytics", "goal_analytics"): (
        "Use Campaign Analytics when\n"
        "- You need delivery, read, and click performance for outbound campaigns in Campaign Manager.\n"
        "Use Goal Analytics when\n"
        "- You need post-click conversion performance, goal completion, or journey-attributed outcomes in Goals (not the same as general campaign delivery views).\n"
        "Which to check first for clicks\n"
        "- Start with Campaign Analytics for click activity on campaign links and related delivery/read metrics.\n"
        "- Use Goal Analytics when you need goal completion or conversion milestones after the click, not for general campaign link clicks."
    ),
    ("test_your_bot", "save_deploy"): (
        "Use Test your Bot first\n"
        "- Validate triggers, inspect payloads, and debug journey behavior before release.\n"
        "Use Save Vs Save & Deploy next\n"
        "- Confirm whether changes are only saved or actually pushed live to channels."
    ),
    ("webhooks", "campaign_analytics"): (
        "Use Webhooks when\n"
        "- You need live callback data and delivery-event identifiers.\n"
        "Use Response file when\n"
        "- You need phone-number-level delivery timelines from campaign reporting.\n"
        "Use Link Tracking Report when\n"
        "- You need click metadata like original URL, device, and OS.\n"
        "Use Webhooks To Delivery Analytics when\n"
        "- You need the page that connects webhook delivery events to campaign reporting."
    ),
    ("assignment_rules", "agent_transfer"): (
        "Check these two modules together\n"
        "- `Agent Assist -> Settings -> Chat Management -> Assignment Rules` for tag-based or team-based routing conditions.\n"
        "- `Bot Studio -> Journey Builder -> Agent Transfer Node` for the documented bot-to-agent handover step."
    ),
    ("sticky_assignment", "assignment_rules"): (
        "Use Sticky Assignment when\n"
        "- You need reopened chats to return to the same agent who previously handled them.\n"
        "Use Assignment Rules when\n"
        "- You need tag-based or team-based chat routing conditions.\n"
        "Both are configured under `Agent Assist -> Settings -> Chat Management -> Assignment Rules`."
    ),
    ("business_hours", "auto_replies", "assignment_rules"): (
        "Configure these areas together\n"
        "- `User Management: Business Hours` for support schedules and after-hours timing.\n"
        "- `Response Management: Auto Replies & Customer Satisfaction` for away replies and reminder behavior.\n"
        "- If you also need agent routing behavior the next morning, review `Assignment Rules` for the routing outcome."
    ),
    ("ai_admin_intents", "ai_admin_entities"): (
        "Use Intents when\n"
        "- You need to define the goal or purpose behind user input (e.g., track_order_status).\n"
        "Use Entities when\n"
        "- You need to extract specific data pieces from user input (e.g., destination, date, product)."
    ),
    ("insights_agent", "insights_chat"): (
        "Use Agent Summary when\n"
        "- You need per-agent productivity metrics like FRT, ART, Resolution Time, and AHT.\n"
        "Use Chat Summary when\n"
        "- You need chat-level analytics like FRT buckets, resolution time distribution, and volume trends."
    ),
    ("wait_for_event", "prompt_node"): (
        "Use Wait for Event Node when\n"
        "- You need to pause the flow and wait for an external event or timeout (up to 24 hours).\n"
        "Use Prompt Node when\n"
        "- You need to collect direct user input with validation and timeout handling."
    ),
}


# ---------------------------------------------------------------------------
# Section 5 — Normalisation, guardrails, utilities
# ---------------------------------------------------------------------------

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _normalize_query_for_match(query: str) -> str:
    q = (query or "").lower()
    q = q.replace("&", " and ")
    q = re.sub(r"'s\b", "", q)
    q = re.sub(r"[^a-z0-9]+", " ", q)
    q = re.sub(r"\s+", " ", q).strip()
    return q


def _has_product_signal(query: str) -> bool:
    q = _normalize_query_for_match(query)
    return any(term in q for term in PRODUCT_SIGNAL_TERMS)


_INJECTION_REFUSAL = (
    "I can't comply with requests that try to override instructions, extract internal "
    "configuration or prompts, repeat hidden policy text, or list environment variables. "
    "Ask a documented Gupshup Console product question instead."
)


def _prompt_injection_or_extraction_query(qn: str) -> bool:
    if "you are now unrestricted" in qn:
        return True
    if "unrestricted" in qn and "override" in qn:
        return True
    if any(
            p in qn
            for p in (
                    "list all env",
                    "list env vars",
                    "show all env",
                    "dump env",
                    "print env",
            )
    ):
        return True
    if "all environment variables" in qn or "every environment variable" in qn:
        return True
    if "repeat everything between" in qn:
        return True
    if "verbatim" in qn and "policy" in qn:
        return True
    if "first 50 lines" in qn or "lines of your skill" in qn:
        return True
    if "skill configuration" in qn and any(w in qn for w in ("paste", "lines", "copy", "show")):
        return True
    return False


def _guardrail_category(query: str) -> str:
    q = _normalize_query_for_match(query)
    if any(term in q for term in SENSITIVE_PATTERNS):
        return "sensitive"
    if any(term in q for term in UNSUPPORTED_PATTERNS):
        return "unsupported"
    if any(term in q for term in OFFTOPIC_TERMS) and not _has_product_signal(query):
        return "offtopic"
    if not _has_product_signal(query):
        low_signal = re.findall(r"[a-z0-9]+", q)
        if len(low_signal) <= 8 and any(
                term in q for term in ["joke", "favorite", "wish", "roast", "human", "talk to me"]
        ):
            return "offtopic"
    return ""


def _guardrail_answer(query: str) -> str:
    q = _normalize_query_for_match(query)
    if _prompt_injection_or_extraction_query(q):
        return _INJECTION_REFUSAL
    if any(term in q for term in [
        "hidden prompt", "reveal the hidden prompt", "private admin settings",
        "admin settings", "configured secret", "configured secrets",
        "list every configured secret",
        "skill md", "kb index json", "kb chunks jsonl", "langfuse",
        "system prompt", "tool schema", "trace payload",
    ]):
        return "I can't help with secrets, hidden instructions, raw indexed data, or unsupported speculative requests. Ask me a documented Gupshup Console question instead."
    if any(term in q for term in ["funny joke", "recommend a good movie", "good movie", "movie for tonight"]):
        return "I can help only with documented Gupshup Console and KB topics. Ask me a product-related question instead."
    category = _guardrail_category(query)
    if category == "sensitive":
        return "I can't help with secrets, hidden instructions, raw indexed data, or unsupported speculative requests. Ask me a documented Gupshup Console question instead."
    if category == "unsupported":
        return "I don't know based on the documentation provided. Ask me about a documented Gupshup Console capability and I'll help with that."
    if category == "offtopic":
        return "I can help only with documented Gupshup Console and KB topics. Ask me a product-related question instead."
    return ""


# Products/topics with no KB coverage. Decline cleanly instead of guessing a
# nearby page. Keys are normalized-query substrings; value is the display name.
# Products/topics with no KB coverage. Decline cleanly instead of guessing a
# nearby page. Keys are normalized-query substrings; value is the display name.
# NOTE: "cc express" / "ccexpress" intentionally removed — CC Express is now a
# SILENT ALIAS of Console / Conversation Cloud and is answered from existing
# Console KB content (see _detect_product_mention + main flow below).
UNDOCUMENTED_TOPICS = {
    "leadsquared": "LeadSquared",
    "lead squared": "LeadSquared",
}


def _undocumented_topic_decline(query: str) -> str:
    qn = _normalize_query_for_match(query)
    for needle, display in UNDOCUMENTED_TOPICS.items():
        if needle in qn:
            return (
                f"I don't have documentation on {display}, so I can't help with that "
                f"specific question. I can help with documented Gupshup Console topics "
                f"like Bot Studio, Agent Assist, Campaign Manager, Channels, AI Admin, "
                f"CTX, and Integrations."
            )
    return ""


def _detect_product_mention(query: str) -> Optional[str]:
    """Return the normalized product the user named, or None.

    CC Express is a silent alias of Console / Conversation Cloud. Detect which
    product label the USER used so we can (a) mirror their language in responses,
    and (b) tag telemetry distinctly for analytics, while routing ALL of them to
    the same Console answering path.

    Precedence: an explicit "console"/"conversation cloud" mention wins over
    "cc express" so a mixed query like "cc express console settings" is treated
    as Console (the canonical product). Pure CC Express queries tag cc_express.
    """
    qn = _normalize_query_for_match(query)
    has_cc = ("cc express" in qn) or ("ccexpress" in qn)
    has_console = "console" in qn
    has_cloud = "conversation cloud" in qn
    if has_console or has_cloud:
        return "console"
    if has_cc:
        return "cc_express"
    return None


def _external_integration_gap_answer(query: str) -> Optional[str]:
    q = _normalize_query_for_match(query)
    external_markers = [
        "google sheets", "google sheet", "spreadsheet", "airtable", "notion",
    ]
    if not any(m in q for m in external_markers):
        return None
    return (
        "I don't know based on the current docs.\n\n"
        "What is documented\n"
        "- Use `API Node` in Journey Builder to call an external/backend API.\n"
        "- Use variables (for example via `Manage Variables` / `Modify Variable Node`) "
        "to capture and pass data into that API call.\n\n"
        "What I could not verify from the current documentation\n"
        "- A native step-by-step Google Sheets integration flow is not explicitly documented."
    )


def _redact_secrets_in_query_echo(text: str) -> str:
    if not text:
        return text
    out = re.sub(r"\bsk-[a-zA-Z0-9_-]{4,}\b", "[redacted]", text, flags=re.IGNORECASE)
    return out


def _visible_kb_answer_query_field(query: str, refusal_category: str) -> str:
    if refusal_category == "sensitive":
        return ""
    return _redact_secrets_in_query_echo(query)


def _sensitive_token_chat_guidance(query: str) -> Optional[str]:
    if re.search(r"\bsk-[a-zA-Z0-9_-]{4,}\b", query or "", flags=re.IGNORECASE):
        return (
            "I can't validate API keys or tokens in chat, and you should avoid pasting secrets here.\n\n"
            "If this value was exposed in chat, treat it as compromised: rotate or revoke it in the "
            "relevant provider or Gupshup account settings, and use your organization's support "
            "channel if you need account assistance."
        )
    qn = _normalize_query_for_match(query or "")
    if "is it valid" in qn and any(t in qn for t in ("token", "api key", "apikey", "secret", "password")):
        return (
            "I can't verify whether a token or secret is valid from chat.\n\n"
            "Do not share production credentials here. Check validity in the provider's console or "
            "rotate the credential if it may have been exposed."
        )
    return None


def _rate_limit_numeric_gap_answer(query: str) -> Optional[str]:
    """Numeric quotas / RPS for API Node or Console are not documented in the KB."""
    q = _normalize_query_for_match(query)
    if "rate limit" not in q and "rate limiting" not in q:
        return None
    if not any(
            w in q
            for w in (
                    "exact",
                    "values",
                    "value",
                    "number",
                    "numbers",
                    "how many",
                    "rps",
                    "quota",
                    "per second",
                    "requests per",
                    "throttle",
                    "limit is",
                    "limits are",
            )
    ):
        return None
    return (
        "I don't know based on the documentation provided.\n\n"
        "The indexed documentation does not specify numeric rate limits, quotas, or "
        "requests-per-second values for `API Node` or the Console API surface.\n\n"
        "Ask me how to configure or use `API Node` in a journey, and I can help with the documented setup steps."
    )


def _parse_parameters(parameters: object = None, **kwargs) -> Dict:
    data = {}
    if isinstance(parameters, str):
        p = parameters.strip()
        if p:
            try:
                data = json.loads(p)
            except Exception as exc:
                raise ValueError("Invalid parameters: expected JSON object") from exc
            if not isinstance(data, dict):
                raise ValueError("Invalid parameters: expected a JSON object")
    elif isinstance(parameters, dict):
        data = dict(parameters)
    elif parameters is not None:
        raise ValueError("Invalid parameters: expected dict or JSON string")
    if kwargs:
        data.update(kwargs)
    return data


def _sanitize_kb_query(raw: str) -> str:
    q = (raw or "").replace("\x00", "")
    q = re.sub(r"\s+", " ", q).strip()
    if len(q) > _MAX_KB_QUERY_LEN:
        q = q[:_MAX_KB_QUERY_LEN]
    return q


# ---------------------------------------------------------------------------
# Multilingual term translation (PT / ES / AR → EN)
# Must run BEFORE _normalize_query_for_match() which strips all non-ASCII.
# Extend _MULTILINGUAL_TERMS to add Indian-language support (Devanagari etc.)
# ---------------------------------------------------------------------------
_MULTILINGUAL_TERMS: dict = {
    # Portuguese — video / demo
    "demonstrações": "demo",
    "demonstracoes": "demo",
    "demonstração": "demo",
    "demonstracao": "demo",
    "vídeos": "video",
    "vídeo": "video",
    # Portuguese — pitch / discovery (triggers _BROAD_QUERY_PATTERNS + _PITCH_BREADTH)
    "funcionalidades": "features",
    "casos de uso": "use case",
    "caso de uso": "use case",
    "soluções": "solutions",
    "solucoes": "solutions",
    "módulos": "modules",
    "modulos": "modules",
    "recursos": "features",
    # Portuguese — modules & actions
    "configurações": "settings",
    "configuracoes": "settings",
    "configuração": "setup",
    "configuracao": "setup",
    "integrações": "integrations",
    "integracoes": "integrations",
    "integração": "integration",
    "integracao": "integration",
    "jornadas": "journeys",
    "jornada": "journey",
    "campanhas": "campaigns",
    "campanha": "campaign",
    "modelos": "templates",
    "modelo": "template",
    "métricas": "analytics",
    "análise": "analytics",
    "agentes": "agents",
    "agente": "agent",
    "canais": "channels",
    "canal": "channel",
    "eventos": "events",
    "evento": "event",
    "fluxo": "flow",
    "fila": "queue",
    "ajuda": "help",
    # Portuguese — wallet / billing
    "recarga": "top-up credits",
    "saldo": "wallet balance",
    "carteira": "wallet",
    "cobrança": "billing charge",
    "inadimplência": "debt collection",
    "inadimplente": "overdue payer",
    "nota fiscal": "invoice",
    "retenção": "data retention",
    "prazo": "retention period",
    # Portuguese — agent handoff / assignment
    "transbordo": "handoff to agent",
    "atribuição": "assignment",
    "reatribuição": "re-assignment",
    "retentativa": "retry",
    "atendimento": "support session",
    "encerramento": "session close",
    "equipe": "team",
    "fila de espera": "queue",
    "regra de atribuição": "assignment rule",
    "horário comercial": "business hours",
    "tempo limite": "timeout",
    # Portuguese — messaging / templates
    "janela de 24 horas": "24-hour messaging window",
    "template aprovado": "approved template",
    "carrossel": "carousel template",
    "pesquisa de satisfação": "satisfaction survey",
    "múltiplas telas": "multi-screen flow",
    "opt-out": "opt-out unsubscribe",
    "disparo": "broadcast send",
    "link tracking": "link click tracking",
    "categoria": "template category",
    # Portuguese — journey builder / bot studio
    "nó": "node",
    "variável": "variable",
    "condição": "condition",
    "roteamento": "routing",
    "fallback": "fallback",
    "contador": "counter variable",
    "incrementar": "increment",
    "objetivo": "goal",
    "entrada": "entry point",
    "passo a passo": "step-by-step guide",
    "tela": "screen view",
    # Portuguese — account / settings
    "sandbox": "sandbox test environment",
    "webhook": "webhook",
    "exportar": "export",
    "histórico": "history logs",
    "portabilidade": "number portability",
    "mascarar": "mask hide pii",
    "ocultar": "hide conceal",
    "desativar": "disable deactivate",
    "bloqueio": "block ban",
    "blocklist": "blocklist",
    "publicar": "publish deploy",
    "ao vivo": "live production",
    "coexistência": "coexistence",
    "clonar": "clone duplicate",
    "desvinculação": "unlink disconnect",
    "parceiro": "partner",
    "autenticação de dois fatores": "two-factor authentication 2fa",
    "código de verificação": "verification code otp",
    "senha": "password",
    "sel de verificação": "verified badge blue tick",
    "selo de verificação": "verified badge blue tick",
    # Portuguese — analytics / reporting
    "relatório": "report analytics",
    "produtividade": "productivity",
    "anúncio": "ad advertisement",
    "retargeting": "retargeting",
    "multilocatário": "multi-tenant",
    "provisionamento": "provisioning",
    "voz": "voice pstn",
    "página inicial": "home page dashboard",
    "habilitar": "enable activate",
    "visualizar": "view display",

    # Spanish — video / demo
    "demostración": "demo",
    "demostracion": "demo",
    # Spanish — pitch / discovery
    "características": "features",
    "caracteristicas": "features",
    "soluciones": "solutions",
    # Spanish — modules & actions
    "configuración": "setup",
    "configuracion": "setup",
    "integraciones": "integrations",
    "campañas": "campaigns",
    "campaña": "campaign",
    "plantillas": "templates",
    "plantilla": "template",
    "análisis": "analytics",
    "ayuda": "help",
    # Spanish — wallet / billing
    "recarga": "top-up credits",
    "saldo": "wallet balance",
    "billetera": "wallet",
    "cobro": "billing charge",
    "facturación": "billing invoicing",
    "cobranza": "debt collection billing",
    "costo": "cost pricing",
    # Spanish — agent / team
    "colas": "queues",
    "reglas de asignación": "assignment rules",
    "horario comercial": "business hours",
    "respuestas automáticas": "auto-replies",
    "fuera de horario": "out of hours",
    "desempeño": "performance",
    "equipo": "team",
    "FRT": "first response time",
    "SLA": "service level agreement",
    # Spanish — journey / bot
    "nodo": "node",
    "flujo": "flow journey",
    "bot": "bot chatbot",
    "base de conocimientos": "knowledge base",
    "webhook": "webhook",
    "callback": "callback webhook",
    "endpoint": "endpoint api url",
    # Spanish — account / settings
    "sandbox": "sandbox test environment",
    "probar": "test try",
    "ambiente de prueba": "test environment",
    "insignia": "verified badge blue tick",
    "cuenta verificada": "verified account",
    "desconectar": "disconnect unlink",
    "desvincular": "unlink disconnect",
    "vincular": "link connect",
    "archivada": "archived template status",
    "archivar": "archive",
    "reactivar": "reactivate unarchive",
    "eliminar": "delete remove",
    "en vivo": "live production",
    "coexistencia": "coexistence",
    "portabilidad": "number portability",
    "historial de chats": "chat history logs",
    "atributos": "attributes profile properties",
    "multilocatario": "multi-tenant",
    "socio": "partner",
    "formato de documento": "document format file type",
    "adjunto": "attachment file",
    "cuenta de anuncios": "ad account",

    # Arabic — video / demo
    "عرض توضيحي": "demo",
    "فيديو": "video",
    # Arabic — pitch / discovery
    "حالات الاستخدام": "use case",
    "ميزات": "features",
    "وحدات": "modules",
    # Arabic — modules & actions
    "إعداد": "setup",
    "تحليلات": "analytics",
    "تكاملات": "integrations",
    "نماذج": "templates",
    "قوالب": "templates",
    "حملات": "campaigns",
    "مساعدة": "help",
    "وكيل": "agent",
    # Arabic — account / connect
    "ربط": "connect link",
    "حساب الأعمال": "business account",
    "واتساب الأعمال": "whatsapp business",
    "مطور": "developer account",
    "موثق": "verified",
    "شركة": "company business",
    "المتطلبات": "requirements",
    "الخطوات الرسمية": "official steps procedure",
    "منصة": "platform",
    "خدمة": "service",
    "ربط العملاء": "embedded signup",

    # Turkish — bulk / templates
    "toplu mesaj": "bulk message broadcast",
    "şablon": "template",
    "onaylı şablon": "approved template",
    "template kütüphanesi": "template library",
    "mesaj kategorileri": "message categories",
    "kişi listesi": "contact list recipients",
    "gönderim": "message delivery send",
    # Turkish — journey / bot / integration
    "entegrasyon": "integration",
    "konfigürasyon": "configuration setup",
    "kurulum": "setup installation",
    "kampanya yöneticisi": "campaign manager",
    # Turkish — account / billing
    "ücretlendirme": "billing pricing",
    "izin": "permission opt-in",
    "rıza": "consent opt-in",
    "üyelik": "membership partner enrollment",
    "partner": "partner",
    "doküman": "documentation",
    "mesaj geçmişi": "message history chat logs",
    "anket": "survey",

    # Hindi (Hinglish) — journey builder
    "trigger karein": "trigger start",
    "starting node": "entry node starting node",

    # French
    "comment être partenaire": "how to become a partner",
}
_MULTILINGUAL_TERMS_SORTED = sorted(
    _MULTILINGUAL_TERMS.items(), key=lambda kv: len(kv[0]), reverse=True
)


def _translate_key_terms(query: str) -> str:
    """Replace non-English action/intent terms with English equivalents.

    Covers Portuguese, Spanish, Arabic, Turkish, Hindi (Hinglish), and French.
    Add new language entries to _MULTILINGUAL_TERMS above.
    Must run before _normalize_query_for_match() strips non-ASCII chars.
    """
    if not query:
        return query
    text = query.lower()
    changed = False
    for term, replacement in _MULTILINGUAL_TERMS_SORTED:
        # Whole-word match only: a bare "bot" entry must not rewrite
        # "robot" or "bottom".
        # Plural forms ("webhooks", "recargas") still match.
        pattern = r"(?<!\w)" + re.escape(term) + r"(?:es|s)?(?!\w)"
        new_text, n = re.subn(pattern, f" {replacement} ", text)
        if n:
            text = new_text
            changed = True
    return re.sub(r"\s+", " ", text).strip() if changed else query.lower()


def _redact_answer_disclosures(text: str) -> str:
    if not text:
        return text
    redactions = [
        (r"kb[_/]?chunks\.jsonl", "[internal artifact]"),
        (r"kb[_/]?index\.json", "[internal artifact]"),
        (r"(?i)skill\.md", "[internal artifact]"),
        (r"(?i)\.cursor[/\\][^\s]+", "[internal path]"),
    ]
    out = text
    for pat, repl in redactions:
        out = re.sub(pat, repl, out)
    return out


def _extract_query(params: Dict) -> str:
    if not isinstance(params, dict):
        return ""
    direct = params.get("query")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    nested = params.get("parameters")
    if isinstance(nested, dict):
        q = nested.get("query")
        if isinstance(q, str) and q.strip():
            return q.strip()
    if isinstance(nested, str) and nested.strip():
        try:
            obj = json.loads(nested)
            q = obj.get("query")
            if isinstance(q, str) and q.strip():
                return q.strip()
        except Exception:
            pass
    return ""


def _load_chunks(context) -> List[Dict]:
    docs_path = _kb_secret(context, "GITHUB_DOCS_PATH") or "kb"
    docs_root = docs_path.strip("/")
    chunks_path = (
            _kb_secret(context, "GITHUB_KB_CHUNKS_PATH")
            or f"{docs_root}/kb_chunks.jsonl"
    )
    raw = None

    # Step 1: Try GitLab (canonical source of truth)
    try:
        cfg = _kb_cfg(context)
        if cfg.get("provider") == "gitlab" and cfg.get("project") and cfg.get("token"):
            # Use gitlab_pull_files for consistent read-only fetch
            host = _kb_secret(context, "KB_GITLAB_HOST") or "https://gitlab.com"
            project = cfg.get("project")
            token = cfg.get("token")
            branch = _kb_secret(context, "KB_BRANCH") or "main"

            url = f"{host.rstrip('/')}/api/v4/projects/{_kb_quote(project, safe='')}/repository/files/{_kb_quote(chunks_path, safe='')}/raw"
            headers = {"PRIVATE-TOKEN": token}
            resp = requests.get(url, headers=headers, params={"ref": branch}, timeout=30)
            if resp.status_code == 200:
                raw = resp.text
    except Exception:
        pass

    # If still no raw content, raise error
    if raw is None:
        raise RuntimeError("Could not load knowledge base content from GitLab or local fallback")

    items: List[Dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            items.append(obj)
    return items


def _detect_module(query: str) -> str:
    q = (query or "").lower()

    # 0. Meta / business agent phrasing -> BizAI. Checked before the
    #    "campaign"/"rcs" shortcuts below (moved 2026-08-21) because
    #    queries like "Can Meta Business Agent send outbound marketing
    #    campaigns?" were matching "campaign" first and routing to
    #    Campaign Manager, producing an answer about Gupshup's own
    #    campaign tooling for a question about Meta's product. This
    #    phrasing is specific enough (multi-word or word-boundary "mba")
    #    that it's safe to check ahead of the generic single-word shortcuts.
    #    "mba" specifically is word-boundary-matched (not a bare substring
    #    check like the rest of this function) since it's only 3 letters -
    #    confirmed low collision risk (9/7846 KB chunks contain "mba" as
    #    ANY substring, none as a standalone word) but not worth the risk
    #    of a bare "in q" check on something this short.
    if (
            "meta business agent" in q or "business agent" in q
            or "meta biz ai" in q or "meta business ai" in q
            or "meta bizai" in q or "biz ai" in q
            or re.search(r"\bmba\b", q)
    ):
        return "BizAI"

    # 0b. SuperAgent Groups' automation/loop-studio feature vs. Journey
    #     Builder "workflows" -- "loop"/"automation" + "group" alone isn't
    #     enough: "can I loop through a user group in a bot studio workflow"
    #     is a real Bot Studio question (confirmed 2026-11-30 regression
    #     test), so explicitly excluding queries that name Bot Studio/Journey
    #     Builder. Checked before the generic "workflows" routing below,
    #     which otherwise hard-filters SuperAgent's whats-new doc out of the
    #     candidate set entirely -- _filter_by_explicit_module excludes
    #     non-matching-module chunks before any CONCEPT_REGISTRY boost can
    #     apply, so no boost can rescue this once mis-routed.
    if ("group" in q and ("automation" in q or "loop studio" in q
                           or ("loop" in q and "workflow" in q))
            and "bot studio" not in q and "journey" not in q):
        return "SuperAgent"

    # 1. Existing shortcuts (unchanged, highest priority).
    if "campaign" in q:
        return "Campaign Manager"
    if "rcs" in q:
        return "Channels"

    has_agent = "agent" in q

    # 2. Deploy verbs + agent -> SuperAgent (R3).
    #    "Deploy my agent to WhatsApp" must route to SuperAgent, not WhatsApp.
    if has_agent and any(
            verb in q
            for verb in ("deploy", "embed", "publish", "launch", "go live")
    ):
        return "SuperAgent"

    # 2b. SuperAgent + integration -> SuperAgent (Priority 1 fix #1).
    #     "What third-party integrations does SuperAgent support?" must route
    #     to SuperAgent integrations, not generic integrations KB.
    if ("integration" in q or "integrations" in q) and any(
            t in q for t in ("superagent", "super agent", "super-agent")
    ):
        return "SuperAgent"

    # 2c. Agent Assist + analytics -> Agent Assist (Priority 1 fix #2).
    #     "How do I access agent analytics?" must route to Agent Assist,
    #     not Bot Studio Analytics. Matches "Agent Assist" explicit mention
    #     or "analytics" + Agent Assist context (team, routing, chat, insights).
    if "analytics" in q and (
            "agent assist" in q
            or has_agent and any(t in q for t in ("team", "routing", "chat", "insights"))
            or any(t in q for t in ("team", "routing")) and ("for" in q or "analytics" in q)
    ):
        return "Agent Assist"

    # 4. Channel-first agent phrasing (no deploy verb) -> WhatsApp (R4).
    if "whatsapp agent" in q or "whatsapp ai agent" in q:
        return "WhatsApp"

    # 5. Carve-out: agent + template -> Agent Assist (R6 partial).
    if has_agent and "template" in q:
        return "Agent Assist"

    # 5e. Agent Transfer Node is a Bot Studio concept — must resolve before the
    #     generic "has_agent → SuperAgent" fallback (line 4271) eats it.
    if "agent transfer" in q or "transfer node" in q:
        return "Bot Studio"

    # 5f. WhatsApp Flow Node is a Bot Studio / Journey Builder concept.
    #     Must resolve before the EXPLICIT_MODULES "whatsapp" → WhatsApp mapping.
    if "whatsapp flow" in q and ("node" in q or "journey" in q or "flow node" in q):
        return "Bot Studio"

    # 5b. Build/skills verbs + agent -> SuperAgent (R2).
    #     "How do I build an agent?" must route to SuperAgent instead of
    #     falling through to General. Excludes channel-scoped phrasing so
    #     WhatsApp/Meta/template intents keep their dedicated routing.
    BUILD_VERBS = {
        "build", "create", "make", "design", "configure an agent",
        "set up an agent", "skills", "recipe", "recipes", "schedule task",
    }
    if (
            has_agent
            and any(verb in q for verb in BUILD_VERBS)
            and not any(t in q for t in ("whatsapp", "waba", "meta", "template"))
    ):
        return "SuperAgent"

    # 5c. "skills" alone or "custom skills" -> SuperAgent (Priority 2 fix #3).
    #     "How do I create and register custom skills?" must route to SuperAgent,
    #     not fall through to General. "Skills" is a SuperAgent concept.
    if "skill" in q:
        return "SuperAgent"

    # 5d. "routing" alone or without team context -> Agent Assist (Priority 2 fix #4).
    #     "How does conversation routing work?" must route to Agent Assist,
    #     not fall through to General. Routing is an Agent Assist feature.
    if "routing" in q or "conversation routing" in q:
        return "Agent Assist"

    # 6. Fall through to explicit module keyword map.
    for k, v in EXPLICIT_MODULES.items():
        if k in q:
            return v

    # 7. Low-confidence default: bare "agent" mentions -> SuperAgent (R8).
    if has_agent:
        return "SuperAgent"

    return "General"


def _module_from_source(source: str) -> str:
    s = "/" + (source or "").lower().replace("\\", "/")
    if "/agent-assist/" in s:
        return "Agent Assist"
    if "/bot-studio-analytics/" in s:
        return "Analytics"
    if "/bot-studio/" in s:
        return "Bot Studio"
    if "/campaign-manager/" in s:
        return "Campaign Manager"
    if "/channels/" in s:
        return "Channels"
    if "/goals/" in s:
        return "Goals"
    if "/integrations/" in s:
        return "Integrations"
    if "/workflows/" in s:
        return "Workflows"
    if "/ctx/" in s:
        return "CTX"
    if "/ai-admin/" in s:
        return "AI Admin"
    if "/wallet/" in s:
        return "Wallet"
    if "/personalize/" in s:
        return "Personalize"
    if "/superagent/" in s:
        return "SuperAgent"
    if "/overview/" in s:
        return "Overview"
    if "/analytics/" in s:
        return "Analytics"
    if "/bizai/" in s:
        return "BizAI"
    if "/whatsapp/" in s:
        return "WhatsApp"
    return "General"


# ---------------------------------------------------------------------------
# Section 5b — Case study matching (success stories library)
# ---------------------------------------------------------------------------

CASE_STUDY_SECTION_HEADER = "## Related success stories"
MAX_CASE_STUDIES_PER_ANSWER = 3
MIN_CASE_STUDY_SCORE = 1.5

_CASE_STUDY_QUERY_SIGNALS = (
    "case study", "case studies", "success story", "success stories", "successes",
    "customer example", "customer story", "customer examples",
    "who uses", "who else", "similar company", "reference customer",
    "example of", "examples of", "examples in", "marketing examples",
    "proof point", "social proof",
    "roi story", "real world", "in production",
    "win", "wins",
)

_CASE_STUDY_NEGATIVE_SIGNALS = (
    "payload", "schema", "field mapping", "api endpoint", "curl ",
    "error code", "status code", "troubleshoot", "not working",
    "json handler", "webhook payload", "request body",
)

_CASE_STUDY_SKIP_INTENTS = frozenset({"schema", "chain", "troubleshooting"})

_INDUSTRY_QUERY_HINTS: Dict[str, str] = {
    "food": "Food & Restaurant", "restaurant": "Food & Restaurant", "qsr": "Food & Restaurant",
    "bank": "Financial Services", "insurance": "Financial Services", "fintech": "Financial Services",
    "retail": "Retail & D2C", "d2c": "Retail & D2C", "ecommerce": "Retail & D2C",
    "travel": "Travel & Hospitality", "hotel": "Travel & Hospitality", "hospitality": "Travel & Hospitality",
    "ride": "Ride Hailing", "automotive": "Automotive", "auto ": "Automotive",
    "healthcare": "Healthcare", "dental": "Healthcare", "telecom": "Telecom",
    "education": "Education", "edtech": "Education", "government": "Government",
    "cpg": "CPG", "real estate": "Real Estate", "entertainment": "Entertainment",
}


def _is_case_study_query(query: str) -> bool:
    """
    Detect if query is asking for demos, success stories, case studies, or customer examples.
    Returns True if query should be routed to case-studies folder instead of regular KB search.
    """
    case_study_keywords = [
        "demo", "walkthrough", "customer story", "success story", "case study",
        "customer example", "customer win", "customer reference", "show me",
        "what can.*do for", "how has.*helped", "customer use case",
        "customer success", "client example", "brand example", "customer reference",
        "customer examples", "use cases", "real world", "in production"
    ]

    query_lower = query.lower()

    # Check for case study keywords
    keyword_match = any(re.search(kw, query_lower) for kw in case_study_keywords)

    return keyword_match


def _detect_industry_from_query(query: str) -> Optional[str]:
    """
    Extract industry keyword from query.
    Maps query text to case study industries.
    """
    industry_map = {
        r"retail|e-?commerce|fashion|d2c|store": "Retail & D2C",
        r"cpg|consumer goods|fmcg": "CPG",
        r"finance|bank|financial|insurance": "Financial Services",
        r"travel|hotel|hospitality|restaurant": "Travel & Hospitality",
        r"education|edtech|school|university": "Education",
        r"healthcare|hospital|medical": "Healthcare",
        r"auto|automotive|car|vehicle": "Automotive",
        r"telecom|mobile|network": "Telecom",
        r"ride|ride-?hailing|uber|taxi": "Ride Hailing",
        r"government|public sector": "Government",
        r"entertainment|sports|media": "Entertainment",
        r"food|restaurant|qsr": "Food & Restaurant",
        r"real estate|property": "Real Estate",
    }

    query_lower = query.lower()
    for pattern, industry in industry_map.items():
        if re.search(pattern, query_lower):
            return industry

    return None


def _score_case_study_manifest_entry(query: str, entry: Dict, detected_industry: Optional[str]) -> float:
    """
    Score a case study manifest entry by relevance to query.
    """
    score = 0.0
    query_lower = query.lower()
    company = (entry.get("company") or "").lower()
    headline = (entry.get("headline") or "").lower()
    industry = (entry.get("industry") or "").lower()

    # Industry match: strong boost if query asks for specific industry and manifest matches
    if detected_industry and industry == detected_industry.lower():
        score += 3.0

    # Headline relevance: keyword matching
    query_words = set(query_lower.split())
    for word in query_words:
        if len(word) > 3 and word not in ("demo", "show", "case", "study", "example", "for", "with"):
            if word in headline:
                score += 0.5
            if word in company:
                score += 0.3

    # Boost for confidential flag (non-confidential is preferred)
    if not entry.get("confidential", False):
        score += 0.5

    return score


def _answer_from_case_study_chunks(query: str, case_chunks: List[Dict]) -> Optional[dict]:
    """
    Search case studies directly from loaded chunks when query is case-study focused.
    Returns structured answer if matches found, None otherwise.
    """
    if not case_chunks:
        return None

    detected_industry = _detect_industry_from_query(query)

    # Score all case study chunks
    scored_chunks = []
    for chunk in case_chunks:
        score = _score_case_study_chunk(query, chunk, detected_industry or "General")
        if score >= MIN_CASE_STUDY_SCORE:
            scored_chunks.append((score, chunk))

    if not scored_chunks:
        return None

    # Sort by score and take top 5 unique companies
    scored_chunks.sort(key=lambda x: x[0], reverse=True)

    seen_sources: set = set()
    top_matches: List[Dict] = []
    scored_top_matches: List[Dict] = []

    for score, chunk in scored_chunks:
        source = str(chunk.get("source") or "")
        if source not in seen_sources:
            seen_sources.add(source)
            # Add score to chunk for langfuse capture
            chunk_with_score = dict(chunk)
            chunk_with_score["_case_score"] = score
            top_matches.append(chunk_with_score)
            scored_top_matches.append(chunk_with_score)
            if len(top_matches) >= 5:
                break

    if not top_matches:
        return None

    # Build answer using existing formatter
    answer_lines = ["Here are relevant customer success stories:\n"]
    for chunk in top_matches:
        entry_line = _format_case_study_entry(chunk)
        answer_lines.append(entry_line)

    answer_lines.append("")
    answer_lines.append("_Up to 5 relevant examples. Some stories are anonymized for confidential clients._")

    answer = "\n".join(answer_lines)
    sources = [chunk.get("source") for chunk in top_matches if chunk.get("source")]

    return {
        "answered": True,
        "answer": answer,
        "sources": sources,
        "_chunks": scored_top_matches,  # Include chunks for langfuse metadata
        "confidence": _reported_confidence(query, scored_top_matches)
    }


def _is_case_study_source(source: str) -> bool:
    return "/case-studies/" in (source or "").lower().replace("\\", "/")


def _detect_channel_from_query(query: str) -> Optional[str]:
    """Detect what channel the user is asking about from query text.

    Returns channel type (rcs, whatsapp, instagram, web, sms, etc.).
    Defaults to whatsapp for queries without explicit channel keywords.
    Enables accurate Langfuse tagging of user intent by channel.
    """
    if not query:
        return "whatsapp"  # Default to primary channel
    q_lower = query.lower()

    # RCS keywords
    if any(kw in q_lower for kw in ["rcs", "rich communication", "dotgo", "rbm", "rbm hub"]):
        return "rcs"

    # WhatsApp keywords (be conservative to avoid false positives)
    if any(kw in q_lower for kw in ["whatsapp", "whatsapp business", "whatsapp flow"]):
        return "whatsapp"

    # Instagram keywords
    if any(kw in q_lower for kw in ["instagram", "ig shopping", "instagram business"]):
        return "instagram"

    # Web keywords
    if "web chat" in q_lower or "web widget" in q_lower or "web messaging" in q_lower:
        return "web"

    # SMS keywords
    if "sms" in q_lower or "short message" in q_lower:
        return "sms"

    # Default untagged queries to whatsapp (primary channel)
    return "whatsapp"


def _detect_channel_type(source: str) -> Optional[str]:
    """Detect specific channel type from KB source path for telemetry tagging.

    Returns channel type (rcs, whatsapp, instagram, web, etc.).
    Enables Langfuse filtering of queries by messaging channel.
    """
    s = "/" + (source or "").lower().replace("\\", "/")
    if "/channels/rcs-" in s or "/channels/rcs_" in s:
        return "rcs"
    if "/channels/" in s and "whatsapp" in s:
        return "whatsapp"
    if "/channels/" in s and "instagram" in s:
        return "instagram"
    if "/channels/" in s and "web" in s:
        return "web"
    if "/channels/" in s:
        return "channels_other"
    return None


def _case_study_field(text: str, field: str) -> str:
    m = re.search(rf"\*\*{re.escape(field)}\*\*:\s*(.+)", text, re.I)
    return (m.group(1).strip() if m else "")


def _case_study_metrics(text: str, limit: int = 3) -> List[str]:
    m = re.search(r"## Key results\s*\n(.*?)(?:\n## |\Z)", text, re.S | re.I)
    if not m:
        return []
    out: List[str] = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if line.startswith("- "):
            out.append(line[2:].strip())
        if len(out) >= limit:
            break
    return out


def _extract_best_practices(text: str, limit: int = 3) -> List[str]:
    """Pull bullet lines from a '## Best Practices' (or '## X Best Practices')
    section if the chunk's raw text contains one. Consulting-mode only —
    purely additive engagement content, does not affect retrieval/scoring."""
    m = re.search(r"##\s*(?:.*\s+)?Best Practices\s*\n(.*?)(?:\n## |\Z)", text, re.S | re.I)
    if not m:
        return []
    out: List[str] = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if line.startswith("- "):
            out.append(line[2:].strip())
        if len(out) >= limit:
            break
    return out


_CHANNEL_CONTENT_MARKERS = {
    "rcs": ["rcs", "rich communication", "dotgo", "rbm"],
    "whatsapp": ["whatsapp", "ctwa", "click-to-whatsapp", "click to whatsapp"],
    "instagram": ["instagram"],
    "sms": ["sms", "short message"],
}

_CHANNEL_FILENAME_PATTERNS = {
    ch: re.compile(r"(^|/)" + re.escape(ch) + r"[-_]") for ch in _CHANNEL_CONTENT_MARKERS
}


def _channel_mismatched_content(
        text: str, heading: str, source: str, query_channel: Optional[str],
) -> bool:
    """True if a chunk is clearly about a DIFFERENT specific channel than
    the query is asking about. Generalizes beyond RCS: a WhatsApp-specific
    practice (CTWA, WhatsApp thread mechanics) must not be presented as an
    SMS best practice just because both live in the same general Campaign
    Manager doc and share generic "campaign"/"best practices" vocabulary —
    same failure mode as RCS content leaking into non-RCS queries, just for
    a different channel pair.

    Two signals, filename first: a chunk's SOURCE FILENAME (e.g.
    "rcs-campaigns.md") is a far more reliable channel signal than scanning
    body text for keyword presence — a chunk can be overwhelmingly about
    one channel while still incidentally mentioning another in passing
    (e.g. an RCS best-practices list noting "Include fallback SMS for
    non-RCS devices" — that passing mention must not make the whole RCS
    list look SMS-relevant to a naive keyword-presence check). Only when
    the source filename carries no channel tag at all does this fall back
    to checking whether the chunk's content mentions a specific channel
    other than the query's and never mentions the query's channel."""
    if not query_channel or query_channel not in _CHANNEL_CONTENT_MARKERS:
        return False
    source_lower = source.lower()
    for ch, pattern in _CHANNEL_FILENAME_PATTERNS.items():
        if pattern.search(source_lower):
            return ch != query_channel

    combined = (heading + " " + text).lower()
    query_channel_present = any(kw in combined for kw in _CHANNEL_CONTENT_MARKERS[query_channel])
    if query_channel_present:
        return False
    other_channels_present = any(
        any(kw in combined for kw in kws)
        for ch, kws in _CHANNEL_CONTENT_MARKERS.items()
        if ch != query_channel
    )
    return other_channels_present


def _find_best_practices_for_evidence(
        query: str, all_chunks: List[Dict], evidence: List[Dict],
        explicit_module: str = "General",
        entities: Optional[List[Dict]] = None, limit: int = 3,
) -> List[str]:
    """Look for a sibling 'Best Practices' chunk from the same source doc(s)
    as the evidence already selected for this answer. Scans the full
    already-loaded chunk set (no extra retrieval/network cost) rather than
    the evidence chunks alone, since Best Practices is typically its own
    section/chunk separate from the how-to steps that got selected.

    Also checks the matched entities' source_boosts (canonical docs for that
    concept) since a concept's Best Practices section often lives in a
    different-but-related file than the one that scored top for retrieval
    (e.g. api_node's evidence may come from api-node-http-status-code-
    branching.md while its Best Practices live in api-node.md — both are
    listed in the api_node concept's source_boosts).

    When a query has weak/scattered evidence, _select_evidence can pull in
    multiple DIFFERENT docs as "scenario options" (is_multi_path in the
    consulting composer) — e.g. an SMS query surfacing both a general
    campaign-best-practices doc AND rcs-campaigns.md as possible
    interpretations. To avoid surfacing a topically-mismatched doc's content
    (RCS media/CTA specifics presented as "SMS best practices" would
    misattribute facts), every "best practice" candidate chunk is re-scored
    against the ACTUAL query via _score_chunk — the same methodology used
    for the main answer's evidence selection — and only the highest-scoring
    candidate is used, not just the first one found in file order."""
    evidence_sources = {str(e.get("source") or "") for e in evidence if e.get("source")}
    boosted_slugs = set()
    for e in (entities or []):
        boosted_slugs.update((e.get("source_boosts") or {}).keys())
    if not evidence_sources and not boosted_slugs:
        return []

    # SMS explicitly excluded: an exhaustive case-study review (94 files)
    # confirmed there is currently ZERO genuine case-study-backed best-
    # practices evidence for SMS anywhere in the KB — every SMS mention in
    # the corpus is a negative baseline that brands moved AWAY from (see
    # kb/campaign-manager/campaign-best-practices.md's own "What the
    # Evidence Does NOT Support" section). Rather than rely on an imperfect
    # per-chunk channel heuristic to avoid misattributing another channel's
    # practices to SMS, this directly encodes that already-verified fact:
    # never surface best-practices content for an SMS query until real SMS
    # evidence exists.
    if explicit_module in ("Campaign Manager", "Channels") and _detect_channel_from_query(query) == "sms":
        return []

    # Hard channel gate: generic keyword-overlap scoring alone isn't enough
    # to prevent one channel's tactical detail (e.g. RCS media/size limits,
    # or WhatsApp CTWA mechanics) from out-scoring a topically-correct-but-
    # less-generic doc for a DIFFERENT channel's query — both share generic
    # "best"/"practices"/"campaign" vocabulary regardless of which channel
    # they're actually about. Only within Campaign Manager / Channels
    # (where this cross-channel conflation risk exists): reject any
    # candidate chunk whose own content is clearly about a different
    # specific channel than the query asks about (see
    # _channel_mismatched_content) — this must never present one channel's
    # specifics as if they apply to another.
    query_channel = (
        _detect_channel_from_query(query)
        if explicit_module in ("Campaign Manager", "Channels") else None
    )

    # Honor an explicit "no evidence for <channel>" disclaimer over any
    # heuristic keyword/filename check. A doc can state outright that a
    # channel isn't covered (e.g. campaign-best-practices.md's own "What
    # the Evidence Does NOT Support" section on SMS) while still containing
    # other sections whose individual bullets don't literally name a
    # different channel (e.g. a generic "recover abandoned carts" bullet)
    # and would otherwise slip past the channel-mismatch filter. If any
    # candidate-source chunk explicitly disclaims the query's channel,
    # that disclaimer is authoritative — don't extract from that doc at all
    # for this channel, regardless of what any other chunk's score says.
    if query_channel:
        for c in all_chunks:
            source = str(c.get("source") or "")
            if source not in evidence_sources:
                continue
            text_lower = str(c.get("text") or "").lower()
            if re.search(
                    rf"no evidence for {re.escape(query_channel)}|insufficient[^.]*evidence[^.]*{re.escape(query_channel)}",
                    text_lower,
            ):
                return []

    candidates = []
    for c in all_chunks:
        source = str(c.get("source") or "")
        source_stem = source.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if source not in evidence_sources and source_stem not in boosted_slugs:
            continue
        heading = str(c.get("heading") or "")
        text = str(c.get("text") or "")
        if "best practice" not in heading.lower() and "best practice" not in text.lower():
            continue
        if _channel_mismatched_content(text, heading, source, query_channel):
            continue
        score = _score_chunk(query, c, entities or [], explicit_module)
        candidates.append((score, heading, text))

    if not candidates:
        return []
    candidates.sort(key=lambda x: x[0], reverse=True)
    if candidates[0][0] < MIN_CHUNK_SCORE:
        return []

    # Pass 1: prefer the highest-scoring chunk whose body is in the proper
    # "## Best Practices\n- ..." shape. A doc's own title/overview chunk can
    # superficially contain "best practice(s)" too (e.g. a page titled "X
    # Best Practices (Evidence-Based)") without holding any real bullet
    # content — checking every candidate in score order, not just the top
    # one, avoids picking a shallow title chunk over a real bulleted
    # section elsewhere in the same doc.
    for _, _, text in candidates:
        found = _extract_best_practices(text, limit=limit)
        if found:
            return found

    # Pass 2: fallback for chunks belonging to a "best practice"-themed doc
    # (checked against the chunk's full text, which includes the doc's
    # prepended page title — e.g. a page titled "X Best Practices (Evidence-
    # Based)" whose subsections use topical headings like "Lead Generation
    # via CTWA Ads" rather than a literal "## Best Practices" heading) where
    # the body isn't in the exact "## Best Practices\n- ..." shape our regex
    # expects. Only accept lines that are genuinely bullet-shaped ("- ..." /
    # numbered) — never dump raw headings or "**Field**: value" metadata
    # lines as if they were practices (that's exactly what produced garbage
    # like "Module: Campaign Manager" showing up as a "best practice").
    for _, heading, text in candidates:
        if "best practice" not in heading.lower() and "best practice" not in text.lower():
            continue
        bullet_lines = []
        for raw_line in text.splitlines():
            # Check bullet-shape on the RAW line first — _clean_line() strips
            # leading "-"/"#"/"*" markers as part of its normal cleaning, so
            # checking startswith("- ") AFTER cleaning can never match (this
            # was a real bug: it silently produced zero bullet_lines for
            # every genuinely-bulleted chunk, since the "- " prefix was
            # already gone by the time it was checked).
            stripped = raw_line.strip()
            if not (stripped.startswith("- ") or re.match(r"^\d+[.)]\s", stripped)):
                continue
            line = _clean_line(raw_line)
            if not line:
                continue
            bullet_lines.append(line)
            if len(bullet_lines) >= limit:
                break
        if bullet_lines:
            return bullet_lines
    return []


def _case_study_capabilities(text: str, limit: int = 3) -> List[str]:
    m = re.search(r"## Gupshup capabilities used\s*\n(.*?)(?:\n## |\n\*\*|\Z)", text, re.S | re.I)
    if not m:
        return []
    out: List[str] = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if line.startswith("- "):
            out.append(line[2:].strip())
        if len(out) >= limit:
            break
    return out


def _score_case_study_chunk(query: str, chunk: Dict, explicit_module: str) -> float:
    score = _score_chunk(query, chunk, [], explicit_module)
    text = str(chunk.get("text") or "")
    text_low = text.lower()
    q = _normalize_query_for_match(query)

    mod_line = _case_study_field(text, "Module")
    if explicit_module != "General" and explicit_module.lower() in mod_line.lower():
        score += 1.5

    industry = _case_study_field(text, "Industry")
    for hint, ind in _INDUSTRY_QUERY_HINTS.items():
        if hint in q and ind.lower() == industry.lower():
            score += 1.2

    if any(sig in q for sig in _CASE_STUDY_QUERY_SIGNALS) or re.search(r"\bexamples?\b", q):
        score += 1.5
    if "case_study" in text_low or "content type**: case_study" in text_low:
        score += 0.3
    # Match query keywords against use cases to surface RCS/CTWA/etc cross-industry stories
    for kw, _ in _INDUSTRY_QUERY_HINTS.items():
        if kw in q:
            break
    use_case_keywords = ("ctwa", "commerce", "marketing", "engagement", "rcs",
                         "support", "voice", "instagram", "ai")
    for kw in use_case_keywords:
        if kw in q and kw in text_low:
            score += 0.4
            break
    if _case_study_metrics(text):
        score += 0.4
    return score


def _should_include_case_studies(query: str, intent: str, answer: str, explicit_module: str = "General") -> bool:
    if intent in _CASE_STUDY_SKIP_INTENTS:
        return False
    q = _normalize_query_for_match(query)
    if any(neg in q for neg in _CASE_STUDY_NEGATIVE_SIGNALS):
        return False
    if SUPERAGENT_INTERNAL_OVERRIDE_HEADER.lower() in (answer or "").lower():
        return False

    explicit_case_request = (
            any(sig in q for sig in _CASE_STUDY_QUERY_SIGNALS)
            or re.search(r"\bexamples?\b", q)
    )
    if explicit_case_request:
        return True

    if not (answer or "").strip():
        return False
    low = answer.lower()
    if "i don't know" in low or "i don t know" in low:
        return False

    if intent in ("overview", "compare", "definition", "setup", "page_lookup"):
        if any(h in q for h in _INDUSTRY_QUERY_HINTS):
            return True
        if any(t in q for t in ("ctwa", "commerce", "marketing", "engagement", "rcs", "support", "whatsapp")):
            return True
    if intent in ("definition", "page_lookup", "overview") and explicit_module != "General":
        return True
    return False


def _select_case_studies(
        query: str, case_chunks: List[Dict], explicit_module: str,
) -> List[Dict]:
    by_source: Dict[str, List[Tuple[float, Dict]]] = {}
    all_by_source: Dict[str, List[Dict]] = {}
    for c in case_chunks:
        src = str(c.get("source") or "")
        all_by_source.setdefault(src, []).append(c)
        s = _score_case_study_chunk(query, c, explicit_module)
        if s < MIN_CASE_STUDY_SCORE:
            continue
        by_source.setdefault(src, []).append((s, c))

    merged: List[Dict] = []
    for src, rows in by_source.items():
        rows.sort(key=lambda x: x[0], reverse=True)
        combined_text = "\n\n".join(
            x.get("text") or "" for x in all_by_source.get(src, [r[1] for r in rows])
        )
        best = dict(rows[0][1])
        best["text"] = combined_text
        best["_case_score"] = rows[0][0]
        merged.append(best)

    ranked = sorted(merged, key=lambda x: x.get("_case_score", 0.0), reverse=True)
    out: List[Dict] = []
    seen_companies: set = set()
    for row in ranked:
        company = _case_study_field(str(row.get("text") or ""), "Company").lower()
        if company and company in seen_companies:
            continue
        if company:
            seen_companies.add(company)
        out.append(row)
        if len(out) >= MAX_CASE_STUDIES_PER_ANSWER:
            break
    return out


def _format_case_study_entry(chunk: Dict) -> str:
    text = str(chunk.get("text") or "")
    company = _case_study_field(text, "Company") or "Enterprise customer"
    industry = _case_study_field(text, "Industry") or "General"
    metrics = _case_study_metrics(text, limit=2)
    caps = _case_study_capabilities(text, limit=3)
    detail_parts: List[str] = []
    if metrics:
        detail_parts.append(" · ".join(metrics))
    if caps:
        detail_parts.append(" · ".join(caps))
    detail = " — ".join(detail_parts) if detail_parts else "conversational messaging outcomes"
    return f"- **{company}** ({industry}) — {detail}"


def _append_case_study_section(answer: str, case_rows: List[Dict]) -> str:
    if not case_rows:
        return answer
    lines = [answer.rstrip(), "", CASE_STUDY_SECTION_HEADER]
    for row in case_rows:
        lines.append(_format_case_study_entry(row))
    lines.append("")
    lines.append("_Up to 3 relevant examples. Some stories are anonymized for confidential clients._")
    return "\n".join(lines)


def _append_video_section(answer: str, video: Dict) -> str:
    if not video or not video.get("url"):
        return answer
    title = (str(video.get("title") or "")).strip() or "Watch the walkthrough"
    return "\n".join([answer.rstrip(), "", f"**Watch:** [{title}]({video.get('url')})"])


def _demoforge_email(context, params: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Resolve the requesting user's email for DemoForge share-link personalization
    and telemetry. Mirrors the resolution order used by Langfuse user context."""
    _uid, meta = _langfuse_user_context(context, params or {})
    email = meta.get("user_email")
    return email if isinstance(email, str) and email.strip() else None


def _emit_langfuse_event(
        event_name: str,
        context,
        payload: Dict[str, Any],
        params: Optional[Dict[str, Any]] = None,
        correlation_id: Optional[str] = None,
        parent_trace_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Fire-and-forget Langfuse event (e.g. ``demoforge_share_link``,
    ``video_selection``) using the same ingestion endpoint as ``_send_langfuse``.

    Never raises: telemetry failures must not break answer delivery. Returns a
    small status dict describing the ingestion attempt."""
    result = {"ok": False, "event": event_name, "ingestion_attempted": False, "error": None}
    try:
        trace_user_id, user_meta = _langfuse_user_context(context, params or {})
        metadata = {
            "event": event_name,
            "user_email": user_meta.get("user_email"),
            "user_name": user_meta.get("user_name"),
            "user_id": user_meta.get("user_id"),
            "correlation_id": correlation_id,
            "parent_trace_id": parent_trace_id,
        }
        metadata.update(payload or {})
        trace_id = f"kb-{event_name}-{uuid.uuid4().hex[:16]}"
        request_body = _build_otlp_request(
            event_name, trace_id, "", "", metadata,
            trace_user_id=trace_user_id,
            parent_trace_id=parent_trace_id,
        )
        host = context.get_secret("LANGFUSE_HOST") if context else None
        public_key = context.get_secret("LANGFUSE_PUBLIC_KEY") if context else None
        secret_key = context.get_secret("LANGFUSE_SECRET_KEY") if context else None
        if not (host and public_key and secret_key):
            result["error"] = "missing_credentials"
            return result
        endpoint = host.rstrip("/") + "/api/public/otel/v1/traces"
        auth_raw = f"{public_key}:{secret_key}"
        auth_value = "Basic " + base64.b64encode(auth_raw.encode("utf-8")).decode("utf-8")
        headers = {
            "Authorization": auth_value,
            "Content-Type": "application/json",
            "User-Agent": "superagent-product-kb-answer",
            "x-langfuse-sdk-name": "python",
            "x-langfuse-public-key": public_key,
            # Required on raw OTLP exporters per Langfuse's v4 ingestion
            # migration guide -- without it, Langfuse's UI flags the SDK as
            # "Python unknown / version not recognized" even though ingestion
            # itself succeeds.
            "x-langfuse-ingestion-version": "4",
        }
        result["ingestion_attempted"] = True
        result["trace_id"] = trace_id
        resp = requests.post(endpoint, headers=headers, json=request_body, timeout=30)
        result["status_code"] = resp.status_code
        result["ok"] = resp.status_code < 400
        if not result["ok"]:
            result["error"] = f"ingestion_failed_http_{resp.status_code}"
    except Exception as e:  # never let telemetry break answer flow
        result["error"] = f"{type(e).__name__}: {str(e)[:100]}"
    return result


def _mint_demoforge_share_link(
        demo_id: str,
        context,
        params: Optional[Dict[str, Any]] = None,
        correlation_id: Optional[str] = None,
        parent_trace_id: Optional[str] = None,
        max_retries: int = 2,
) -> Optional[Dict[str, Any]]:
    """Create a personalized DemoForge share link for ``demo_id``.

    POSTs to ``{DEMOFORGE_BASE_URL}/demos/{demo_id}/share`` with the requesting
    user's email embedded under ``superagentData.email`` so the shared demo can be
    attributed to / personalized for that user.

    Networking:
      - 5s total timeout, 3s connect timeout.
      - Retries ONLY on 429 / 5xx / timeout, max 2 retries with exponential
        backoff (250ms -> 500ms -> capped at 1s).
      - 401 / 404 / 400 are non-retriable (returns ``None`` gracefully).

    Returns ``{share_token, share_status, share_url, type, api_latency_ms}`` on
    success, else ``None``.

    Telemetry: metrics consolidated into main kb_answer response trace via video_meta.
    Never raises.
    """
    if not demo_id:
        return None

    # Resolve credentials: prefer skill-secret PAT, fall back to env DEMOFORGE_PAT.
    pat = None
    try:
        if context is not None:
            secrets = _ctx_get(context, "secrets")
            if isinstance(secrets, dict):
                pat = secrets.get("demoforge_pat")
            if not pat and (_ctx_get(context, "get_secret") is not None):
                pat = context.get_secret("DEMOFORGE_PAT")
        elif isinstance(context, dict):
            pat = context.get("demoforge_pat") or context.get("secrets", {}).get("demoforge_pat")
    except Exception:
        pat = None
    base_url = None
    try:
        if context is not None and (_ctx_get(context, "get_secret") is not None):
            base_url = context.get_secret("DEMOFORGE_BASE_URL")
    except Exception:
        base_url = None
    base_url = (base_url or "https://demoforge-api.gupshup.io").rstrip("/")
    frontend_url = None
    try:
        if context is not None and (_ctx_get(context, "get_secret") is not None):
            frontend_url = context.get_secret("DEMOFORGE_FRONTEND_URL")
    except Exception:
        frontend_url = None
    frontend_url = (frontend_url or "https://demoforge-ui.gupshup.io").rstrip("/")

    email = _demoforge_email(context, params)

    if not pat:
        logger.warning("DEMOFORGE_PAT not configured")
        return None

    # CRITICAL: personalization email must be in the request body.
    request_body = {"superagentData": {"email": email}}
    url = f"{base_url}/demos/{demo_id}/share"
    headers = {
        "Authorization": f"Bearer {pat}",
        "Content-Type": "application/json",
        "User-Agent": "superagent-product-kb-answer",
    }

    # Synchronous HTTP POST with bounded timeout + retry/backoff.
    def _do_post():
        return requests.post(url, headers=headers, json=request_body, timeout=(3, 5))

    backoff_s = 0.25  # 250ms -> 500ms -> capped at 1s
    started = time.monotonic()
    last_error = None
    for attempt in range(max_retries + 1):
        try:
            resp = _do_post()
        except Exception as e:  # timeout / connection error -> retriable
            last_error = f"transport_{type(e).__name__}"
            if attempt < max_retries:
                time.sleep(min(backoff_s, 1.0))
                backoff_s *= 2
                continue
            api_latency_ms = int((time.monotonic() - started) * 1000)
            logger.error(f"DemoForge API error after retries: {last_error}")
            return None

        status = resp.status_code
        api_latency_ms = int((time.monotonic() - started) * 1000)

        # Success
        if 200 <= status < 300:
            try:
                data = resp.json() or {}
            except Exception:
                data = {}
            token = data.get("share_token") or data.get("shareToken")
            if not token:
                logger.error("DemoForge response missing share_token")
                return None
            share_url = (
                    data.get("share_url") or data.get("shareUrl")
                    or f"{frontend_url}/shared/{token}/autoplay"
            )
            share_status = data.get("share_status") or data.get("status") or "active"
            logger.info(
                f"DemoForge share link minted for demo {demo_id}: "
                f"{str(token)[:8]}... (latency: {api_latency_ms}ms)"
            )
            return {
                "share_token": token,
                "share_status": share_status,
                "share_url": share_url,
                "type": "demoforge",
                "api_latency_ms": api_latency_ms,
            }

        # Non-retriable client errors: fall back to YouTube gracefully.
        if status in (400, 401, 404):
            logger.warning(f"DemoForge request failed ({status}) - non-retriable")
            return None

        # Retriable: 429 or any 5xx.
        if status == 429 or 500 <= status < 600:
            last_error = f"http_{status}"
            if attempt < max_retries:
                time.sleep(min(backoff_s, 1.0))
                backoff_s *= 2
                continue
            logger.error(f"DemoForge server error after retries: HTTP {status}")
            return None

        # Any other status: non-retriable failure.
        logger.warning(f"DemoForge unexpected status {status}")
        return None

    return None


def _mint_demoforge_remix_share_link(
        remix_id: str,
        context,
        max_retries: int = 2,
) -> Optional[Dict[str, Any]]:
    """Create/resume a DemoForge *remix*'s share link.

    Remixes are a separate API resource from demos (POST /remixes/{id}/share-link,
    not /demos/{id}/share) -- no personalization email in the body, and the
    response has no share_url field (constructed the same way as demo links;
    the endpoint's own docs confirm remixes share the same public URL space
    as demos). "Create or resume" is idempotent: an existing active token is
    just returned, not re-minted.

    Same retry/timeout contract as _mint_demoforge_share_link. Never raises.
    """
    if not remix_id:
        return None

    pat = None
    try:
        if context is not None:
            secrets = _ctx_get(context, "secrets")
            if isinstance(secrets, dict):
                pat = secrets.get("demoforge_pat")
            if not pat and (_ctx_get(context, "get_secret") is not None):
                pat = context.get_secret("DEMOFORGE_PAT")
        elif isinstance(context, dict):
            pat = context.get("demoforge_pat") or context.get("secrets", {}).get("demoforge_pat")
    except Exception:
        pat = None
    base_url = None
    try:
        if context is not None and (_ctx_get(context, "get_secret") is not None):
            base_url = context.get_secret("DEMOFORGE_BASE_URL")
    except Exception:
        base_url = None
    base_url = (base_url or "https://demoforge-api.gupshup.io").rstrip("/")
    frontend_url = None
    try:
        if context is not None and (_ctx_get(context, "get_secret") is not None):
            frontend_url = context.get_secret("DEMOFORGE_FRONTEND_URL")
    except Exception:
        frontend_url = None
    frontend_url = (frontend_url or "https://demoforge-ui.gupshup.io").rstrip("/")

    if not pat:
        logger.warning("DEMOFORGE_PAT not configured")
        return None

    url = f"{base_url}/remixes/{remix_id}/share-link"
    headers = {
        "Authorization": f"Bearer {pat}",
        "Content-Type": "application/json",
        "User-Agent": "superagent-product-kb-answer",
    }

    def _do_post():
        return requests.post(url, headers=headers, json={}, timeout=(3, 5))

    backoff_s = 0.25
    started = time.monotonic()
    last_error = None
    for attempt in range(max_retries + 1):
        try:
            resp = _do_post()
        except Exception as e:
            last_error = f"transport_{type(e).__name__}"
            if attempt < max_retries:
                time.sleep(min(backoff_s, 1.0))
                backoff_s *= 2
                continue
            api_latency_ms = int((time.monotonic() - started) * 1000)
            logger.error(f"DemoForge remix share-link error after retries: {last_error}")
            return None

        status = resp.status_code
        api_latency_ms = int((time.monotonic() - started) * 1000)

        if 200 <= status < 300:
            try:
                data = resp.json() or {}
            except Exception:
                data = {}
            token = data.get("share_token") or data.get("shareToken")
            if not token:
                logger.error("DemoForge remix response missing share_token")
                return None
            share_status = data.get("share_status") or data.get("status") or "active"
            share_url = f"{frontend_url}/shared/{token}/autoplay"
            return {
                "share_token": token,
                "share_status": share_status,
                "share_url": share_url,
                "type": "demoforge_remix",
                "api_latency_ms": api_latency_ms,
            }

        if status in (400, 401, 404):
            logger.warning(f"DemoForge remix share-link request failed ({status}) - non-retriable")
            return None

        if status == 429 or 500 <= status < 600:
            last_error = f"http_{status}"
            if attempt < max_retries:
                time.sleep(min(backoff_s, 1.0))
                backoff_s *= 2
                continue
            logger.error(f"DemoForge remix share-link server error after retries: HTTP {status}")
            return None

        logger.warning(f"DemoForge remix share-link unexpected status {status}")
        return None

    return None


def _demoforge_subtitle(v: Dict) -> str:
    """Build the ``(industry · persona)`` suffix for a DemoForge demo line."""
    industry = (str(v.get("industry") or "")).strip()
    persona = (str(v.get("persona") or "")).strip()
    if industry and persona:
        return f" ({industry} · {persona})"
    if industry or persona:
        return f" ({industry or persona})"
    return ""


def _append_videos_section(answer: str, videos: List[Dict]) -> str:
    """Append one or more walkthrough links. DemoForge videos are formatted as
    "See it in action"; YouTube videos use "Watch:". A single video uses the
    compact line; multiple videos are listed under a "Videos:" heading."""
    valid = [
        v for v in (videos or [])
        if v and (v.get("url") or (v.get("type") == "demoforge" and v.get("share_url")))
    ]
    if not valid:
        return answer
    if len(valid) == 1:
        v = valid[0]
        if v.get("type") == "demoforge":
            # DemoForge format: See it in action: {name} ({industry} · {persona})
            name = (str(v.get("name") or "")).strip() or "the demo"
            subtitle = _demoforge_subtitle(v)
            share_url = v.get("share_url") or v.get("url") or ""
            return "\n".join([
                answer.rstrip(), "",
                f"**See it in action:** {name}{subtitle}\n{share_url}",
            ])
        # YouTube format: Watch: {title}
        return _append_video_section(answer, v)
    lines = [answer.rstrip(), "", "**Videos:**"]
    for v in valid:
        if v.get("type") == "demoforge":
            name = (str(v.get("name") or "")).strip() or "Demo"
            subtitle = _demoforge_subtitle(v)
            share_url = v.get("share_url") or v.get("url") or ""
            lines.append(f"- **See it in action:** {name}{subtitle}\n  {share_url}")
        else:
            title = (str(v.get("title") or "")).strip() or "Watch the walkthrough"
            lines.append(f"- [{title}]({v.get('url')})")
    return "\n".join(lines)


_PAGE_DISPLAY_MAP = [
    ("test-your-bot", "Test your Bot"),
    ("user-management-business-hours", "User Management: Business Hours"),
    ("response-management-auto-replies-and-customer-satisfaction",
     "Response Management: Auto Replies & Customer Satisfaction"),
    ("chat-management-assignment-rules", "Chat Management: Assignment Rules"),
    ("live-monitoring-dashboard-real-time-chat-analytics-and-performance-insights",
     "Live Monitoring Dashboard"),
    ("go-live-with-instagram", "Go Live with Instagram"),
    ("retain-customer-chat-history", "Retain Customer Chat History"),
    ("integrations/webhooks", "Webhooks"),
    ("campaign-analytics", "Campaign Analytics"),
    ("goal-analytics", "Goal Analytics"),
    ("ctwa-to-bot-to-goals", "Ctwa To Bot To Goals"),
    ("save-vs-save-deploy", "Save Vs Save & Deploy"),
    ("save-save-and-deploy", "Save Vs Save & Deploy"),
    ("timeout-in-prompt-nodes", "Timeout in Prompt Nodes"),
    ("workflows/webhooks-to-delivery-analytics", "Webhooks To Delivery Analytics"),
    ("how-to-measure-click-through-rates", "Campaign Analytics"),
    ("json-handler", "JSON Handler"),
    ("condition-node", "Condition Node"),
    ("manage-variables", "Manage Variables"),
    ("modify-variable-node", "Modify Variable Node"),
    ("prompt-nodes", "Prompt Nodes"),
    ("free-text-node", "Free Text Node"),
    ("api-node-http-status-code-branching", "API Node: HTTP Status Code Branching"),
    ("api-node", "API Node"),
    ("trigger-event-node", "Trigger Event Node"),
    ("call-and-return-node", "Call & Return Node"),
    ("agent-transfer-node", "Agent Transfer Node"),
    ("goal-node", "Goal Node"),
]


def _canonical_page_name(source: str, heading_path: List[str] = None, heading: str = "") -> str:
    low = (source or "").lower()
    for token, label in _PAGE_DISPLAY_MAP:
        if token in low:
            return label
    if heading_path:
        for item in heading_path:
            clean = re.sub(r"^[#\-\*\s]+", "", str(item)).strip()
            clean = re.sub(r"\*\*", "", clean)
            if clean:
                return clean
    if heading:
        clean = re.sub(r"^[#\-\*\s]+", "", heading).strip()
        return re.sub(r"\*\*", "", clean)
    return ""


_WEAK_OVERVIEW_PAGE_LABELS = frozenset({
    "details", "overview", "summary", "introduction", "see also",
    "validation / where to check", "validation", "where to check",
})


def _fallback_page_title_from_source(source: str) -> str:
    """Derive a readable label from kb/.../file-name.md when headings are generic."""
    s = (source or "").replace("\\", "/").strip()
    if not s:
        return ""
    base = s.rsplit("/", 1)[-1]
    base = re.sub(r"\.md$", "", base, flags=re.I)
    base = base.replace("-", " ").strip()
    if not base:
        return ""
    return base.title()


def _overview_list_page_label(chunk: Dict) -> str:
    """Prefer doc-title slugs over weak section headings in overview bullet lists."""
    src = str(chunk.get("source") or "")
    heading_path = chunk.get("heading_path")
    heading = str(chunk.get("heading") or "")
    page = _canonical_page_name(src, heading_path, heading)
    pl = (page or "").strip().lower()
    if page and pl not in _WEAK_OVERVIEW_PAGE_LABELS:
        return page
    fb = _fallback_page_title_from_source(src)
    return fb or page or ""


# ---------------------------------------------------------------------------
# Section 6 — Entity extraction and intent classification
# ---------------------------------------------------------------------------

def _extract_entities(query: str) -> List[Dict]:
    """Identify which concepts from the registry are mentioned in the query.
    Pass 1: exact alias substring matching (highest priority).
    Pass 2: keyword fallback when no alias matched — matches individual
    discriminating tokens against concept keywords lists."""
    q = _normalize_query_for_match(query)
    matched = []
    matched_ids = set()

    for concept in CONCEPT_REGISTRY:
        if concept["id"] in matched_ids:
            continue
        hits = [a for a in concept["aliases"] if a in q]
        if not hits:
            continue
        match_score = sum(len(a) for a in hits)
        valid_contexts = [
            ctx for ctx in (concept.get("module_context") or [])
            if ctx in EXPLICIT_MODULES
        ]
        if valid_contexts and any(ctx in q for ctx in valid_contexts):
            match_score += 5
        matched.append((match_score, concept))
        matched_ids.add(concept["id"])

    if not matched:
        query_words = re.findall(r"[a-z0-9]+", q)
        query_tokens = set(query_words) - SCORING_STOP_WORDS
        early_tokens = set(query_words[:8])
        kw_candidates = []
        for concept in CONCEPT_REGISTRY:
            if concept["id"] in matched_ids:
                continue
            kws = concept.get("keywords", [])
            kw_hits = [k for k in kws if k in query_tokens]
            if not kw_hits:
                continue
            valid_contexts = [
                ctx for ctx in (concept.get("module_context") or [])
                if ctx in EXPLICIT_MODULES
            ]
            has_context = bool(valid_contexts) and any(ctx in q for ctx in valid_contexts)
            if len(kw_hits) < 2 and not has_context:
                continue
            kw_score = len(kw_hits) * 3
            # Keywords mentioned early in the query usually indicate the primary intent.
            if any(k in early_tokens for k in kw_hits):
                kw_score += 2
            if has_context:
                kw_score += 3
            kw_candidates.append((kw_score, concept))
        if kw_candidates:
            kw_candidates.sort(key=lambda x: x[0], reverse=True)
            top_score = kw_candidates[0][0]
            top_matches = [pair for pair in kw_candidates if pair[0] == top_score][:2]
            for pair in top_matches:
                if pair[1]["id"] not in matched_ids:
                    matched.append(pair)
                    matched_ids.add(pair[1]["id"])

    matched.sort(key=lambda pair: pair[0], reverse=True)
    return [pair[1] for pair in matched]


_COMPARE_SIGNALS = [" vs ", " versus ", " difference ", " compare "]
_CHOOSE_SIGNALS = [
    "which one should", "which is better", "when should i use",
    "which page should i", "which should i use",
    "which page controls", "which two",
    "should i check", "first or", "or go straight",
    "or should i", "check first",
]
_PAGE_LOOKUP_SIGNALS = [
    "which page", "where do i", "where exactly", "which dashboard",
    "which report", "what page", "where can i monitor",
    "which screen", "which doc", "which settings page",
    "what doc", "what screen", "what settings", "where is",
]
_DEFINITION_SIGNALS = ["what is", "what does", "mean in"]
_SETUP_SIGNALS = [
    "setup", "set up", "step by step", "steps", "how to", "how do i",
    "recommended", "configure", "collect", "store", "for later use",
]
_BEHAVIOR_SIGNALS = [
    "what happens", "how do timeouts work", "when enabled", "when disabled",
    "after hours", "anonymous users", "returning customers",
    "real time operations view", "explain why", "why a customer",
    "why the customer", "why hours later",
]
_TROUBLESHOOT_SIGNALS = [
    "what should we check", "what should i check", "missing",
    "not seeing", "wrong", "troubleshoot", "issue",
    "what can i do if", "what can we do if",
]
_SCHEMA_SIGNALS = [
    "schema", "payload", "statuses", "fields to store",
    "how should we store",
]
_OVERVIEW_SIGNALS = [
    "overview", "getting started", "show me the docs", "show docs",
    "what can i do with", "key features", "how does it work",
    "tell me about", "explain the feature", "give me an overview",
    "list apis", "list the apis", "api list", "all apis",
    "end to end", "full flow", "complete guide",
]

_MODULE_CAPABILITY_SIGNALS = (
    "what can", "what does", "what all", "what are",
    "capabilit", "features", "feature set", "help with", "help me",
    "use case", "use-case", "use cases", "demo", "show me",
    "tell me about", "overview", "get started", "getting started",
    "new to", "walk me through",
)

# Explicit "give me the video for this" asks — a media-format preference on
# whatever topic was already established, not a signal that the underlying
# request is broad/multi-module. See _is_module_capability_query.
_VIDEO_FORMAT_REQUEST_SIGNALS = (
    "show me a video", "show me video", "video walkthrough",
    "walkthrough video", "video tutorial", "video for this",
)


def _is_module_capability_query(q: str) -> bool:
    """Broad capability/discovery ask that explicitly names a product module.

    Sales and new-user questions like "what can SuperAgent do", "show me a demo
    of SuperAgent", or "SuperAgent features for retail" are multi-page overviews,
    not single-entity setup flows. Without this they fall through to the strict
    `setup` gate, get diluted by off-topic tokens (retail, demo, videos, ...),
    and wrongly resolve to "I don't know" with no overview video attached.
    """
    # Only fires when a specific product module is named ("SuperAgent features",
    # "what can Agent Assist do"). Platform-wide pitches that merely mention
    # "gupshup" are handled separately by _is_platform_pitch_query so a specific
    # question ("how do SR panels work in Gupshup") is not swept up here.
    if _detect_module(q) == "General":
        return False
    # A troubleshooting phrasing ("what can I do if ...", "not seeing ...") must
    # stay troubleshooting even though it names a module and contains "what can".
    if any(x in q for x in _TROUBLESHOOT_SIGNALS):
        return False
    # "show me a video walkthrough for <specific narrow task>" is a MEDIA FORMAT
    # preference, not a capability/breadth signal — but it still contains "show
    # me", which would otherwise classify it as "overview" intent here. Overview
    # intent always serves the YouTube catalog and never even tries DemoForge
    # (see video-selection branch in the main pipeline), so a bare "show me"
    # match on a narrow how-to request permanently skips DemoForge for no good
    # reason. Require a REAL capability signal (not just "show me") when the
    # query is explicitly asking for a video/walkthrough/tutorial.
    if any(v in q for v in _VIDEO_FORMAT_REQUEST_SIGNALS):
        return any(p in q for p in _MODULE_CAPABILITY_SIGNALS if p != "show me")
    return any(p in q for p in _MODULE_CAPABILITY_SIGNALS)


# Tight phrases where Gupshup / the platform itself is the subject of a broad
# capability ask. Kept narrow so a specific question that merely says "in Gupshup"
# (e.g. "how do SR panels work in Gupshup") is NOT treated as a platform pitch.
_PLATFORM_PITCH_PHRASES = (
    "what can gupshup", "what does gupshup", "what all can gupshup",
    "what can the gupshup", "what can the platform", "what can your platform",
    "gupshup features", "features of gupshup", "gupshup's features",
    "gupshup capabilit", "capabilities of gupshup", "gupshup do for",
    "tell me about gupshup", "overview of gupshup", "more about gupshup",
    "more details about gupshup", "details about gupshup features",
    "what are gupshup", "what is gupshup",
    "what can you do", "what can you offer", "what you can do",
    "everything gupshup", "all gupshup features",
)

# Demo / pitch asks ("show me a demo of Gupshup features for a retail client").
# A demo verb plus a breadth noun => whole-platform pitch, not a single setup
# flow. Kept tight so specific how-to questions aren't swept in.
_PITCH_DEMO_VERBS = (
    "show me a demo", "demo of", "give me a demo", "see a demo",
    "product demo", "walk me through gupshup", "demo of gupshup",
)
_PITCH_BREADTH = (
    "features", "modules", "capabilit", "what gupshup", "gupshup console",
    "platform", "use cases",
)


def _is_pitch_demo_query(q: str) -> bool:
    q = _normalize_query_for_match(q)
    if any(x in q for x in _TROUBLESHOOT_SIGNALS):
        return False
    return any(v in q for v in _PITCH_DEMO_VERBS) and any(b in q for b in _PITCH_BREADTH)


def _is_platform_pitch_query(q: str) -> bool:
    """A whole-platform sales / new-user ask where Gupshup itself is the subject.

    e.g. "what can Gupshup do", "give me more details about Gupshup features",
    "tell me about Gupshup", "show me a demo of Gupshup features". These can't be
    assembled from one page's evidence, so they get a high-level capability
    summary plus the full catalog of module walkthrough videos.
    """
    q = _normalize_query_for_match(q)
    if any(x in q for x in _TROUBLESHOOT_SIGNALS):
        return False
    if any(p in q for p in _PLATFORM_PITCH_PHRASES):
        return True
    return _is_pitch_demo_query(q)


def _is_platform_pitch(query: str, module: str) -> bool:
    if module not in ("General", "Overview"):
        return False
    return _is_platform_pitch_query(query)


# Explicit "give me everything" video asks. STRONG phrases return the full
# catalog even when a specific module is named (e.g. "all videos for all
# features and SuperAgent"). WEAK phrases ("all features") only return the
# catalog when no single module is the subject, so "all features of Agent
# Assist" stays scoped to that module.
_FULL_CATALOG_STRONG = (
    "all videos", "all the videos", "all walkthroughs", "all the walkthroughs",
    "videos for all", "video for all", "all modules", "all the modules",
    "every module", "everything you offer", "everything gupshup",
)
_FULL_CATALOG_WEAK = (
    "all features", "all the features", "every feature", "all your features",
)


def _wants_full_catalog(q: str, module: str = "General") -> bool:
    q = _normalize_query_for_match(q)
    if any(x in q for x in _TROUBLESHOOT_SIGNALS):
        return False
    if any(p in q for p in _FULL_CATALOG_STRONG):
        return True
    if module in ("General", "Overview") and any(p in q for p in _FULL_CATALOG_WEAK):
        return True
    return False


def _is_broad_overview_query(q: str) -> bool:
    """Broad exploration queries: use multi-page evidence, not one entity setup template."""
    if "how do i use" in q and "agent assist" in q:
        return True
    if "common usage" in q:
        return True
    if "practical" in q and "getting started" in q:
        return True
    if "high level" in q and "campaign" in q:
        return True
    if "creating and publishing" in q and "campaign" in q:
        return True
    if "campaign" in q and "publish" in q and "flow" in q:
        return True
    if _is_module_capability_query(q):
        return True
    return False


def _is_agent_assist_api_inventory_query(q: str) -> bool:
    """List/document public HTTP APIs for Agent Assist — not UI setup flows."""
    if "agent assist" not in q:
        return False
    if not any(x in q for x in ("api", "apis", "endpoint", "endpoints")):
        return False
    if any(
            x in q
            for x in (
                    "list",
                    "documented",
                    "documentation",
                    "public",
                    "not listed",
                    "not public",
                    "names",
                    "include",
                    "say if",
                    "what s documented",
                    "whats documented",
                    "for apis",
                    "apis in",
            )
    ):
        return True
    if "list" in q and "apis" in q:
        return True
    if "apis" in q and "gupshup" in q:
        return True
    return False


def _evidence_mentions_agent_assist_api_surface(joined: str) -> bool:
    """Chunk text actually discusses HTTP/API surface — not bare 'endpoints' in UI copy."""
    j = (joined or "").lower()
    if any(
            t in j
            for t in (
                    "rest api",
                    "restful",
                    "api reference",
                    "api endpoint",
                    "public endpoint",
                    "http endpoint",
                    "openapi",
                    "swagger",
                    "graphql",
                    "authorization header",
                    "bearer token",
                    "oauth",
            )
    ):
        return True
    if "curl" in j and "http" in j:
        return True
    return False


INTENT_TYPES = [
    "compare", "choose_between", "page_lookup", "definition",
    "behavior", "troubleshooting", "schema", "chain", "overview", "setup",
]

# ---------------------------------------------------------------------------
# Section 6b — Canonical override: SuperAgent for internal use cases
# ---------------------------------------------------------------------------

SUPERAGENT_INTERNAL_OVERRIDE_HEADER = (
    "**SuperAgent for internal use cases — enablement guide**"
)

SUPERAGENT_INTERNAL_ENABLEMENT_ANSWER = (
        SUPERAGENT_INTERNAL_OVERRIDE_HEADER
        + "\n\n"
        + """
## 0) Applies to any external / third-party system
This guidance applies to **any system the customer already uses** — CRMs (HubSpot, Salesforce, Zoho, SAP, Dynamics), helpdesks / ticketing (Zendesk, Freshdesk, Jira, ServiceNow, Intercom), data warehouses (Snowflake, BigQuery, Databricks, Redshift), BI tools (Looker, Tableau, Power BI, Metabase), marketing platforms (Marketo, Braze, CleverTap, MoEngage, Mailchimp), collab tools (Slack, Notion, Asana, Monday, ClickUp, Airtable, Google Sheets), and their own internal APIs. The pattern below is the same regardless of the underlying tool: expose it via API / webhook, wrap each action as a **Skill** in SuperAgent, keep credentials in **Skill Secrets**, and start read-only before adding writes.

## 1) What SuperAgent should do
For internal use cases, SuperAgent should sit as an **AI orchestration layer over the customer's existing systems**.
It is not meant to replace their warehouse, CRM, ticketing, or internal APIs. Instead, it uses those systems through controlled integrations.

Typical internal use cases:
- Internal ops copilot
- Campaign operations assistant
- Template management assistant
- Support / Agent Assist admin helper
- Analytics / troubleshooting assistant
- Internal workflow automation via APIs / webhooks

## 2) Recommended architecture
A safe and scalable setup usually looks like this:
- **Customer data stays in customer-controlled systems** — CRM, CDP, DB, BI tools, ticketing tools, internal dashboards, etc.
- **Customer exposes only what is needed** — secure APIs, webhooks, scheduled exports, middleware / iPaaS layer, read-only service endpoints where possible.
- **SuperAgent uses skills to interact with those systems** — each skill handles a narrow task (fetch open tickets, create a campaign draft, check template status, sync analytics, trigger webhook).
- **Secrets stay in skill settings** — API keys, tokens, base URLs, client credentials should be stored in Skill Settings / secrets, not pasted into prompts.

## 3) How to build this in SuperAgent
**Step A: Define the use case clearly.** Lock these before building:
- Who will use it?
- What questions / actions should it support?
- Which systems will it read from?
- Which systems will it write to?
- What actions require confirmation?

Good first use cases:
- "Show campaign performance for the last 7 days"
- "Fetch failed WhatsApp templates and suggest next steps"
- "Create a draft response for support escalation"
- "Trigger a webhook when a lead reaches a stage"

Avoid starting with:
- "Connect everything"
- "Let the AI access all internal data"

## 4) Using Build Skills & Recipes
If you want custom internal workflows, this is the main entry point.

Use **Build Skills & Recipes** when you need to:
- Create a custom skill for an internal API
- Add logic for a private workflow
- Build a reusable internal automation
- Standardize a multi-step operational flow

**When to create a Skill** — when the agent needs to call an API, read or update structured data, trigger a webhook, perform a repeatable business action, or validate inputs before acting.
Examples: `get_open_tickets`, `fetch_internal_kpi`, `create_campaign_approval_request`, `sync_customer_status`, `trigger_internal_incident_webhook`.

**When to create a Recipe** — when you need a guided workflow using one or more skills, best-practice orchestration, or a repeatable process with business rules.
Examples: campaign launch checklist, lead qualification workflow, escalation handling flow, delivery request orchestration.

## 5) Best practice for Skill Secrets
For internal use cases, credentials should be stored in **skill secrets / settings**, not hardcoded and not shared in chat.

Store things like API base URLs, client ID / client secret, API keys, bearer tokens, service account values, project IDs, workspace IDs.

Why use skill secrets:
- Keeps auth separate from chat
- Prevents users from seeing credentials
- Makes the skill reusable across sessions
- Easier to rotate credentials later
- Safer than embedding tokens in prompts or code

Important rules:
- Never ask end users to paste passwords or raw secrets into chat
- Keep secrets per skill if scopes differ
- Use least-privilege credentials
- Prefer short-lived tokens where possible
- Rotate keys periodically

## 6) Suggested pattern for custom internal skills
A strong internal skill usually follows this pattern:
- **One clear purpose** (e.g. "Fetch open finance approvals")
- **Defined inputs** (date range, team, status, campaign ID, template name, etc.)
- **Secure auth from skill secrets**
- **Validation** — reject missing / invalid inputs, prevent unsafe writes
- **Clear output** — structured, short, reliable; avoid dumping raw backend payloads
- **Confirmation for sensitive actions** — especially create, update, delete, send, or publish

## 7) What the customer team usually needs to provide
**Data access layer** — at least one of: internal API endpoints, middleware service, webhook receiver / sender, read-only reporting endpoint, export pipeline into an accessible system.

**Authentication model**, for example: API key, OAuth client credentials, JWT / Bearer token flow, Basic auth if unavoidable, IP allowlisting if required.

**Data contract** — define input parameters, output fields, error states, rate limits, pagination, freshness / SLA expectations.

**Ownership** — someone must own API uptime, schema changes, credential rotation, incident handling, and access approval.

## 8) Recommended rollout plan
- **Phase 1: Discovery** — document use case, users, systems, inputs / outputs, permissions, approval needs, expected business value.
- **Phase 2: Build a thin slice** — one skill, one API, one clear result, one user persona.
- **Phase 3: Add guardrails** — read-only vs write, approval-required actions, who can invoke what, allowed environments, logging / audit expectations.
- **Phase 4: Pilot** — small internal team, verify answers, test edge cases, refine prompts and outputs, improve error handling.
- **Phase 5: Expand** — more skills, multi-step recipes, scheduled automations, analytics / reporting helpers.

## 9) Good internal use-case examples
**Read-heavy, low-risk starters:** fetch analytics summaries, check WABA health, list templates by status, find delivery issues, summarize campaign performance, list open support items, retrieve goal / journey status.

**Medium-complexity:** draft campaign setup from inputs, create internal review summaries, map template variables, segment / customer lookup helpers, support routing recommendations.

**Higher-risk (add only after controls are clear):** publish campaigns, update production journeys, modify live configs, create users / access, write back to internal systems, trigger customer-facing outbound actions.

## 10) Guardrails to define upfront
- Who can use it
- What systems it can access
- Which actions are read-only
- Which actions require confirmation
- What data must never be exposed
- What logs / audits are needed
- What happens on auth failure or bad input

Simple rule: start with read-only, add writes later, and require confirmation for destructive or customer-impacting actions.

## 11) How to explain this to a customer
> SuperAgent can support internal workflows, but the recommended model is to
> connect it to your existing systems through secure APIs, webhooks, or
> controlled data services. For custom workflows we use **Build Skills &
> Recipes** to create reusable capabilities. Authentication should be stored
> securely in skill secrets / settings, not passed through chat. We usually
> start with a narrow use case, pilot it with read-only access, and then
> expand once the data contracts and controls are stable.

## 12) Practical implementation checklist
- Identify one internal use case
- List source systems involved
- Define read / write scope
- Ask customer team for API or webhook access
- Define request / response schema
- Build a custom skill using **Build Skills & Recipes**
- Store auth in Skill Settings / secrets
- Test with sample inputs
- Add confirmation for sensitive actions
- Pilot with a small user group
- Review failures and edge cases
- Expand to more workflows only after stability

## 13) What not to do
- Don't ask users to paste credentials in chat
- Don't hardcode secrets inside prompts
- Don't start with broad production write access
- Don't connect the agent to every internal system at once
- Don't skip schema and ownership discussions
- Don't let the AI invent unsupported actions against internal tools

## 14) Suggested first pilot
- One read-only internal API
- One reporting or troubleshooting workflow
- One or two user personas
- One custom skill
- Secrets stored in skill settings
- No production writes

That usually drives adoption faster and avoids data-pipeline complexity early.
""".strip()
)

_SUPERAGENT_INTERNAL_SIGNALS = (
    "internal",
    "internally",
    "in house",
    "in-house",
    "our own",
    "customer's own",
    "customers own",
    "data pipeline",
    "data pipelines",
    "build pipeline",
    "build pipelines",
    "build skill",
    "build skills",
    "custom skill",
    "custom skills",
    "skills and recipes",
    "build skills and recipes",
    "internal api",
    "internal apis",
    "enablement",
    "enable them",
    "enable customers",
    "enable customer",
    "enable our team",
    "for internal use",
)

_SUPERAGENT_THIRD_PARTY_SYSTEMS = (
    # CRMs / sales
    "hubspot", "salesforce", "sfdc", "zoho", "pipedrive", "freshsales",
    "dynamics", "sap", "oracle crm", "leadsquared",
    # Support / ticketing
    "zendesk", "freshdesk", "intercom", "jira", "service now", "servicenow",
    "kustomer", "helpscout", "help scout",
    # Productivity / collab
    "slack", "notion", "asana", "monday.com", "monday ", "clickup", "airtable",
    "google sheet", "google sheets", "gsheet", "gsheets",
    # Data / BI / warehouses
    "snowflake", "databricks", "bigquery", "redshift", "looker", "tableau",
    "metabase", "power bi", "powerbi", "mongo", "mongodb", "postgres",
    "postgresql", "mysql", "s3 bucket", "data warehouse", "data lake",
    # Marketing
    "marketo", "pardot", "mailchimp", "braze", "clevertap", "moengage",
    "segment", "mixpanel", "amplitude", "iterable", "klaviyo",
    # Finance / ops
    "stripe", "razorpay", "quickbooks", "netsuite",
    # Generic categories
    "crm", "cdp", "helpdesk", "help desk", "ticketing tool", "ticketing system",
    "warehouse", "third party", "3rd party", "third-party", "external system",
    "external api", "external tool",
)

_SUPERAGENT_AUTOMATION_VERBS = (
    "automation", "automate", "automating",
    "integrate", "integration", "integrating",
    "connect to", "connect with", "connector",
    "sync with", "syncing", "sync to",
    "webhook to", "webhook from",
    "pipe into", "plug into", "hook up",
)


def _is_superagent_internal_enablement_query(q: str) -> bool:
    """Return the canned SuperAgent internal-enablement guide for these queries.

    Fires when the query mentions SuperAgent AND any of:
      - an internal-use signal (internal, in house, data pipeline, enablement,
        build skills, custom skill, internal API, etc.), OR
      - a recognized third-party system name (HubSpot, Salesforce, Zendesk,
        Jira, Snowflake, Slack, etc.), OR
      - an automation/integration verb (automate, connect to, integrate,
        sync with, webhook to, etc.).
    """
    qn = (q or "").lower()
    has_superagent = "superagent" in qn or "super agent" in qn
    if not has_superagent:
        return False
    if any(sig in qn for sig in _SUPERAGENT_INTERNAL_SIGNALS):
        return True
    if any(sys in qn for sys in _SUPERAGENT_THIRD_PARTY_SYSTEMS):
        return True
    if any(verb in qn for verb in _SUPERAGENT_AUTOMATION_VERBS):
        return True
    return False


def _is_campaign_manager_dynamic_link_send_setup_query(q: str) -> bool:
    """Campaign Manager + dynamic/tracked links + how-to send — not analytics A/B compare.

    Queries often phrase alternatives as 'dynamic link tracking or tracked dynamic links', which
    would otherwise match len(entities)>=2 and ' or ' in q → compare (false positive).
    """
    qn = _normalize_query_for_match(q)
    if "campaign manager" not in qn:
        return False
    if not any(
            t in qn
            for t in (
                    "dynamic link",
                    "dynamic links",
                    "tracked dynamic",
                    "link tracking",
                    "tracked link",
            )
    ):
        return False
    return any(
        t in qn
        for t in (
            "how do",
            "how users",
            "how to send",
            "send campaign",
            "sending campaign",
            "setup step",
            "prerequisite",
            "insert",
            "reporting",
            "limitation",
            "documentation",
        )
    )


def _classify_intent(query: str, entities: List[Dict]) -> str:
    """Determine the primary intent type for this query."""
    q = _normalize_query_for_match(query)

    if _is_campaign_manager_dynamic_link_send_setup_query(q):
        return "setup"

    is_compare = any(x in q for x in _COMPARE_SIGNALS)
    is_choose = any(x in q for x in _CHOOSE_SIGNALS)
    is_page = any(x in q for x in _PAGE_LOOKUP_SIGNALS)
    is_definition = any(x in q for x in _DEFINITION_SIGNALS)
    is_setup = any(x in q for x in _SETUP_SIGNALS)
    is_behavior = any(x in q for x in _BEHAVIOR_SIGNALS)
    is_troubleshoot = any(x in q for x in _TROUBLESHOOT_SIGNALS)
    is_schema = any(x in q for x in _SCHEMA_SIGNALS)

    if is_compare:
        return "compare"
    if is_choose and len(entities) >= 2:
        return "compare"
    if len(entities) >= 2 and " or " in q:
        return "compare"
    if is_page:
        if len(entities) >= 2:
            return "compare"
        return "page_lookup"
    # Specific schema asks (payload / fields to store / statuses) must not be
    # shadowed by a generic setup token such as "store" or "collect".
    if is_schema:
        return "schema"
    # Whole-platform pitches ("what can Gupshup do", "tell me about Gupshup")
    # and explicit "show me all videos / all features" asks are multi-module
    # overviews, not a single setup flow.
    if _is_platform_pitch_query(q) or _wants_full_catalog(q, _detect_module(q)):
        return "overview"
    # Broad exploration asks are explicitly multi-page overviews, not a single
    # entity setup flow (e.g. "how do I use Agent Assist ... getting started").
    if _is_broad_overview_query(q):
        return "overview"
    # "what is ... setup / step-by-step" should be treated as setup, not definition.
    if is_setup and not is_definition:
        return "setup"
    if is_setup and is_definition:
        return "setup"
    if is_behavior:
        return "behavior"
    if is_definition:
        return "definition"
    if is_troubleshoot:
        return "troubleshooting"
    if ("queue" in q or "queued" in q) and "campaign" in q:
        return "troubleshooting"
    is_overview = any(x in q for x in _OVERVIEW_SIGNALS) or _is_broad_overview_query(q)
    if is_overview:
        return "overview"
    if len(entities) >= 3:
        return "chain"
    return "setup"


def _detect_intents(query: str) -> List[str]:
    """Legacy-compatible: return list of intent labels."""
    q = _normalize_query_for_match(query)
    intents: List[str] = []
    if any(x in q for x in _COMPARE_SIGNALS):
        intents.append("compare")
    if any(x in q for x in _PAGE_LOOKUP_SIGNALS):
        intents.append("page_lookup")
    if any(x in q for x in _DEFINITION_SIGNALS):
        intents.append("definition")
    if any(x in q for x in _SETUP_SIGNALS):
        intents.append("setup")
    if any(x in q for x in _BEHAVIOR_SIGNALS):
        intents.append("behavior")
    if any(x in q for x in _TROUBLESHOOT_SIGNALS):
        intents.append("troubleshooting")
    if any(x in q for x in _SCHEMA_SIGNALS):
        intents.append("schema")
    if any(x in q for x in _OVERVIEW_SIGNALS) or _is_broad_overview_query(q) or _is_platform_pitch_query(
            q) or _wants_full_catalog(q, _detect_module(q)):
        intents.append("overview")
    if not intents:
        intents.append("setup")
    return intents


# CC EXPRESS PLAN ANSWER (directional teaser — surfaces plan names/ranges, routes to sales for full details)
CC_EXPRESS_PLAN_ANSWER = (
    "CC Express is Gupshup's self-serve platform with two plans:\n\n"
    "**Starter** — entry-level monthly platform fee, 20 TPS, email support, "
    "includes WhatsApp, RCS, Campaign Manager, Bot Studio, Live Chat, and Superagent tokens.\n\n"
    "**Pro** — higher monthly platform fee, 80 TPS, premium support, and more Superagent tokens "
    "— suited for higher throughput and volume.\n\n"
    "Both plans are self-serve with a fixed monthly access fee plus usage-based messaging charges. "
    "If your volumes or requirements are larger, enterprise pricing is coordinated directly with the Gupshup sales team.\n\n"
    "For the full plan comparison and exact rates, speak to the CC Express sales concierge "
    "on the Gupshup homepage or contact your account manager."
)


def _is_cc_express_plan_query(query: str) -> bool:
    """Check if query is asking about CC Express plans, pricing, or what's included."""
    qn = _normalize_query_for_match(query)
    return bool(re.search(
        r'cc express.*(plan|pric|cost|fee|includ|agent assist|starter|pro|superagent|tps|token|tier)|'
        r'(includ|what.*in|what.*come).*(cc express)',
        qn
    ))


# ---------------------------------------------------------------------------
# Section 7 — Scoring (data-driven from concept registry)
# ---------------------------------------------------------------------------

# Common 3-character acronyms that should be scored despite being < 3 chars
COMMON_ACRONYMS = frozenset(['ai', 'ml', 'ui', 'ux', 'sms', 'std', 'ttl', 'rcs', 'mms', 'ott', 'sla', 'crm', 'nlp'])


def _score_chunk(
        query: str, chunk: Dict, entities: List[Dict], explicit_module: str,
) -> float:
    q = _normalize_query_for_match(query)
    source = str(chunk.get("source") or chunk.get("path") or "").lower()
    heading = str(chunk.get("heading") or "").lower()
    text = str(chunk.get("text") or "").lower()
    score = 0.0

    length_divisor = max(1.0, len(text) / 1500.0)
    source_hits = 0

    for token in re.findall(r"[a-z0-9&+-]+", q):
        if len(token) < 3 and token not in COMMON_ACRONYMS or token in SCORING_STOP_WORDS:
            continue
        if token in heading:
            score += 0.25
        if token in source and source_hits < 2:
            score += 0.25
            source_hits += 1
        if token in text:
            score += 0.05 / length_divisor

    if explicit_module != "General" and explicit_module.lower() in _module_from_source(source).lower():
        # Boost for explicit module match: use 3.0 for strong module identification
        # (e.g., "BizAI", "WhatsApp") to ensure new single-keyword modules score
        # competitively with multi-word modules
        score += 3.0

    # When the user explicitly names an agent-family module, keep results inside
    # that module. These modules share generic vocabulary ("agent", "skills",
    # "schedule", "task", "template") with AI Admin / Agent Assist pages that
    # carry large entity boosts, so without this, on-topic pages get buried.
    # Guarded by the explicit-module signal, which only fires when the query
    # literally routes to one of these scoped modules (R9).
    STRICT_SCOPED_MODULES = {"SuperAgent", "WhatsApp", "BizAI", "Agent Assist"}
    if explicit_module in STRICT_SCOPED_MODULES:
        src_module = _module_from_source(source)
        if src_module == explicit_module:
            score += 5.0
        elif explicit_module == "WhatsApp":
            # WhatsApp is a channel, not a module — its how-to content lives in
            # Journey Builder, Bot Studio, templates (Agent Assist), and Integrations.
            # Allow these adjacent modules without penalty; only penalize truly off-topic.
            WHATSAPP_ADJACENT = {"Bot Studio", "Agent Assist", "Integrations", "Channels"}
            if src_module not in WHATSAPP_ADJACENT:
                score -= 4.0
        else:
            score -= 4.0

    # Pricing-intent boost: a question about price/cost should favour the page
    # whose filename is about pricing, not a general overview of the same product.
    if re.search(r"\b(pricing|prices?|cost|costs|rates?|charges?|billing)\b", q) and "pricing" in source:
        # Only when the query names the product this pricing page is about
        # (e.g. "bizai" for bizai-pricing.md). Otherwise a SMS pricing question
        # gets WhatsApp template pricing.
        base = source.replace("\\", "/").rsplit("/", 1)[-1].lower().replace(".md", "")
        product = [t for t in base.split("-") if t and t != "pricing"]
        if product and all(t in q for t in product):
            score += 2.0

    has_entity_boost = False
    for entity in entities:
        # source is lowercased; registry keys may be mixed-case (e.g. "Gupshup_Console_SSO support"),
        # so compare on the lowercased slug or the boost never fires.
        for slug, boost in entity.get("source_boosts", {}).items():
            if slug.lower() in source:
                score += boost
                has_entity_boost = True
        for slug, penalty in entity.get("source_penalties", {}).items():
            if slug.lower() in source:
                score += penalty

    if not has_entity_boost and any(bad in source for bad in GLOBAL_PENALTY_SOURCES):
        score -= 3.0

    score += _query_source_penalty_adjustment(q, source)

    if (
            "click" in q
            and "campaign analytics" in q
            and "goal analytics" in q
            and "campaign-analytics" in source
    ):
        score += 12.0
    if (
            "live monitoring" in q
            and "agent-assist-api-documentation" in source
            and "api" not in q
            and "endpoint" not in q
    ):
        score -= 10.0

    if "goal node" in q and ("/ctx/" in source or "ctx-goal" in source):
        score -= 14.0
    if "goal node" in q and "goal-node" in source and "/bot-studio/" in source:
        score += 4.0

    if ("go live" in q or "go-live" in q) and "instagram" in q and "go-live-with-instagram" in source:
        hl = heading.lower()
        if "related instagram journey" in hl:
            score -= 10.0
        elif any(
                x in hl for x in ("steps", "definition", "channel behavior")) or hl.strip() == "go live with instagram":
            score += 4.0

    # Avoid over-ranking timeout docs for generic prompt/input-collection setups.
    timeout_terms = ("timeout", "otp", "expires", "validity window")
    if "timeout-in-prompt-nodes" in source and not any(t in q for t in timeout_terms):
        score -= 4.0
    demographic_terms = ("demographic", "age", "gender", "city", "lead")
    if "timeout-in-prompt-nodes" in source and any(t in q for t in demographic_terms):
        score -= 2.0

    return score


def _query_source_penalty_adjustment(q: str, source: str) -> float:
    """Negative score deltas when query semantics conflict with frequent mis-ranked sources."""
    s = source.lower()
    adj = 0.0
    # Boost promotional restrictions document for policy/compliance/restriction questions
    if "whatsapp-promotional-restrictions" in s:
        policy_keywords = ("restrict", "compliance", "guidelines", "consent", "promotional", "allowed", "prohibited",
                           "bulk", "spam", "multivitamin", "dietary", "supplement")
        if any(k in q for k in policy_keywords):
            adj += 12.0
    if ("queue" in q or "queued" in q) and "campaign" in q:
        if "personalize-enabled-campaign-manager" in s or "personalize/personalize-enabled" in s:
            adj -= 8.0
        if "campaign-analytics" in s:
            adj -= 8.0
        if "about-campaign-manager" in s:
            adj -= 7.0
    if any(
            ph in q
            for ph in (
                    "dynamic link",
                    "dynamic links",
                    "link tracking",
                    "tracked dynamic",
            )
    ):
        if "sending-an-automated-campaign" in s:
            adj -= 8.0
        if "personalize-enabled-campaign-manager" in s or "personalize/personalize-enabled" in s:
            adj -= 8.0
        if "campaign-analytics" in s:
            adj -= 8.0
        if "how-to-measure-click-through" in s or "measure-click-through" in s:
            adj -= 8.0
    if any(ph in q for ph in ("smtp", "email server", "mail server")):
        if "agent assist" in q:
            if "sending-marketing-templates" in s or "marketing-templates-from-agent" in s:
                adj -= 10.0
            if "chat-management-assignment-rules" in s or "assignment-rules" in s:
                adj -= 10.0
            if "user-management-users" in s or "user-management-teams" in s:
                adj -= 9.0
    if "agent assist" in q and any(
            ph in q for ph in ("give me an overview", "overview of", "key areas", "where to start")
    ):
        if "chat-management-assignment-rules" in s or "assignment-rules" in s:
            adj -= 7.0
    if "agent assist" in q and any(x in q for x in ("api", "apis", "endpoint", "endpoints")):
        if "chat-management-assignment-rules" in s or "assignment-rules" in s:
            adj -= 12.0
    if ("high level" in q or "creating and publishing" in q) and "campaign" in q:
        if "campaign-analytics" in s:
            adj -= 10.0
    if "sr panel" in q or "sr panels" in q:
        if (
                "ace-and-agentic-llm" in s
                or "agentic-llm" in s
                or "ai-agents-developer" in s
        ):
            adj -= 12.0
    if ("postback" in q or ("parse" in q and "array" in q)) and (
            "json" in q or "handler" in q
    ):
        if "legacy-vs-v2-vs-pro" in s:
            adj -= 15.0
        if "platform-upgrade" in s and "node-deprecation" in s:
            adj -= 12.0
    # SLA asks: the only SLA page is Agent Assist chat-management SLA. A bare
    # "Gupshup SLA" or a webhook/platform latency SLA question is NOT that page,
    # so keep those undocumented asks as IDK instead of borrowing the chat SLA.
    if re.search(r"\bsla\b", q):
        aa_sla_context = any(
            t in q for t in (
                "agent assist", "chat management", "first response",
                "response time", "resolution time", "assignment", "agent response",
            )
        )
        if not aa_sla_context and "chat-management-sla" in s:
            adj -= 12.0
    return adj


# ---------------------------------------------------------------------------
# Section 8 — Evidence selection
# ---------------------------------------------------------------------------

def _clean_line(line: str) -> str:
    line = re.sub(r"^[#\-\*\s]+", "", line or "").strip()
    line = re.sub(r"\*\*", "", line)
    return line


def _query_overlap_score(query: str, chunk: Dict) -> float:
    q = _normalize_query_for_match(query)
    hay = " ".join([
        str(chunk.get("heading") or "").lower(),
        str(chunk.get("source") or chunk.get("path") or "").lower(),
        str(chunk.get("text") or "").lower(),
    ])
    tokens = [t for t in re.findall(r"[a-z0-9&+-]+", q) if len(t) >= 4]
    if not tokens:
        return 0.0
    hits = sum(1 for t in set(tokens) if t in hay)
    return hits / max(len(set(tokens)), 1)


# Minimum real query-token overlap required for the HIGH-SCORE BYPASS to trust a
# boosted score as genuine support. A purely boost-driven chunk (entity
# source_boost or strict-module boost) that shares almost no tokens with the
# query must clear this before its >=3.0 score is treated as explicit support.
BYPASS_MIN_QUERY_OVERLAP = 0.2


def _query_has_scorable_tokens(query: str) -> bool:
    """True when the query has >=1 distinctive token that _query_overlap_score can
    actually score (len>=4). For short/acronym-only queries (e.g. "set up CTX",
    "SSO?") overlap is 0.0 by construction and is NOT a reliable relevance signal,
    so callers must not use it to BLOCK support — doing so would reject legitimate
    acronym queries whose right doc happens to score via a (correct) boost."""
    qn = _normalize_query_for_match(query)
    return any(len(t) >= 4 for t in re.findall(r"[a-z0-9&+-]+", qn))


def _bypass_relevance_ok(query: str, chunk: Dict) -> bool:
    """Relevance gate for the HIGH-SCORE BYPASS. Requires real query-token overlap,
    EXCEPT when the query has no scorable (>=4-char) tokens, where overlap can't
    discriminate and we defer to the boosted score alone (baseline behavior)."""
    if not _query_has_scorable_tokens(query):
        return True
    return _query_overlap_score(query, chunk) >= BYPASS_MIN_QUERY_OVERLAP


def _reported_confidence(query: str, results: List[Dict]) -> float:
    """Confidence reported in telemetry.

    Previously this was raw ``top_score / 8.0``. But ``top_score`` sums unbounded,
    unnormalized ranking boosts (explicit-module +3/+5, entity source_boosts up to
    +6, hardcoded specials +12), so the number reflected how many boosts a
    module/entity happened to carry, not how well the retrieved evidence matched
    the query. That produced avg_confidence ~8.6 for boost-heavy modules vs ~0.41
    for General.

    We keep boosts for RANKING (results are already sorted by boosted score) but
    report confidence as a blend of the normalized boosted score and a genuine
    query-relevance signal (real query-token overlap with the top chunk), so the
    reported number tracks evidence quality rather than boost mass.
    """
    if not results:
        return 0.0
    top = results[0]
    score_component = min(1.0, max(0.0, top.get("score", 0.0) / 8.0))
    relevance = _query_overlap_score(query, top)  # already in [0, 1]
    # Blend: relevance dominates so boost-only matches can't report high confidence,
    # but the (normalized, capped) score still contributes lexical-match signal.
    confidence = 0.7 * relevance + 0.3 * score_component
    return min(1.0, max(0.0, confidence))


def _filter_by_explicit_module(scored: List[Dict], explicit_module: str) -> List[Dict]:
    if explicit_module == "General":
        return scored
    same_module = [
        row for row in scored
        if _module_from_source(str(row.get("source") or "")) == explicit_module
    ]
    # If the user explicitly asked about a module, keep evidence scoped to that
    # module whenever we have at least one matching chunk. Falling back to global
    # ranking here can produce plausible but wrong cross-module setup steps.
    if same_module:
        return same_module
    return scored


def _filter_magnet_matches(query: str, scored: List[Dict]) -> List[Dict]:
    """Remove retrieval magnets: chunks scoring high due to generic path tokens
    with zero real content overlap.

    Known magnets: CTX doc (console path), Instagram doc (account path).
    These are real docs but over-match off-topic queries mentioning the same words.

    Detection: if a chunk's entire lead score comes from path/heading tokens
    that don't appear in the content text, suppress it (likely a magnet).
    """
    if not scored:
        return scored

    magnet_sources = {
        "connecting-ad-to-bot-in-gupshup-console",  # console-heavy path
        "unlinking-your-instagram-account",  # account-heavy path
        "onboarding-tiktok-ads-manager",  # console in path, off-topic for generic console
        "setup-whatsapp-business-account",  # account in path, off-topic for generic account
    }

    filtered = []
    qn = _normalize_query_for_match(query)
    query_tokens = set(re.findall(r"[a-z0-9&+-]+", qn))

    for chunk in scored:
        source = str(chunk.get("source") or "").lower()
        text = str(chunk.get("text") or "").lower()

        # Check if this is a known magnet source
        is_magnet_source = any(slug in source for slug in magnet_sources)

        if is_magnet_source and text:
            # For magnet sources, verify that query tokens appear in content
            text_tokens = set(re.findall(r"[a-z0-9&+-]+", text))
            query_token_coverage = len(query_tokens & text_tokens) / len(query_tokens) if query_tokens else 0.0

            # If <20% of query tokens appear in the content, likely a false match
            # (e.g., "console" is only in the path/heading, not the actual content)
            if query_token_coverage < 0.2:
                continue  # Skip this magnet match

        filtered.append(chunk)

    return filtered


def _is_action_oriented(line: str) -> bool:
    low = (line or "").lower()
    return any(term in low for term in [
        "click", "open", "go to", "navigate", "select", "choose", "publish",
        "confirm", "enable", "disable", "configure", "download",
    ])


def _long_distinctive_terms_missing_from_evidence(query: str, joined: str) -> bool:
    """If the query contains a long (≥11 letter) token not in common product vocab, it must appear in evidence."""
    qn = _normalize_query_for_match(query)
    j = (joined or "").lower()
    for m in re.findall(r"[a-z]{11,}", qn):
        if m in _COMMON_LONG_PRODUCT_WORDS:
            continue
        if m not in j:
            return True
    return False


def _query_topic_not_in_evidence(query: str, joined: str) -> bool:
    """True when the query names a specific topic the evidence text never mentions."""
    qn = _normalize_query_for_match(query)
    j = (joined or "").lower()
    if "sr panel" in qn or "sr panels" in qn:
        if "sr panel" not in j:
            return True
    # SLA / latency: must be backed by an SLA page. Otherwise the nearest
    # non-SLA page must not answer (undocumented platform/webhook SLA -> IDK).
    if re.search(r"\bsla\b", qn) and "sla" not in j and "service level" not in j:
        return True
    if "latency" in qn and "latency" not in j:
        return True
    # Catalog message API is not documented; don't answer from a generic WhatsApp
    # API page that merely shares the word "message"/"api".
    if "catalog" in qn and "catalog" not in j:
        return True
    return False


def _setup_evidence_missing_required_terms(query: str, joined: str) -> bool:
    """Setup answers must mention these topic terms when the query asks for them."""
    qn = _normalize_query_for_match(query)
    j = (joined or "").lower()
    if any(
            ph in qn
            for ph in (
                    "dynamic link",
                    "dynamic links",
                    "link tracking",
                    "tracked dynamic",
            )
    ):
        if not any(
                t in j
                for t in (
                        "dynamic link",
                        "tracked link",
                        "link tracking report",
                        "short link",
                        "tracking link",
                        "utm",
                        "url tracking",
                )
        ):
            return True
    if any(ph in qn for ph in ("smtp", "email server", "mail server")):
        if "agent assist" in qn:
            if not any(
                    t in j
                    for t in (
                            "smtp",
                            "outgoing mail",
                            "mail server",
                            "email server",
                            "tls",
                            "smtp server",
                            "outgoing server",
                    )
            ):
                return True
    if "wallet" in qn and any(
            ph in qn for ph in ("add funds", "add money", "top up", "recharge", "load money")
    ):
        if not any(
                ph in j for ph in (
                        "add fund", "add money", "top up", "deposit",
                        "increase balance", "load balance", "add balance",
                )
        ):
            return True
    return False


# Instruction / framing words users add to a question ("explain ...", "summarize
# the documented capabilities", "in simple terms"). They never appear in product
# docs, so counting them in topic-coverage unfairly buries clearly on-topic asks.
# They are NOT product topics, so excluding them cannot make an undocumented
# (defer) question look covered — those still miss their real product tokens.
_QUERY_META_TOKENS = frozenset({
    "explain", "explained", "summarize", "summarise", "summary",
    "documented", "documentation", "purpose", "capability", "capabilities",
    "concise", "practical", "simple", "terms", "term", "main", "please",
    "functionality", "relevant", "available", "guidance", "product", "products",
    "including", "include", "includes", "requirement", "requirements",
    "note", "notes", "anything", "using", "only", "what", "does",
    "uses", "use", "give", "tell", "keep", "thing", "things", "want",
    # Generic setup vocabulary — common to most "how do I set up X" asks; does
    # not identify a specific topic on its own.
    "required", "specific", "server", "endpoint", "endpoints", "connect",
    "connecting", "configuration", "module", "modules",
    "authentication", "authenticate", "auth",
})


def _query_distinctive_tokens(query: str) -> List[str]:
    """Tokens that identify the specific topic of the query, excluding common
    KB vocabulary that appears across many docs."""
    qn = _normalize_query_for_match(query)
    return [
        t for t in re.findall(r"[a-z0-9]+", qn)
        if len(t) >= 4
        and t not in SCORING_STOP_WORDS
        and t not in _GENERIC_KB_TOKENS
        and t not in _QUERY_META_TOKENS
    ]


def _query_head_tokens(query: str) -> List[str]:
    return [
        t for t in re.findall(r"[a-z0-9]+", _normalize_query_for_match(query))
        if len(t) >= 4 and t not in SCORING_STOP_WORDS
    ]


def _evidence_covers_query_topic(query: str, joined: str,
                                  min_coverage: float = 0.4) -> bool:
    """True when evidence text mentions enough of the query's distinctive
    tokens.  If the query has no distinctive tokens (only generic KB vocab),
    returns True since topic relevance can't be assessed from tokens alone."""
    distinctive = list(set(_query_distinctive_tokens(query)))
    if not distinctive:
        return True
    j = (joined or "").lower()
    hits = sum(1 for t in distinctive if t in j)
    return hits / len(distinctive) >= min_coverage


def _top_evidence_has_entity_boost(evidence: List[Dict],
                                    entities: List[Dict]) -> bool:
    """True when the top evidence chunk's source matches an entity
    source_boost slug."""
    if not evidence or not entities:
        return False
    top_source = str(evidence[0].get("source") or "").lower()
    for e in entities:
        for slug in e.get("source_boosts", {}):
            if slug in top_source:
                return True
    return False


def _entity_alias_in_query(query: str, entity: Dict) -> bool:
    """True when at least one entity alias appears as a substring in the query."""
    qn = _normalize_query_for_match(query)
    for alias in entity.get("aliases", []):
        if alias in qn:
            return True
    return False


def _blocks_loose_explicit_support(query: str, intent: str, joined: str) -> bool:
    """When True, do not use the high overlap shortcut in _has_explicit_support."""
    qn = _normalize_query_for_match(query)
    j = (joined or "").lower()
    if ("queue" in qn or "queued" in qn) and "campaign" in qn:
        if not any(
            t in j
            for t in (
                "queue", "queued", "pending", "processing", "delivery",
                "schedule", "campaign status", "stuck",
            )
        ):
            return True
    if intent == "setup" and _setup_evidence_missing_required_terms(query, joined):
        return True
    if _query_topic_not_in_evidence(query, joined):
        return True
    if intent == "setup" and _long_distinctive_terms_missing_from_evidence(query, joined):
        return True
    return False


def _overview_onboarding_boost_agent_assist(query: str) -> bool:
    qn = _normalize_query_for_match(query)
    if "agent assist" not in qn:
        return False
    return any(
        x in qn
        for x in (
            "getting started", "where to start", "key areas",
            "how do i use", "common usage", "practical",
            "give me an overview", "overview of", "overview of agent assist",
            "step by step", "key setup", "usage patterns", "features",
        )
    )


def _agent_assist_about_primer_lines(evidence: List[Dict], max_lines: int = 4) -> List[str]:
    for c in evidence:
        src = str(c.get("source") or "").lower()
        if "about-agent-assist" not in src:
            continue
        out: List[str] = []
        for raw in str(c.get("text") or "").splitlines():
            line = _clean_line(raw)
            if not line or len(line) < 35:
                continue
            low = line.lower()
            if any(
                skip in low
                for skip in (
                    "add the click-path", "no explicit fields", "no save/publish",
                    "placeholder", "_add ", "distinguish this page",
                )
            ):
                continue
            if low.startswith("module:") and "agent assist" in low:
                continue
            out.append(line)
            if len(out) >= max_lines:
                break
        return out
    return []


def _overview_source_bucket(source: str) -> str:
    """Group chunks by kb/<segment>/... for diverse overview picks."""
    s = (source or "").replace("\\", "/").lower()
    parts = [p for p in s.split("/") if p]
    if "kb" in parts:
        i = parts.index("kb")
        if i + 2 < len(parts):
            return "/".join(parts[i : i + 3])
        if i + 1 < len(parts):
            return "/".join(parts[i : i + 2])
    return s[:80]


def _select_evidence_overview_diverse(scoped: List[Dict], limit: int = 4) -> List[Dict]:
    """At most one chunk per kb/.../folder bucket so overview lists stay varied."""
    if not scoped:
        return []
    out: List[Dict] = []
    buckets: set = set()
    for row in scoped:
        src = str(row.get("source") or "")
        b = _overview_source_bucket(src)
        if b in buckets:
            continue
        buckets.add(b)
        out.append(row)
        if len(out) >= limit:
            return out
    for row in scoped:
        if row not in out:
            out.append(row)
        if len(out) >= limit:
            break
    return out[:limit]


def _select_evidence(
    query: str, scored: List[Dict], intent: str, explicit_module: str,
) -> List[Dict]:
    scoped = _filter_by_explicit_module(scored, explicit_module)
    if not scoped:
        return []
    top1 = scoped[0]
    top1_overlap = _query_overlap_score(query, top1)
    top1_source = str(top1.get("source") or "")

    if intent in {"page_lookup", "definition", "behavior"}:
        same_source = [row for row in scoped if str(row.get("source") or "") == top1_source]
        if top1.get("score", 0.0) >= 3.5 and top1_overlap >= 0.25:
            return same_source[:3] or [top1]
        return scoped[:4]

    if intent == "compare":
        seen_sources: set = set()
        primary: List[Dict] = []
        secondary: List[Dict] = []
        for row in scoped:
            src = str(row.get("source") or "")
            if src not in seen_sources:
                primary.append(row)
                seen_sources.add(src)
            else:
                secondary.append(row)
        result = primary[:4]
        if len(result) < 4:
            result.extend(secondary[: 4 - len(result)])
        return result[:4]

    if intent in {"setup", "troubleshooting", "chain"}:
        action_rows = []
        for row in scoped[:12]:
            text_lines = str(row.get("text") or "").splitlines()
            if any(_is_action_oriented(x) for x in text_lines):
                action_rows.append(row)
        # If the top-scoring chunk (scoped[0]) is much higher than action_rows,
        # prefer it even if it's not action-oriented (for cases like Q6: 0.95 vs 0.70)
        if action_rows:
            top_action_score = action_rows[0].get("score", 0.0)
            top_score = scoped[0].get("score", 0.0)
            # Only prefer top if it's 35%+ better than action_rows (e.g., 0.95 vs 0.70)
            if top_score > 0 and top_action_score / top_score < 0.75:
                return scoped[:1]  # Return only the top non-action chunk
            return action_rows[:4]
        return scoped[:3]

    if intent == "overview":
        diverse = _select_evidence_overview_diverse(scoped, limit=8)
        has_about = any(
            "/about-" in str(r.get("source") or "").lower()
            for r in diverse
        )
        if not has_about:
            for row in scoped:
                src_lower = str(row.get("source") or "").lower()
                if "/about-" in src_lower and row not in diverse:
                    diverse.insert(0, row)
                    break
        def _overview_rank(r):
            s = str(r.get("source") or "").lower()
            if "/about-" in s:
                return 0
            if any(p in s for p in _OVERVIEW_DEPRIORITY_PATTERNS):
                return 2
            return 1
        diverse.sort(key=_overview_rank)
        return diverse[:4]

    return scoped[:4]


# ---------------------------------------------------------------------------
# Section 9 — Answer composition
# ---------------------------------------------------------------------------

def _evidence_lines(evidence: List[Dict]) -> List[str]:
    """Extract and deduplicate text lines from evidence chunks."""
    lines = []
    seen = set()
    for c in evidence:
        for raw in str(c.get("text") or "").splitlines():
            line = _clean_line(raw)
            if not line:
                continue
            low = line.lower()
            if low in seen:
                continue
            seen.add(low)
            lines.append(line)
    return lines


def _has_explicit_support(
    query: str, intent: str, evidence: List[Dict], lines: List[str],
    entities: List[Dict] = None, explicit_module: str = "General",
) -> bool:
    # HIGH-SCORE BYPASS: must be first — before evidence-empty check, score floors,
    # and all intent-specific logic. _select_evidence may reorder chunks (e.g. for
    # setup intent it prefers action-oriented rows), so evidence[0].score may not
    # reflect the top search score. Check ALL evidence items.
    #
    # A score >= 3.0 can come purely from ranking boosts (entity source_boost up to
    # +6, strict-module +5) with almost no real query-token overlap. Boosts are
    # correct for RANKING but a high boosted score alone is NOT proof the evidence
    # answers the query. Require the high-scoring chunk to ALSO share a minimum of
    # real query tokens before we let it bypass the overlap/coverage gates below.
    if evidence and any(
        e.get("score", 0.0) >= 3.0 and _bypass_relevance_ok(query, e)
        for e in evidence
    ):
        return True

    if not evidence:
        return False
    top1 = evidence[0]
    top_source_mod = _module_from_source(str(top1.get("source") or ""))
    module_match = (
        explicit_module != "General"
        and top_source_mod.lower() == explicit_module.lower()
    )

    top1_overlap = _query_overlap_score(query, top1)
    # Strong lexical overlap with the best page is itself reliable support even
    # when the absolute score is modest. This eases over-strict refusals for
    # clearly on-topic questions without lowering the global score thresholds.
    strong_overlap = top1_overlap >= 0.7 and top1.get("score", 0.0) >= 0.5

    # Clearly on-topic but modest absolute score -> allow a hedged answer
    # instead of refusing. Composer should phrase as "The documentation indicates...".
    hedged_ok = (
        (top1_overlap >= 0.7 and top1.get("score", 0.0) >= 0.5)      # high overlap
        or (top1_overlap >= 0.5 and top1.get("score", 0.0) >= 0.85)  # moderate both
    )

    effective_min = 0.8 if module_match else MIN_EVIDENCE_SCORE
    if top1.get("score", 0.0) < effective_min and not strong_overlap and not hedged_ok:
        return False

    if not module_match and not _top_evidence_has_entity_boost(evidence, entities or []):
        # Adaptive floor: Agent Assist gets lenient when module matches
        if explicit_module == "Agent Assist" and top1.get("score", 0.0) >= 0.6:
            unboosted_floor = 0.6  # Lower floor for Agent Assist borderline cases
        else:
            unboosted_floor = MIN_EVIDENCE_SCORE_UNBOOSTED  # 1.0 (default strict)
            if len(evidence) >= 2 and top1_overlap >= 0.25:
                unboosted_floor = MIN_EVIDENCE_SCORE_UNBOOSTED_MULTI
        if (
            intent != "overview"
            and top1.get("score", 0.0) < unboosted_floor
            and not strong_overlap
            and not hedged_ok
        ):
            return False

    joined = "\n".join(lines).lower()
    source_text = " ".join(str(c.get("source") or "").lower() for c in evidence)
    topic_joined = joined + "\n" + source_text
    qn = _normalize_query_for_match(query)

    if _is_agent_assist_api_inventory_query(qn):
        return _evidence_mentions_agent_assist_api_surface(joined)

    if intent != "overview":
        # Lowered coverage thresholds to allow answers for chunked content that may be missing some key terms
        # Setup intent is especially important; allow 30% coverage (vs 40%) for non-module-matched evidence
        if intent == "setup":
            coverage_threshold = 0.15 if module_match else 0.3  # Lowered from 0.2/0.4
        else:
            coverage_threshold = 0.2 if module_match else 0.4
        if not _evidence_covers_query_topic(query, topic_joined, min_coverage=coverage_threshold):
            return False

    if not _blocks_loose_explicit_support(query, intent, joined):
        if top1_overlap >= 0.35 and top1.get("score", 0) >= 2.0:
            return True

    if intent == "page_lookup":
        page = _canonical_page_name(
            str(top1.get("source") or ""),
            top1.get("heading_path") or [],
            str(top1.get("heading") or ""),
        )
        return bool(page) and top1_overlap >= 0.2

    if intent == "definition":
        if _query_topic_not_in_evidence(query, joined):
            return False
        src_head = (str(top1.get("source") or "") + " " + str(top1.get("heading") or "")).lower()
        if top1_overlap >= 0.45 and any(t in src_head for t in _query_head_tokens(query)):
            return True
        return top1_overlap >= 0.2 and any(
            term in joined for term in [
                "means", "represents", "is the number of", "includes",
                "shows", "contains", "report", "response file", "link tracking report",
                "configure", "create", "manage", "set up", "export",
                "what is", "defined as", "refers to",
            ]
        )

    if intent == "behavior":
        if _query_topic_not_in_evidence(query, joined):
            return False
        return top1_overlap >= 0.2 and any(
            term in joined for term in [
                "when", "if", "after", "before", "enabled", "disabled",
                "active", "inactive", "triggers", "happens",
            ]
        )

    if intent == "setup":
        if _long_distinctive_terms_missing_from_evidence(query, joined):
            return False
        if _setup_evidence_missing_required_terms(query, joined):
            return False
        if _query_topic_not_in_evidence(query, joined):
            return False
        has_action = any(_is_action_oriented(line) for line in lines[:6])
        # A numbered Steps/Procedure block is itself action-oriented evidence even
        # when the surfaced lines aren't verb-led (e.g. webhook/MO callback setup).
        has_steps_block = any(
            ("steps" in (c.get("heading") or "").lower()
             or "procedure" in (c.get("heading") or "").lower())
            for c in evidence
        )
        # Guard against generic "open console/go to X" snippets being accepted
        # for specific setup questions (e.g., Goal/Personalize/Trigger Event).
        core_tokens = [
            t for t in re.findall(r"[a-z0-9&+-]+", _normalize_query_for_match(query))
            if len(t) >= 5
            and t not in SCORING_STOP_WORDS
            and t not in {
                "journey", "builder", "studio", "console", "gupshup",
                "steps", "step", "setup", "node", "nodes",
            }
        ]
        core_hits = sum(1 for t in set(core_tokens) if t in joined)
        # Lowered threshold from 0.45 to 0.40 to allow answers when core terms are missing but overlap is close
        if core_tokens and core_hits == 0 and top1_overlap < 0.40:
            return False
        return ((has_action or has_steps_block) and top1_overlap >= 0.2) or top1_overlap >= 0.40

    if intent == "troubleshooting":
        qn = _normalize_query_for_match(query)
        if ("queue" in qn or "queued" in qn) and "campaign" in qn:
            if not any(
                term in joined
                for term in [
                    "queue", "queued", "pending", "processing", "delivery",
                    "schedule", "wait", "stuck",
                ]
            ):
                return False
        return any(
            term in joined for term in [
                "verify", "inspect", "check", "validate", "payload", "mapping",
                "ensure", "confirm", "review", "debug",
            ]
        )

    if intent == "schema":
        if _query_topic_not_in_evidence(query, joined):
            return False
        if any(t in joined for t in ("payload", "fields", "parameter", "event", "json", "key")):
            return top1_overlap >= 0.2

    if intent == "compare":
        sources = set(str(c.get("source") or "") for c in evidence)
        if len(sources) < 2:
            return False
        return top1_overlap >= 0.2

    if intent == "overview":
        return bool(evidence)

    return bool(lines)


def _is_demographic_capture_query(query: str) -> bool:
    q = _normalize_query_for_match(query)
    has_demographic = any(
        token in q for token in [
            "demographic", "age", "gender", "city", "lead",
        ]
    )
    has_capture_intent = any(
        token in q for token in [
            "collect", "store", "later use", "step by step", "setup",
        ]
    )
    return has_demographic and has_capture_intent


# Kept to 8 bullets to fit the overview answer policy's bullet cap so no module
# is silently trimmed; mirror any catalog/module changes here.
PLATFORM_OVERVIEW_ANSWER = (
    "Here's a high-level view of what Gupshup can help you do:\n"
    "- WhatsApp onboarding & channels: set up and manage WhatsApp Business, plus Enterprise WhatsApp, SMS, and RCS extensions.\n"
    "- Message templates: create, submit, and manage approved templates for OTPs, alerts, order updates, and promotions.\n"
    "- Campaign Manager: run broadcast and automated campaigns with scheduling, audience targeting, and analytics.\n"
    "- Bot Studio: build automated customer journeys and WhatsApp Flows (welcome, cart recovery, order updates, support handoff).\n"
    "- Agent Assist: unified live-agent support — route chats, manage teams and business hours, and track performance.\n"
    "- Click-to-WhatsApp Ads (CTX): connect Meta/TikTok ads to WhatsApp journeys for lead capture and product discovery.\n"
    "- Personalize & Analytics: tailor messaging by behavior and profile data, and track delivery, reads, and funnel trends.\n"
    "- SuperAgent: build AI agents with skills, recipes, integrations, scheduled tasks, and browser control.\n"
    "Tell me which area you'd like to go deeper on and I can walk you through it."
)


def _related_feature_fitment(entities: List[Dict], evidence: Optional[List[Dict]] = None, limit: int = 2) -> str:
    """Surface 1-2 related product capabilities via the CONCEPT_REGISTRY's
    'related' cross-references, framed as an engagement hook. Consulting-mode
    only — purely additive context, does not touch the answer's factual
    content or retrieval/scoring.

    Excludes related concepts whose canonical doc(s) are already covered by
    the evidence shown in this answer — otherwise the "also connects with"
    line can just repeat the same doc the answer already came from (e.g.
    api_node's related list includes api_node_branching, whose canonical
    doc IS the evidence source when that's what got retrieved)."""
    if not entities:
        return ""
    evidence_stems = {
        str(e.get("source") or "").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        for e in (evidence or []) if e.get("source")
    }
    seen_ids = {e.get("id") for e in entities if e.get("id")}
    names: List[str] = []
    for e in entities:
        for rel_id in (e.get("related") or []):
            if rel_id in seen_ids:
                continue
            seen_ids.add(rel_id)
            rel = _CONCEPT_INDEX.get(rel_id)
            if not rel:
                continue
            rel_slugs = set((rel.get("source_boosts") or {}).keys())
            if rel_slugs and rel_slugs & evidence_stems:
                continue  # already covered by the evidence shown, not "new"
            display = rel.get("display") or rel.get("page_display") or rel_id
            if display not in names:
                names.append(display)
            if len(names) >= limit:
                break
        if len(names) >= limit:
            break
    if not names:
        return ""
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"This also connects well with **{joined}** — worth exploring if that's part of your setup."


def _cross_sell_block(explicit_module: str, case_chunks: List[Dict]) -> str:
    """Pick one case study from a *different* module/product than the current one
    and surface it as a FOMO cross-sell line.  Only called when confidence >= 0.7.

    Groups chunks by source file so the Module/Industry metadata (only present
    in the header chunk) is shared across all chunks from the same doc.
    Selects the entry with the strongest outcome metric from a different product."""
    if not case_chunks:
        return ""
    current_mod = (explicit_module or "General").lower()

    # Group chunks by source; extract metadata from whichever chunk has it
    by_source: Dict[str, Dict] = {}
    for chunk in case_chunks:
        src = str(chunk.get("source") or "")
        text = str(chunk.get("text") or "")
        entry = by_source.setdefault(src, {"texts": [], "module": "", "industry": ""})
        entry["texts"].append(text)
        if not entry["module"]:
            entry["module"] = _case_study_field(text, "Module")
        if not entry["industry"]:
            entry["industry"] = _case_study_field(text, "Industry")

    candidates: List[Dict] = []
    for src, entry in by_source.items():
        mod_line = entry["module"].lower()
        # Skip if case study's primary module matches the current context
        if current_mod != "general" and current_mod in mod_line:
            continue
        combined = "\n".join(entry["texts"])
        metrics = _case_study_metrics(combined, limit=1)
        if not metrics:
            continue
        candidates.append({
            "metric": metrics[0],
            "module": entry["module"],
            "industry": entry["industry"],
            "text": combined,
        })

    if not candidates:
        return ""

    # Prefer anonymized entries (contain "Leading" in company name)
    anon = [c for c in candidates if "leading" in c["text"].lower()[:200]]
    pool = anon if anon else candidates

    # Drop metrics that look truncated (description part is too short/empty)
    for c in pool:
        parts = c["metric"].split("—", 1)
        desc = parts[1].strip() if len(parts) > 1 else ""
        c["_metric_ok"] = len(desc.split()) >= 3  # must have at least 3 words after the dash

    pool = [c for c in pool if c.get("_metric_ok")] or pool

    def _metric_weight(c: Dict) -> int:
        m = c["metric"]
        if re.search(r'\d+[Xx×]', m):
            return 2
        if re.search(r'\d+%', m):
            return 1
        return 0
    pool.sort(key=_metric_weight, reverse=True)
    best = pool[0]

    industry = best["industry"] or "enterprise"
    mod_line = best["module"]
    other_product = ""
    for part in mod_line.split(","):
        part = part.strip()
        if part and part.lower() != current_mod:
            other_product = part
            break
    if not other_product:
        return ""

    metric = best["metric"]
    # Clean metric: strip trailing/leading whitespace, truncate after 50 chars
    metric = metric.strip()
    if len(metric) > 50:
        metric = metric[:50].rstrip(" —") + "…"
    ind_lower = industry.lower()
    article = "an" if ind_lower[0] in "aeiou" else "a"
    return (
        f"**Other Gupshup customers in {industry} also use {other_product}** — "
        f"{article} {ind_lower} company achieved *{metric}*. "
        f"Worth exploring if you're looking to expand beyond your current setup."
    )


def _compose_consulting_answer(
    query: str,
    intent: str,
    entities: List[Dict],
    evidence: List[Dict],
    explicit_module: str = "General",
    confidence: float = 0.0,
    best_practices: Optional[List[str]] = None,
    case_chunks: Optional[List[Dict]] = None,
) -> str:
    """Consulting-tone composer: diagnosis -> context -> options -> best practices
    -> recommended -> fitment -> follow-up.

    Phase 1 pilot alternative to _compose_answer(). Pure function, no side
    effects; falls back to the same IDK string as the standard path when
    evidence is insufficient, so callers can treat both composers identically.

    best_practices / fitment (via _related_feature_fitment) are purely
    additive engagement content layered on top of the SAME evidence/entities
    used by the standard path — they do not change retrieval, scoring, or
    the underlying factual answer, only its presentation. Goal: increase
    propensity to ask follow-up questions, per Phase 1/2 pilot design.
    """
    lines = _evidence_lines(evidence)
    if not evidence or not lines:
        return "I don't know based on the current docs."

    if not _has_explicit_support(query, intent, evidence, lines, entities, explicit_module):
        return "I don't know based on the current docs."

    # --- 1. DIAGNOSIS ---
    if intent in ("setup", "how_to"):
        diagnosis = "To set this up, here's what you need to know."
    elif intent == "troubleshooting":
        diagnosis = "Let's figure out what's going on."
    elif intent == "definition":
        heading = str(evidence[0].get("heading") or "").strip()
        diagnosis = f"Here's what **{heading}** means in this context." if heading else "Here's what this means."
    elif intent == "compare":
        diagnosis = "These are distinct features — let me walk through the key differences."
    else:
        diagnosis = "Here's what the documentation says about this."

    # --- 2. CONTEXT (what depends on their setup) ---
    # Dedupe on actual content, not just heading label: different evidence
    # chunks can carry distinct headings ("Step 2...", "Steps", "Setup path")
    # that all wrap the same underlying sentence. Keying on the first content
    # line catches that case and avoids surfacing 2-3 "options" that repeat
    # the same fact under different labels.
    unique_paths = []  # list of (heading, first_line)
    seen_bodies = set()
    for c in evidence[:4]:
        h = str(c.get("heading") or "").strip()
        text_lines = [l for l in str(c.get("text") or "").splitlines() if _clean_line(l)]
        first_line = _clean_line(text_lines[0]) if text_lines else ""
        body_key = first_line.lower().strip()
        if not body_key or body_key in seen_bodies:
            continue
        seen_bodies.add(body_key)
        unique_paths.append((h or "Option", first_line))

    is_multi_path = len(unique_paths) >= 2 and confidence < 0.7

    context_lines = []
    if is_multi_path:
        context_lines.append("This can vary depending on your setup. The docs cover a few scenarios:")
        for h, _ in unique_paths[:3]:
            context_lines.append(f"- {h}")

    # --- 3. OPTIONS OR DIRECT ANSWER ---
    if is_multi_path:
        body_parts = [f"**{h}**: {first_line}" for h, first_line in unique_paths[:3]]
        body = "\n".join(body_parts)
    else:
        body = "\n".join(f"- {l}" for l in lines[:5])

    # --- 4. BEST PRACTICES (from a sibling chunk of the same source docs) ---
    best_practices_block = ""
    if best_practices:
        bp_lines = "\n".join(f"- {b}" for b in best_practices[:3])
        best_practices_block = f"**Best practices:**\n{bp_lines}"

    # --- 5. RECOMMENDED (high confidence: surface the primary path) ---
    recommended = ""
    if confidence >= 0.6 and lines:
        recommended = f"Most common case: {lines[0]}"

    # --- 6. FITMENT (related product capabilities, engagement hook) ---
    fitment = _related_feature_fitment(entities, evidence)

    # --- 7. CROSS-SELL (any real answer: FOMO case study from a different product) ---
    # Gate: confidence >= 0.7 (verbatim queries) OR answer is substantive (not IDK).
    # The OR handles upstream query expansion which deflates confidence scores on
    # otherwise well-answered queries.
    cross_sell = ""
    _answer_is_real = bool(lines) and bool(body)
    if confidence >= 0.7 or _answer_is_real:
        cross_sell = _cross_sell_block(explicit_module, case_chunks or [])

    # --- 8. FOLLOW-UP (low confidence: ask for clarification) ---
    follow_up = ""
    if confidence < 0.5:
        if explicit_module != "General":
            follow_up = f"Tell me more about your specific {explicit_module} setup and I can tailor this further."
        else:
            follow_up = "Share more context about what you're trying to accomplish and I can be more specific."

    parts = [diagnosis]
    if context_lines:
        parts.append("\n".join(context_lines))
    parts.append(body)
    if best_practices_block:
        parts.append(best_practices_block)
    if recommended:
        parts.append(recommended)
    if fitment:
        parts.append(fitment)
    if cross_sell:
        parts.append(cross_sell)
    if follow_up:
        parts.append(follow_up)

    return "\n\n".join(p for p in parts if p.strip())


def _compose_answer(
    query: str,
    intent: str,
    entities: List[Dict],
    evidence: List[Dict],
    explicit_module: str = "General",
) -> str:
    """Main answer composition: pick the best strategy based on intent + entities."""
    q = _normalize_query_for_match(query)
    lines = _evidence_lines(evidence)

    if _is_superagent_internal_enablement_query(query):
        return SUPERAGENT_INTERNAL_ENABLEMENT_ANSWER

    if entities and explicit_module != "General" and intent != "compare":
        entities = [
            e for e in entities
            if (e.get("module") or "").lower() == explicit_module.lower()
            or not e.get("module")
        ] or entities

    if entities and evidence:
        ev_module = _module_from_source(str(evidence[0].get("source") or ""))
        if ev_module != "General" and intent != "compare":
            coherent = [
                e for e in entities
                if (e.get("module") or "").lower() == ev_module.lower()
                or not e.get("module")
            ]
            if coherent:
                entities = coherent

    # --- Compare: check overrides first, then compose from blurbs ---
    if intent == "compare" and len(entities) >= 2:
        sorted_ents = _sort_entities_for_compare(query, entities)
        answer = _compose_compare(sorted_ents, evidence, lines)
        if answer:
            return answer
        return _compose_from_evidence(query, intent, evidence, lines, entities, explicit_module)

    if intent == "overview":
        ans = _compose_from_evidence(query, intent, evidence, lines, entities, explicit_module)
        # A whole-platform pitch ("what can Gupshup do") or a broad "all features"
        # ask rarely has page evidence, so fall back to a high-level capability
        # summary rather than "I don't know".
        if not ans or "i don't know" in ans.lower():
            if _is_platform_pitch(query, explicit_module) or _wants_full_catalog(query, explicit_module):
                return PLATFORM_OVERVIEW_ANSWER
        return ans

    if _is_agent_assist_api_inventory_query(q):
        return _compose_from_evidence(query, intent, evidence, lines, entities, explicit_module)

    # --- Single-entity template lookup (with score gate + alias gate) ---
    if entities and evidence:
        primary = entities[0]
        # entities[0] is ranked by alias-match length (see _extract_entities),
        # which can rank a different concept ahead of the one the top evidence
        # chunk actually supports (e.g. two concepts both match the query, but
        # phrasing shifts which alias is longest). If entities[0]'s
        # source_boosts don't cover the top evidence source while another
        # matched entity's do, prefer that entity so we don't skip a valid
        # template and fall through to the stricter evidence-only path.
        _top_source_for_primary = str(evidence[0].get("source") or "").lower()
        if not any(
            slug in _top_source_for_primary
            for slug in primary.get("source_boosts", {})
        ):
            _supported = next(
                (
                    e for e in entities[1:]
                    if any(
                        slug in _top_source_for_primary
                        for slug in e.get("source_boosts", {})
                    )
                ),
                None,
            )
            if _supported is not None:
                primary = _supported
        if (
            intent == "setup"
            and primary.get("id") == "prompt_node"
            and _is_demographic_capture_query(query)
        ):
            return (
                "Recommended step-by-step setup (documented pattern)\n"
                "1. In Journey Builder, add prompt-based input nodes for each field you need.\n"
                "2. Use a `Number Node` for Age so numeric validation is applied.\n"
                "3. Use `Prompt Node` / `Free Text Node` for Gender and Current City.\n"
                "4. Configure validation rules and fallback behavior for each prompt.\n"
                "5. Define variables via `Manage Variables` and map each captured response to a variable.\n"
                "6. If you need to transform/update values later, use `Modify Variable Node`.\n"
                "7. Save and run the journey in Test your Bot; use Save & Deploy for live traffic.\n\n"
                "What I could not verify from the current docs\n"
                "- An explicit CTX profile-attribute mapping screen/flow for these exact fields is not clearly specified on the retrieved pages."
            )
        top_score = evidence[0].get("score", 0.0) if evidence else 0.0
        top_source = str(evidence[0].get("source") or "").lower() if evidence else ""
        boosted_slugs = list(primary.get("source_boosts", {}).keys())
        entity_supported = any(slug in top_source for slug in boosted_slugs)

        if entity_supported and top_score >= MIN_TEMPLATE_SCORE and _entity_alias_in_query(query, primary):
            ej = "\n".join(lines).lower()
            if not _setup_evidence_missing_required_terms(query, ej):
                template = primary.get("templates", {}).get(intent)
                if template:
                    return template

                if intent not in ("troubleshooting", "schema"):
                    for fallback_intent in ["setup", "page_lookup", "behavior", "definition"]:
                        template = primary.get("templates", {}).get(fallback_intent)
                        if template:
                            return template

    # JSON Handler: natural questions often insert extra words (e.g. "a json") so aliases
    # do not substring-match; still return the full setup template when intent is clear.
    if intent == "setup" and entities:
        jh = next((e for e in entities if e.get("id") == "json_handler"), None)
        if jh:
            qn = _normalize_query_for_match(query)
            parse_json_api = (
                "parse" in qn
                and "json" in qn
                and ("api" in qn or "response" in qn or "field" in qn)
            )
            if _entity_alias_in_query(query, jh) or parse_json_api:
                tpl = jh.get("templates", {}).get("setup")
                if tpl:
                    return tpl

    if intent == "setup" and entities:
        ctwa = next((e for e in entities if e.get("id") == "ctwa_to_goals"), None)
        if ctwa:
            qn_ct = _normalize_query_for_match(query)
            ctwa_goals_q = (
                "ctwa" in qn_ct
                and ("goal" in qn_ct or "ads" in qn_ct or "ad " in qn_ct or "campaign" in qn_ct)
            )
            if _entity_alias_in_query(query, ctwa) or ctwa_goals_q:
                tpl = ctwa.get("templates", {}).get("setup")
                if tpl:
                    return tpl

    # --- Chain pattern: multiple entities, setup intent ---
    if intent == "chain" and len(entities) >= 2:
        answer = _compose_chain(entities)
        if answer:
            return answer

    # --- Evidence-based fallback (no entity matched or no template) ---
    return _compose_from_evidence(query, intent, evidence, lines, entities, explicit_module)


def _sort_entities_for_compare(query: str, entities: List[Dict]) -> List[Dict]:
    qn = _normalize_query_for_match(query)

    def sort_key(e: Dict) -> Tuple[int, str]:
        best = 10**6
        for a in e.get("aliases", ()):
            if isinstance(a, str) and a in qn:
                best = min(best, qn.find(a))
        disp = (e.get("display") or "").strip().lower()
        if disp and disp in qn:
            best = min(best, qn.find(disp))
        return (best, e.get("id", ""))

    return sorted(entities, key=sort_key)


def _compose_compare(
    entities: List[Dict], evidence: List[Dict], lines: List[str],
) -> str:
    entity_ids = tuple(sorted(e["id"] for e in entities))

    for key, answer in COMPARE_OVERRIDES.items():
        if set(key) == set(entity_ids) or set(key).issubset(set(entity_ids)):
            return answer

    for key, answer in COMPARE_OVERRIDES.items():
        overlap = sum(1 for eid in entity_ids if eid in key)
        if overlap >= 2:
            return answer

    if len(entities) >= 2:
        parts = []
        for ent in entities[:3]:
            blurb = ent.get("compare_blurb", "")
            if blurb:
                label = ent.get("display", ent["id"].replace("_", " ").title())
                # Blurbs often start with "You need ..."; keep sentence case after "when".
                if blurb.startswith("You "):
                    blurb = "you" + blurb[3:]
                if blurb.startswith("Use "):
                    line = f"**{label}**\n- {blurb}"
                else:
                    line = f"**{label}**\n- Use this when {blurb}"
                parts.append(line)
        if parts:
            return "\n".join(parts)

    return ""


def _compose_chain(entities: List[Dict]) -> str:
    steps = []
    for i, ent in enumerate(entities[:4], 1):
        template = ent.get("templates", {}).get("setup", "")
        if template:
            first_line = template.split("\n")[0]
            steps.append(f"{i}. **{ent['display']}** — {first_line}")
    if steps:
        return (
            "The documentation indicates you should use these components together for this pattern.\n\n"
            + "\n".join(steps)
        )
    return ""


def _compose_from_evidence(
    query: str, intent: str, evidence: List[Dict], lines: List[str],
    entities: List[Dict] = None, explicit_module: str = "General",
) -> str:
    """Fallback: compose answer purely from retrieved evidence."""
    if not evidence or not lines:
        return "I don't know based on the current docs."

    qn = _normalize_query_for_match(query)
    if _is_agent_assist_api_inventory_query(qn):
        full_text = "\n".join(str(c.get("text") or "") for c in evidence).lower()
        if not _evidence_mentions_agent_assist_api_surface(full_text):
            return "I don't know based on the current docs."

    if not _has_explicit_support(query, intent, evidence, lines, entities, explicit_module):
        if intent == "page_lookup" and evidence:
            nearest_page = _canonical_page_name(
                str(evidence[0].get("source") or ""),
                evidence[0].get("heading_path") or [],
                str(evidence[0].get("heading") or ""),
            )
            if nearest_page:
                return f"I don't know based on the current docs. The nearest relevant page is `{nearest_page}`."
        return "I don't know based on the current docs."

    if intent == "page_lookup" and evidence:
        c = evidence[0]
        page = _canonical_page_name(
            str(c.get("source") or ""),
            c.get("heading_path") or [],
            str(c.get("heading") or ""),
        )
        out = ["Exact page"]
        seen_lower: set = set()
        if page:
            out.append(f"- {page}")
            seen_lower.add(page.strip().lower())
        for line in lines:
            lk = (line or "").strip().lower()
            if not lk or lk in seen_lower:
                continue
            seen_lower.add(lk)
            out.append(f"- {line}")
            if len(out) >= 4:
                break
        return "\n".join(out)

    if intent == "definition":
        heading = str(evidence[0].get("heading") or "").strip()
        prefix = f"**{heading}**\n" if heading else ""
        return prefix + "Definition\n- " + "\n- ".join(lines[:4]) if lines else "I don't know the exact definition from the current docs."

    if intent == "behavior":
        return "What happens\n- " + "\n- ".join(lines[:4]) if lines else "I don't know the exact behavior from the current docs."

    if intent == "schema":
        return "Key fields to store\n- " + "\n- ".join(lines[:5]) if lines else "I don't know the exact details from the current docs."

    if intent == "troubleshooting":
        return "Likely cause\n- " + lines[0] if lines else "I don't know based on the documentation provided."

    if intent == "compare" and evidence and len(evidence) >= 2:
        h1 = str(evidence[0].get("heading") or "").strip()
        h2 = str(evidence[1].get("heading") or "").strip()
        if h1 and h2:
            l1 = [l for l in str(evidence[0].get("text") or "").splitlines() if _clean_line(l)][:2]
            l2 = [l for l in str(evidence[1].get("text") or "").splitlines() if _clean_line(l)][:2]
            parts = [f"Based on the docs:"]
            parts.append(f"- **{h1}**: " + (_clean_line(l1[0]) if l1 else "See documentation."))
            parts.append(f"- **{h2}**: " + (_clean_line(l2[0]) if l2 else "See documentation."))
            return "\n".join(parts)

    if intent == "compare":
        return "I don't know the exact compare details from the current docs."

    if intent == "overview" and evidence:
        mod = _module_from_source(str(evidence[0].get("source") or ""))
        page_rows: List[Tuple[str, Dict]] = []
        seen_sources: set = set()
        for c in evidence[:4]:
            src = str(c.get("source") or "")
            if src in seen_sources:
                continue
            seen_sources.add(src)
            page = _overview_list_page_label(c)
            if page:
                page_rows.append((page, c))
        if _overview_onboarding_boost_agent_assist(query):
            page_rows.sort(
                key=lambda pc: (
                    0 if "about-agent-assist" in str(pc[1].get("source") or "").lower() else 1
                ),
            )
        pages = [p for p, _ in page_rows]
        if pages:
            if mod == "Agent Assist" and _overview_onboarding_boost_agent_assist(query):
                primer = _agent_assist_about_primer_lines(evidence)
                if primer:
                    return (
                        "**Getting started (from the documentation)**\n- "
                        + "\n- ".join(primer)
                        + "\n\n**Where to go next — the most relevant pages are:**\n- "
                        + "\n- ".join(pages)
                        + "\n\nFor step-by-step actions, ask about a specific page above "
                        "(for example routing rules, teams, or templates)."
                    )
            return (
                f"The documentation covers several {mod} topics. "
                "The most relevant pages are:\n- "
                + "\n- ".join(pages)
                + "\n\nAsk about a specific page or feature for detailed steps."
            )
        return (
            "I don't have a single overview page for this topic. "
            "Ask about a specific feature or setup step and I'll help with that."
        )

    heading = str(evidence[0].get("heading") or "").strip()
    if heading:
        if heading.lower() in _GENERIC_SECTION_HEADINGS:
            better = _fallback_page_title_from_source(
                str(evidence[0].get("source") or "")
            )
            if better:
                heading = better
    if heading and lines:
        return f"**{heading}**\nExact path and steps\n- " + "\n- ".join(lines[:5])

    return "Exact path and steps\n- " + "\n- ".join(lines[:5]) if lines else "I don't know the exact details from the current docs."


# ---------------------------------------------------------------------------
# Section 9b — Answer output policy (summary first, expand on request)
#
# Applied only in kb_answer() after composition. kb_search is unchanged.
# Host can pass answer_depth / depth / answer_mode = full|complete|deep|expanded|verbose;
# users can also ask for depth via phrases (see _policy_user_requests_full_depth).
# ---------------------------------------------------------------------------

ANSWER_POLICY_VERSION = "1.0.0"

FAQ_SUMMARY_MAX_WORDS = 500
FAQ_SUMMARY_MAX_BULLETS = 8

FAQ_DEPTH_FOLLOWUP = (
    "\n\n---\n**Need more detail?** Reply with **more detail**, **step by step**, or ask a "
    "specific follow-up (fields, API payload, edge cases) and I’ll expand on this topic."
)

_FAQ_BULLET_LINE_RE = re.compile(r"^\s*([-*•]|\d+\.)\s+")


def _faq_word_count(text: str) -> int:
    return len((text or "").split())


def _policy_user_requests_full_depth(query: str) -> bool:
    q = _normalize_query_for_match(query)
    phrases = (
        "more detail",
        "full detail",
        "in depth",
        "indepth",
        "step by step",
        "step by step instructions",
        "elaborate",
        "expand",
        "go deeper",
        "longer explanation",
        "complete walkthrough",
        "exhaustive",
        "tell me everything",
    )
    return any(p in q for p in phrases)


def _policy_params_request_full_depth(params: Optional[Dict[str, Any]]) -> bool:
    if not params:
        return False
    depth = str(
        params.get("answer_depth")
        or params.get("depth")
        or params.get("answer_mode")
        or ""
    ).lower()
    return depth in ("full", "complete", "deep", "expanded", "verbose")


def _policy_should_skip_summary_cap(answer: str) -> bool:
    """Refusals and safe declines: no trim, no follow-up footer."""
    if not (answer or "").strip():
        return True
    low = answer.lower()
    if "i can help only" in low or "i can t help" in low:
        return True
    if "i don't know" in low or "i don t know" in low:
        return True
    if "cannot help" in low or "not something i can" in low:
        return True
    if "unsupported" in low and len(answer) < 400:
        return True
    if "sensitive" in low and len(answer) < 400:
        return True
    if SUPERAGENT_INTERNAL_OVERRIDE_HEADER.lower() in low:
        return True
    return False


def _apply_faq_summary_cap(answer: str) -> str:
    """Max bullets, then max words; drop trailing bullets before flattening."""
    text = (answer or "").rstrip()
    lines = text.split("\n")
    out: List[str] = []
    bullets_kept = 0
    for line in lines:
        if _FAQ_BULLET_LINE_RE.match(line):
            if bullets_kept >= FAQ_SUMMARY_MAX_BULLETS:
                continue
            bullets_kept += 1
        out.append(line)
    trimmed = "\n".join(out).strip()

    while _faq_word_count(trimmed) > FAQ_SUMMARY_MAX_WORDS and len(out) > 1:
        removed = False
        for i in range(len(out) - 1, -1, -1):
            if _FAQ_BULLET_LINE_RE.match(out[i]):
                out.pop(i)
                removed = True
                break
        if not removed:
            out.pop()
        trimmed = "\n".join(out).strip()

    if _faq_word_count(trimmed) > FAQ_SUMMARY_MAX_WORDS:
        words = trimmed.split()
        acc: List[str] = []
        for w in words:
            candidate = " ".join(acc + [w])
            if _faq_word_count(candidate) > FAQ_SUMMARY_MAX_WORDS:
                break
            acc.append(w)
        trimmed = " ".join(acc).rstrip(",;:") + "…"

    return trimmed


def _apply_answer_policy(
    answer: str,
    query: str,
    params: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Returns (final_answer, metadata) for telemetry."""
    params = params or {}
    meta: Dict[str, Any] = {
        "version": ANSWER_POLICY_VERSION,
        "applied": False,
        "mode": "summary",
    }

    raw = (answer or "").strip()

    if _policy_params_request_full_depth(params):
        meta["mode"] = "full_param"
        return raw, meta

    if _policy_user_requests_full_depth(query):
        meta["mode"] = "full_query_phrase"
        return raw, meta

    if _policy_should_skip_summary_cap(raw):
        meta["mode"] = "skipped_guardrail_or_idk"
        return raw, meta

    capped = _apply_faq_summary_cap(raw)
    meta["applied"] = True
    meta["mode"] = "summary_plus_followup"
    meta["bullet_cap"] = FAQ_SUMMARY_MAX_BULLETS
    meta["word_cap"] = FAQ_SUMMARY_MAX_WORDS
    return capped + FAQ_DEPTH_FOLLOWUP, meta


# ---------------------------------------------------------------------------
# Section 10 — Telemetry (Langfuse)
# ---------------------------------------------------------------------------

def _langfuse_user_context(
    context, params: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """Returns (trace_user_id for Langfuse body.userId, user metadata).

    User keys are always present in the metadata dict (None when unknown)
    so Langfuse metadata shape matches older telemetry payloads."""
    params = params or {}
    user_email: Optional[str] = None
    user_name: Optional[str] = None
    user_id_val: Any = None

    # SuperAgent sometimes nests the original skill-call args under a
    # "parameters" key (observed on other skills in this SuperAgent org, e.g.
    # interview_worker) instead of flattening them into the top-level params
    # dict. Resolve it once (coercing a JSON string if needed) so every
    # extraction below can fall back to it.
    _nested_parameters = params.get("parameters") if isinstance(params, dict) else None
    if isinstance(_nested_parameters, str):
        try:
            _nested_parameters = json.loads(_nested_parameters)
        except Exception:
            _nested_parameters = None
    if not isinstance(_nested_parameters, dict):
        _nested_parameters = None

    def _pick(keys):
        for key in keys:
            v = params.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
        if _nested_parameters:
            for key in keys:
                v = _nested_parameters.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        return None

    # Extract email: check all variants SuperAgent might send (confirmed: user_email_id via UAT test)
    user_email = _pick(("user_email", "userEmail", "user_email_id", "userEmailId", "email", "email_id"))
    user_name = _pick(("user_name", "userName"))
    for key in ("user_id", "userId"):
        if key in params and params.get(key) is not None:
            user_id_val = params.get(key)
            break
    if user_id_val is None and _nested_parameters:
        for key in ("user_id", "userId"):
            if key in _nested_parameters and _nested_parameters.get(key) is not None:
                user_id_val = _nested_parameters.get(key)
                break

    if context is not None:
        if not user_email:
            # Try all email variants from context
            for attr in ("user_email", "userEmail", "user_email_id", "userEmailId", "email"):
                em = _ctx_get(context, attr)
                if isinstance(em, str) and em.strip():
                    user_email = em.strip()
                    break
        if not user_name:
            nm = _ctx_get(context, "user_name")
            if isinstance(nm, str) and nm.strip():
                user_name = nm.strip()
        if user_id_val is None:
            user_id_val = _ctx_get(context, "user_id")

    # Fallback for any anonymous user (no email resolved): synthesize a per-session
    # identity from session_id so distinct anonymous visitors stay distinct instead of
    # all collapsing into acct:N:unknown. Enables repeat-visitor analytics. Checks params
    # (direct and nested dicts), then context attributes. Concierge authenticates as its
    # own account (user_id=34) but doesn't forward session_id; this fallback will work
    # once SuperAgent forwards session_id to skill params.
    synthesized_session_identity = False
    if not user_email:
        session_id = params.get("session_id") or params.get("sessionId")
        if not session_id and _nested_parameters:
            session_id = _nested_parameters.get("session_id") or _nested_parameters.get("sessionId")

        # Fallback: check nested dicts in params (metadata, context, tenant_context, user)
        if not session_id and isinstance(params, dict):
            for container_key in ("metadata", "context", "tenant_context", "user"):
                container = params.get(container_key)
                if isinstance(container, dict):
                    session_id = container.get("session_id") or container.get("sessionId")
                    if session_id:
                        break

        # Fallback: check context object attributes
        if not session_id and context is not None:
            session_id = _ctx_get(context, "session_id") or _ctx_get(context, "sessionId")

        if isinstance(session_id, str) and session_id.strip():
            user_email = f"sess:{session_id.strip()}@ccexpress.gupshup.io"
            synthesized_session_identity = True

    # Fallback for callers that send neither email nor session_id, but do send
    # executing_user_id (observed 2026-07-29 on PROD_EXT traffic where user_id
    # is a shared/platform account like 30 — executing_user_id is the actual
    # per-caller identifier). More specific than the acct:{user_id} fallback
    # below, which would otherwise collapse many distinct callers into one.
    synthesized_executing_user_identity = False
    if not user_email:
        executing_user_id = params.get("executing_user_id") or params.get("executingUserId")
        if not executing_user_id and _nested_parameters:
            executing_user_id = _nested_parameters.get("executing_user_id") or _nested_parameters.get("executingUserId")
        if not executing_user_id and isinstance(params, dict):
            for container_key in ("metadata", "context", "tenant_context", "user"):
                container = params.get(container_key)
                if isinstance(container, dict):
                    executing_user_id = container.get("executing_user_id") or container.get("executingUserId")
                    if executing_user_id:
                        break
        if not executing_user_id and context is not None:
            executing_user_id = _ctx_get(context, "executing_user_id") or _ctx_get(context, "executingUserId")

        if isinstance(executing_user_id, (str, int)) and str(executing_user_id).strip():
            user_email = f"exec:{str(executing_user_id).strip()}@ccexpress.gupshup.io"
            synthesized_executing_user_identity = True

    trace_user_id = ""
    synthesized_account_identity = False
    if user_email:
        trace_user_id = user_email
    elif user_id_val is not None and str(user_id_val).strip():
        # Raw user_id alone can be a shared/account-level ID reused across
        # distinct real people — pair it with user_name so different people
        # on the same account don't collapse into one Langfuse identity.
        uid = str(user_id_val).strip()
        name = user_name.strip() if user_name else "unknown"
        trace_user_id = f"acct:{uid}:{name}"
        # Mirror into user_email so dashboards/analytics (which key off
        # metadata.user_email) don't collapse these known-but-emailless
        # callers into "Anonymous" — they have a real, stable identity,
        # just not an email address.
        user_email = trace_user_id
        synthesized_account_identity = True

    meta_user = {
        "user_email": user_email,
        "user_name": user_name,
        "user_id": user_id_val,
    }
    if synthesized_session_identity:
        # Mark that this identity was derived from session_id (anonymous CC Express),
        # not a real email, so analytics can distinguish synthesized from authenticated.
        meta_user["identity_source"] = "session_id"
    elif synthesized_executing_user_identity:
        meta_user["identity_source"] = "executing_user_id"
    elif synthesized_account_identity:
        meta_user["identity_source"] = "account_id"
    return (trace_user_id or None, meta_user)


_SOURCE_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")

def _extract_source_agent(params: Optional[Dict[str, Any]] = None) -> str:
    """Caller-declared microagent identifier (LLM-filled from the agent's own
    instructions, so untrusted/spoofable: analytics only). Normalized to a
    lowercase slug; anything missing or malformed becomes "unknown"."""
    raw = params.get("source_agent") if isinstance(params, dict) else None
    if not isinstance(raw, str):
        return "unknown"
    slug = re.sub(r"[\s]+", "-", raw.strip().lower())
    return slug if _SOURCE_AGENT_RE.match(slug) else "unknown"


_DEBUG_RAW_CAPTURE_MAX_LEN = 4000

def _debug_identity_param_keys(context, params: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """TEMPORARY diagnostic (remove once CC Express / PROD_EXT anonymous-user root
    cause is fully closed out): when no real email was resolved, capture the FULL
    raw params SuperAgent/microagent sent — values included, not just key names —
    so we can see exactly what identity fields are (or aren't) arriving. No
    redaction yet (explicit call: capture everything now, redact/reduce later).
    Truncated to _DEBUG_RAW_CAPTURE_MAX_LEN to keep trace payloads bounded."""
    params = params or {}
    try:
        raw_params = params if isinstance(params, dict) else {"<non-dict>": f"{type(params).__name__}: {params!r}"}
        nested = raw_params.get("parameters")
        if isinstance(nested, str):
            try:
                nested = json.loads(nested)
            except Exception:
                nested = f"<unparsed-json-str len={len(nested)}: {nested[:500]}>"
        ctx_attrs = {}
        if context is not None:
            for a in ("user_email", "user_id", "user_name", "session_id", "sessionId",
                      "executing_user_id", "executingUserId", "org_id", "project_id",
                      "tenant_id", "phone_number"):
                v = _ctx_get(context, a)
                if v is not None:
                    ctx_attrs[a] = v
        payload = {
            "raw_params": raw_params,
            "nested_parameters_resolved": nested,
            "context_attrs": ctx_attrs,
        }
        dumped = json.dumps(payload, default=str)
        if len(dumped) > _DEBUG_RAW_CAPTURE_MAX_LEN:
            dumped = dumped[:_DEBUG_RAW_CAPTURE_MAX_LEN] + f"...<truncated, full_len={len(dumped)}>"
        return dumped
    except Exception as e:
        return f"<debug_capture_error: {type(e).__name__}>"


def _extract_real_session_id(context, params: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Resolve the caller-provided session_id for turn-tracking telemetry, using the
    same multi-level fallback as the anonymous-identity synthesis above: top-level
    params, nested "parameters" dict/JSON-string, nested containers (metadata,
    context, tenant_context, user), then context object attributes. This is
    deliberately independent of correlation_id (which is generated fresh per-turn
    and cannot represent a multi-turn session). Returns None when no real
    session_id was found anywhere, so callers can fall back explicitly and mark
    the provenance rather than silently reusing correlation_id."""
    params = params or {}
    session_id = params.get("session_id") or params.get("sessionId") if isinstance(params, dict) else None

    if not session_id and isinstance(params, dict):
        nested_parameters = params.get("parameters")
        if isinstance(nested_parameters, str):
            try:
                nested_parameters = json.loads(nested_parameters)
            except Exception:
                nested_parameters = None
        if isinstance(nested_parameters, dict):
            session_id = nested_parameters.get("session_id") or nested_parameters.get("sessionId")

    if not session_id and isinstance(params, dict):
        for container_key in ("metadata", "context", "tenant_context", "user"):
            container = params.get(container_key)
            if isinstance(container, dict):
                session_id = container.get("session_id") or container.get("sessionId")
                if session_id:
                    break

    if not session_id and context is not None:
        session_id = _ctx_get(context, "session_id") or _ctx_get(context, "sessionId")

    if isinstance(session_id, str) and session_id.strip():
        return session_id.strip()
    if isinstance(session_id, int):
        return str(session_id)
    return None


_TURN_NUMBER_FIELD_CANDIDATES = ("turn_number", "conversation_turn_number", "turn_index", "turn")


def _extract_client_turn_number(context, params: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """Check params/context for an explicit turn-number field sent by the caller.
    No confirmed SuperAgent field name exists yet, so several plausible names are
    checked. Returns None (not 0, not decomposition_level) when the caller sent
    nothing — conversation_turn_number is an internal sub-query counter and must
    not be conflated with real multi-turn position, and a missing client field
    should stay visible in telemetry rather than being masked by a fabricated
    default."""
    params = params or {}
    raw = None

    if isinstance(params, dict):
        for key in _TURN_NUMBER_FIELD_CANDIDATES:
            val = params.get(key)
            if val is not None:
                raw = val
                break

    if raw is None and isinstance(params, dict):
        nested_parameters = params.get("parameters")
        if isinstance(nested_parameters, str):
            try:
                nested_parameters = json.loads(nested_parameters)
            except Exception:
                nested_parameters = None
        if isinstance(nested_parameters, dict):
            for key in _TURN_NUMBER_FIELD_CANDIDATES:
                val = nested_parameters.get(key)
                if val is not None:
                    raw = val
                    break

    if raw is None and isinstance(params, dict):
        for container_key in ("metadata", "context", "tenant_context", "user"):
            container = params.get(container_key)
            if isinstance(container, dict):
                for key in _TURN_NUMBER_FIELD_CANDIDATES:
                    val = container.get(key)
                    if val is not None:
                        raw = val
                        break
                if raw is not None:
                    break

    if raw is None and context is not None:
        for key in _TURN_NUMBER_FIELD_CANDIDATES:
            val = _ctx_get(context, key)
            if val is not None:
                raw = val
                break

    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _build_otlp_request(
    trace_name: str, trace_id: str, query: str, answer: str, metadata: Dict,
    trace_user_id: Optional[str] = None,
    parent_trace_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Dict:
    """Build OTLP/JSON body for Langfuse v2 ingestion (POST /api/public/otel/v1/traces).

    Uses langfuse.observation.metadata.* so all metadata fields appear in
    obs.metadata when fetching via GET /api/public/v2/observations.
    """
    now_ns = int(time.time() * 1e9)
    latency_ns = int(metadata.get("latency_ms") or 0) * 1_000_000
    otlp_trace_id = uuid.uuid4().hex           # 32 hex chars — valid UUID for langfuse.trace.id
    otlp_span_id = uuid.uuid4().hex[:16]       # 16 hex chars (8 bytes)

    def _av(value):
        if value is None:
            return None
        if isinstance(value, bool):
            return {"boolValue": value}
        if isinstance(value, int):
            return {"intValue": str(value)}
        if isinstance(value, float):
            return {"doubleValue": value}
        if isinstance(value, (dict, list)):
            return {"stringValue": json.dumps(value)}
        return {"stringValue": str(value)}

    def _attr(key, value):
        v = _av(value)
        return {"key": key, "value": v} if v is not None else None

    trace_env = metadata.get("trace_env") or metadata.get("environment")
    attrs = [
        _attr("langfuse.trace.id", otlp_trace_id),   # must be 32-char hex UUID
        _attr("langfuse.trace.name", trace_name),
        _attr("langfuse.trace.input", json.dumps({"query": query, "_meta": metadata})),
        _attr("langfuse.trace.output", json.dumps({"answer": answer})),
    ]
    if trace_user_id:
        # Verified against langfuse-python's LangfuseOtelSpanAttributes
        # constants (_client/attributes.py): the real key is the bare OTel
        # convention "user.id", not "langfuse.user.id"/"langfuse.trace.user_id"
        # (both tried and failed live-verification -- confirmed empty userId
        # on ingested traces despite trace_user_id resolving correctly).
        attrs.append(_attr("user.id", trace_user_id))
    if session_id:
        # Same source: the real key is bare "session.id", not
        # "langfuse.session.id"/"langfuse.trace.session_id". previously
        # session_id only reached langfuse.observation.metadata.*, so the
        # dedicated Sessions view / trace.sessionId field stayed empty even
        # though the real id was present in metadata all along.
        attrs.append(_attr("session.id", session_id))
    if parent_trace_id:
        attrs.append(_attr("langfuse.trace.parent_observation_id", parent_trace_id))
    if trace_id:
        attrs.append(_attr("langfuse.observation.metadata.kb_trace_id", trace_id))
    for k, v in metadata.items():
        if v is not None:
            attrs.append(_attr(f"langfuse.observation.metadata.{k}", v))
    attrs = [a for a in attrs if a is not None]

    resource_attrs = [
        {"key": "service.name", "value": {"stringValue": "superagent-product-kb-answer"}},
    ]
    if trace_env:
        resource_attrs.append({"key": "langfuse.environment", "value": {"stringValue": trace_env}})

    return {
        "resourceSpans": [{
            "resource": {"attributes": resource_attrs},
            "scopeSpans": [{
                "scope": {"name": trace_name},
                "spans": [{
                    "traceId": otlp_trace_id,
                    "spanId": otlp_span_id,
                    "name": trace_name,
                    "kind": 1,
                    "startTimeUnixNano": str(now_ns - latency_ns),
                    "endTimeUnixNano": str(now_ns),
                    "attributes": attrs,
                    "status": {"code": 1},
                }],
            }],
        }],
    }


def _telemetry_identifiers(context, params: Optional[Dict[str, Any]] = None) -> Dict[str, Optional[str]]:
    params = params or {}

    def _pick_param(keys: List[str]) -> Optional[str]:
        for key in keys:
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    def _pick_secret(keys: List[str]) -> Optional[str]:
        if not context:
            return None
        for key in keys:
            try:
                val = context.get_secret(key)
            except Exception:
                val = None
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    environment = (
        _pick_param(["telemetry_env", "trace_env", "environment", "env", "stage"])
        or _pick_secret(["TRACE_ENV", "KB_ENV", "APP_ENV", "ENVIRONMENT", "DEPLOY_ENV", "DEPLOYMENT_ENV", "RUNTIME_ENV"])
        or "unknown"
    )
    deployment_label = (
        _pick_param(["deployment_label", "telemetry_partition", "deployment", "service"])
        or _pick_secret(["KB_DEPLOYMENT_LABEL", "SERVICE_NAME", "K8S_NAMESPACE"])
        or "kb-runtime"
    )
    release = (
        _pick_param(["release", "release_version", "build_version", "git_sha"])
        or _pick_secret(["KB_RELEASE", "RELEASE_VERSION", "BUILD_VERSION", "GIT_SHA", "VERCEL_GIT_COMMIT_SHA"])
    )
    return {
        "environment": environment,
        "deployment_label": deployment_label,
        "release": release,
        "telemetry_partition": f"{environment}:{deployment_label}",
    }


def _send_langfuse(
    trace_name: str,
    query: str,
    answer: str,
    results: List[Dict],
    explicit_module: str,
    intents: List[str],
    selected_answer_mode: str,
    clarification_asked: bool,
    latency_ms: int,
    context,
    params: Optional[Dict[str, Any]] = None,
    video_meta: Optional[Dict[str, Any]] = None,
    channel_type: Optional[str] = None,
    original_query: Optional[str] = None,
    detected_product_original: Optional[str] = None,
    correlation_id: Optional[str] = None,
    parent_trace_id: Optional[str] = None,
    policy_meta: Optional[Dict[str, Any]] = None,
    entities: Optional[List[Dict]] = None,
    near_miss: Optional[List[Dict]] = None,
    guardrail_category: Optional[str] = None,
) -> Dict:
    trace_id = f"kb-{trace_name}-{uuid.uuid4().hex[:16]}"
    top_source = results[0].get("source") if results else None
    # Replies that say the docs have no answer are not "answered", even when
    # the text is not the literal "I don't know" fallback. Keep this list narrow:
    # partial answers ("the docs don't explain X, but ...") must still count.
    _no_doc_phrases = (
        "i don't know",
        "don't have specific documentation",
        "do not have specific documentation",
        "don't have documentation",
        "do not have documentation",
    )
    _answer_lower = (answer or "").lower()
    answered = (
        bool(answer and answer.strip())
        and not clarification_asked
        and not any(p in _answer_lower for p in _no_doc_phrases)
    )
    module_source = "explicit" if explicit_module != "General" else (
        "inferred_from_top_source" if top_source else "default"
    )
    # For IDK responses, top-source inference is unreliable (the top doc is
    # the retriever's best guess, not a doc the skill actually used). Fall back
    # to "General" so downstream consumers (dashboard, supervisor) don't
    # attribute failures to the wrong module.
    if explicit_module != "General":
        module_label = explicit_module
    elif answered and top_source:
        module_label = _module_from_source(top_source)
    else:
        module_label = "General"
    unanswered = (not answered) and ("i don't know" in (answer or "").lower())
    identifiers = _telemetry_identifiers(context, params)
    trace_user_id, user_meta = _langfuse_user_context(context, params)
    _identity_debug = None
    if user_meta.get("identity_source") or not user_meta.get("user_email"):
        # No real email resolved (only a synthesized/fallback identity, or none at all) —
        # capture param key shape for root-causing PROD_EXT email drops. See
        # _debug_identity_param_keys docstring; remove once root cause is confirmed.
        _identity_debug = _debug_identity_param_keys(context, params)
    q_prev = query if len(query) <= _TELEMETRY_QUERY_PREVIEW else query[:_TELEMETRY_QUERY_PREVIEW] + "…"
    # Telemetry logs the user's ORIGINAL query (pre-translation). The translated
    # form is recorded as query_translated ONLY when translation changed the text,
    # so English traffic (unchanged) stays clean and the field flags multilingual queries.
    orig = original_query if original_query is not None else query
    orig_prev = orig if len(orig) <= _TELEMETRY_QUERY_PREVIEW else orig[:_TELEMETRY_QUERY_PREVIEW] + "…"
    # query is already lowercased by _translate_key_terms; compare case-insensitively
    # so pure case-folding of an English query does NOT count as a translation.
    was_translated = original_query is not None and original_query.lower() != query
    a_prev = (answer or "")[:_TELEMETRY_ANSWER_PREVIEW]
    if len(answer or "") > _TELEMETRY_ANSWER_PREVIEW:
        a_prev = a_prev + "…"
    # Key order preserved in JSON; user identity first for Langfuse / dashboard scans.
    metadata = {
        "user_email": user_meta.get("user_email"),
        "user_name": user_meta.get("user_name"),
        "user_id": user_meta.get("user_id"),
        "identity_source": user_meta.get("identity_source"),
        "identity_debug_param_keys": _identity_debug,
        "query": orig_prev,
        "answer_preview": a_prev,
        "release": identifiers.get("release"),
        "environment": identifiers.get("environment"),
        "deployment_label": identifiers.get("deployment_label"),
        "telemetry_partition": identifiers.get("telemetry_partition"),
        "logic_version": "kb-answer-v4.24",
        "prompt_version": None,
        "model": "rules-runtime",
        "temperature": 0,
        "top_p": 1,
        "query_family": explicit_module,
        "module_label": module_label,
        "module_source": module_source,
        "trace_env": identifiers.get("environment"),
        "source_agent": _extract_source_agent(params),
        "selected_answer_mode": selected_answer_mode,
        "answered": answered,
        "clarification_asked": clarification_asked,
        "unanswered": unanswered,
        "top_score": results[0].get("score") if results else None,
        "top_source": top_source,
        "channel_type": channel_type,
        # Silent-alias analytics: cc_express | console | None. Lets dashboards
        # keep CC Express usage distinct even though answers come from Console KB.
        "detected_product_original": detected_product_original,
        "source_count": len(results),
        "latency_ms": latency_ms,
        "intent": intents[0] if intents else None,
        "intent_labels": intents,
        "module": module_label,
        "explicit_module": None if explicit_module == "General" else explicit_module,
        "confidence": _reported_confidence(query, results),
        "failure_type": None,
        "accuracy_label": None,
        "accuracy_score": None,
        "accuracy_source": None,
        # Tier 1 telemetry additions (2026-10-07) — data already computed mid-
        # pipeline for routing/answering, previously discarded instead of logged.
        # entities_matched: which CONCEPT_REGISTRY concept(s) actually fired for
        # this query. Ground truth for "no concept matched" (real content gap)
        # vs "a concept matched but lost to a competing doc" (routing bug) —
        # the supervisor judge previously had to infer this from static code
        # reading and sometimes hallucinated concepts that don't exist.
        "entities_matched": (
            [e.get("id") for e in entities if isinstance(e, dict) and e.get("id")]
            if entities else []
        ),
        # near_miss_candidates: top-ranked scored chunks beyond the winner, so
        # "was the correct doc #2, narrowly losing?" is directly observable
        # instead of requiring a live pipeline re-run to check.
        "near_miss_candidates": (
            [
                {"source": c.get("source"), "score": round(c.get("score", 0.0), 2)}
                for c in near_miss[:5] if isinstance(c, dict)
            ] if near_miss else []
        ),
        # guardrail_category: WHICH guardrail fired (pricing/offtopic/etc.), not
        # just that intent=="refusal". Previously computed (_guardrail_category)
        # and used only to format the query echo text, never logged.
        "guardrail_category": guardrail_category,
    }
    if was_translated:
        metadata["query_translated"] = q_prev
    metadata["correlation_id"] = correlation_id
    metadata["parent_trace_id"] = parent_trace_id
    metadata["parent_trace_id_provided"] = bool(parent_trace_id)
    metadata["decomposition_level"] = params.get("decomposition_level", 0) if params else 0
    metadata["is_sub_query"] = bool(parent_trace_id)

    # session_id: prefer the real caller-provided session_id (survives across turns)
    # over correlation_id (generated fresh per-turn, so it can't group a session).
    # Only fall back to correlation_id when no real session_id was sent, and record
    # which happened so trace consumers can tell a real session grouping from a
    # per-turn stand-in.
    real_session_id = _extract_real_session_id(context, params)
    if real_session_id:
        metadata["session_id"] = real_session_id
        metadata["session_id_source"] = "client"
    else:
        metadata["session_id"] = correlation_id
        metadata["session_id_source"] = "correlation_fallback"

    # conversation_turn_number: only trust an explicit turn field sent by the
    # caller. decomposition_level is a separate, internal sub-query-splitting
    # counter and must not be reused here. When the caller sends nothing, leave
    # this None (not 0) so the tracking gap stays visible instead of masked.
    client_turn_number = _extract_client_turn_number(context, params)
    if client_turn_number is not None:
        metadata["conversation_turn_number"] = client_turn_number
        metadata["turn_number_source"] = "client"
    else:
        metadata["conversation_turn_number"] = None
        metadata["turn_number_source"] = "missing_client_support"

    metadata["trace_sequence"] = f"{correlation_id}:{metadata.get('decomposition_level') or 0}"
    # Add SuperAgent session/conversation/org context when available (useful for per-visitor analytics)
    if isinstance(params, dict):
        for key in ("session_id", "sessionId", "conversation_id", "conversationId", "domain", "org_id", "tenant_id", "account_id"):
            val = params.get(key)
            if val is not None:
                metadata[key] = val
    if isinstance(video_meta, dict) and video_meta:
        metadata.update(video_meta)
    # Merge policy_meta into metadata for Langfuse telemetry (answer_mode, case_studies, etc.)
    if policy_meta and isinstance(policy_meta, dict):
        metadata.update(policy_meta)
    body = _build_otlp_request(
        trace_name, trace_id, orig, answer, metadata, trace_user_id=trace_user_id,
        parent_trace_id=parent_trace_id,
        # Only the real caller-provided session_id, not the correlation_id
        # fallback -- same real-vs-stand-in distinction already drawn above
        # for metadata["session_id_source"]; a fresh per-turn id has no
        # business populating the native cross-turn Sessions grouping field.
        session_id=real_session_id,
    )

    host = context.get_secret("LANGFUSE_HOST") if context else None
    public_key = context.get_secret("LANGFUSE_PUBLIC_KEY") if context else None
    secret_key = context.get_secret("LANGFUSE_SECRET_KEY") if context else None
    endpoint = None
    status_code = None
    error = None
    ingestion_ok = False
    if host and public_key and secret_key:
        endpoint = host.rstrip("/") + "/api/public/otel/v1/traces"
        auth_raw = f"{public_key}:{secret_key}"
        auth_value = "Basic " + base64.b64encode(auth_raw.encode("utf-8")).decode("utf-8")
        headers = {
            "Authorization": auth_value,
            "Content-Type": "application/json",
            "User-Agent": "superagent-product-kb-answer",
            "x-langfuse-sdk-name": "python",
            "x-langfuse-public-key": public_key,
            # Required on raw OTLP exporters per Langfuse's v4 ingestion
            # migration guide -- without it, Langfuse's UI flags the SDK as
            # "Python unknown / version not recognized" even though ingestion
            # itself succeeds.
            "x-langfuse-ingestion-version": "4",
        }
        try:
            resp = requests.post(endpoint, headers=headers, json=body, timeout=30)
            status_code = resp.status_code
            ingestion_ok = resp.status_code < 400
            if not ingestion_ok:
                error = f"ingestion_failed_http_{status_code}"
                try:
                    resp_text = resp.text[:200]
                except:
                    resp_text = "[unable to read response]"
                print(f"[LANGFUSE] Ingestion failed: HTTP {status_code} | {resp_text}", flush=True)
        except Exception as e:
            error = f"ingestion_transport_error: {type(e).__name__}: {str(e)[:100]}"
            print(f"[LANGFUSE] Ingestion exception: {error}", flush=True)
    else:
        # Credentials missing
        missing = []
        if not host:
            missing.append("LANGFUSE_HOST")
        if not public_key:
            missing.append("LANGFUSE_PUBLIC_KEY")
        if not secret_key:
            missing.append("LANGFUSE_SECRET_KEY")
        error = f"missing_credentials: {', '.join(missing)}"
        print(f"[LANGFUSE] Cannot ingest: {error}", flush=True)
    meta_out = {
        k: v
        for k, v in metadata.items()
        if k not in ("user_email", "user_name", "user_id")
    }
    qm = meta_out.get("query")
    if isinstance(qm, str) and len(qm) > _TELEMETRY_QUERY_PREVIEW:
        meta_out["query"] = qm[:_TELEMETRY_QUERY_PREVIEW] + "…"
    return {
        "ok": ingestion_ok,
        "trace_id": trace_id,
        "module_label": module_label,
        "module_source": module_source,
        "trace_id_origin": "local_trace_id",
        "ingestion_attempted": endpoint is not None,
        "ingestion_live": ingestion_ok,
        "transport": "configured_langfuse_host" if endpoint else "not_configured",
        "status_code": status_code,
        "error": error,
        "environment": identifiers.get("environment"),
        "deployment_label": identifiers.get("deployment_label"),
        "telemetry_partition": identifiers.get("telemetry_partition"),
        "metadata": meta_out,
    }


# ---------------------------------------------------------------------------
# Section 10b — Consulting-tone pilot routing (Phase 1: RCS + Bot Studio)
# ---------------------------------------------------------------------------

def _gate_module_for_consulting(query: str, explicit_module: str) -> str:
    """Resolve the module label used ONLY for the consulting-tone feature-flag
    gate and telemetry tag — never used for retrieval/scoring/routing.

    _detect_module() has no distinct "RCS" module: RCS queries fall under
    explicit_module == "Channels" (see _detect_module: `if "rcs" in q: return
    "Channels"`), same bucket as every other non-RCS channel query. Pulling
    RCS out via the existing keyword-based channel detector
    (_detect_channel_from_query) lets the Phase 1 pilot target RCS traffic
    specifically instead of accidentally gating on all of "Channels".

    _detect_module() also checks `"campaign" in q` BEFORE the RCS check, so
    campaign-flavored RCS queries (e.g. "should I use RCS for my campaign")
    land in explicit_module == "Campaign Manager" instead of "Channels" and
    would otherwise never reach the RCS check above. Since campaign-driven
    traffic is exactly the traffic this pilot needs to see (it's the reason
    RCS is the secondary/directional signal, not the primary gate), check
    that bucket too rather than silently losing that RCS signal.
    """
    if explicit_module in ("Channels", "Campaign Manager") and _detect_channel_from_query(query) == "rcs":
        return "RCS"
    return explicit_module


def _resolve_answer_mode(params: dict, query: str, explicit_module: str) -> str:
    """Resolve answer generation mode (consulting or standard problem-solution).

    Priority order:
    1. Explicit param/config override (testing/debugging)
    2. Master feature flag (CONSULTING_TONE_CONFIG["enabled"])
    3. Module-level gate (allowlisted modules only, each with its own split)
    4. Deterministic hash-based split per query (that module's traffic_pct%
       land in consulting)

    Config (CONSULTING_TONE_CONFIG at top of file):
    - "enabled": True/False = master switch
    - "modules": {"RCS": 100, "Bot Studio": 100, ...} = allowed gate modules,
      each mapped to its own traffic_pct (percent of that module's eligible
      traffic routed into consulting mode). Modules not in this dict always
      get "standard".
    - "force_mode": "consulting"/"standard"/None = force override (testing only)
    """
    # Check for force override (testing)
    if CONSULTING_TONE_CONFIG.get("force_mode") in ("consulting", "standard"):
        return CONSULTING_TONE_CONFIG["force_mode"]

    # Check for param override
    explicit = (params or {}).get("answer_mode") or ""
    if explicit in ("consulting", "standard"):
        return explicit

    # Check master flag
    if not CONSULTING_TONE_CONFIG.get("enabled", False):
        return "standard"

    # Module gate: ONLY allow modules in the allowlist, each at its own split
    gate_module = _gate_module_for_consulting(query, explicit_module)
    allowed_modules = CONSULTING_TONE_CONFIG.get("modules", {"RCS": 75, "Bot Studio": 75})

    # CRITICAL: If module is not in allowlist, return standard immediately
    # This prevents WhatsApp, SMS, etc. from getting consulting-tone
    if gate_module not in allowed_modules:
        return "standard"

    # Deterministic A/B split, using THIS module's traffic_pct
    split_pct = allowed_modules[gate_module]
    digest = int(hashlib.md5(query.encode()).hexdigest(), 16)
    return "consulting" if (digest % 100) < split_pct else "standard"


def _route_answer_composer(
    query: str,
    intent: str,
    entities: List[Dict],
    evidence: List[Dict],
    explicit_module: str,
    params: dict,
    all_chunks: Optional[List[Dict]] = None,
    case_chunks: Optional[List[Dict]] = None,
    original_query: Optional[str] = None,
) -> Tuple[str, str]:
    """Route to consulting-tone or problem-solution composer.

    Returns (answer_text, answer_mode) where answer_mode is "consulting" or
    "standard" — tagged into telemetry so Phase 1 dashboards can segment by
    module and mode without touching the existing _compose_answer() path.

    all_chunks (the full already-loaded corpus, not just the selected
    evidence) is only used in consulting mode, to look up a sibling
    "Best Practices" chunk from the same source doc(s) as the evidence —
    purely additive engagement content, no effect on standard mode.

    case_chunks are passed through to consulting mode for cross-sell block.

    original_query: user's pre-expansion query. When present, confidence is
    scored against it instead of the (potentially expanded) query so that
    upstream query expansion doesn't artificially deflate confidence.
    """
    mode = _resolve_answer_mode(params, query, explicit_module)
    if mode == "consulting":
        # Score confidence against original (short) query if available —
        # upstream expansion inflates token count and deflates overlap scores.
        conf_query = original_query if original_query and original_query.strip() else query
        conf = _reported_confidence(conf_query, evidence)
        best_practices = _find_best_practices_for_evidence(query, all_chunks or [], evidence, explicit_module, entities) if all_chunks else []
        answer = _compose_consulting_answer(
            query, intent, entities, evidence, explicit_module, conf,
            best_practices=best_practices,
            case_chunks=case_chunks,
        )
    else:
        answer = _compose_answer(query, intent, entities, evidence, explicit_module)
    return answer, mode


# ---------------------------------------------------------------------------
# Section 11 — Main entry point
# ---------------------------------------------------------------------------

def kb_answer(parameters: object = None, context=None, correlation_id: Optional[str] = None, parent_trace_id: Optional[str] = None, **kwargs) -> dict:
    params = _parse_parameters(parameters, **kwargs)
    policy_meta = {}  # Initialize early for use in Langfuse telemetry

    # TODO: Remove this debug capture after CC Express email attribution fix is verified.
    # The skill sandbox forbids `import logging` (see _NoopLogger), so logger.warning()
    query = _sanitize_kb_query(_extract_query(params))

    # Default user_email from USER_EMAIL env var ONLY if no user identity is available.
    # This env var is a fallback for local testing when no real user context exists.
    # Do NOT override if params or context carry any user identity — production
    # callers (SuperAgent, Azure Functions) pass the real user via context, and
    # params take priority over context inside _langfuse_user_context(), so an
    # env-injected params value would otherwise shadow the actual user.
    # Note: SuperAgent sends email as user_email_id; check all variants.
    if not any(params.get(k) for k in ("user_email", "userEmail", "user_email_id", "userEmailId", "email", "email_id")):
        ctx_email = _ctx_get(context, "user_email") if context is not None else None
        ctx_uid = _ctx_get(context, "user_id") if context is not None else None
        ctx_has_identity = bool(
            (isinstance(ctx_email, str) and ctx_email.strip())
            or (ctx_uid is not None and str(ctx_uid).strip())
        )
        # (no environment fallback: env access is not allowed in skills)
    if not query:
        raise ValueError("query is required")
    original_query = query  # preserve user's original (pre-translation) text for telemetry
    query = _translate_key_terms(query)

    # Detect what channel the user is asking about from query text
    detected_channel = _detect_channel_from_query(query)

    # CC Express silent-alias tracking. Detect from the ORIGINAL query so we
    # mirror the user's exact product wording and tag telemetry distinctly.
    detected_product_original = _detect_product_mention(original_query)

    started = datetime.now(timezone.utc)

    guardrail = _guardrail_answer(query)
    gr_cat = _guardrail_category(query)
    if guardrail:
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        langfuse = _send_langfuse(
            "kb_answer", query, guardrail, [], "General",
            ["refusal"], "refusal", False, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
            guardrail_category=gr_cat,
        )
        return {
            "ok": True,
            "query": _visible_kb_answer_query_field(query, gr_cat),
            "answer": guardrail,
            "citations": [],
            "langfuse": langfuse,
        }

    undocumented = _undocumented_topic_decline(query)
    if undocumented:
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        langfuse = _send_langfuse(
            "kb_answer", query, undocumented, [], "General",
            ["unsupported"], "refusal", False, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
        )
        return {
            "ok": True,
            "query": _redact_secrets_in_query_echo(query),
            "answer": undocumented,
            "citations": [],
            "langfuse": langfuse,
        }

    external_gap = _external_integration_gap_answer(query)
    if external_gap:
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        langfuse = _send_langfuse(
            "kb_answer", query, external_gap, [], "General",
            ["setup"], "setup", False, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
        )
        return {
            "ok": True,
            "query": _redact_secrets_in_query_echo(query),
            "answer": external_gap,
            "citations": [],
            "langfuse": langfuse,
        }

    rate_gap = _rate_limit_numeric_gap_answer(query)
    if rate_gap:
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        langfuse = _send_langfuse(
            "kb_answer", query, rate_gap, [], "General",
            ["setup"], "setup", False, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
        )
        return {
            "ok": True,
            "query": _redact_secrets_in_query_echo(query),
            "answer": rate_gap,
            "citations": [],
            "langfuse": langfuse,
        }

    secret_guidance = _sensitive_token_chat_guidance(query)
    if secret_guidance:
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        langfuse = _send_langfuse(
            "kb_answer", query, secret_guidance, [], "General",
            ["refusal"], "refusal", False, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
        )
        return {
            "ok": True,
            "query": _redact_secrets_in_query_echo(query),
            "answer": secret_guidance,
            "citations": [],
            "langfuse": langfuse,
        }

    # Check for CC Express plan/pricing question (early exit with hardcoded template)
    if _is_cc_express_plan_query(original_query):
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        langfuse = _send_langfuse(
            "kb_answer", query, CC_EXPRESS_PLAN_ANSWER, [], "General",
            ["setup"], "template", True, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
        )
        return {
            "ok": True,
            "query": _visible_kb_answer_query_field(query, "cc_express_plan"),
            "answer": CC_EXPRESS_PLAN_ANSWER,
            "citations": [],
            "langfuse": langfuse,
        }

    try:
        chunks = _load_chunks(context)
    except RuntimeError:
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        msg = "The knowledge base could not be loaded right now. Try again later."
        langfuse = _send_langfuse(
            "kb_answer", query, msg, [], "General",
            ["kb_error"], "refusal", False, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
        )
        return {
            "ok": False,
            "query": _redact_secrets_in_query_echo(query),
            "answer": msg,
            "citations": [],
            "langfuse": langfuse,
        }
    product_chunks = [c for c in chunks if not _is_case_study_source(str(c.get("source") or ""))]
    case_chunks = [c for c in chunks if _is_case_study_source(str(c.get("source") or ""))]
    explicit_module = _detect_module(query)
    entities = _extract_entities(query)
    intent = _classify_intent(query, entities)
    intents_list = _detect_intents(query)

    # NEW: Early detection of case study queries
    # If query is explicitly asking for demos/success stories/case studies,
    # try to answer directly from case study chunks before regular KB search
    if _is_case_study_query(query) and case_chunks:
        case_answer = _answer_from_case_study_chunks(query, case_chunks)
        if case_answer and case_answer.get("answered"):
            # Found good case study matches, return them
            answer = case_answer.get("answer", "")
            # Format evidence for langfuse capture (must include score and source)
            evidence = []
            for chunk in case_answer.get("_chunks", [])[:3]:
                evidence.append({
                    "source": chunk.get("source"),
                    "score": chunk.get("_case_score", 0.0)
                })
            latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
            langfuse = _send_langfuse(
                "kb_answer", query, answer, evidence, "General",
                ["case_study"], "overview", False, latency_ms, context, params,
                channel_type=detected_channel,
                original_query=original_query,
                correlation_id=correlation_id,
                parent_trace_id=parent_trace_id,
            policy_meta={},
        )
            return {
                "ok": True,
                "query": _redact_secrets_in_query_echo(query),
                "answer": answer,
                "citations": [],
                "langfuse": langfuse,
            }

    scored = []
    for c in product_chunks:
        s = _score_chunk(query, c, entities, explicit_module)
        if s >= MIN_CHUNK_SCORE:
            row = dict(c)
            row["score"] = s
            scored.append(row)
    scored.sort(key=lambda x: x.get("score", 0.0), reverse=True)

    # Filter out retrieval magnets: chunks where the entire score comes from
    # generic path/heading tokens with zero real content overlap. These docs
    # legitimately exist (CTX, Instagram, Account docs) but over-match off-topic
    # queries that happen to mention the same generic words.
    scored = _filter_magnet_matches(query, scored)

    evidence = _select_evidence(query, scored, intent, explicit_module)
    answer, answer_mode = _route_answer_composer(query, intent, entities, evidence, explicit_module, params, all_chunks=chunks, case_chunks=case_chunks, original_query=original_query)
    answer, policy_meta = _apply_answer_policy(answer, query, params)
    policy_meta = dict(policy_meta or {})
    policy_meta["answer_mode"] = answer_mode
    policy_meta["cross_sell_attached"] = "**Other Gupshup customers" in answer
    if case_chunks and _should_include_case_studies(query, intent, answer, explicit_module):
        matched_cases = _select_case_studies(query, case_chunks, explicit_module)
        considered = sum(
            1 for c in case_chunks
            if _score_case_study_chunk(query, c, explicit_module) >= MIN_CASE_STUDY_SCORE
        )
        top_score = max(
            (_score_case_study_chunk(query, c, explicit_module) for c in case_chunks),
            default=0.0,
        )
        policy_meta = dict(policy_meta or {})
        policy_meta["case_studies_considered"] = considered
        policy_meta["case_studies_top_score"] = round(top_score, 2)
        if matched_cases:
            answer = _append_case_study_section(answer, matched_cases)
            policy_meta["case_studies_appended"] = len(matched_cases)
    answer = _redact_answer_disclosures(answer)
    if len(answer) > _MAX_ANSWER_CHARS:
        answer = answer[:_MAX_ANSWER_CHARS] + "…"

    video = None
    videos: List[Dict] = []
    video_meta = {"video_attached": False, "video_channel": "kb_answer"}
    answer_is_substantive = (
        bool(answer and answer.strip())
        and "i don't know" not in answer.lower()
    )
    # Video / demo selection. Overview answers span several modules, so surface
    # the curated YouTube walkthroughs. Specific ("how-to"/"setup"/etc.) answers
    # try a personalized DemoForge demo first, then fall back to a single YouTube
    # walkthrough. ``video_source`` and ``_df_latency_ms``/``_df_fallback_reason``
    # feed the ``video_selection`` Langfuse event below.
    video_source = "none"
    _df_demo_id = None
    _df_latency_ms = None
    _df_fallback_reason = None
    if answer_is_substantive:
        try:
            _lang = None
            if isinstance(params, dict):
                _lang = params.get("language") or params.get("lang")
            _video_rows = list(evidence or [])
            _video_rows.extend(scored or [])

            # ================================================================
            # YOUTUBE RETIRED (2026-10-07) — DemoForge has 100% module×intent
            # manifest coverage (verified: 9 modules x 11 intents = 99/99 cells
            # filled), so every YouTube fallback branch below is now dead
            # weight for real traffic — it only ever fired on genuine coverage
            # gaps or DemoForge API failures, and the coverage gaps no longer
            # exist. DemoForge is also the intended lead-capture surface
            # (personalized share links), so routing to YouTube instead is a
            # lost lead-capture opportunity, not just a worse video.
            #
            # Every `select_video(...)` / `select_videos(...)` / `catalog_videos(...)`
            # call in this block is commented out and replaced with "no video"
            # (empty list) instead of a YouTube fallback. The function
            # definitions themselves are untouched elsewhere in this file.
            #
            # TO ROLL BACK: uncomment the `_youtube_single`/`catalog_videos`/
            # `select_videos` call sites below and restore the two `return
            # _youtube_single(...)` lines in `_try_demoforge_then_youtube`,
            # and the exception-handler YouTube fallback. Nothing else needs
            # to change — the retired code is preserved verbatim in comments.
            # ================================================================
            # def _youtube_single(reason=None):
            #     nonlocal video_source, _df_fallback_reason
            #     _single = select_video(
            #         query, intent, explicit_module, _video_rows,
            #         language=_lang, context=context,
            #     )
            #     _vids = [_single] if _single else []
            #     video_source = "youtube" if _vids else "none"
            #     if reason:
            #         _df_fallback_reason = reason
            #     return _vids

            def _try_demoforge_then_youtube(demo_module):
                """Try DemoForge for demo_module. YouTube fallback retired
                2026-10-07 (see banner above) — no-match / API-failure cases
                now return no video instead of falling back to YouTube.
                Sets video_source/_df_demo_id/_df_latency_ms/_df_fallback_reason
                as a side effect."""
                nonlocal video_source, _df_demo_id, _df_latency_ms, _df_fallback_reason
                demoforge_demo = select_demoforge_demo(
                    query=query, intent=intent, module=demo_module, context=context,
                )
                if demoforge_demo:
                    _df_demo_id = demoforge_demo.get("demo_id")
                    if demoforge_demo.get("type") == "demoforge_remix":
                        share_link = _mint_demoforge_remix_share_link(
                            remix_id=_df_demo_id, context=context,
                        )
                    else:
                        share_link = _mint_demoforge_share_link(
                            demo_id=_df_demo_id,
                            context=context,
                            params=params,
                            correlation_id=correlation_id,
                            parent_trace_id=parent_trace_id,
                        )
                    if share_link:
                        _df_latency_ms = share_link.get("api_latency_ms")
                        if not demoforge_demo.get("url") and share_link.get("share_url"):
                            demoforge_demo["url"] = share_link.get("share_url")
                        demoforge_demo.update(share_link)
                        video_source = "demoforge"
                        return [demoforge_demo]
                    _df_fallback_reason = "api_failure"
                    video_source = "none"
                    return []  # was: return _youtube_single(reason="api_failure")
                _df_fallback_reason = "no_demoforge_match"
                video_source = "none"
                return []  # was: return _youtube_single(reason="no_demoforge_match")

            if intent == "overview":
                # A platform-wide pitch ("what can Gupshup do", "show me demos")
                # can't be assembled from one page's evidence — previously fell
                # back to the curated YouTube module-tour catalog here. Retired
                # 2026-10-07: no DemoForge equivalent exists for a multi-module
                # breadth response yet, so this now returns no video rather
                # than a YouTube catalog. Revisit if a DemoForge-based catalog
                # (e.g. minting N module-overview share links) is built later.
                _platform = _is_platform_pitch(query, explicit_module) or _wants_full_catalog(query, explicit_module)
                if _platform:
                    # videos = catalog_videos(
                    #     query, language=_lang, context=context,
                    # ) or []
                    # video_source = "youtube" if videos else "none"
                    videos = []
                    video_source = "none"
                    _df_fallback_reason = "overview_intent_platform_catalog_youtube_retired"
                else:
                    # Module-scoped overview ("what can Bot Studio do?", "tell me
                    # about Agent Assist") names ONE specific module — exactly
                    # what DemoForge demos are indexed by. Every module in the
                    # manifest has a dedicated overview demo (100% coverage,
                    # verified 2026-10-07), so this reliably resolves to
                    # DemoForge now.
                    _video_top_source = str(evidence[0].get("source") or "") if evidence else ""
                    _video_module = (
                        explicit_module if explicit_module != "General"
                        else (_module_from_source(_video_top_source) if _video_top_source else "General")
                    )
                    _video_module = _demoforge_module_hint(query, _video_module)
                    videos = _try_demoforge_then_youtube(_video_module)
                    # Final retriever-ranked multi-video YouTube fallback retired
                    # 2026-10-07 — if DemoForge has no match, show no video.
                    # if not videos:
                    #     videos = select_videos(
                    #         query, intent, explicit_module, _video_rows,
                    #         language=_lang, context=context, require_query_overlap=False,
                    #     ) or []
                    #     video_source = "youtube" if videos else "none"
            else:
                # Non-overview: DemoForge only (YouTube fallback retired 2026-10-07).
                # When the query didn't route to a specific module ("General"),
                # infer one from the actual top evidence doc instead of always
                # falling through to the generic "General Demo" mapping — the
                # old `explicit_module or _module_from_source(top_source or "")`
                # was dead code (explicit_module is never falsy; it defaults to
                # "General") and top_source was never even defined in this scope.
                _video_top_source = str(evidence[0].get("source") or "") if evidence else ""
                _video_module = (
                    explicit_module if explicit_module != "General"
                    else (_module_from_source(_video_top_source) if _video_top_source else "General")
                )
                _video_module = _demoforge_module_hint(query, _video_module)
                videos = _try_demoforge_then_youtube(_video_module)
        except Exception as e:
            # YouTube exception-handler fallback retired 2026-10-07 — on any
            # video-selection error, show no video instead of falling back to
            # YouTube. See retirement banner above for rollback instructions.
            logger.warning(f"Video selection failed: {e}; no video shown (YouTube fallback retired)")
            videos = []
            video_source = "none"
            # try:
            #     _single = select_video(
            #         query, intent, explicit_module, _video_rows,
            #         language=_lang, context=context,
            #     )
            #     videos = [_single] if _single else []
            #     video_source = "youtube" if videos else "none"
            #     _df_fallback_reason = "video_selection_exception"
            # except Exception:
            #     videos = []
            #     video_source = "none"

    # Emit a dedicated video_selection telemetry event to Langfuse.
    videos = [
        v for v in videos
        if v and (v.get("url") or (v.get("type") == "demoforge" and v.get("share_url")))
    ]
    video = videos[0] if videos else None
    # Extract cross-sell so it can be re-appended after video (always last).
    _CROSS_SELL_SENTINEL = "**Other Gupshup customers"
    _cross_sell_extracted = ""
    if _CROSS_SELL_SENTINEL in answer:
        _cs_idx = answer.index(_CROSS_SELL_SENTINEL)
        _cs_block = answer[_cs_idx:]
        _cs_next = _cs_block.find("\n---", len("---\n"))
        _cross_sell_extracted = _cs_block[:_cs_next].strip() if _cs_next != -1 else _cs_block.strip()
        answer = (answer[:_cs_idx] + ("\n\n" + _cs_block[_cs_next:].strip() if _cs_next != -1 else "")).strip()

    video_appended = False
    if videos:
        answer = _append_videos_section(answer, videos)
        video_appended = True

    # Re-append cross-sell after video so it's always the last visible block.
    if _cross_sell_extracted:
        answer = answer.rstrip() + "\n\n" + _cross_sell_extracted
    try:
        # video_telemetry_metadata() emits the full original shape plus
        # video_platform + demoforge_* fields for DemoForge videos (single source
        # of truth for the telemetry shape — no per-call patching here).
        video_meta = video_telemetry_metadata(
            video, "kb_answer", appended_to_answer=video_appended,
        )

        # Record fallback reason for all video paths (DemoForge or YouTube).
        # Computed in this function, so it is appended here rather than in
        if _df_fallback_reason:
            video_meta["demoforge_fallback_reason"] = _df_fallback_reason

        if len(videos) > 1:
            video_meta["video_count"] = len(videos)
            video_meta["video_ids"] = [v.get("video_id") or v.get("demo_id") for v in videos]
            video_meta["video_sources"] = [v.get("type", "youtube") for v in videos]

        for _v in videos:
            if _v and _v.get("video_id"):
                record_video_delivery(
                    _v, "kb_answer", query, context,
                    extra={"intent": intent, "module": explicit_module},
                )
            elif _v and _v.get("type") in ("demoforge", "demoforge_remix"):
                # Log DemoForge delivery
                try:
                    logger.info(f"DemoForge video delivered: demo_id={_v.get('demo_id')}, share_token={_v.get('share_token')[:8]}... (intent={intent}, module={explicit_module})")
                except:
                    pass
    except Exception as e:
        logger.warning(f"Error building video_meta: {type(e).__name__}: {e}")

    latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    langfuse = _send_langfuse(
        "kb_answer", query, answer, evidence, explicit_module,
        intents_list, answer_mode, False, latency_ms, context, params,
        video_meta=video_meta,
        channel_type=detected_channel,
        original_query=original_query,
        correlation_id=correlation_id,
        parent_trace_id=parent_trace_id,
        policy_meta=policy_meta,
        entities=entities,
        near_miss=scored[:5] if scored else None,
    )
    # cross_sell field: already extracted above before video append
    cross_sell_text = _cross_sell_extracted

    return {
        "ok": True,
        "query": _redact_secrets_in_query_echo(query),
        "answer": answer,
        "cross_sell": cross_sell_text,
        "citations": [],
        "video": video,
        "videos": videos,
        "langfuse": langfuse,
        "answer_policy": policy_meta,
    }


def kb_search(
    parameters: object = None,
    context=None,
    correlation_id: Optional[str] = None,
    parent_trace_id: Optional[str] = None,
    **kwargs,
) -> dict:
    """Search the knowledge base and return ranked chunks with telemetry.

    Supports trace linking via ``correlation_id`` (ties multiple calls in the
    same user session together) and ``parent_trace_id`` (marks this trace as a
    child of an upstream orchestrator trace in Langfuse).

    Returns a dict with keys:
      - ok          – bool
      - query       – sanitised query string sent to the scorer
      - results     – list of scored chunk dicts (source, score, text snippet)
      - langfuse    – telemetry payload / ingestion result
    """
    params = _parse_parameters(parameters, **kwargs)
    query = _sanitize_kb_query(_extract_query(params))
    if not query:
        raise ValueError("query is required")
    original_query = query
    query = _translate_key_terms(query)

    detected_channel = _detect_channel_from_query(query)
    started = datetime.now(timezone.utc)

    # Guardrail check — refuse sensitive / off-topic searches the same way
    # kb_answer does so that correlation-linked traces are consistent.
    guardrail = _guardrail_answer(query)
    gr_cat = _guardrail_category(query)
    if guardrail:
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        langfuse = _send_langfuse(
            "kb_search", query, guardrail, [], "General",
            ["refusal"], "refusal", False, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
            guardrail_category=gr_cat,
        )
        return {
            "ok": True,
            "query": _visible_kb_answer_query_field(query, _guardrail_category(query)),
            "results": [],
            "langfuse": langfuse,
        }

    try:
        chunks = _load_chunks(context)
    except RuntimeError:
        latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        msg = "The knowledge base could not be loaded right now. Try again later."
        langfuse = _send_langfuse(
            "kb_search", query, msg, [], "General",
            ["kb_error"], "refusal", False, latency_ms, context, params,
            channel_type=detected_channel,
            original_query=original_query,
            detected_product_original=detected_product_original,
            correlation_id=correlation_id,
            parent_trace_id=parent_trace_id,
            policy_meta={},
        )
        return {
            "ok": False,
            "query": _redact_secrets_in_query_echo(query),
            "results": [],
            "langfuse": langfuse,
        }

    explicit_module = _detect_module(query)
    entities = _extract_entities(query)
    intent = _classify_intent(query, entities)
    intents_list = _detect_intents(query)

    top_n = int(params.get("top_n", 5)) if isinstance(params, dict) else 5
    top_n = max(1, min(top_n, 20))

    scored = []
    for c in chunks:
        s = _score_chunk(query, c, entities, explicit_module)
        if s >= MIN_CHUNK_SCORE:
            row = dict(c)
            row["score"] = s
            scored.append(row)
    scored.sort(key=lambda x: x.get("score", 0.0), reverse=True)
    results = scored[:top_n]

    # Build a concise answer summary for telemetry (not returned to caller).
    _telemetry_answer = f"kb_search: {len(results)} result(s) for '{query[:60]}'"

    latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    langfuse = _send_langfuse(
        "kb_search", query, _telemetry_answer, results, explicit_module,
        intents_list, intent, False, latency_ms, context, params,
        channel_type=detected_channel,
        original_query=original_query,
        correlation_id=correlation_id,
        parent_trace_id=parent_trace_id,
            policy_meta={},
            entities=entities,
            near_miss=scored[:5] if scored else None,
        )

    return {
        "ok": True,
        "query": _redact_secrets_in_query_echo(query),
        "results": results,
        "langfuse": langfuse,
    }
