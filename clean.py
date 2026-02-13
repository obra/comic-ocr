#!/usr/bin/env python3
"""Clean up raw OCR comic transcripts using Claude.

Sends batches to `claude -p` for cleanup, matching results back by filename
so partial responses are always usable.

Usage: clean.py [transcripts.json] [output.json]
"""

import json
import subprocess
import sys
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

BATCH_SIZE = 50
MAX_RETRIES = 2
PARALLEL = 4

SYSTEM_PROMPT = r"""You are a comic strip transcript editor.

You receive raw OCR output as a TSV: one line per strip, tab-separated as FILENAME<TAB>TEXT.
Within TEXT, newlines are escaped as literal \n sequences.

Clean up each line's TEXT and return the same TSV format — same number of lines, same filenames, same tab-separated structure. Do not add or remove lines.

Fixes to apply:
1. Strip metadata: Remove the comic title/header, author byline, copyright notices, URLs, email addresses, and year-range attributions that are part of the strip's frame — not dialogue.
2. Fix OCR errors: Correct misread letters, broken words, garbled punctuation. Use context to infer intended words.
3. Preserve dialogue structure: Keep each speech bubble as a separate \n-delimited block within the line.
4. Normalize casing: Convert ALL-CAPS to sentence case. Preserve emphasis with *asterisks*.
5. Keep non-dialogue text in brackets: [Sound effect: CRASH], [Sign: "Joe's Bar"], [Caption: Later that evening...].
6. Guest strips or announcements: Clean up but preserve the informational content.
7. Truncated text: Keep as-is with an ellipsis, don't guess missing words.

Output ONLY the cleaned TSV lines. No headers, no commentary, no markdown fences."""

_log_lock = threading.Lock()
_write_lock = threading.Lock()


def log(msg, log_file=None):
    with _log_lock:
        print(msg, flush=True)
        if log_file:
            with open(log_file, "a") as f:
                f.write(msg + "\n")


def encode_line(filename, text):
    escaped = text.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", " ")
    return f"{filename}\t{escaped}"


def decode_line(line):
    parts = line.split("\t", 1)
    if len(parts) != 2:
        return None
    filename = parts[0]
    text = parts[1].replace("\\n", "\n").replace("\\\\", "\\")
    return filename, text


def call_claude(batch_tsv):
    proc = subprocess.run(
        [
            "claude", "-p",
            "--no-session-persistence",
            "--model", "haiku",
            "--output-format", "text",
            "--append-system-prompt", SYSTEM_PROMPT,
            "Clean up these raw OCR comic transcripts. Return the cleaned TSV:",
        ],
        input=batch_tsv,
        capture_output=True,
        text=True,
    )
    return proc.stdout, proc.stderr, proc.returncode


def parse_response(raw_output, batch):
    """Match response lines back to batch entries by filename.

    Returns (results, hits) where results covers every batch entry
    (cleaned if matched, raw if not), or None if nothing matched.
    """
    text = raw_output.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
    if text.endswith("```"):
        text = text.rsplit("\n", 1)[0] if "\n" in text else ""
    text = text.strip()

    cleaned = {}
    for line in text.split("\n"):
        if not line.strip():
            continue
        decoded = decode_line(line)
        if decoded is None:
            continue
        filename, cleaned_text = decoded
        cleaned[filename] = cleaned_text

    if not cleaned:
        return None

    results = []
    hits = 0
    for entry in batch:
        fn = entry["filename"]
        if fn in cleaned:
            results.append((fn, cleaned[fn]))
            hits += 1
        else:
            results.append((fn, entry["text"]))

    return results, hits


def process_batch(batch, batch_num, batch_total, log_file):
    batch_tsv = "\n".join(encode_line(e["filename"], e["text"]) for e in batch)
    expected = len(batch)
    best_results = None
    best_hits = 0

    for attempt in range(1, MAX_RETRIES + 1):
        label = f"[{batch_num}/{batch_total}]"
        if attempt > 1:
            label += f" (retry {attempt})"
        log(f"{label} Processing {expected} entries...", log_file)

        stdout, stderr, rc = call_claude(batch_tsv)
        if rc != 0:
            log(f"  stderr: {stderr.strip()}", log_file)

        parsed = parse_response(stdout, batch)

        if parsed is None:
            log(f"  ✗ Got no usable lines", log_file)
            continue

        results, hits = parsed
        if hits > best_hits:
            best_results, best_hits = results, hits

        if hits == expected:
            log(f"  ✓ {hits}/{expected} entries cleaned", log_file)
            return results
        else:
            log(f"  ~ {hits}/{expected} matched (keeping best so far)", log_file)

    if best_results:
        log(f"  → Using best result: {best_hits}/{expected} cleaned, rest kept as raw OCR", log_file)
        return best_results

    log(f"  ✗ All retries failed, keeping raw OCR for this batch", log_file)
    return [(e["filename"], e["text"]) for e in batch]


def write_output(results_by_batch, total_batches, output_path):
    ordered = []
    for i in range(total_batches):
        ordered.extend(results_by_batch.get(i, []))

    with open(output_path, "w") as f:
        json.dump(
            [{"filename": fn, "text": txt} for fn, txt in ordered],
            f, indent=2, ensure_ascii=False,
        )


def main():
    raw_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("transcripts.json")
    output_path = Path(sys.argv[2]) if len(sys.argv) > 2 else raw_path.with_name("transcripts_clean.json")
    log_file = output_path.with_suffix(".log")

    if not raw_path.exists():
        print(f"Error: {raw_path} not found. Run ocr.swift first.", file=sys.stderr)
        sys.exit(1)

    with open(raw_path) as f:
        data = json.load(f)

    log_file.write_text("")
    total = len(data)
    batches = [data[i : i + BATCH_SIZE] for i in range(0, total, BATCH_SIZE)]
    log(f"Processing {total} entries in {len(batches)} batches of up to {BATCH_SIZE} ({PARALLEL} parallel)...", log_file)

    results_by_batch = {}

    def run(batch_index):
        batch = batches[batch_index]
        cleaned = process_batch(batch, batch_index + 1, len(batches), log_file)
        with _write_lock:
            results_by_batch[batch_index] = cleaned
            write_output(results_by_batch, len(batches), output_path)
        return batch_index

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        futures = {pool.submit(run, i): i for i in range(len(batches))}
        for future in as_completed(futures):
            future.result()

    total_entries = sum(len(v) for v in results_by_batch.values())
    log(f"\nDone! Wrote {total_entries} entries to {output_path.name}", log_file)


if __name__ == "__main__":
    main()
