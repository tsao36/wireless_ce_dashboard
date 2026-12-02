"""
case_domain_reader.py — classify an IPS case into a debugging-checklist domain.

Standalone extract of the handsfree "case reader" (services/handsfree/case_reader.py
+ resolve_domain from services/handsfree/checklist.py). Stdlib only. You supply:

  * debug_checklist.json  — the CE checklist converted to JSON (domains, descriptions,
                            sub-categories). Get it from the handsfree team per revision.
  * an LLM callable        — llm(prompt: str, system: str) -> str  (any model/client)

Usage:
    reader = CaseDomainReader("debug_checklist.json", llm=my_llm)
    res = reader.classify(subject=..., description=..., env_detail={...},
                          comments=[(ts, author_type, text), ...],
                          attachments=[(name, uploaded_ts, subtitle), ...])
    res["issue_domain"]        # e.g. "Connectivity"  (always a checklist tab name, or "Others")
    res["issue_subcategory"]   # e.g. "Roaming"       ("" for domains without sub-categories)
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

# ---- caps (keep the prompt bounded on comment-heavy cases) -----------------
MAX_SUBJECT_CHARS = 500
MAX_DESC_CHARS = 4000
MAX_COMMENTS = 30            # most recent N comments are kept
MAX_COMMENT_CHARS = 1200
MAX_ENV_ENTRIES = 25
MAX_ENV_VALUE_CHARS = 300
MAX_ATTACHMENTS = 25

FALLBACK_DOMAIN = "Others"

# Wordings seen in IPS / triage output -> checklist tab names. Extend when a
# tab is renamed or a new synonym shows up in real cases.
DOMAIN_ALIASES = {
    "yb": "Yellow Bang",
    "yb/lost": "Yellow Bang",
    "yellow bang (yb)": "Yellow Bang",
    "device lost": "Yellow Bang",
    "wowlan": "WowLAN",
    "wake on wlan": "WowLAN",
    "p2p": "P2P (Miracast)",
    "miracast": "P2P (Miracast)",
    "throughput": "Performance",
    "power consumption": "Power Consumption (MS)",
    "sleepstudy": "Power Consumption (MS)",
    "hang": "System Hang",
}

INTEL_AUTHOR_PREFIXES = ("agent", "fae", "jira agent")
CUSTOMER_AUTHOR_PREFIXES = ("partner", "customer", "jira customer")
AI_NOTE_MARKER = "[AI-Avatar"
INTEL_ASK_RE = re.compile(
    r"(?i)\?|\b(?:please|kindly|could you|can you|would you|we(?:'d| would)? need|"
    r"need(?:ed)?|request(?:ing|ed)?|let us know|a?waiting for)\b"
)
CUSTOMER_COMMITMENT_RE = re.compile(
    r"(?i)\b(?:continue(?:s|d)? tracking|continu(?:e|ing) to (?:track|test|retest)|"
    r"will (?:keep you posted|provide|send|update|retest|test|follow up)|"
    r"(?:we|i)(?:'ll| will) (?:retest|test|follow up|update)|plan(?:ning)? to (?:retest|test)|"
    r"awaiting (?:the )?(?:retest|test) result)\b"
)

# Classification prompt plus the latest-thread next-action owner. Keep the
# reading rules aligned with handsfree: later comments supersede earlier ones.
PROMPT = """\
You are an Intel Wi-Fi support engineer reviewing an IPS case. Read the ISSUE
DESCRIPTION first, then the COMMENTS strictly in time order — later comments
often supersede the original description (new symptoms, corrected scope).
Comment authors tagged [Partner], [Customer], [Partner - ...] are the customer
side; [Agent] and [FAE] are Intel. Jira comments are tagged [Jira Customer]
when written by the Jira reporter and [Jira Agent] otherwise. When Jira
comments exist, treat that Jira thread as the authoritative final status for
ownership and next action, even when older IPS comments suggest something else.
Comments starting with "[AI-Avatar" are automated Intel notes. [System] comments are system-generated/internal, not
customer statements; use them as context only when they clearly record a case
update.

Your tasks:
 1. State the CURRENT issue under investigation in one clean paragraph
    (the latest understanding, not necessarily the original description).
 2. Classify the issue into exactly ONE debugging domain from this list
    (name must match verbatim; use "Others" when nothing fits):
{domains_block}
    Category boundaries:
    - OEM Tools applies when the symptom is in a named OEM/WRT debug tool or
      a requested function is absent from that tool. ANT, DRTU, CITU, NDT,
      GNNR, WRT BIOS tool, and WCPE belong to OEM Tools. A tool/UI limitation
      is not BIOS merely because its name contains "BIOS".
    - BIOS is for an in-BIOS setup item, firmware table, or runtime BIOS
      interface defect. POST and pre-boot failures belong to UEFI.
    - Use the reader's current thread understanding; the IPS subcategory only
      supplies fallback context and must not override a specific reader pick.
    When the chosen domain has sub-categories, also pick the ONE
    "issue_subcategory" that fits best (empty string for other domains):
{subcats_block}
 3. From the authoritative thread, state the next action and its owner. Jira
    comments, when present, supersede IPS comments for this decision.
    "action_owner" is "intel" when Intel must act next, or "customer" ONLY
    after an Intel comment has asked the customer for logs, information, repro,
    or a test and no later customer reply answers it. Use "unknown" only when
    the thread is inconclusive. Missing information does not make the customer
    the owner until Intel has actually asked for it. Automated [AI-Avatar notes
    are Intel status, not customer requests.
    "next_action" is one concise sentence naming the concrete next step.

Output ONLY a valid JSON object (no markdown, no code fences):
{{
  "clean_description": "<one-paragraph current issue statement>",
  "reasoning": "<1-3 sentences: which wording in the case decided the domain>",
  "issue_domain": "<one domain name from the list, verbatim>",
  "issue_subcategory": "<sub-category name, or ''>",
  "action_owner": "<intel | customer | unknown>",
  "next_action": "<one sentence>"
}}

=== SUBJECT ===
{subject}

=== ENVIRONMENT DETAILS (structured Q&A form filled by the customer) ===
{env_block}

=== ISSUE DESCRIPTION ===
{description}

=== COMMENTS (chronological; #1 is oldest) ===
{comments_block}

=== ATTACHMENTS ===
{attachments_block}
"""

SYSTEM = "You are a meticulous Wi-Fi support engineer. Output strict JSON only."


# ---------------------------------------------------------------------------
# Checklist data + normalization
# ---------------------------------------------------------------------------

def load_checklist(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _resolve_domain(name: Any, domains: dict) -> str:
    """Map a free-form domain wording onto a checklist tab name.
    exact -> alias -> substring either way -> alias-substring -> Others."""
    raw = re.sub(r"\s+", " ", str(name or "")).strip()
    if not raw:
        return FALLBACK_DOMAIN
    low = raw.lower()
    for domain in domains:
        if domain.lower() == low:
            return domain
    if low in DOMAIN_ALIASES:
        return DOMAIN_ALIASES[low]
    for domain in domains:
        if domain.lower() in low or low in domain.lower():
            return domain
    for alias, domain in DOMAIN_ALIASES.items():
        if alias in low:
            return domain
    return FALLBACK_DOMAIN


def _oem_tool_issue_context(text: str) -> bool:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    tool = re.search(r"\b(?:ANT|DRTU|CITU|NDT|GNNR|WRT|WCPE)\b", value, re.IGNORECASE)
    bios_tool = re.search(r"\bBIOS\s+tool\b", value, re.IGNORECASE)
    missing_function = re.search(
        r"(?:cannot|can't|unable|fail(?:s|ed)? to)\s+(?:find|locate|see|open|use)|"
        r"\b(?:not\s+added|not\s+implemented|missing|absent|does not exist)\b|"
        r"\bpunctur(?:e|ing)\b",
        value,
        re.IGNORECASE,
    )
    return bool((tool or bios_tool) and missing_function)


def resolve_domain(name: Any, domains: dict, context_text: str = "") -> str:
    """Normalize a reader domain and apply high-precision checklist boundaries."""
    raw = re.sub(r"\s+", " ", str(name or "")).strip()
    resolved = _resolve_domain(raw, domains)
    if resolved == "BIOS" and "OEM Tools" in domains and _oem_tool_issue_context(context_text):
        return "OEM Tools"
    return resolved


def resolve_subcategory(domain: str, name: str, domains: dict,
                        context_text: str = "") -> str:
    """Snap a model sub-category onto the domain's configured list."""
    subs = dict((domains.get(domain) or {}).get("subcategories") or {})
    if not subs:
        return ""

    def _word(sub: str, text: str) -> bool:
        return bool(re.search(rf"\b{re.escape(sub.lower())}\b", text))

    raw = re.sub(r"\s+", " ", str(name or "")).strip().lower()
    for sub in subs:
        if not raw:
            break
        if sub.isupper():                      # acronyms: whole word only
            if _word(sub, raw):
                return sub
        elif sub.lower() == raw or sub.lower() in raw or raw in sub.lower():
            return sub
    text = str(context_text or "").lower()
    if text:
        for sub in subs:
            if sub.lower() == domain.lower():
                continue
            if sub.isupper():
                if _word(sub, text):
                    return sub
                continue
            root = sub.lower().rstrip("gmi")[:4] if len(sub) > 4 else sub.lower()
            if root and root in text:
                return sub
    for sub in subs:
        if sub.lower() == domain.lower():
            return sub
    if domain == "OEM Tools":
        return ""
    return next(iter(subs))


# ---------------------------------------------------------------------------
# Input formatting (this IS the input contract — keep the shapes)
# ---------------------------------------------------------------------------

def normalize_comments(comments: Any) -> list[dict]:
    """(ts, author_type, text) rows or dicts -> sorted [{ts, author, text}].
    Chronological ascending; undated rows go last."""
    rows: list[dict] = []
    for c in (comments or []):
        if isinstance(c, (list, tuple)) and len(c) >= 3:
            ts, author, text = c[0], c[1], c[2]
        elif isinstance(c, dict):
            ts = c.get("ts") or c.get("created") or ""
            author = c.get("author") or ""
            text = c.get("text") or c.get("comment") or ""
        else:
            ts, author, text = "", "", str(c)
        text = (str(text) if text is not None else "").strip()
        if text:
            rows.append({"ts": str(ts or ""), "author": str(author or ""), "text": text})
    dated = sorted([r for r in rows if r["ts"]], key=lambda r: r["ts"])
    return dated + [r for r in rows if not r["ts"]]


def normalize_action_owner(raw: Any) -> str:
    """Normalize a model owner label to intel, customer, or unknown."""
    value = str(raw or "").strip().lower()
    if any(token in value for token in ("intel", "agent", "case owner", "fae", "engineer")):
        return "intel"
    if any(token in value for token in CUSTOMER_AUTHOR_PREFIXES + ("oem", "odm")):
        return "customer"
    return "unknown"


def intel_has_asked(comments: Any) -> bool:
    """Return whether an Intel comment actually asked the customer to act."""
    return latest_intel_request_index(comments) is not None


def latest_intel_request_index(comments: Any) -> int | None:
    """Index of the latest non-automated Intel request in chronological order."""
    latest = None
    for index, row in enumerate(normalize_comments(comments)):
        author = row["author"].strip().lower()
        if not author.startswith(INTEL_AUTHOR_PREFIXES):
            continue
        if AI_NOTE_MARKER.casefold() in row["text"].casefold():
            continue
        if INTEL_ASK_RE.search(row["text"]):
            latest = index
    return latest


def customer_is_pending(comments: Any) -> bool:
    """True only when the latest authoritative handoff is an Intel request."""
    rows = normalize_comments(comments)
    jira_rows = [row for row in rows if row["author"].strip().lower().startswith("jira ")]
    authoritative_rows = jira_rows or rows
    request_index = latest_intel_request_index(authoritative_rows)
    latest_customer_index = max(
        (index for index, row in enumerate(authoritative_rows)
         if row["author"].strip().lower().startswith(CUSTOMER_AUTHOR_PREFIXES)),
        default=-1,
    )
    if request_index is not None and request_index > latest_customer_index:
        return True
    return (
        bool(authoritative_rows)
        and latest_customer_index == len(authoritative_rows) - 1
        and bool(CUSTOMER_COMMITMENT_RE.search(authoritative_rows[-1]["text"]))
    )


def format_comments(rows: list[dict]) -> str:
    if not rows:
        return "(no comments)"
    out = []
    for i, r in enumerate(rows[-MAX_COMMENTS:], 1):
        text = r["text"]
        if len(text) > MAX_COMMENT_CHARS:
            text = text[:MAX_COMMENT_CHARS] + " ...[truncated]"
        who = f" [{r['author']}]" if r["author"] else ""
        ts = f" ({r['ts']})" if r["ts"] else ""
        out.append(f"#{i}{ts}{who}: {text}")
    return "\n".join(out)


def format_env_detail(env: Any) -> str:
    """Environment Details Q&A dict -> 'Q: A' lines; empty answers skipped."""
    if not isinstance(env, dict) or not env:
        return "(none)"
    out = []
    for q, a in list(env.items())[:MAX_ENV_ENTRIES]:
        a = str(a or "").strip()
        if not a:
            continue
        if len(a) > MAX_ENV_VALUE_CHARS:
            a = a[:MAX_ENV_VALUE_CHARS] + " ...[truncated]"
        out.append(f"{str(q).strip()}: {a}")
    return "\n".join(out) or "(none)"


def format_attachments(attachments: Any) -> str:
    """(name, uploaded_ts, subtitle) rows -> '- name | uploaded: ts | note: subtitle'."""
    if not attachments:
        return "(no attachments)"
    out = []
    for item in list(attachments)[:MAX_ATTACHMENTS]:
        if isinstance(item, (list, tuple)):
            name = str(item[0]) if item else ""
            ts = str(item[1]) if len(item) > 1 and item[1] else ""
            sub = str(item[2]) if len(item) > 2 and item[2] else ""
        elif isinstance(item, dict):
            name, ts, sub = (str(item.get("name") or ""), str(item.get("uploaded") or ""),
                             str(item.get("subtitle") or ""))
        else:
            name, ts, sub = str(item), "", ""
        if name:
            out.append(f"- {name}" + (f" | uploaded: {ts}" if ts else "")
                       + (f" | note: {sub}" if sub else ""))
    return "\n".join(out) or "(no attachments)"


def image_description_row(ts: str, author: str, descriptions: list[str]) -> tuple:
    """Optional enrichment: describe screenshots embedded in a comment with a
    vision model, then append this synthetic row to the comments list so the
    reader 'sees' them. Same shape handsfree uses."""
    body = " ".join(f"{i}) {d}" for i, d in enumerate(descriptions, 1))
    return (ts, author, f"[Images embedded in the comment of {ts} by {author}] {body}")


def extract_json(raw: str) -> dict:
    """First {...} object in the reply (models sometimes wrap JSON in prose/fences)."""
    m = re.search(r"\{.*\}", str(raw or ""), re.DOTALL)
    if not m:
        raise ValueError("no JSON object in LLM reply")
    return json.loads(m.group(0))


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------

class CaseDomainReader:
    def __init__(self, checklist_path: str | Path,
                 llm: Callable[[str, str], str]):
        self.data = load_checklist(checklist_path)
        self.domains: dict = self.data["domains"]
        self.llm = llm

    def domains_block(self) -> str:
        return "\n".join(
            f"    - {name}" + (f": {d.get('description', '')}" if d.get("description") else "")
            for name, d in self.domains.items())

    def subcats_block(self) -> str:
        return "\n".join(
            f"      * {name}: " + "; ".join(
                f"{sub} ({desc})" if desc else sub
                for sub, desc in d["subcategories"].items())
            for name, d in self.domains.items() if d.get("subcategories")) or "      (none)"

    def build_prompt(self, *, subject: str = "", description: str = "",
                     env_detail: Any = None, comments: Any = None,
                     attachments: Any = None) -> str:
        return PROMPT.format(
            domains_block=self.domains_block(),
            subcats_block=self.subcats_block(),
            subject=(subject or "").strip()[:MAX_SUBJECT_CHARS] or "(empty)",
            env_block=format_env_detail(env_detail),
            description=(description or "").strip()[:MAX_DESC_CHARS] or "(empty)",
            comments_block=format_comments(normalize_comments(comments)),
            attachments_block=format_attachments(attachments),
        )

    def classify(self, *, subject: str = "", description: str = "",
                 env_detail: Any = None, comments: Any = None,
                 attachments: Any = None, snap_subcategory: bool = True) -> dict:
        prompt = self.build_prompt(subject=subject, description=description,
                                   env_detail=env_detail, comments=comments,
                                   attachments=attachments)
        raw = self.llm(prompt, SYSTEM)
        try:
            res = extract_json(raw)
        except Exception as e:                       # unparseable -> Others
            return {"issue_domain": FALLBACK_DOMAIN, "issue_subcategory": "",
                    "clean_description": "", "reasoning": "", "error": str(e), "raw": raw}
        context_text = " ".join([
            str(res.get("clean_description") or ""),
            description or "",
            subject or "",
            *[str(row.get("text") or "") for row in normalize_comments(comments)],
        ])
        domain = resolve_domain(res.get("issue_domain"), self.domains, context_text)
        subcat = str(res.get("issue_subcategory") or "").strip()
        if domain == "OEM Tools" and subcat and not re.search(
            rf"\b{re.escape(subcat)}\b", context_text, re.IGNORECASE
        ):
            subcat = ""
        if snap_subcategory:
            subcat = resolve_subcategory(domain, subcat, self.domains,
                                         " ".join([str(res.get("clean_description") or ""),
                                                   description or "", subject or ""]))
        action_owner = normalize_action_owner(res.get("action_owner"))
        if customer_is_pending(comments):
            action_owner = "customer"
        elif action_owner == "customer":
            action_owner = "intel"
        try:
            confidence = max(0.0, min(1.0, float(res.get("confidence") or 0.0)))
        except (TypeError, ValueError):
            confidence = 0.0
        evidence = res.get("evidence") or []
        if isinstance(evidence, str):
            evidence = [evidence]
        return {"issue_domain": domain, "issue_subcategory": subcat,
                "clean_description": str(res.get("clean_description") or "").strip(),
                "reasoning": str(res.get("reasoning") or "").strip(),
                "confidence": confidence,
                "evidence": [str(item).strip() for item in evidence if str(item).strip()][:8],
                "action_owner": action_owner,
                "next_action": re.sub(r"\s+", " ", str(res.get("next_action") or "")).strip()[:300],
                "refined": bool(res.get("refined")),
                "raw": res}
