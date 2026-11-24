#!/usr/bin/env python3
"""
pst2archive.py - Turn a readpst dump (or any .eml tree) into the archive
layout expected by eml2html.py.

Produces:
    <out>/folders.json     list of dotted folder names
    <out>/metadata.json    one record per message
    <out>/mail/<path>/*.eml

Usage:
    python3 pst2archive.py --src ./pst_dump --out ./archive
    python3 pst2archive.py --src ./pst_dump --out ./archive --strip-root 1
    python3 pst2archive.py --src ./pst_dump --out ./archive --dedup
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import unicodedata
from email import message_from_binary_file, policy
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from pathlib import Path

SAFE = re.compile(r"[^A-Za-z0-9._\- ]+")
WS = re.compile(r"\s+")

# readpst sometimes creates helper files we must ignore
SKIP_NAMES = {"pst2ldif.log", "readpst.log", ".DS_Store", "Thumbs.db"}

# Fallback extraction for message ids the RFC parser chokes on
MSGID_RE = re.compile(r"<([^<>]{1,998})>")


def decode_mime(value) -> str:
    """Decode an RFC2047 header into plain unicode, never raising."""
    if value is None:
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
    text = text.replace("\r", " ").replace("\n", " ")
    return WS.sub(" ", text).strip()


def safe_header(msg, name: str) -> str:
    """
    Fetch a single header as a decoded string.

    Works around CPython bugs in the structured header parser by using
    compat32 semantics and falling back to the raw header list.
    """
    try:
        raw = msg.get(name)
        if raw is not None:
            return decode_mime(raw)
    except Exception:
        pass

    # Last resort: scan the raw header list without any parsing
    try:
        target = name.lower()
        for key, val in msg._headers:          # noqa: SLF001
            if key.lower() == target:
                return decode_mime(val)
    except Exception:
        pass
    return ""


def extract_message_id(msg) -> str:
    """Return a normalised Message-ID, tolerating malformed values."""
    raw = safe_header(msg, "Message-ID")
    if not raw:
        return ""
    m = MSGID_RE.search(raw)
    if m:
        return f"<{m.group(1).strip()}>"
    return raw.strip()


def parse_date(raw: str) -> str:
    """Convert an RFC2822 date into ISO 8601, or return an empty string."""
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
    except Exception:
        return ""
    if dt is None:
        return ""
    try:
        return dt.isoformat()
    except Exception:
        return ""


def sanitize_component(name: str) -> str:
    """Make a single path component safe for any filesystem."""
    name = unicodedata.normalize("NFC", name)
    name = SAFE.sub("_", name).strip(" ._")
    return name or "unnamed"


def dotted_from_parts(parts: list[str]) -> str:
    """Join path components into an IMAP-style dotted folder name."""
    return ".".join(sanitize_component(p) for p in parts)


def sha256_of(path: Path) -> str:
    """Compute the SHA-256 of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_eml(path: Path) -> bool:
    """Heuristically decide whether a file is an RFC822 message."""
    try:
        if not path.is_file() or path.name in SKIP_NAMES:
            return False
    except OSError:
        return False

    if path.suffix.lower() in (".eml", ".msg"):
        return True
    if path.suffix:
        return False

    try:
        with path.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False

    return b":" in head and (
        b"From:" in head
        or b"Received:" in head
        or b"Subject:" in head
        or b"Message-ID:" in head
    )


def read_headers(path: Path) -> dict | None:
    """
    Extract the headers needed for the metadata record.

    Returns None only if the file cannot be opened at all; malformed
    headers yield empty strings instead of aborting.
    """
    try:
        with path.open("rb") as fh:
            # compat32 keeps headers as plain strings and never invokes
            # the fragile RFC5322 structured parser.
            msg = message_from_binary_file(fh, policy=policy.compat32)
    except Exception as exc:
        print(f"  ! open {path.name}: {exc}", file=sys.stderr)
        return None

    raw_date = safe_header(msg, "Date")

    return {
        "subject": safe_header(msg, "Subject"),
        "from": safe_header(msg, "From"),
        "to": safe_header(msg, "To"),
        "cc": safe_header(msg, "Cc"),
        "date": raw_date,
        "date_iso": parse_date(raw_date),
        "message_id": extract_message_id(msg),
    }


def main() -> int:
    """Entry point."""
    ap = argparse.ArgumentParser(
        description="Build an eml2html-compatible archive from an .eml tree."
    )
    ap.add_argument("--src", required=True, type=Path,
                    help="readpst output directory")
    ap.add_argument("--out", required=True, type=Path,
                    help="Archive directory to create")
    ap.add_argument("--strip-root", type=int, default=0, metavar="N",
                    help="Drop N leading path components, e.g. 1 to remove "
                         "'Persoenliche Ordner'")
    ap.add_argument("--move", action="store_true",
                    help="Move instead of copy the .eml files")
    ap.add_argument("--keep-names", action="store_true",
                    help="Keep original filenames instead of uid_<n>.eml")
    ap.add_argument("--dedup", action="store_true",
                    help="Skip messages whose SHA-256 was already seen")
    ap.add_argument("--progress", type=int, default=500, metavar="N",
                    help="Print a progress line every N messages")
    args = ap.parse_args()

    src: Path = args.src.resolve()
    out: Path = args.out.resolve()
    mail_root = out / "mail"

    if not src.is_dir():
        print(f"Source not found: {src}", file=sys.stderr)
        return 1

    mail_root.mkdir(parents=True, exist_ok=True)

    records: list[dict] = []
    folders: set[str] = set()
    seen_hashes: set[str] = set()
    uid = 1
    skipped = 0
    deduped = 0

    try:
        candidates = sorted(src.rglob("*"))
    except OSError as exc:
        print(f"Cannot scan source: {exc}", file=sys.stderr)
        return 1

    for path in candidates:
        if not is_eml(path):
            continue

        try:
            rel_parts = list(path.relative_to(src).parent.parts)
        except ValueError:
            skipped += 1
            continue

        rel_parts = rel_parts[args.strip_root:]
        if not rel_parts:
            rel_parts = ["INBOX"]

        dotted = dotted_from_parts(rel_parts)

        # Register every ancestor so container folders appear in the tree
        acc: list[str] = []
        for part in dotted.split("."):
            acc.append(part)
            folders.add(".".join(acc))

        dest_dir = mail_root / Path(*[sanitize_component(p)
                                      for p in rel_parts])
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"  ! mkdir {dest_dir}: {exc}", file=sys.stderr)
            skipped += 1
            continue

        name = path.name if args.keep_names else f"uid_{uid}.eml"
        if not name.lower().endswith(".eml"):
            name = f"{name}.eml"

        dest = dest_dir / name
        n = 1
        while dest.exists():
            dest = dest_dir / f"{Path(name).stem}_{n}.eml"
            n += 1

        try:
            if args.move:
                shutil.move(str(path), str(dest))
            else:
                shutil.copy2(path, dest)
        except Exception as exc:
            print(f"  ! copy {path.name}: {exc}", file=sys.stderr)
            skipped += 1
            continue

        try:
            digest = sha256_of(dest)
        except Exception as exc:
            print(f"  ! hash {dest.name}: {exc}", file=sys.stderr)
            digest = ""

        if args.dedup and digest and digest in seen_hashes:
            try:
                dest.unlink()
            except OSError:
                pass
            deduped += 1
            continue
        if digest:
            seen_hashes.add(digest)

        hdr = read_headers(dest)
        if hdr is None:
            hdr = {
                "subject": "", "from": "", "to": "", "cc": "",
                "date": "", "date_iso": "", "message_id": "",
            }
            skipped += 1

        try:
            size = dest.stat().st_size
        except OSError:
            size = 0

        rec = {
            "uid": uid,
            "folder": dotted,
            "file": dest.relative_to(out).as_posix(),
            "sha256": digest,
            "size": size,
        }
        rec.update(hdr)
        records.append(rec)
        uid += 1

        if args.progress and uid % args.progress == 0:
            print(f"  ... {uid} Nachrichten", flush=True)

    records.sort(key=lambda r: (r["folder"], r.get("date_iso") or ""))

    try:
        (out / "folders.json").write_text(
            json.dumps(sorted(folders), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (out / "metadata.json").write_text(
            json.dumps({"messages": records}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"Cannot write metadata: {exc}", file=sys.stderr)
        return 1

    print(f"\nFertig: {len(records)} Nachrichten, {len(folders)} Ordner")
    if deduped:
        print(f"  {deduped} Duplikate entfernt")
    if skipped:
        print(f"  {skipped} problematisch (Header leer oder uebersprungen)")
    print(f"  -> {out / 'metadata.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())