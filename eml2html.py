#!/usr/bin/env python3
"""
eml2html.py - Render a local EML archive into a static, Gmail-like HTML site.

All asset links are emitted relative to the directory of the generated
message HTML file, so the output tree works from file:// without a server.

A global full-text search index (MiniSearch compatible) is written as
assets/search-index.js so that searching also works under file://, where
fetch() on local JSON is blocked by the browser.

Every node of the folder tree receives an index.html, including pure
container folders and folders without messages, so that no sidebar link
can ever point at a missing file.

All header access goes through safe_header()/raw_header() to work around
CPython bpo-42892, where malformed Message-ID values raise IndexError in
the RFC5322 structured header parser on Python < 3.10.

Usage:
    python3 eml2html.py --archive ./archive --out ./html [--copy-eml]
                        [--minisearch ./minisearch.min.js]
                        [--index-body-chars 20000] [--no-search]
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import mimetypes
import re
import shutil
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_binary_file, policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

SAFE_CHARS = re.compile(r"[^A-Za-z0-9._\- ]+")


def decode_mime(value: str | None) -> str:
    """Decode RFC2047 encoded header values into plain unicode."""
    if not value:
        return ""
    if not isinstance(value, str):
        try:
            value = str(value)
        except Exception:
            return ""
    try:
        text = str(make_header(decode_header(value)))
    except Exception:
        text = value
    return text.replace("\r", " ").replace("\n", " ").strip()


# --------------------------------------------------------------------------- #
# Robust header access
#
# policy.default parses headers structurally per RFC 5322. Malformed values,
# e.g. Office 365 Message-IDs like <[BASE32...=@microsoft.com]>, raise
# HeaderParseError and then trip a CPython bug (bpo-42892) that surfaces as
# IndexError on Python < 3.10. We therefore never call msg.get() unguarded.
# --------------------------------------------------------------------------- #

MSGID_RE = re.compile(r"<([^<>]{1,998})>")
FILENAME_RE = re.compile(r'filename\*?\s*=\s*"?([^";]+)"?', re.I)


def raw_header(msg, name: str) -> str:
    """
    Return the undecoded raw value of a header without structural parsing.

    Reads msg._headers directly, which holds the (name, value) pairs as they
    were found in the source, bypassing the header factory entirely.
    """
    target = name.lower()
    try:
        for key, val in msg._headers:            # noqa: SLF001
            if key.lower() == target:
                return val if isinstance(val, str) else str(val)
    except Exception:
        pass
    return ""


def safe_header(msg, name: str) -> str:
    """
    Fetch one header as a decoded unicode string, never raising.

    Tries the structured parser first because it handles folding and RFC2047
    correctly, then falls back to the raw value.
    """
    try:
        value = msg.get(name)
        if value is not None:
            return decode_mime(str(value))
    except Exception:
        pass
    return decode_mime(raw_header(msg, name))


def safe_message_id(msg, fallback: str = "") -> str:
    """Extract a normalised Message-ID, tolerating malformed values."""
    raw = raw_header(msg, "Message-ID") or fallback
    if not raw:
        return ""
    raw = raw.replace("\r", " ").replace("\n", " ").strip()
    m = MSGID_RE.search(raw)
    return f"<{m.group(1).strip()}>" if m else raw


def safe_part_header(part, name: str) -> str:
    """Raw header access for a MIME sub-part (Content-ID, Content-Location)."""
    try:
        value = part.get(name)
        if value is not None:
            return str(value)
    except Exception:
        pass
    return raw_header(part, name)


def safe_filename(part) -> str:
    """Return a part's filename, decoded, never raising."""
    try:
        name = part.get_filename()
        if name:
            return decode_mime(name)
    except Exception:
        pass
    raw = raw_header(part, "Content-Disposition") or \
        raw_header(part, "Content-Type")
    m = FILENAME_RE.search(raw)
    return decode_mime(m.group(1).strip()) if m else ""


def slugify(value: str, maxlen: int = 80) -> str:
    """Make a filesystem-safe component out of an arbitrary string."""
    value = value.replace("/", "_").replace("\\", "_")
    value = SAFE_CHARS.sub("_", value).strip(" ._")
    return (value or "unnamed")[:maxlen]


def url_quote(path: str) -> str:
    """Percent-encode a relative URL path, keeping slashes intact."""
    return quote(path, safe="/")


def fmt_date(raw: str | None) -> tuple[str, str]:
    """Return (display_string, sort_key) for a raw Date header."""
    if not raw:
        return "", "0000-00-00"
    try:
        dt = parsedate_to_datetime(raw)
        if dt is None:
            return raw, "0000-00-00"
        return dt.strftime("%d.%m.%Y, %H:%M"), dt.strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return raw, "0000-00-00"


def addr_list(value: str | None) -> list[tuple[str, str]]:
    """Parse an address header into [(display_name, email), ...]."""
    if not value:
        return []
    try:
        pairs = getaddresses([decode_mime(str(value))])
    except Exception:
        return [(str(value).strip(), "")]
    out: list[tuple[str, str]] = []
    for name, mail in pairs:
        if name or mail:
            out.append((name.strip(), mail.strip()))
    return out


def addr_html(value: str | None) -> str:
    """Render an address header as escaped HTML with e-mail tooltips."""
    parts = []
    for name, mail in addr_list(value):
        label = name or mail
        parts.append(
            f'<span class="addr" title="{html.escape(mail)}">'
            f"{html.escape(label)}</span>"
        )
    return ", ".join(parts) or '<span class="addr muted">&mdash;</span>'


def primary_label(value: str | None) -> str:
    """Return the display label of the first address in a header."""
    lst = addr_list(value)
    if lst:
        return lst[0][0] or lst[0][1] or "(unbekannt)"
    return "(unbekannt)"


def initial_of(value: str | None) -> str:
    """First letter for the Gmail-style avatar circle."""
    label = primary_label(value)
    return label[0].upper() if label else "?"


def avatar_color(seed: str) -> str:
    """Deterministic colour from a seed string."""
    palette = [
        "#1a73e8", "#d93025", "#188038", "#e37400", "#9334e6",
        "#0b8043", "#c5221f", "#3f51b5", "#00796b", "#ad1457",
    ]
    return palette[sum(seed.encode("utf-8", "ignore")) % len(palette)]


def size_str(n: int) -> str:
    """Compact human-readable byte size."""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / 1048576:.1f} MB"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

@dataclass
class Attachment:
    """One extracted attachment file."""

    filename: str
    rel_path: str          # relative to the directory of the message HTML
    size: int
    content_type: str


@dataclass
class ParsedMail:
    """Everything needed to render one message page."""

    uid: str
    folder: str
    sha256: str
    subject: str
    from_raw: str
    to_raw: str
    cc_raw: str
    date_display: str
    date_sort: str
    message_id: str
    body_html: str
    body_text: str = ""                    # plain text used for indexing
    attachments: list[Attachment] = field(default_factory=list)
    eml_rel: str = ""
    html_name: str = ""
    href: str = ""                         # path relative to the output root


@dataclass
class FolderNode:
    """Node of the IMAP folder tree."""

    name: str
    dotted: str
    children: dict[str, "FolderNode"] = field(default_factory=dict)
    count: int = 0         # recursive message count including children
    own: int = 0           # messages stored directly in this folder


# --------------------------------------------------------------------------- #
# HTML sanitising (conservative, no external deps)
# --------------------------------------------------------------------------- #

TAG_BLOCKLIST = re.compile(
    r"<\s*(script|iframe|object|embed|form|link|meta|base)\b[^>]*>"
    r".*?<\s*/\s*\1\s*>|"
    r"<\s*(script|iframe|object|embed|form|link|meta|base)\b[^>]*/?>",
    re.IGNORECASE | re.DOTALL,
)
ON_ATTR = re.compile(r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", re.I)
JS_URL = re.compile(
    r"(href|src|action)\s*=\s*([\"']?)\s*javascript:[^\"'>\s]*", re.I
)


def sanitize_html(raw: str) -> str:
    """Strip active content from an HTML mail part."""
    out = TAG_BLOCKLIST.sub("", raw)
    out = ON_ATTR.sub("", out)
    out = JS_URL.sub(r"\1=\2#", out)
    return out


def text_to_html(raw: str) -> str:
    """Convert plain text into simple HTML, autolinking URLs."""
    esc = html.escape(raw)
    esc = re.sub(
        r"(https?://[^\s<>\"]+)",
        r'<a href="\1" target="_blank" rel="noopener noreferrer">\1</a>',
        esc,
    )
    return f'<div class="plain">{esc}</div>'


# --------------------------------------------------------------------------- #
# Plain-text extraction for the search index
# --------------------------------------------------------------------------- #

STRIP_TAGS = re.compile(
    r"<\s*(script|style|head)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
ANY_TAG = re.compile(r"<[^>]+>")
WS = re.compile(r"[ \t\r\f\v\u00a0]+")
NL = re.compile(r"\n{3,}")


def html_to_text(raw: str) -> str:
    """Reduce an HTML fragment to indexable plain text."""
    out = STRIP_TAGS.sub(" ", raw)
    out = re.sub(r"<\s*br\s*/?\s*>", "\n", out, flags=re.I)
    out = re.sub(r"<\s*/\s*(p|div|tr|li|h[1-6])\s*>", "\n", out, flags=re.I)
    out = ANY_TAG.sub(" ", out)
    out = html.unescape(out)
    out = WS.sub(" ", out)
    out = NL.sub("\n\n", out)
    return out.strip()


def body_to_index_text(body: str, is_html: bool, limit: int) -> str:
    """Return the body text used for indexing, truncated to limit chars."""
    text = html_to_text(body) if is_html else body
    text = WS.sub(" ", text).strip()
    if limit > 0 and len(text) > limit:
        text = text[:limit]
    return text


def make_snippet(text: str, length: int = 180) -> str:
    """Build a short preview snippet from indexable text."""
    flat = re.sub(r"\s+", " ", text).strip()
    return flat[:length] + ("..." if len(flat) > length else "")


# --------------------------------------------------------------------------- #
# EML parsing
# --------------------------------------------------------------------------- #

def pick_body(msg: EmailMessage) -> tuple[str, bool]:
    """Return (body_string, is_html), preferring text/html."""
    for pref, is_html in (("html", True), ("plain", False)):
        try:
            part = msg.get_body(preferencelist=(pref,))
        except Exception:
            part = None
        if part is None:
            continue
        try:
            return part.get_content(), is_html
        except Exception:
            try:
                payload = part.get_payload(decode=True) or b""
                return payload.decode("utf-8", "replace"), is_html
            except Exception:
                continue
    return "", False


def collect_inline_parts(msg: EmailMessage) -> dict[str, str]:
    """
    Build a lookup of inline resource keys to base64 data URIs.

    Keys include the bare Content-ID, the Content-Location value and the
    part filename, each lower-cased, so cid:, plain filename and relative
    Content-Location references can all be resolved.
    """
    lookup: dict[str, str] = {}

    try:
        parts = list(msg.walk())
    except Exception:
        return lookup

    for part in parts:
        try:
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
        except Exception:
            continue
        if not ctype.startswith("image/"):
            continue

        cid = safe_part_header(part, "Content-ID").strip().strip("<>")
        loc = safe_part_header(part, "Content-Location").strip()
        fname = safe_filename(part)
        if not (cid or loc or fname):
            continue

        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            continue
        if not payload:
            continue

        uri = f"data:{ctype};base64,{base64.b64encode(payload).decode('ascii')}"
        for key in (cid, loc, fname):
            if key:
                lookup[key.lower()] = uri

    return lookup


def inline_cid_images(body: str, msg: EmailMessage) -> str:
    """Replace cid: and inline resource references with data URIs."""
    lookup = collect_inline_parts(msg)
    if not lookup:
        return body

    def repl_cid(match: re.Match[str]) -> str:
        """Resolve a cid: reference."""
        raw = match.group(2).strip()
        uri = lookup.get(raw.lower(), "cid:" + raw)
        return match.group(1) + uri + match.group(3)

    body = re.sub(
        r"(src\s*=\s*[\"'])cid:([^\"']+)([\"'])",
        repl_cid,
        body,
        flags=re.IGNORECASE,
    )

    def repl_plain(match: re.Match[str]) -> str:
        """Resolve a filename or Content-Location reference."""
        raw = match.group(2).strip()
        key = raw.lower()
        if key in lookup:
            return match.group(1) + lookup[key] + match.group(3)
        tail = key.rsplit("/", 1)[-1]
        if tail in lookup:
            return match.group(1) + lookup[tail] + match.group(3)
        return match.group(0)

    body = re.sub(
        r"(src\s*=\s*[\"'])(?!data:|https?:|cid:|//)([^\"']+)([\"'])",
        repl_plain,
        body,
        flags=re.IGNORECASE,
    )
    return body


def is_attachment_part(part: EmailMessage) -> bool:
    """Decide whether a MIME leaf should be exported as a file."""
    try:
        disp = (part.get_content_disposition() or "").lower()
    except Exception:
        raw = raw_header(part, "Content-Disposition").lower()
        disp = "attachment" if "attachment" in raw else ""

    try:
        ctype = part.get_content_type()
    except Exception:
        ctype = "application/octet-stream"

    fname = safe_filename(part)

    if disp == "attachment":
        return True
    if fname:
        return True
    if ctype in ("text/plain", "text/html"):
        return False
    if ctype.startswith("multipart/"):
        return False
    if safe_part_header(part, "Content-ID"):
        return False
    return not ctype.startswith("image/")


def extract_attachments(msg: EmailMessage, dest_dir: Path) -> list[Attachment]:
    """
    Write attachments into dest_dir.

    dest_dir is expected to be <folder>/attachments/uid_<n>, so rel_path is
    computed against dest_dir.parent.parent, i.e. the directory that holds
    the generated message HTML file.
    """
    results: list[Attachment] = []
    seen: set[str] = set()
    html_base = dest_dir.parent.parent

    try:
        parts = list(msg.walk())
    except Exception:
        return results

    for part in parts:
        try:
            if part.is_multipart():
                continue
            if not is_attachment_part(part):
                continue
        except Exception:
            continue

        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            continue
        if not payload:
            continue

        try:
            ctype = part.get_content_type()
        except Exception:
            ctype = "application/octet-stream"

        name = safe_filename(part)
        if not name:
            ext = mimetypes.guess_extension(ctype) or ".bin"
            name = f"attachment{ext}"

        base = slugify(name)
        candidate, n = base, 1
        while candidate in seen:
            candidate = f"{Path(base).stem}_{n}{Path(base).suffix}"
            n += 1
        seen.add(candidate)

        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / candidate
            target.write_bytes(payload)
        except OSError as exc:
            print(f"  ! write attachment {candidate}: {exc}", file=sys.stderr)
            continue

        results.append(
            Attachment(
                filename=name,
                rel_path=target.relative_to(html_base).as_posix(),
                size=len(payload),
                content_type=ctype,
            )
        )
    return results


def parse_eml(
    eml_path: Path, meta: dict, att_dir: Path, body_limit: int
) -> ParsedMail | None:
    """
    Parse one .eml file into a ParsedMail record.

    Every stage is isolated so that a single malformed header, body or
    attachment degrades gracefully instead of aborting the whole run.
    """
    try:
        with eml_path.open("rb") as fh:
            msg: EmailMessage = message_from_binary_file(
                fh, policy=policy.default
            )
    except Exception as exc:
        print(f"  ! parse failed {eml_path}: {exc}", file=sys.stderr)
        return None

    try:
        body, is_html = pick_body(msg)
    except Exception as exc:
        print(f"  ! body failed {eml_path.name}: {exc}", file=sys.stderr)
        body, is_html = "", False

    try:
        if is_html:
            body_html = sanitize_html(inline_cid_images(body, msg))
        else:
            body_html = text_to_html(body)
    except Exception as exc:
        print(f"  ! render failed {eml_path.name}: {exc}", file=sys.stderr)
        body_html = text_to_html(body)

    try:
        body_text = body_to_index_text(body, is_html, body_limit)
    except Exception:
        body_text = ""

    raw_date = safe_header(msg, "Date") or meta.get("date", "")
    disp, sort = fmt_date(raw_date)

    try:
        attachments = extract_attachments(msg, att_dir)
    except Exception as exc:
        print(f"  ! attachments failed {eml_path.name}: {exc}",
              file=sys.stderr)
        attachments = []

    return ParsedMail(
        uid=str(meta.get("uid", "0")),
        folder=meta.get("folder", ""),
        sha256=meta.get("sha256", ""),
        subject=(safe_header(msg, "Subject") or meta.get("subject", "")
                 or "(kein Betreff)"),
        from_raw=safe_header(msg, "From") or meta.get("from", ""),
        to_raw=safe_header(msg, "To") or meta.get("to", ""),
        cc_raw=safe_header(msg, "Cc") or meta.get("cc", ""),
        date_display=disp,
        date_sort=sort,
        message_id=safe_message_id(msg, meta.get("message_id", "")),
        body_html=body_html,
        body_text=body_text,
        attachments=attachments,
    )


# --------------------------------------------------------------------------- #
# Search index
# --------------------------------------------------------------------------- #

def addr_index_text(*raw_values: str) -> str:
    """Flatten address headers into a single searchable string."""
    parts: list[str] = []
    for raw in raw_values:
        for name, mail in addr_list(raw):
            if name:
                parts.append(name)
            if mail:
                parts.append(mail)
                local, _, domain = mail.partition("@")
                if local:
                    parts.append(local)
                if domain:
                    parts.append(domain)
    seen: set[str] = set()
    uniq = [p for p in parts if not (p.lower() in seen or seen.add(p.lower()))]
    return " ".join(uniq)


def build_search_docs(parsed: dict[str, list[ParsedMail]]) -> list[dict]:
    """Create the flat document list consumed by MiniSearch."""
    docs: list[dict] = []
    doc_id = 0
    for dotted in sorted(parsed):
        for m in parsed[dotted]:
            atts = [a.filename for a in m.attachments]
            docs.append({
                "id": doc_id,
                "s": m.subject,
                "f": addr_index_text(m.from_raw),
                "t": addr_index_text(m.to_raw, m.cc_raw),
                "b": m.body_text,
                "a": " ".join(atts),
                "fd": dotted,
                "u": m.uid,
                "h": m.href,
                "d": m.date_display,
                "k": m.date_sort,
                "n": len(atts),
                "p": make_snippet(m.body_text),
                "fl": primary_label(m.from_raw),
            })
            doc_id += 1
    return docs


def write_search_index(
    assets_dir: Path, docs: list[dict], folders: list[str]
) -> tuple[int, int]:
    """
    Write the search index as JS (file:// safe) and JSON (server use).

    Returns (document_count, json_byte_size).
    """
    payload = {
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "count": len(docs),
        "folders": sorted(folders),
        "fields": ["s", "f", "t", "b", "a", "fd"],
        "store": ["s", "fl", "fd", "h", "d", "k", "n", "p", "u"],
        "docs": docs,
    }
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    (assets_dir / "search-index.json").write_text(blob, encoding="utf-8")
    (assets_dir / "search-index.js").write_text(
        "window.MAIL_INDEX = " + blob + ";\n", encoding="utf-8"
    )
    return len(docs), len(blob.encode("utf-8"))


# --------------------------------------------------------------------------- #
# CSS / JS assets
# --------------------------------------------------------------------------- #

CSS = """
:root{
  --bg:#f6f8fc; --surface:#fff; --border:#e0e0e0; --text:#202124;
  --muted:#5f6368; --accent:#1a73e8; --hover:#f1f3f4; --sel:#c2e7ff;
}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 "Google Sans",Roboto,Arial,sans-serif;
     color:var(--text);background:var(--bg)}
a{color:var(--accent)}
.topbar{display:flex;align-items:center;gap:16px;height:64px;padding:0 16px;
        background:var(--surface);border-bottom:1px solid var(--border);
        position:sticky;top:0;z-index:20}
.logo{display:flex;align-items:center;gap:8px;font-size:22px;color:var(--muted)}
.logo svg{width:28px;height:28px}
.search{flex:1;max-width:720px}
.search input{width:100%;height:46px;border:0;border-radius:8px;
              background:#eaf1fb;padding:0 16px;font-size:15px;outline:none}
.layout{display:grid;grid-template-columns:260px 1fr;
        min-height:calc(100vh - 64px)}
.sidebar{padding:12px 8px;overflow:auto}
.tree,.tree ul{list-style:none;margin:0;padding:0}
.tree ul{margin-left:14px}
.tree li>a{display:flex;justify-content:space-between;gap:8px;
           padding:7px 12px;border-radius:0 16px 16px 0;color:var(--text);
           text-decoration:none;font-size:13px}
.tree li>a:hover{background:var(--hover)}
.tree li>a.active{background:var(--sel);font-weight:600}
.tree li>a.hollow{color:var(--muted)}
.tree .cnt{color:var(--muted);font-size:12px}
.content{background:var(--surface);border-left:1px solid var(--border);
         border-radius:16px 0 0 0;overflow:hidden}
.crumb{padding:16px 24px;border-bottom:1px solid var(--border);
       font-size:13px;color:var(--muted)}
.crumb strong{color:var(--text);font-size:16px}
.crumb a{text-decoration:none}
.list{list-style:none;margin:0;padding:0}
.list li{border-bottom:1px solid #f1f3f4}
.row{display:grid;grid-template-columns:40px 220px 1fr 110px;gap:12px;
     align-items:center;padding:10px 24px;text-decoration:none;color:inherit}
.row:hover{box-shadow:inset 1px 0 0 #dadce0,0 1px 2px rgba(60,64,67,.3);
           z-index:1;position:relative}
.av{width:32px;height:32px;border-radius:50%;display:grid;place-items:center;
    color:#fff;font-weight:600;font-size:13px;flex:0 0 32px}
.sender{font-weight:600;overflow:hidden;text-overflow:ellipsis;
        white-space:nowrap}
.subj{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.when{color:var(--muted);font-size:12px;text-align:right}
.clip{color:var(--muted);margin-left:6px}
.msg{padding:24px 32px;max-width:1000px}
.msg h1{font-size:22px;font-weight:400;margin:0 0 20px}
.hdr{display:flex;gap:16px;padding-bottom:16px;
     border-bottom:1px solid var(--border)}
.hdr .meta{flex:1;min-width:0}
.hdr .line{font-size:13px;color:var(--muted);margin-top:2px}
.hdr .line b{color:var(--text);font-weight:600}
.addr{white-space:nowrap}
.muted{color:var(--muted)}
.body{padding:20px 0;overflow-x:auto;word-wrap:break-word}
.body img{max-width:100%;height:auto}
.body table{max-width:100%}
.plain{white-space:pre-wrap;font-family:inherit}
.atts{border-top:1px solid var(--border);padding-top:16px;margin-top:8px}
.atts h3{font-size:13px;color:var(--muted);font-weight:500;margin:0 0 12px}
.chips{display:flex;flex-wrap:wrap;gap:10px}
.chip{display:flex;flex-direction:column;gap:2px;
      border:1px solid var(--border);border-radius:8px;padding:10px 14px;
      text-decoration:none;color:var(--text);min-width:180px;background:#fafafa}
.chip:hover{background:var(--hover)}
.chip .n{font-weight:500;font-size:13px;word-break:break-all}
.chip .s{font-size:11px;color:var(--muted)}
.foot{padding:16px 0;border-top:1px solid var(--border);font-size:12px;
      color:var(--muted);display:flex;gap:16px;flex-wrap:wrap}
.nav{display:flex;gap:8px;padding:12px 32px;
     border-bottom:1px solid var(--border)}
.btn{display:inline-block;padding:7px 16px;border:1px solid var(--border);
     border-radius:18px;text-decoration:none;color:var(--accent);font-size:13px}
.btn:hover{background:var(--hover)}
.empty{padding:48px;text-align:center;color:var(--muted)}
.subs{padding:24px;display:flex;flex-wrap:wrap;gap:12px}
.subcard{display:flex;flex-direction:column;gap:4px;min-width:200px;
         border:1px solid var(--border);border-radius:10px;padding:14px 18px;
         text-decoration:none;color:var(--text);background:#fafafa}
.subcard:hover{background:var(--hover)}
.subcard .fn{font-weight:600;font-size:14px;word-break:break-word}
.subcard .fc{font-size:12px;color:var(--muted)}
@media(max-width:860px){
  .layout{grid-template-columns:1fr}
  .sidebar{display:none}
  .row{grid-template-columns:40px 1fr;gap:8px}
  .when,.subj{grid-column:2}
}
.searchwrap{display:flex;gap:8px;flex:1;max-width:860px;align-items:center}
.searchwrap input[type=search]{flex:1;height:46px;border:0;border-radius:8px;
                               background:#eaf1fb;padding:0 16px;
                               font-size:15px;outline:none}
.searchwrap select{height:40px;border:1px solid var(--border);
                   border-radius:8px;background:var(--surface);
                   padding:0 10px;font-size:13px;max-width:240px}
.gsearch{margin-left:4px;white-space:nowrap}
.slist .srow{display:grid;grid-template-columns:40px 1fr;gap:12px;
             padding:12px 24px;text-decoration:none;color:inherit;
             align-items:start}
.slist .srow:hover{background:var(--hover)}
.scol{min-width:0;display:flex;flex-direction:column;gap:2px}
.sline{display:flex;justify-content:space-between;gap:12px}
.prev{color:var(--muted);font-size:13px;overflow:hidden;
      text-overflow:ellipsis;white-space:nowrap}
.fpath{color:var(--accent);font-size:11px;background:#e8f0fe;
       border-radius:4px;padding:1px 6px;align-self:flex-start;
       margin-top:4px}
mark{background:#fff3b0;color:inherit;padding:0 1px;border-radius:2px}
#smeta{font-size:12px;color:var(--muted)}
"""

JS = r"""
/* Folder-local filter plus redirect into the global search page. */
document.addEventListener('DOMContentLoaded', function () {
  var q = document.getElementById('q');
  if (!q) { return; }

  var root = window.ARCHIVE_ROOT || '';
  var rows = Array.prototype.slice.call(
    document.querySelectorAll('.list > li')
  );

  if (rows.length) {
    q.addEventListener('input', function () {
      var term = q.value.toLowerCase().trim();
      rows.forEach(function (li) {
        var hit = !term || li.textContent.toLowerCase().indexOf(term) > -1;
        li.style.display = hit ? '' : 'none';
      });
    });
  }

  /* Enter escalates the query to the global index. */
  q.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Enter') { return; }
    var term = q.value.trim();
    if (!term) { return; }
    ev.preventDefault();
    location.href = root + 'search.html?q=' + encodeURIComponent(term);
  });
});
"""

SEARCH_JS = r"""
/* Global full-text search over all folders. */
(function () {
  'use strict';

  var DATA = window.MAIL_INDEX || null;
  var MS = window.MiniSearch || null;
  var engine = null;
  var byId = {};
  var ROOT = (window.ARCHIVE_ROOT || '');

  function buildEngine() {
    if (!DATA || !DATA.docs) { return null; }
    DATA.docs.forEach(function (d) { byId[d.id] = d; });
    if (!MS) { return null; }
    var ms = new MS({
      fields: DATA.fields,
      storeFields: ['id'],
      idField: 'id',
      searchOptions: {
        prefix: true,
        fuzzy: 0.15,
        boost: { s: 4, f: 3, t: 2, a: 2, b: 1 },
        combineWith: 'AND'
      }
    });
    ms.addAll(DATA.docs);
    return ms;
  }

  /* Fallback scorer used when minisearch.min.js is absent. */
  function naiveSearch(term) {
    var toks = term.toLowerCase().split(/\s+/).filter(Boolean);
    if (!toks.length) { return []; }
    var hits = [];
    DATA.docs.forEach(function (d) {
      var hay = (d.s + ' ' + d.f + ' ' + d.t + ' ' + d.a + ' ' +
                 d.fd + ' ' + d.b).toLowerCase();
      var score = 0;
      for (var i = 0; i < toks.length; i++) {
        if (hay.indexOf(toks[i]) === -1) { return; }
        score += (d.s.toLowerCase().indexOf(toks[i]) > -1) ? 4 : 1;
      }
      hits.push({ id: d.id, score: score });
    });
    hits.sort(function (a, b) { return b.score - a.score; });
    return hits;
  }

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function mark(text, toks) {
    var outp = esc(text);
    toks.forEach(function (t) {
      if (t.length < 2) { return; }
      var re = new RegExp('(' + t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') +
                          ')', 'gi');
      outp = outp.replace(re, '<mark>$1</mark>');
    });
    return outp;
  }

  function avColor(seed) {
    var pal = ['#1a73e8', '#d93025', '#188038', '#e37400', '#9334e6',
               '#0b8043', '#c5221f', '#3f51b5', '#00796b', '#ad1457'];
    var n = 0;
    for (var i = 0; i < seed.length; i++) { n += seed.charCodeAt(i); }
    return pal[n % pal.length];
  }

  function render(container, hits, term, folderFilter, limit) {
    var toks = term.toLowerCase().split(/\s+/).filter(Boolean);
    var rows = [];
    var shown = 0;

    for (var i = 0; i < hits.length && shown < limit; i++) {
      var d = byId[hits[i].id];
      if (!d) { continue; }
      if (folderFilter && d.fd.indexOf(folderFilter) !== 0) { continue; }
      var label = d.fl || '(unbekannt)';
      rows.push(
        '<li><a class="srow" href="' + ROOT + encodeURI(d.h) + '">' +
        '<span class="av" style="background:' + avColor(label) + '">' +
        esc(label.charAt(0).toUpperCase()) + '</span>' +
        '<span class="scol">' +
        '<span class="sline"><b class="sender">' + mark(label, toks) +
        '</b><span class="when">' + esc(d.d) + '</span></span>' +
        '<span class="subj">' + mark(d.s, toks) +
        (d.n ? ' <span class="clip">&#128206;' + d.n + '</span>' : '') +
        '</span>' +
        '<span class="prev">' + mark(d.p, toks) + '</span>' +
        '<span class="fpath">' + esc(d.fd) + '</span>' +
        '</span></a></li>'
      );
      shown++;
    }

    if (!rows.length) {
      container.innerHTML = '<div class="empty">Keine Treffer fuer &bdquo;' +
        esc(term) + '&ldquo;.</div>';
      return 0;
    }
    container.innerHTML = '<ul class="list slist">' + rows.join('') + '</ul>';
    return shown;
  }

  function init() {
    var box = document.getElementById('q');
    var panel = document.getElementById('sresults');
    var meta = document.getElementById('smeta');
    var sel = document.getElementById('sfolder');
    if (!box || !panel) { return; }

    if (!DATA) {
      box.placeholder = 'Suchindex nicht gefunden';
      box.disabled = true;
      panel.innerHTML = '<div class="empty">assets/search-index.js fehlt.' +
        '</div>';
      return;
    }

    engine = buildEngine();
    if (!engine) {
      console.warn('MiniSearch missing - using fallback substring search.');
    }

    if (sel && DATA.folders) {
      DATA.folders.forEach(function (f) {
        var o = document.createElement('option');
        o.value = f;
        o.textContent = f;
        sel.appendChild(o);
      });
    }

    var timer = null;

    function run() {
      var term = box.value.trim();
      var filter = sel ? sel.value : '';

      if (term.length < 2) {
        panel.innerHTML = '<div class="empty">Mindestens 2 Zeichen ' +
          'eingeben. ' + DATA.count + ' Nachrichten im Index.</div>';
        if (meta) { meta.textContent = ''; }
        return;
      }

      var t0 = Date.now();
      var hits = engine ? engine.search(term) : naiveSearch(term);
      var n = render(panel, hits, term, filter, 300);
      if (meta) {
        meta.textContent = hits.length + ' Treffer' +
          (n < hits.length ? ' (' + n + ' angezeigt)' : '') +
          ' \u00b7 ' + (Date.now() - t0) + ' ms';
      }
    }

    box.addEventListener('input', function () {
      clearTimeout(timer);
      timer = setTimeout(run, 160);
    });
    if (sel) { sel.addEventListener('change', run); }

    var pre = new URLSearchParams(location.search).get('q');
    if (pre) { box.value = pre; }
    run();
    box.focus();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
}());
"""

GMAIL_SVG = (
    '<svg viewBox="0 0 24 24" fill="#ea4335" aria-hidden="true">'
    '<path d="M22 5.5v13a1.5 1.5 0 0 1-1.5 1.5H19V8.3l-7 5.2-7-5.2V20H3.5'
    'A1.5 1.5 0 0 1 2 18.5v-13A1.5 1.5 0 0 1 3.5 4h.8L12 9.9 19.7 4h.8'
    'A1.5 1.5 0 0 1 22 5.5z"/></svg>'
)


def page(
    title: str,
    body: str,
    depth: int,
    search_page: bool = False,
    with_search: bool = True,
) -> str:
    """Wrap body HTML into the full document shell."""
    up = "../" * depth

    if search_page:
        controls = (
            '<div class="searchwrap">'
            '<input id="q" type="search" autocomplete="off" '
            'placeholder="Alle Ordner durchsuchen (Betreff, Absender, Text, '
            'Anhang)">'
            '<select id="sfolder"><option value="">Alle Ordner</option>'
            "</select></div>"
            '<span id="smeta"></span>'
        )
        scripts = (
            f'<script src="{up}assets/search-index.js"></script>\n'
            f'<script src="{up}assets/minisearch.min.js"></script>\n'
            f'<script src="{up}assets/search.js"></script>'
        )
    else:
        gbtn = (
            f'<a class="btn gsearch" href="{up}search.html">Globale Suche</a>'
            if with_search
            else ""
        )
        ph = (
            "Filtern &middot; Enter = globale Suche"
            if with_search
            else "Filtern"
        )
        controls = (
            '<div class="searchwrap">'
            f'<input id="q" type="search" autocomplete="off" '
            f'placeholder="{ph}">{gbtn}</div>'
        )
        scripts = f'<script src="{up}assets/app.js"></script>'

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="stylesheet" href="{up}assets/style.css">
<script>window.ARCHIVE_ROOT = {json.dumps(up)};</script>
</head>
<body>
<div class="topbar">
  <div class="logo">{GMAIL_SVG}<span>Archiv</span></div>
  {controls}
</div>
{body}
{scripts}
</body>
</html>"""


# --------------------------------------------------------------------------- #
# Folder tree
# --------------------------------------------------------------------------- #

def build_tree(folders: Iterable[str]) -> FolderNode:
    """Build a nested folder tree from dotted IMAP folder names."""
    root = FolderNode(name="", dotted="")
    for dotted in folders:
        if not dotted:
            continue
        node = root
        parts = dotted.split(".")
        for i, part in enumerate(parts):
            if part not in node.children:
                node.children[part] = FolderNode(
                    name=part, dotted=".".join(parts[: i + 1])
                )
            node = node.children[part]
    return root


def walk_tree(node: FolderNode) -> Iterator[FolderNode]:
    """Yield every descendant node of node, depth first, excluding node."""
    for child in sorted(node.children.values(), key=lambda c: c.name.lower()):
        yield child
        yield from walk_tree(child)


def folder_dir(dotted: str) -> str:
    """Map a dotted folder name to its relative output directory."""
    return "/".join(slugify(p) for p in dotted.split("."))


def folder_depth(dotted: str) -> int:
    """Number of path components of a folder's output directory."""
    return len(dotted.split(".")) if dotted else 0


def render_tree(node: FolderNode, active: str, depth: int) -> str:
    """Render the sidebar navigation tree."""
    up = "../" * depth
    items = []
    for child in sorted(node.children.values(), key=lambda c: c.name.lower()):
        href = url_quote(f"{up}{folder_dir(child.dotted)}/index.html")
        cls = []
        if child.dotted == active:
            cls.append("active")
        if child.own == 0:
            cls.append("hollow")
        attr = f' class="{" ".join(cls)}"' if cls else ""
        cnt = f'<span class="cnt">{child.count}</span>' if child.count else ""
        sub = render_tree(child, active, depth)
        items.append(
            f'<li><a href="{html.escape(href)}"{attr}>'
            f"<span>{html.escape(child.name)}</span>{cnt}</a>{sub}</li>"
        )
    return f'<ul class="tree">{"".join(items)}</ul>' if items else ""


def child_links(node: FolderNode, depth: int) -> str:
    """Render cards linking to the direct subfolders of node."""
    if not node.children:
        return ""
    up = "../" * depth
    cards = []
    for child in sorted(node.children.values(), key=lambda c: c.name.lower()):
        href = url_quote(f"{up}{folder_dir(child.dotted)}/index.html")
        cards.append(
            f'<a class="subcard" href="{html.escape(href)}">'
            f'<span class="fn">{html.escape(child.name)}</span>'
            f'<span class="fc">{child.count} Nachricht(en)</span></a>'
        )
    return f'<div class="subs">{"".join(cards)}</div>'


def crumb_trail(dotted: str, depth: int) -> str:
    """Render a clickable breadcrumb path for a folder."""
    up = "../" * depth
    parts = dotted.split(".") if dotted else []
    links = [f'<a href="{html.escape(up)}index.html">Archiv</a>']
    for i, part in enumerate(parts[:-1]):
        sub = ".".join(parts[: i + 1])
        href = url_quote(f"{up}{folder_dir(sub)}/index.html")
        links.append(f'<a href="{html.escape(href)}">{html.escape(part)}</a>')
    tail = html.escape(parts[-1]) if parts else "Archiv"
    return " &rsaquo; ".join(links) + f" &rsaquo; <strong>{tail}</strong>"


# --------------------------------------------------------------------------- #
# Page rendering
# --------------------------------------------------------------------------- #

def render_folder_page(
    node: FolderNode,
    mails: list[ParsedMail],
    tree: FolderNode,
    depth: int,
    with_search: bool,
) -> str:
    """
    Render the message list page for one folder.

    Folders without own messages still get a page; it lists the direct
    subfolders instead, so that sidebar links never dangle.
    """
    dotted = node.dotted
    rows = []
    for m in mails:
        label = primary_label(m.from_raw)
        clip = ' <span class="clip">&#128206;</span>' if m.attachments else ""
        href = url_quote(m.html_name)
        rows.append(
            f'<li><a class="row" href="{html.escape(href)}">'
            f'<span class="av" style="background:{avatar_color(label)}">'
            f"{html.escape(initial_of(m.from_raw))}</span>"
            f'<span class="sender">{html.escape(label)}</span>'
            f'<span class="subj">{html.escape(m.subject)}{clip}</span>'
            f'<span class="when">{html.escape(m.date_display)}</span>'
            f"</a></li>"
        )

    if rows:
        listing = f'<ul class="list">{"".join(rows)}</ul>'
        if node.children:
            listing += child_links(node, depth)
    elif node.children:
        listing = (
            '<div class="empty">Dieser Ordner enthaelt keine Nachrichten, '
            f"aber {len(node.children)} Unterordner "
            f"({node.count} Nachrichten gesamt).</div>"
            + child_links(node, depth)
        )
    else:
        listing = '<div class="empty">Keine Nachrichten in diesem Ordner.</div>'

    summary = f"{len(mails)} Nachricht(en)"
    if node.children and node.count != len(mails):
        summary += f", {node.count} inkl. Unterordner"

    body = f"""
<div class="layout">
  <nav class="sidebar">{render_tree(tree, dotted, depth)}</nav>
  <main class="content">
    <div class="crumb">{crumb_trail(dotted, depth)}
      &nbsp;&middot;&nbsp;{summary}</div>
    {listing}
  </main>
</div>"""
    return page(dotted or "Archiv", body, depth, with_search=with_search)


def render_message_page(
    m: ParsedMail,
    tree: FolderNode,
    depth: int,
    prev_href: str | None,
    next_href: str | None,
    with_search: bool,
) -> str:
    """Render a single message page."""
    atts = ""
    if m.attachments:
        chips = "".join(
            f'<a class="chip" href="{html.escape(url_quote(a.rel_path))}" '
            f'download="{html.escape(a.filename)}">'
            f'<span class="n">{html.escape(a.filename)}</span>'
            f'<span class="s">{html.escape(a.content_type)} &middot; '
            f"{size_str(a.size)}</span></a>"
            for a in m.attachments
        )
        atts = (
            f'<div class="atts"><h3>{len(m.attachments)} Anhang/Anhaenge</h3>'
            f'<div class="chips">{chips}</div></div>'
        )

    cc = (
        f'<div class="line"><b>Cc:</b> {addr_html(m.cc_raw)}</div>'
        if m.cc_raw
        else ""
    )

    nav = []
    if prev_href:
        nav.append(
            f'<a class="btn" href="{html.escape(url_quote(prev_href))}">'
            "&lsaquo; Neuer</a>"
        )
    nav.append('<a class="btn" href="index.html">Zur Liste</a>')
    if next_href:
        nav.append(
            f'<a class="btn" href="{html.escape(url_quote(next_href))}">'
            "&Auml;lter &rsaquo;</a>"
        )

    label = primary_label(m.from_raw)

    eml_link = (
        f'<a href="{html.escape(url_quote(m.eml_rel))}" download>'
        "Original (.eml) laden</a>"
        if m.eml_rel
        else ""
    )

    body = f"""
<div class="layout">
  <nav class="sidebar">{render_tree(tree, m.folder, depth)}</nav>
  <main class="content">
    <div class="nav">{"".join(nav)}</div>
    <article class="msg">
      <h1>{html.escape(m.subject)}</h1>
      <div class="hdr">
        <span class="av" style="background:{avatar_color(label)}">{
          html.escape(initial_of(m.from_raw))}</span>
        <div class="meta">
          <div class="line"><b>{addr_html(m.from_raw)}</b></div>
          <div class="line"><b>An:</b> {addr_html(m.to_raw)}</div>
          {cc}
          <div class="line">{html.escape(m.date_display)}</div>
        </div>
      </div>
      <div class="body">{m.body_html}</div>
      {atts}
      <div class="foot">
        <span>Ordner: {html.escape(m.folder)}</span>
        <span>UID: {html.escape(m.uid)}</span>
        <span>Message-ID: {html.escape(m.message_id)}</span>
        {eml_link}
      </div>
    </article>
  </main>
</div>"""
    return page(m.subject, body, depth, with_search=with_search)


def render_search_page(tree: FolderNode, doc_count: int) -> str:
    """Render the global full-text search page."""
    body = f"""
<div class="layout">
  <nav class="sidebar">{render_tree(tree, "", 0)}</nav>
  <main class="content">
    <div class="crumb"><strong>Globale Volltextsuche</strong>
      &nbsp;&middot;&nbsp;{doc_count} Nachrichten indexiert</div>
    <div id="sresults"></div>
  </main>
</div>"""
    return page("Suche", body, 0, search_page=True)


# --------------------------------------------------------------------------- #
# Metadata loading
# --------------------------------------------------------------------------- #

def load_metadata(archive: Path) -> dict[str, list[dict]]:
    """Collect metadata records grouped by dotted folder name."""
    records: dict[str, dict[str, dict]] = {}

    def ingest(path: Path) -> None:
        """Merge one JSON index file into the record map."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"  ! bad json {path}: {exc}", file=sys.stderr)
            return
        if isinstance(data, dict):
            data = data.get("messages", [])
        if not isinstance(data, list):
            return
        for rec in data:
            if not isinstance(rec, dict):
                continue
            folder = rec.get("folder", "")
            key = f"{rec.get('uid')}|{rec.get('sha256', '')}"
            records.setdefault(folder, {})[key] = rec

    root_meta = archive / "metadata.json"
    if root_meta.exists():
        ingest(root_meta)
    for idx in sorted(archive.rglob("index.json")):
        ingest(idx)

    return {k: list(v.values()) for k, v in records.items()}


def resolve_eml(archive: Path, rec: dict) -> Path | None:
    """Resolve the .eml path of a metadata record against the archive root."""
    raw = rec.get("file") or rec.get("path") or ""
    if not raw:
        return None
    cand = Path(raw)
    if cand.is_absolute() and cand.is_file():
        return cand
    direct = archive / raw
    if direct.is_file():
        return direct
    name = Path(raw).name
    try:
        for hit in archive.rglob(name):
            if hit.is_file():
                return hit
    except OSError:
        pass
    return None


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #

def main() -> int:
    """Entry point."""
    ap = argparse.ArgumentParser(
        description="Render an EML archive into static Gmail-style HTML."
    )
    ap.add_argument("--archive", required=True, type=Path,
                    help="Archive root (contains folders.json / metadata.json)")
    ap.add_argument("--out", required=True, type=Path,
                    help="Output directory for generated HTML")
    ap.add_argument("--copy-eml", action="store_true",
                    help="Copy .eml files into the output tree")
    ap.add_argument("--index-body-chars", type=int, default=20000, metavar="N",
                    help="Max body characters per message in the search index "
                         "(0 = unlimited, default: 20000)")
    ap.add_argument("--no-search", action="store_true",
                    help="Skip generating the global search index")
    ap.add_argument("--minisearch", type=Path, metavar="FILE",
                    help="Path to minisearch.min.js to copy into assets/")
    ap.add_argument("--prune-empty", action="store_true",
                    help="Hide folders that contain no messages at all "
                         "instead of generating stub pages for them")
    args = ap.parse_args()

    archive: Path = args.archive.resolve()
    out: Path = args.out.resolve()
    with_search = not args.no_search

    if not archive.is_dir():
        print(f"Archive not found: {archive}", file=sys.stderr)
        return 1

    out.mkdir(parents=True, exist_ok=True)
    assets = out / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "style.css").write_text(CSS, encoding="utf-8")
    (assets / "app.js").write_text(JS, encoding="utf-8")

    if with_search:
        (assets / "search.js").write_text(SEARCH_JS, encoding="utf-8")
        if args.minisearch and args.minisearch.is_file():
            shutil.copy2(args.minisearch, assets / "minisearch.min.js")
        elif not (assets / "minisearch.min.js").exists():
            (assets / "minisearch.min.js").write_text(
                "/* MiniSearch not bundled - fallback search active. */\n",
                encoding="utf-8",
            )
            print("  i minisearch.min.js fehlt -> Fallback-Suche aktiv")

    # --- folder list --------------------------------------------------------
    folders: list[str] = []
    fj = archive / "folders.json"
    if fj.exists():
        try:
            data = json.loads(fj.read_text(encoding="utf-8"))
            if isinstance(data, list):
                folders = [
                    d if isinstance(d, str) else d.get("name", "")
                    for d in data
                ]
            elif isinstance(data, dict):
                folders = list(data.keys())
        except Exception as exc:
            print(f"  ! bad folders.json: {exc}", file=sys.stderr)
    folders = [f for f in folders if f]

    meta_by_folder = load_metadata(archive)
    for name in meta_by_folder:
        if name and name not in folders:
            folders.append(name)

    tree = build_tree(folders)
    parsed: dict[str, list[ParsedMail]] = {}
    total = 0
    failed = 0

    # --- pass 1: parse and extract -----------------------------------------
    for dotted in folders:
        recs = meta_by_folder.get(dotted, [])
        if not recs:
            continue

        rel_dir = folder_dir(dotted)
        target_dir = out / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        depth = folder_depth(dotted)

        mails: list[ParsedMail] = []
        for rec in recs:
            eml = resolve_eml(archive, rec)
            if eml is None:
                print(f"  ! missing eml for uid {rec.get('uid')} in {dotted}",
                      file=sys.stderr)
                failed += 1
                continue

            uid_slug = slugify(str(rec.get("uid", "0")))
            att_dir = target_dir / "attachments" / f"uid_{uid_slug}"

            # A single malformed message must never abort the whole run.
            try:
                pm = parse_eml(eml, rec, att_dir, args.index_body_chars)
            except Exception as exc:
                print(f"  ! skipped uid {rec.get('uid')} in {dotted}: {exc}",
                      file=sys.stderr)
                failed += 1
                continue
            if pm is None:
                failed += 1
                continue

            pm.folder = dotted
            pm.html_name = f"uid_{uid_slug}.html"
            pm.href = f"{rel_dir}/{pm.html_name}"

            if args.copy_eml:
                src_dir = target_dir / "source"
                src_dir.mkdir(exist_ok=True)
                dst = src_dir / f"uid_{uid_slug}.eml"
                try:
                    shutil.copy2(eml, dst)
                    pm.eml_rel = f"source/{dst.name}"
                except Exception as exc:
                    print(f"  ! copy failed {eml}: {exc}", file=sys.stderr)
                    pm.eml_rel = ""
            else:
                try:
                    rel = Path("/".join([".."] * depth)) \
                        / eml.relative_to(out.parent)
                    pm.eml_rel = rel.as_posix()
                except ValueError:
                    pm.eml_rel = eml.as_uri()

            mails.append(pm)
            total += 1

        if mails:
            mails.sort(key=lambda x: x.date_sort, reverse=True)
            parsed[dotted] = mails

    # --- counts -------------------------------------------------------------
    def set_counts(node: FolderNode) -> int:
        """Aggregate message counts bottom-up and record own counts."""
        node.own = len(parsed.get(node.dotted, []))
        node.count = node.own + sum(
            set_counts(c) for c in node.children.values()
        )
        return node.count

    set_counts(tree)

    # --- optional pruning of completely empty branches ----------------------
    if args.prune_empty:
        def prune(node: FolderNode) -> None:
            """Drop subtrees that hold no messages anywhere."""
            for key in [k for k, c in node.children.items() if c.count == 0]:
                del node.children[key]
            for child in node.children.values():
                prune(child)

        prune(tree)

    # --- pass 2: render every tree node ------------------------------------
    # Iterating the tree (not parsed) guarantees that each sidebar link
    # resolves to an existing index.html, including container-only folders.
    rendered = 0
    stubs = 0

    for node in walk_tree(tree):
        dotted = node.dotted
        mails = parsed.get(dotted, [])
        rel_dir = folder_dir(dotted)
        target_dir = out / rel_dir
        depth = folder_depth(dotted)

        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            (target_dir / "index.html").write_text(
                render_folder_page(node, mails, tree, depth, with_search),
                encoding="utf-8",
            )
            rendered += 1
        except Exception as exc:
            print(f"  ! folder page {dotted}: {exc}", file=sys.stderr)
            continue

        for i, m in enumerate(mails):
            prev_h = mails[i - 1].html_name if i > 0 else None
            next_h = mails[i + 1].html_name if i + 1 < len(mails) else None
            try:
                (target_dir / m.html_name).write_text(
                    render_message_page(
                        m, tree, depth, prev_h, next_h, with_search
                    ),
                    encoding="utf-8",
                )
            except Exception as exc:
                print(f"  ! message page uid {m.uid}: {exc}", file=sys.stderr)

        if mails:
            print(f"  {dotted}: {len(mails)} Mails")
        else:
            stubs += 1
            kind = "Container" if node.children else "leer"
            print(f"  {dotted}: 0 Mails ({kind}, Stub-Seite erzeugt)")

    # --- search index -------------------------------------------------------
    idx_docs = 0
    if with_search:
        docs = build_search_docs(parsed)
        idx_docs, idx_bytes = write_search_index(
            assets, docs, list(parsed.keys())
        )
        (out / "search.html").write_text(
            render_search_page(tree, idx_docs), encoding="utf-8"
        )
        print(f"  Suchindex: {idx_docs} Dokumente, {size_str(idx_bytes)}")

    # --- landing page -------------------------------------------------------
    search_hint = (
        '<p><a class="btn" href="search.html">Globale Volltextsuche '
        f"&middot; {idx_docs} Nachrichten</a></p>"
        if with_search
        else ""
    )

    body = f"""
<div class="layout">
  <nav class="sidebar">{render_tree(tree, "", 0)}</nav>
  <main class="content">
    <div class="crumb"><strong>E-Mail-Archiv</strong></div>
    <div class="empty">
      <p>{total} Nachrichten in {len(parsed)} Ordnern
         ({rendered} Ordnerseiten).</p>
      {search_hint}
      <p>Waehle links einen Ordner.</p>
    </div>
    {child_links(tree, 0)}
  </main>
</div>"""
    (out / "index.html").write_text(
        page("E-Mail-Archiv", body, 0, with_search=with_search),
        encoding="utf-8",
    )

    print(
        f"\nFertig: {total} Mails, {rendered} Ordnerseiten "
        f"({stubs} ohne eigene Mails) -> {out / 'index.html'}"
    )
    if failed:
        print(f"  {failed} Nachrichten konnten nicht verarbeitet werden")
    return 0


if __name__ == "__main__":
    sys.exit(main())