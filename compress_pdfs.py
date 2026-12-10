#!/usr/bin/env python3
"""
Compress oversized recipe PDFs in docs/pdfs/ using Ghostscript.

Safely compresses PDFs exceeding --min-size-mb to a temporary file first,
verifies Ghostscript exit status, valid %PDF- header, and minimum size
reduction before replacing the original, and records processed files in
.pdf_compress_cache.json so no file is compressed twice.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any

MIB = 1024 * 1024


def load_cache(cache_path: str) -> dict[str, dict[str, Any]]:
    """Load the compression cache mapping filename -> {size, status}."""
    if not os.path.exists(cache_path):
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"⚠️ Could not read cache {cache_path} ({exc}); starting fresh.")
        return {}


def save_cache(cache_path: str, cache: dict[str, dict[str, Any]]) -> None:
    """Persist the compression cache sorted by filename."""
    tmp_cache = f"{cache_path}.tmp"
    with open(tmp_cache, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp_cache, cache_path)


def is_valid_pdf(path: str) -> bool:
    """Check that path exists, is larger than 1 KB, and starts with %PDF-."""
    if not os.path.exists(path) or os.path.getsize(path) <= 1024:
        return False
    with open(path, "rb") as f:
        return f.read(5) == b"%PDF-"


def find_eligible_pdfs(
    pdf_dir: str,
    min_bytes: int,
    cache: dict[str, dict[str, Any]],
) -> list[tuple[str, str, int]]:
    """Return eligible (filename, full_path, size_bytes) sorted largest-first."""
    if not os.path.isdir(pdf_dir):
        return []

    eligible: list[tuple[str, str, int]] = []
    for name in os.listdir(pdf_dir):
        if not name.lower().endswith(".pdf") or name.endswith(".tmp.pdf"):
            continue
        full_path = os.path.join(pdf_dir, name)
        if not os.path.isfile(full_path):
            continue
        size = os.path.getsize(full_path)
        if size <= min_bytes:
            continue
        cached = cache.get(name)
        if isinstance(cached, dict) and cached.get("size") == size:
            continue
        eligible.append((name, full_path, size))

    eligible.sort(key=lambda item: item[2], reverse=True)
    return eligible


def compress_one_pdf(
    filepath: str,
    quality: str,
    min_savings_pct: float,
    timeout: int,
) -> tuple[str, int, str]:
    """
    Compress a single PDF via Ghostscript to a temporary file and validate it.

    Returns (outcome, final_size_bytes, message) where outcome is one of:
    'compressed', 'skipped', or 'failed'.
    """
    old_size = os.path.getsize(filepath)
    tmp_path = f"{filepath}.tmp.pdf"

    cmd = [
        "gs",
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.4",
        f"-dPDFSETTINGS=/{quality}",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        f"-sOutputFile={tmp_path}",
        filepath,
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode != 0:
            err = (result.stderr or result.stdout or f"exit code {result.returncode}").strip()
            return ("failed", old_size, f"gs error: {err}")

        if not is_valid_pdf(tmp_path):
            return ("failed", old_size, "output failed %PDF- / size validation")

        new_size = os.path.getsize(tmp_path)
        savings_pct = ((old_size - new_size) / old_size) * 100.0

        if savings_pct < min_savings_pct:
            return ("skipped", old_size, f"only {savings_pct:.1f}% smaller")

        os.replace(tmp_path, filepath)
        return ("compressed", new_size, f"-{savings_pct:.1f}%")
    except subprocess.TimeoutExpired:
        return ("failed", old_size, f"timed out after {timeout}s")
    except OSError as exc:
        return ("failed", old_size, f"OS error: {exc}")
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Compress oversized PDFs in docs/pdfs/ using Ghostscript."
    )
    parser.add_argument("--dir", default="docs/pdfs", help="Directory containing PDFs")
    parser.add_argument(
        "--cache-file",
        default=".pdf_compress_cache.json",
        help="Path to JSON cache file",
    )
    parser.add_argument(
        "--min-size-mb",
        type=float,
        default=1.0,
        help="Only compress PDFs strictly larger than this size in MiB",
    )
    parser.add_argument(
        "--min-savings-pct",
        type=float,
        default=15.0,
        help="Minimum size reduction percentage required to replace original",
    )
    parser.add_argument(
        "--quality",
        choices=["screen", "ebook", "printer"],
        default="ebook",
        help="Ghostscript -dPDFSETTINGS preset",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of largest eligible PDFs to process (0 = all)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List eligible PDFs and exit without modifying files or cache",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=60,
        help="Per-file Ghostscript timeout in seconds",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    min_bytes = int(args.min_size_mb * MIB)
    cache = load_cache(args.cache_file)
    eligible = find_eligible_pdfs(args.dir, min_bytes, cache)
    eligible_count = len(eligible)

    targets = eligible[: args.limit] if args.limit > 0 else eligible

    print(
        f"Found {eligible_count} eligible PDFs > {args.min_size_mb:.2f} MiB "
        f"(processing {len(targets)}, quality={args.quality})."
    )

    if args.dry_run:
        for name, _, size in targets:
            print(f"  [dry-run] {name} ({size / MIB:.2f} MiB)")
        print("Dry run complete; no files or cache modified.")
        return 0

    if not targets:
        print("Nothing to compress.")
        return 0

    if shutil.which("gs") is None:
        print(
            "Error: Ghostscript ('gs') executable was not found in PATH.",
            file=sys.stderr,
        )
        return 1

    processed = 0
    compressed = 0
    skipped = 0
    failed = 0
    total_before = 0
    total_after = 0
    cache_updated = False

    for name, filepath, old_size in targets:
        processed += 1
        total_before += old_size
        outcome, final_size, detail = compress_one_pdf(
            filepath=filepath,
            quality=args.quality,
            min_savings_pct=args.min_savings_pct,
            timeout=args.timeout,
        )
        total_after += final_size

        if outcome == "compressed":
            compressed += 1
            cache[name] = {"size": final_size, "status": "compressed"}
            cache_updated = True
            print(
                f"✅ {name}: {old_size / MIB:.2f} MiB -> "
                f"{final_size / MIB:.2f} MiB ({detail})"
            )
        elif outcome == "skipped":
            skipped += 1
            cache[name] = {"size": old_size, "status": "skipped"}
            cache_updated = True
            print(f"⏭️ {name}: kept original ({detail})")
        else:
            failed += 1
            print(f"⚠️ {name}: failed ({detail})")

    if cache_updated:
        save_cache(args.cache_file, cache)

    saved_bytes = total_before - total_after
    print("\n--- Compression Summary ---")
    print(f"Eligible:   {eligible_count}")
    print(f"Processed:  {processed}")
    print(f"Compressed: {compressed}")
    print(f"Skipped:    {skipped}")
    print(f"Failed:     {failed}")
    print(
        f"Total size: {total_before / MIB:.2f} MiB -> "
        f"{total_after / MIB:.2f} MiB (saved {saved_bytes / MIB:.2f} MiB)"
    )

    return 0


if __name__ == "__main__":
    sys.exit(main())
