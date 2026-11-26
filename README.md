# Email Archive

The scripts here can be used to create an Email archive as a static Gmail-like HTML
site that also works when opened directly from the filesystem.

The emails can be taken from an IMAP account, an mbox archive or a PST archive as 
it's created for example by Outlook.

All Python scripts use only the Python standard library.

Please check [this BLOG post](https://botblog.bb-zone.com/2026/11/universal-email-archive.html) for some more information and use-cases of the project.

## How the scripts work together

The scripts split the workflow into two stages:

1. **Acquire or convert messages**
   - `getmail.py` downloads messages from an IMAP account.
   - `mbox2archive.py` converts Apple Mail or Thunderbird `*.mbox` exports.
   - `pst2archive.py` converts messages from a Outlook .pst archive.

2. **Render the normalized archive**
   - `eml2html.py` reads the archive metadata and `.eml` files and creates
     static HTML, including folder pages, message pages, attachments, and a
     full-text search index.

The conversion scripts create the following shared archive layout:

```text
<archive>/
  folders.json
  metadata.json
  index.json              # optional per-folder index created by getmail.py
  mail/                   # used by pst2archive.py
  <folder>/               # folders used by getmail.py and mbox2archive.py
    uid_<n>.eml
```

`folders.json` identifies the folder tree, while `metadata.json` contains
message records. The HTML renderer also scans optional `index.json` files.
Its metadata loader accepts both the list produced by `getmail.py` and the
object containing a `messages` list produced by `mbox2archive.py` and
`pst2archive.py`.

The usual workflow is:

```bash
# Choose one source conversion:
python3 getmail.py config.json

# or:
python3 mbox2archive.py --src ./Emails --out ./archive --dedup

# or:
python3 pst2archive.py --src ./pst_dump --out ./archive --strip-root 1

# Finally render any of the archives above:
python3 eml2html.py --archive ./archive --out ./html
```

## getmail.py

Exports mailbox folders below a configured IMAP root folder to `.eml` files.

It:

- connects with SSL and logs in using credentials in a JSON configuration;
- enumerates the IMAP folder hierarchy and detects the server's delimiter;
- excludes folders outside `root_folder`;
- opens selected folders read-only;
- downloads each UID with `FETCH (RFC822)`;
- writes the raw bytes as `uid_<UID>.eml`;
- creates `folders.json`, `metadata.json`, and a per-folder `index.json`;
- calculates a SHA-256 digest and records UID, UIDVALIDITY, folder, file,
  subject, sender, recipients, date, and Message-ID.

Usage:

```bash
python3 getmail.py config.json
```

The configuration file is a JSON object. `config.json` in this repository
shows the expected placeholders:

```json
{
  "imap_host": "mail.example.com",
  "imap_port": 993,
  "imap_user": "user@example.com",
  "imap_password": "replace-me",
  "root_folder": "INBOX",
  "archive_dir": "/path/to/archive"
}
```

`imap_port` defaults to `993`; the other fields are required. Keep
credentials out of command lines and version control.

## mbox2archive.py

Converts Apple Mail bundles and plain Thunderbird-style mbox files below a
source directory into the shared archive format.

It:

- recursively finds both `*.mbox` directories containing an `mbox` payload and
  plain `*.mbox` files;
- derives dotted folder names from the source path;
- registers container folders in `folders.json`;
- parses and reserializes messages with the Python email library;
- records subject, date, sender, recipients, Message-ID, size, attachments,
  and SHA-256;
- can skip repeated message content with `--dedup`.

Usage:

```bash
python3 mbox2archive.py --src ./Emails --out ./archive
python3 mbox2archive.py --src ./Emails --out ./archive --dedup
python3 mbox2archive.py --src ./Emails --out ./archive --strip-root 1
```

`--strip-root N` removes N leading components from derived folder names.
Messages are given sequential UIDs within the conversion run.

## pst2archive.py

Builds an archive from a `readpst` output tree or any tree of `.eml`/`.msg`
files. It is tolerant of malformed headers and helper files left in the dump.

It:

- recursively scans the source and identifies EML-like files;
- derives a dotted folder name from the source directory hierarchy;
- creates ancestors as container folders;
- copies files by default, or moves them with `--move`;
- renames files to `uid_<n>.eml` unless `--keep-names` is used;
- extracts subject, sender, recipients, date, and Message-ID metadata;
- calculates SHA-256 values and can remove duplicates with `--dedup`;
- writes `folders.json` and `metadata.json` below the output directory.

Usage:

```bash
python3 pst2archive.py --src ./pst_dump --out ./archive
python3 pst2archive.py --src ./pst_dump --out ./archive --strip-root 1
python3 pst2archive.py --src ./pst_dump --out ./archive --move --dedup
python3 pst2archive.py --src ./pst_dump --out ./archive --keep-names
```

`--strip-root 1` is useful when the dump starts with a generic top-level folder
such as `Persoenliche Ordner` that should not appear in the archive tree.

## eml2html.py

Reads a normalized archive and renders a self-contained static HTML site.

It:

- loads `folders.json`, root `metadata.json`, and optional folder
  `index.json` files;
- constructs a hierarchical folder tree, including container-only folders;
- parses MIME messages, plain text and HTML bodies, inline images, and
  attachments;
- creates a landing page, folder index pages, and individual message pages;
- generates relative links that support `file://` as well as hosted use;
- creates `assets/search-index.js` and `assets/search-index.json` for full-text
  search unless `--no-search` is used;
- optionally copies original EML files into the output tree with `--copy-eml`.

Usage:

```bash
python3 eml2html.py --archive ./archive --out ./html
python3 eml2html.py --archive ./archive --out ./html --copy-eml
python3 eml2html.py --archive ./archive --out ./html --prune-empty
python3 eml2html.py --archive ./archive --out ./html --no-search
```

Open `html/index.html` in a browser. Use `--minisearch` to copy a local
MiniSearch build into `html/assets/`; otherwise the renderer leaves a fallback
placeholder and search still falls back to JavaScript-side filtering where
applicable.