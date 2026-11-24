#!/usr/bin/env python3
"""Convert Apple Mail or Thunderbird mbox exports into an EML archive.

Usage::

    python3 mbox2archive.py --src ./Emails --out ./archive [--dedup]
                            [--strip-root 1]

The script is intentionally tolerant of malformed headers and processes
messages independently so one bad message does not abort the archive.
"""

from __future__ import annotations

# Standard-library imports only.
import argparse
import hashlib
import json
import mailbox
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

SAFE_CHARS = re.compile(r"[^A-Za-z0-9._\- ]+")
MSGID_RE = re.compile(r"<([^<>]{1,998})>")


def decode_mime(value) -> str:
    """Decode an RFC 2047 header value into Unicode.

    @param value Header value to decode.
    @return Decoded text, or an empty string.
    """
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
    return text.replace("\r", " ").replace("\n", " ").strip()


def raw_header(msg: Message, name: str) -> str:
    """Return an undecoded raw header value.

    @param msg Message to inspect.
    @param name Header name.
    @return Raw header text, or an empty string.
    """
    target = name.lower()
    try:
        for key, val in msg._headers:            # noqa: SLF001
            if key.lower() == target:
                return val if isinstance(val, str) else str(val)
    except Exception:
        pass
    return ""


def safe_header(msg: Message, name: str) -> str:
    """Return a decoded header without raising on parser defects.

    @param msg Message to inspect.
    @param name Header name.
    @return Header text, or an empty string.
    """
    try:
        value = msg.get(name)
        if value is not None:
            return decode_mime(value)
    except Exception:
        pass
    return decode_mime(raw_header(msg, name))


def safe_message_id(msg: Message) -> str:
    """Extract and normalize a Message-ID.

    @param msg Message to inspect.
    @return Normalized Message-ID, or an empty string.
    """
    raw = raw_header(msg, "Message-ID").replace("\r", " ").replace("\n", " ")
    raw = raw.strip()
    if not raw:
        return ""
    m = MSGID_RE.search(raw)
    return f"<{m.group(1).strip()}>" if m else raw


def safe_addrs(value: str) -> str:
    """Normalize an address header without raising.

    @param value Address header text.
    @return Normalized address list or the original value.
    """
    if not value:
        return ""
    try:
        pairs = getaddresses([value])
    except Exception:
        return value
    out = []
    for name, mail in pairs:
        name, mail = name.strip(), mail.strip()
        if name and mail:
            out.append(f"{name} <{mail}>")
        elif mail or name:
            out.append(mail or name)
    return ", ".join(out) or value


def iso_date(msg: Message) -> tuple[str, str]:
    """Return the raw Date header and an ISO 8601 sort key.

    @param msg Message to inspect.
    @return Pair of raw date text and sortable date text.
    """
    raw = raw_header(msg, "Date").strip()
    if not raw:
        return "", ""
    try:
        dt = parsedate_to_datetime(raw)
        if dt is None:
            return raw, ""
        return raw, dt.isoformat()
    except Exception:
        return raw, ""


def slugify(value: str, maxlen: int = 80) -> str:
    """Return a filesystem-safe, truncated path component.

    @param value Folder or file component.
    @param maxlen Maximum result length.
    @return Sanitized path component.
    """
    value = value.replace("/", "_").replace("\\", "_")
    value = SAFE_CHARS.sub("_", value).strip(" ._")
    return (value or "unnamed")[:maxlen]


@dataclass
class MailMeta:
    """Metadata record for one converted message."""

    uid: int
    folder: str
    file: str
    sha256: str
    subject: str = ""
    date: str = ""
    date_iso: str = ""
    message_id: str = ""
    sender: str = field(default="", metadata={"json": "from"})
    to: str = ""
    cc: str = ""
    size: int = 0
    has_attachments: bool = False

    def to_json(self) -> dict:
        """Serialize the record using the expected JSON key names.

        @return Message metadata dictionary.
        """
        data = asdict(self)
        data["from"] = data.pop("sender")
        return data


def find_mboxes(src: Path) -> list[tuple[Path, list[str]]]:
    """Find Apple Mail bundles and plain mbox files below a source path.

    @param src Source directory.
    @return Pairs of mbox paths and relative folder path components.
    """
    results: list[tuple[Path, list[str]]] = []

    for bundle in sorted(src.rglob("*.mbox")):
        if not bundle.is_dir():
            continue

        data = bundle / "mbox"
        if not data.is_file():
            continue

        rel = bundle.relative_to(src)
        parts = [
            p[:-5] if p.lower().endswith(".mbox") else p
            for p in rel.parts
        ]
        results.append((data, parts))

    for plain in sorted(src.rglob("*.mbox")):
        if plain.is_file():
            rel = plain.relative_to(src)
            parts = list(rel.parts[:-1]) + [plain.stem]
            results.append((plain, parts))

    return results


def dotted_name(parts: list[str], strip_root: int) -> str:
    """Convert path components into a dotted folder name.

    @param parts Folder path components.
    @param strip_root Number of leading components to remove.
    @return Dotted folder name.
    """
    use = parts[strip_root:] if strip_root < len(parts) else parts[-1:]
    cleaned = [p for p in use if p and p not in (".", "..")]
    return ".".join(cleaned) or "INBOX"


def container_folders(dotted: str) -> list[str]:
    """Return proper ancestor folder names.

    @param dotted Dotted folder name.
    @return Ancestor folder names.
    """
    parts = dotted.split(".")
    return [".".join(parts[: i + 1]) for i in range(len(parts) - 1)]


def has_attachment(msg: Message) -> bool:
    """Detect attachment MIME parts or file names.

    @param msg Message to inspect.
    @return True if an attachment is indicated.
    """
    try:
        if not msg.is_multipart():
            return False
        for part in msg.walk():
            try:
                if part.is_multipart():
                    continue
                disp = (part.get_content_disposition() or "").lower()
                if disp == "attachment":
                    return True
                if part.get_filename():
                    return True
            except Exception:
                raw = raw_header(part, "Content-Disposition").lower()
                if "attachment" in raw or "filename" in raw:
                    return True
    except Exception:
        return False
    return False


def message_bytes(msg: Message) -> bytes:
    """Serialize a message to RFC 822 bytes.

    @param msg Message to serialize.
    @return Serialized bytes, or an empty byte string on failure.
    """
    try:
        from email.generator import BytesGenerator
        import io
        buf = io.BytesIO()
        gen = BytesGenerator(buf, mangle_from_=False, maxheaderlen=0)
        gen.flatten(msg)
        return buf.getvalue()
    except Exception:
        try:
            return msg.as_string().encode("utf-8", "replace")
        except Exception:
            return b""


def convert_mbox(
    data_file: Path,
    dotted: str,
    out_root: Path,
    seen: set[str] | None,
    uid_start: int,
) -> tuple[list[MailMeta], int, int]:
    """Convert one mbox file into EML files and metadata records.

    @param data_file Mbox payload path.
    @param dotted Dotted folder name.
    @param out_root Archive output directory.
    @param seen Optional set of SHA-256 digests already written.
    @param uid_start First UID for this mbox.
    @return Metadata records, next UID, and failure count.
    """
    target_dir = out_root / slugify(dotted, maxlen=200)
    target_dir.mkdir(parents=True, exist_ok=True)

    records: list[MailMeta] = []
    uid = uid_start
    failed = 0

    try:
        box = mailbox.mbox(str(data_file), create=False)
    except Exception as exc:
        print(f"  ! cannot open {data_file}: {exc}", file=sys.stderr)
        return records, uid, 1

    try:
        keys = list(box.keys())
    except Exception as exc:
        print(f"  ! cannot enumerate {data_file}: {exc}", file=sys.stderr)
        box.close()
        return records, uid, 1

    for key in keys:
        try:
            msg = box.get_message(key)
        except Exception as exc:
            print(f"  ! read {dotted}[{key}]: {exc}", file=sys.stderr)
            failed += 1
            continue

        try:
            blob = message_bytes(msg)
            if not blob:
                raise ValueError("empty serialisation")

            digest = hashlib.sha256(blob).hexdigest()
            if seen is not None:
                if digest in seen:
                    continue
                seen.add(digest)

            name = f"uid_{uid}.eml"
            (target_dir / name).write_bytes(blob)

            raw_date, date_iso = iso_date(msg)
            records.append(
                MailMeta(
                    uid=uid,
                    folder=dotted,
                    file=f"{target_dir.name}/{name}",
                    sha256=digest,
                    subject=safe_header(msg, "Subject"),
                    date=raw_date,
                    date_iso=date_iso,
                    message_id=safe_message_id(msg),
                    sender=safe_addrs(safe_header(msg, "From")),
                    to=safe_addrs(safe_header(msg, "To")),
                    cc=safe_addrs(safe_header(msg, "Cc")),
                    size=len(blob),
                    has_attachments=has_attachment(msg),
                )
            )
            uid += 1
        except Exception as exc:
            print(f"  ! convert {dotted}[{key}]: {exc}", file=sys.stderr)
            failed += 1
            continue

    box.close()
    return records, uid, failed


def main() -> int:
    """Parse command-line arguments and create the archive.

    @return 0 on success, or 1 for unusable input.
    """
    ap = argparse.ArgumentParser(
        description="Convert an mbox export into the eml2html archive layout."
    )
    ap.add_argument("--src", required=True, type=Path,
                    help="Root directory containing *.mbox bundles")
    ap.add_argument("--out", required=True, type=Path,
                    help="Archive output directory")
    ap.add_argument("--strip-root", type=int, default=0, metavar="N",
                    help="Drop the first N path components from folder names")
    ap.add_argument("--dedup", action="store_true",
                    help="Skip messages whose SHA-256 was already written")
    args = ap.parse_args()

    src: Path = args.src.resolve()
    out: Path = args.out.resolve()

    if not src.is_dir():
        print(f"Source not found: {src}", file=sys.stderr)
        return 1

    boxes = find_mboxes(src)
    if not boxes:
        print(f"No .mbox bundles found below {src}", file=sys.stderr)
        return 1

    out.mkdir(parents=True, exist_ok=True)

    seen: set[str] | None = set() if args.dedup else None
    all_meta: list[MailMeta] = []
    folders: set[str] = set()
    uid = 1
    failed = 0

    print(f"{len(boxes)} mbox folder(s) found\n")

    for data_file, parts in boxes:
        dotted = dotted_name(parts, args.strip_root)
        folders.add(dotted)
        folders.update(container_folders(dotted))

        recs, uid, bad = convert_mbox(data_file, dotted, out, seen, uid)
        all_meta.extend(recs)
        failed += bad
        print(f"  {dotted}: {len(recs)} message(s)")

    counts: dict[str, int] = {f: 0 for f in folders}
    for rec in all_meta:
        counts[rec.folder] = counts.get(rec.folder, 0) + 1

    folder_list = [
        {"name": name, "messages": counts.get(name, 0)}
        for name in sorted(folders)
    ]
    (out / "folders.json").write_text(
        json.dumps(folder_list, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    payload = {
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": str(src),
        "count": len(all_meta),
        "messages": [rec.to_json() for rec in all_meta],
    }
    (out / "metadata.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(
        f"\nDone: {len(all_meta)} message(s) in {len(folders)} folder(s)"
        f" -> {out}"
    )
    if failed:
        print(f"  {failed} message(s) could not be converted")
    return 0


if __name__ == "__main__":
    sys.exit(main())