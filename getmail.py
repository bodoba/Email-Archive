#!/usr/bin/env python3

"""
Export mailboxes below an IMAP root folder into a local .eml archive.

The script opens an encrypted IMAP connection, discovers the account's folder
hierarchy, downloads every message from the selected folders, and writes:

* one RFC 822 message file per UID in an on-disk folder mirroring the mailbox;
* an index.json file containing metadata for the messages in one mailbox;
* a folders.json file containing all selected mailbox names;
* a metadata.json file containing a flat list of all exported messages.

The expected command line is:

    python3 getmail.py config.json

The JSON configuration must contain imap_host, imap_user, imap_password,
archive_dir, and root_folder.  imap_port is optional and defaults to 993.
"""

import email
import hashlib
import imaplib
import json
import pathlib
import re
import sys


def load_config(filename):
    """
    Read and decode the JSON configuration file.

    Opening the file as UTF-8 makes the interpretation of account names,
    passwords, paths, and other configuration text independent of the machine's
    locale.  json.load() also returns ordinary Python values for the script to
    use below, such as strings and (possibly) numeric port values.
    """

    with open(filename, "r", encoding="utf-8") as fp:
        return json.load(fp)


def sanitize_path_component(name):
    """
    Replace characters that cannot safely be used in a local path component.

    Mailbox names can contain characters that are reserved or problematic on
    common filesystems.  Backslash, colon, asterisk, question mark, double
    quote, less-than, greater-than, and pipe are normalized to underscores.
    Note that this does not make every path universally portable: it is a
    conservative in-script filename normalization rather than a complete
    cross-platform filesystems sanitization layer.
    """

    return re.sub(r'[\\:*?"<>|]', "_", name)


def header_to_str(message, name):
    """
    Return a message header as text, or an empty string if it is absent.

    email.Message.get() returns None when the requested header is not present,
    while str() provides a stable textual representation for headers that are
    present.  Keeping this policy in one helper ensures that metadata JSON
    always contains a string (instead of a JSON null value) for missing fields.
    """

    value = message.get(name)

    if value is None:
        return ""

    return str(value)


def parse_folder_entry(raw):
    """
    Parse one entry returned by IMAP LIST into a small dictionary.

    IMAP LIST responses contain flags, a hierarchy delimiter, and a mailbox
    name.  The regular expression handles the regular quoted response form:

        (flags) "delimiter" "mailbox name"

    The utf-8 decode uses replacement characters for malformed byte sequences
    so that an unusual server response does not abort the entire export.
    """

    text = raw.decode("utf-8", errors="replace")

    # Group 1 is the parenthesized flags, group 2 is the separator/delimiter,
    # and group 3 is the mailbox name.  The trailing optional quotes allow
    # servers to omit or include quotes around the final name field.
    m = re.match(r'\((.*?)\)\s+"(.*)"\s+"?(.*?)"?$', text)

    if not m:
        return None

    return {
        "flags": m.group(1),
        "delimiter": m.group(2),
        "name": m.group(3)
    }


def get_folders(imap):
    """
    Ask the server for every mailbox and parse all successfully recognized rows.

    imaplib.list() returns an IMAP status plus a list of raw LIST responses.
    A non-OK status means that the server rejected the folder listing; the
    caller can then distinguish this infrastructure failure from an empty or
    unparseable result.  Individual malformed entries are silently skipped by
    parse_folder_entry().
    """

    status, folders = imap.list()

    if status != "OK":
        raise RuntimeError("IMAP LIST fehlgeschlagen")

    result = []

    for folder in folders:

        info = parse_folder_entry(folder)

        # A malformed or unrecognized server row is not a folder usable by
        # this script, so it is ignored rather than preventing valid rows from
        # being processed.
        if info is not None:
            result.append(info)

    return result


def get_hierarchy_separator(folder_infos):
    """
    Find the mailbox hierarchy delimiter reported by the server.

    Folder names use this separator for their hierarchical structure (often
    "/" or ".").  The script examines parsed LIST entries until it finds a
    non-empty, non-NIL delimiter.  "/" is used as a conservative fallback when
    the server provides no usable hierarchy information.
    """

    for info in folder_infos:

        delim = info["delimiter"]

        if delim and delim.upper() != "NIL":
            return delim

    return "/"


def folder_below_root(folder, root, separator):
    """
    Decide whether a mailbox is the root itself or is below that root.

    For hierarchy separator "/", root "Archive" includes "Archive" and
    "Archive/2025", but not "ArchiveOther".  Appending the separator prevents
    similarly named siblings from being mistaken for descendants.
    """

    return (
        folder == root
        or folder.startswith(root + separator)
    )


def folder_to_local_path(folder, separator, archive_dir):
    """
    Translate an IMAP folder hierarchy into a local archive directory.

    First, server-specific separators are normalized to forward slashes.
    Then, empty path components are discarded and each remaining component is
    sanitized.  joinpath() combines those components beneath archive_dir,
    avoiding ad-hoc string concatenation and letting pathlib handle separators.
    """

    folder = folder.replace(separator, "/")

    components = [
        sanitize_path_component(x)
        for x in folder.split("/")
        if x
    ]

    return archive_dir.joinpath(*components)


def sha256_bytes(data):
    """
    Calculate a hexadecimal SHA-256 digest for raw message bytes.

    The digest is useful for integrity checks and identifying duplicate or
    previously downloaded message content.  hashlib.sha256 operates on bytes,
    which is why raw RFC 822 data is passed to it rather than a decoded string.
    """

    return hashlib.sha256(data).hexdigest()


def save_json(path, obj):
    """
    Serialize a Python object to a UTF-8 JSON file.

    indent=2 makes the generated archive metadata human-readable, while
    ensure_ascii=False preserves real Unicode characters instead of converting
    them to ASCII escape sequences.  The file is opened only for this write,
    and json.dump() performs the actual serialization.
    """

    with open(path, "w", encoding="utf-8") as fp:

        json.dump(
            obj,
            fp,
            indent=2,
            ensure_ascii=False
        )


def export_folder(
    imap,
    folder,
    separator,
    archive_dir,
    global_metadata
):
    """
    Export all messages from one selected mailbox into the archive.

    The mailbox is opened read-only, so message flags and server state should
    not be modified merely by downloading data.  For each UID, the complete
    RFC 822 representation is written as <UID>.eml and selected headers are
    collected in JSON records.  Per-folder and global metadata lists are kept
    separate at first, then written as index.json and metadata.json by main().
    """

    print(f"\nExportiere: {folder}")

    # Folder names are IMAP strings, so quote them before passing them to
    # imap.select().  readonly=True is passed as IMAP SELECT's read-only mode
    # rather than attempting to implement that restriction locally.
    status, _ = imap.select(
        f'"{folder}"',
        readonly=True
    )

    if status != "OK":

        print("  Fehler beim Öffnen")

        return

    # UID SEARCH ALL asks for every message in the currently selected mailbox.
    # Using UIDs instead of sequence numbers makes each .eml filename stable
    # with respect to mailbox modifications such as additions and deletions.
    status, uid_data = imap.uid(
        "SEARCH",
        None,
        "ALL"
    )

    if status != "OK":

        print("  SEARCH fehlgeschlagen")

        return

    # UID SEARCH normally returns one bytes row containing whitespace-separated
    # UIDs.  Each UID is also bytes and must be decoded before including it in
    # JSON or constructing a text filename.
    uids = uid_data[0].split()

    print(f"  {len(uids)} Nachrichten")

    # Recreate the server mailbox hierarchy below the configured archive root,
    # while replacing unsafe local path characters through folder_to_local_path().
    local_folder = folder_to_local_path(
        folder,
        separator,
        archive_dir
    )

    local_folder.mkdir(
        parents=True,
        exist_ok=True
    )

    folder_meta = []

    # UIDVALIDITY identifies a mailbox generation.  It is stored with every
    # record because a UID is only meaningfully stable within the same UID
    # validity period.
    uidvalidity = None

    try:

        # imaplib.response() returns server response data for a named response
        # code.  UIDVALIDITY is normally available after SELECT, although servers
        # or response parsing can vary, hence the defensive fallback.
        status, response = imap.response("UIDVALIDITY")

        if response:
            uidvalidity = str(response[0])

    except Exception:
        # UIDVALIDITY is optional metadata: failure to read it must not prevent
        # the message files and remaining metadata from being exported.
        pass

    for index, uid in enumerate(uids, start=1):
        try:

            # UID FETCH (RFC822) requests the complete raw message.  "RFC822" is
            # the IMAP body section used here to retain the full email, not only
            # a header or body excerpt.
            status, data = imap.uid(
                "FETCH",
                uid,
                "(RFC822)"
            )

            if status != "OK":
                continue

            # imaplib commonly represents a fetch result as nested tuple/list
            # data.  data[0][1] is the raw message bytes for this response shape.
            raw_mail = data[0][1]

            uid_str = uid.decode()

            sha256 = sha256_bytes(raw_mail)

            # Prefixing the UID prevents it from being confused with arbitrary
            # file names and makes the provenance of a downloaded message clear.
            filename = f"uid_{uid_str}.eml"

            eml_file = local_folder / filename

            with open(eml_file, "wb") as fp:
                fp.write(raw_mail)

            # Parse only after the original bytes are safely stored.  This
            # preserves the exact server/download representation and lets the
            # email module extract a small set of text metadata independently.
            msg = email.message_from_bytes(raw_mail)

            record = {
                "uid": uid_str,
                "uidvalidity": uidvalidity,
                "sha256": sha256,
                "folder": folder,
                # Store a path relative to the archive root so the metadata
                # remains usable if the whole archive is moved to another base
                # directory.
                "file": str(
                    eml_file.relative_to(archive_dir)
                ),
                "subject": header_to_str(msg, "Subject"),
                "from": header_to_str(msg, "From"),
                "to": header_to_str(msg, "To"),
                "date": header_to_str(msg, "Date"),
                "message_id": header_to_str(
                    msg,
                    "Message-ID"
                )
            }

            # Append to both collections: the folder copy supports index.json,
            # while the global copy supplies one combined metadata.json.
            folder_meta.append(record)
            global_metadata.append(record)

            if index % 100 == 0:

                # Progress output is deliberately reduced to every 100 messages
                # for large mailboxes, avoiding excessive terminal noise.
                print(
                    f"  {index}/{len(uids)}"
                )

        except Exception as exc:

            # A bad single UID or malformed fetch must not abort the remaining
            # mailbox.  uid.decode() is used here in an informational message
            # and is not persisted as part of the record.
            print(
                f"  Fehler UID {uid.decode()}: {exc}"
            )

    # Writing the per-folder index after the loop means that successfully
    # processed messages are retained even if later UIDs fail or the server
    # returns an incomplete result.
    save_json(
        local_folder / "index.json",
        folder_meta
    )


def main():
    """
    Coordinate configuration loading, IMAP connection, folder selection, export,
    and final archive metadata generation.

    This function is the script entry point for normal command-line execution.
    It intentionally exits with a nonzero status for command-line or no-root-
    matches errors, while individual folder/message failures are reported and
    allow best-effort export to continue.
    """

    if len(sys.argv) != 2:

        print(
            "Usage: export_imap.py config.json"
        )

        sys.exit(1)

    cfg = load_config(sys.argv[1])

    # Resolve the configured archive directory as a pathlib.Path so later joins
    # and relative-path calculations use consistent cross-platform path objects.
    archive_dir = pathlib.Path(
        cfg["archive_dir"]
    )

    # mkdir(parents=True) creates missing parent directories, while
    # exist_ok=True makes rerunning the script safe if the root already exists.
    archive_dir.mkdir(
        parents=True,
        exist_ok=True
    )

    print(
        f"Verbinde zu {cfg['imap_host']}"
    )

    # IMAP4_SSL establishes TLS before authentication.  cfg.get() supplies
    # port 993 only when the optional imap_port setting is omitted.
    imap = imaplib.IMAP4_SSL(
        cfg["imap_host"],
        cfg.get("imap_port", 993)
    )

    # Authentication credentials are read solely from the caller's JSON config;
    # they are not written to or embedded in exported message metadata.
    imap.login(
        cfg["imap_user"],
        cfg["imap_password"]
    )

    # Discover folders before selecting one because the hierarchy separator
    # is returned by the server and may differ from the customary slash.
    folder_infos = get_folders(imap)

    separator = get_hierarchy_separator(
        folder_infos
    )

    print(
        f"IMAP Separator: '{separator}'"
    )

    # Filter the complete LIST result to the configured root and its descendants.
    # folder_below_root() prevents a sibling with a matching string prefix from
    # being included accidentally.
    selected = []

    for info in folder_infos:

        folder = info["name"]

        if folder_below_root(
            folder,
            cfg["root_folder"],
            separator
        ):
            selected.append(folder)

    if not selected:

        print(
            "Startordner nicht gefunden"
        )

        sys.exit(1)

    # This manifest is written before message export so it records exactly which
    # mailboxes were selected for this run, even if a later folder export fails.
    save_json(
        archive_dir / "folders.json",
        selected
    )

    # metadata is passed by reference to export_folder(), allowing each function
    # call to append message records to this shared, flat list.
    metadata = []

    for folder in selected:

        export_folder(
            imap,
            folder,
            separator,
            archive_dir,
            metadata
        )

    # The final flat metadata index is saved once all selected folders have been
    # processed, and therefore represents every successfully exported message.
    save_json(
        archive_dir / "metadata.json",
        metadata
    )

    # Logout cleanly closes the server session after all fetches and JSON writes.
    imap.logout()

    print()
    # Report the total number of message records successfully created.  This
    # count excludes selected folders for which no messages were written and
    # individual UIDs that failed during fetch/export processing.
    print(
        f"Export fertig: "
        f"{len(metadata)} Nachrichten"
    )


if __name__ == "__main__":
    main()