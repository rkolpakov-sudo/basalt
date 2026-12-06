#!/usr/bin/env python3
"""Refresh the `basalt` provider's model list in the DeepSeek Harness profile.

The DeepSeek Harness (``dsh``) has no native background refresh for custom
pi-ai routes: its Models page fetches the provider's listing once at setup
and stores the chosen models in
``~/.dsh/profiles/desktop/cordis.patch.yml``. This script keeps that static
list in step with what the local Basalt server actually serves, without
hand-editing the file:

  1. ``GET http://127.0.0.1:8080/v1/models`` -- the authoritative source.
  2. Replace the ``basalt`` provider's ``models:`` list with the fresh list.
  3. Leave every other entry, comment, and line untouched.

Guards:

* If Basalt is unreachable or its listing is unusable, the file is left
  alone (exit 2). A server that is down must never erase a working list.
* If the ``basalt:`` provider block is absent, the file is left alone (exit
  3). Deleting the provider is a deliberate user action; this script never
  resurrects one.
* Nothing is rewritten when the list would not change.

Before every write the file is copied next to itself as ``.bak-refresh``.

Usage::

    python tools/dsh_refresh_models.py [--patch <path>] [--base <url>]
                                       [--dry-run]

Exit codes: 0 ok (changed or unchanged), 2 fetch/parse failure, 3 structure
failure.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request

DEFAULT_PATCH = os.path.join(
    os.path.expanduser("~"), ".dsh", "profiles", "desktop", "cordis.patch.yml"
)
DEFAULT_BASE = "http://127.0.0.1:8080/v1"
DEFAULT_CONTEXT = 131072
FETCH_TIMEOUT_S = 5.0

PROVIDER_INDENT = 6  # "      basalt:" under providers: at 6 spaces
FIELD_INDENT = 8  # "        models:"
ENTRY_INDENT = 10  # "          - id: ..."


def fail(code: int, message: str) -> "NoReturn":
    print(f"dsh_refresh_models: {message}", file=sys.stderr)
    sys.exit(code)


def quoted(text: str) -> str:
    """One double-quoted YAML scalar."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fetch_models(base: str) -> list[dict]:
    url = base.rstrip("/") + "/models"
    with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_S) as response:
        body = json.loads(response.read().decode("utf-8"))
    if not isinstance(body, dict):
        fail(2, f"listing from {url} is not an object")
    entries = body.get("data")
    if not isinstance(entries, list):
        # The pi-ai discovery path also accepts an enriched "models" object;
        # the basalt server emits a "data" array, but keep the guard useful.
        models = body.get("models")
        if isinstance(models, list):
            entries = models
        elif isinstance(models, dict):
            entries = [{"id": key, **(v if isinstance(v, dict) else {})} for key, v in models.items()]
        else:
            fail(2, f"listing from {url} has neither a \"data\" array nor a \"models\" object")
    models = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        model_id = model_id.strip()
        if model_id in seen:
            continue
        seen.add(model_id)
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        context = meta.get("n_ctx") if isinstance(meta.get("n_ctx"), int) and meta["n_ctx"] > 0 else DEFAULT_CONTEXT
        arch = entry.get("architecture") if isinstance(entry.get("architecture"), dict) else {}
        modalities = arch.get("input_modalities") if isinstance(arch.get("input_modalities"), list) else ["text"]
        modalities = [m for m in modalities if m in ("text", "image")]
        if not modalities:
            modalities = ["text"]
        models.append({"id": model_id, "contextWindow": context, "input": modalities})
    if not models:
        fail(2, f"listing from {url} contains no usable models")
    return models


def strip_comments(lines: list[str], start: int, end: int) -> list[int]:
    """Indices of non-blank, non-comment lines within [start, end)."""
    out = []
    for i in range(start, end):
        stripped = lines[i].strip()
        if stripped and not stripped.startswith("#"):
            out.append(i)
    return out


def find_provider_block(lines: list[str]) -> tuple[int, int]:
    """(start, end) line indices of the basalt provider block, or exit 3."""
    pattern = re.compile(r"^[ ]{6}basalt:[ \t]*(?:#.*)?$")
    starts = [i for i, line in enumerate(lines) if pattern.match(line)]
    if not starts:
        fail(3, "the basalt provider block was not found; add it to the patch file first")
    if len(starts) > 1:
        fail(3, "the basalt provider block appears more than once; fix the patch file by hand")
    start = starts[0]
    end = len(lines)
    for i in range(start + 1, len(lines)):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(lines[i]) - len(lines[i].lstrip())
        if indent <= PROVIDER_INDENT:
            end = i
            break
    return start, end


def fresh_models_lines(models: list[dict]) -> list[str]:
    lines = [" " * FIELD_INDENT + "models:"]
    lines.append(
        " " * (FIELD_INDENT + 2)
        + "# Auto-managed by tools/dsh_refresh_models.py -- do not edit by hand."
    )
    for model in models:
        input_list = ", ".join(model["input"])
        lines.append(f'{" " * ENTRY_INDENT}- id: {quoted(model["id"])}')
        lines.append(f'{" " * (ENTRY_INDENT + 2)}name: {quoted(model["id"])}')
        lines.append(f'{" " * (ENTRY_INDENT + 2)}contextWindow: {model["contextWindow"]}')
        lines.append(f"{' ' * (ENTRY_INDENT + 2)}input: [{input_list}]")
    return lines


def refresh_patch(patch_path: str, models: list[dict], dry_run: bool) -> bool:
    with open(patch_path, "rb") as fh:
        raw = fh.read().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()

    start, end = find_provider_block(lines)

    models_pattern = re.compile(r"^[ ]{8}models:[ \t]*(?:#.*)?$")
    models_starts = [i for i in range(start + 1, end) if models_pattern.match(lines[i])]
    new_block = fresh_models_lines(models)

    if models_starts:
        m_start = models_starts[0]
        if len(models_starts) > 1:
            fail(3, "the basalt provider block has more than one models: list; fix it by hand")
        m_end = end
        for i in range(m_start + 1, end):
            stripped = lines[i].strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(lines[i]) - len(lines[i].lstrip())
            if indent <= FIELD_INDENT:
                m_end = i
                break
        new_lines = lines[:m_start] + new_block + lines[m_end:]
    else:
        # No models: list yet -- insert it right before the end of the block.
        non_comments = strip_comments(lines, start, end)
        insertion = non_comments[-1] + 1 if non_comments else end
        new_lines = lines[:insertion] + new_block + lines[insertion:]

    new_raw = newline.join(new_lines)
    if new_raw != raw and not new_raw.endswith(newline):
        new_raw += newline
    if new_raw == raw:
        return False
    if dry_run:
        print("dry-run: the patch file would change", file=sys.stderr)
        return True

    backup = patch_path + ".bak-refresh"
    with open(backup, "wb") as fh:
        fh.write(raw.encode("utf-8"))
    tmp_path = patch_path + ".tmp-refresh"
    with open(tmp_path, "wb") as fh:
        fh.write(new_raw.encode("utf-8"))
    os.replace(tmp_path, patch_path)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--patch", default=DEFAULT_PATCH, help="path to cordis.patch.yml")
    parser.add_argument("--base", default=DEFAULT_BASE, help="basalt /v1 base URL")
    parser.add_argument("--dry-run", action="store_true", help="report without writing")
    args = parser.parse_args()

    if not os.path.isfile(args.patch):
        fail(3, f"patch file not found: {args.patch}")

    models = fetch_models(args.base)
    changed = refresh_patch(args.patch, models, args.dry_run)
    ids = ", ".join(m["id"] for m in models)
    print(f"basalt models: {len(models)} ({ids})")
    print(f"patch file {'updated' if changed else 'unchanged'}: {args.patch}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
