#!/usr/bin/env python3
"""Apply the custom RustDesk server config at CI build time.

This script contains NO server values. The two values come only from
environment variables (GitHub Actions secrets mapped to ``env:`` in the
workflow step). It must never print them, including in error messages.

Target (1.5.5 submodule commit, after recursive checkout):
    libs/hbb_common/src/config.rs

It replaces exactly two lines, by shape, not by value:
    pub const RENDEZVOUS_SERVERS: &[&str] = &[...];
    pub const RS_PUB_KEY: &str = "...";

If either upstream line shape is not found exactly once, or either
secret is empty / has an unexpected shape, the script fails loudly
(non-zero exit) so the job cannot silently produce an upstream-default
binary. Only the two matched lines may change; the total line count and
every other line must be identical before and after. Re-running the
script with the same secrets is a no-op for already-correct lines.

Usage (from the repository root, on any runner):
    python3 .github/scripts/apply-custom-server.py

Required environment:
    RENDEZVOUS_SERVER  bare hostname/IP, no scheme, port, or quotes
    RS_PUB_KEY         Base64-like public key, no whitespace or quotes
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

TARGET_REL = Path("libs/hbb_common/src/config.rs")

# Match the whole line body (without its line ending). The value part is
# deliberately generic: the upstream default value is never embedded
# here, so the script keeps working if the upstream default changes
# shape only in value, and fails loudly if the *shape* changes.
RENDEZVOUS_RE = re.compile(
    r"^(\s*pub const RENDEZVOUS_SERVERS:\s*&\[&str\]\s*=\s*&\[)[^\]]*(\]\s*;)$"
)
PUBKEY_RE = re.compile(
    r'^(\s*pub const RS_PUB_KEY:\s*&str\s*=\s*")[^"]*("\s*;)$'
)


def fail(message: str) -> int:
    # Never include a secret value in any message.
    print(f"apply-custom-server: ERROR: {message}", file=sys.stderr)
    return 2


def read_secret(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    # Tolerate a single trailing newline from secret entry; anything
    # else (internal whitespace, quotes) is rejected below.
    return raw.strip()


def validate_host(value: str) -> bool:
    if not value:
        return False
    if any(ch.isspace() or ch in '"\'\\/:?#@' for ch in value):
        return False
    if value.startswith((".", "-")) or value.endswith((".", "-")):
        return False
    if ".." in value or len(value) > 253:
        return False
    return True


def validate_key(value: str) -> bool:
    if not value:
        return False
    if any(ch.isspace() or ch in '"\'\\' for ch in value):
        return False
    # Base64 alphabet only. Length is intentionally not enforced: the
    # key format is the server's, not this script's, to pin down.
    return re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", value) is not None


def find_root() -> Path:
    workspace = os.environ.get("GITHUB_WORKSPACE")
    candidates = []
    if workspace:
        candidates.append(Path(workspace))
    candidates.append(Path(__file__).resolve().parents[2])
    candidates.append(Path.cwd())
    for root in candidates:
        if (root / TARGET_REL).is_file():
            return root
    return candidates[0]


def main() -> int:
    host = read_secret("RENDEZVOUS_SERVER")
    if host is None or host == "":
        return fail("RENDEZVOUS_SERVER is not set or is empty.")
    if not validate_host(host):
        return fail(
            "RENDEZVOUS_SERVER has an unexpected shape; expected a bare "
            "hostname/IP with no scheme, port, whitespace, or quotes."
        )

    key = read_secret("RS_PUB_KEY")
    if key is None or key == "":
        return fail("RS_PUB_KEY is not set or is empty.")
    if not validate_key(key):
        return fail(
            "RS_PUB_KEY has an unexpected shape; expected a Base64-like "
            "public key with no whitespace or quotes."
        )

    root = find_root()
    target = root / TARGET_REL
    if not target.is_file():
        return fail(f"Target file not found: {TARGET_REL} (repo root: {root})")

    try:
        raw = target.read_bytes()
    except OSError as exc:
        return fail(f"Cannot read {TARGET_REL}: {exc}")
    if b"\x00" in raw:
        return fail(f"{TARGET_REL} contains NUL bytes; refusing to patch.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return fail(f"{TARGET_REL} is not valid UTF-8; refusing to patch.")

    lines = text.splitlines(keepends=True)
    changed: list[int] = []
    new_lines: list[str] = []

    for index, line in enumerate(lines):
        if line.endswith("\r\n"):
            body, ending = line[:-2], "\r\n"
        elif line.endswith(("\n", "\r")):
            body, ending = line[:-1], line[-1]
        else:
            body, ending = line, ""
        match = RENDEZVOUS_RE.match(body)
        if match:
            new_body = match.group(1) + '"' + host + '"' + match.group(2)
            changed.append(index)
            new_lines.append(new_body + ending)
            continue
        match = PUBKEY_RE.match(body)
        if match:
            new_body = match.group(1) + key + match.group(2)
            changed.append(index)
            new_lines.append(new_body + ending)
            continue
        new_lines.append(line)

    rendezvous_hits = sum(
        1 for line in lines if RENDEZVOUS_RE.match(line.rstrip("\r\n"))
    )
    pubkey_hits = sum(
        1 for line in lines if PUBKEY_RE.match(line.rstrip("\r\n"))
    )
    if rendezvous_hits != 1:
        return fail(
            "RENDEZVOUS_SERVERS line shape not found exactly once "
            f"({rendezvous_hits} matches); upstream drift suspected, "
            "refusing to patch."
        )
    if pubkey_hits != 1:
        return fail(
            "RS_PUB_KEY line shape not found exactly once "
            f"({pubkey_hits} matches); upstream drift suspected, "
            "refusing to patch."
        )
    if len(changed) != 2 or len(new_lines) != len(lines):
        return fail("Internal error: expected exactly 2 changed lines.")

    new_text = "".join(new_lines)
    # In-memory post-checks before writing anything. These count
    # occurrences internally and never print the values.
    if new_text.count('"' + host + '"') != 1:
        return fail("Post-check failed for RENDEZVOUS_SERVERS replacement.")
    if new_text.count('"' + key + '"') != 1:
        return fail("Post-check failed for RS_PUB_KEY replacement.")
    if sum(
        1 for index, (before, after) in enumerate(zip(lines, new_lines))
        if before != after and index not in changed
    ) != 0:
        return fail("Post-check failed: a line other than the two "
                    "target lines would change.")

    try:
        tmp = target.with_suffix(".tmp-apply-custom-server")
        tmp.write_bytes(new_text.encode("utf-8"))
        os.replace(tmp, target)
    except OSError as exc:
        return fail(f"Cannot write {TARGET_REL}: {exc}")

    # Redacted summary only: no values, no diff, no file contents.
    print(
        "apply-custom-server: OK: RENDEZVOUS_SERVERS replaced exactly once; "
        f"RS_PUB_KEY replaced exactly once; line count unchanged "
        f"({len(lines)} lines)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
