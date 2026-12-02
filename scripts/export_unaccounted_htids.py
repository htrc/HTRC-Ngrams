#!/usr/bin/env python3
"""Export HTIDs from original task shards not yet marked accounted."""

import argparse
import csv
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path


OUTPUT_FILES = (
    "remaining_htid_lang.tsv",
    "remaining_shards_manifest.txt",
    "remaining_snapshot.json",
)
PROGRESS_INTERVAL = 1000


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Export HTID/language records from unaccounted original shards "
            "recorded in the original-wave monitor database."
        )
    )
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--overwrite", action="store_true")
    return parser.parse_args()


def temporary_path(path):
    return path.with_name(
        "{}.{}_{}.tmp".format(path.name, os.getpid(), uuid.uuid4().hex[:8])
    )


def atomic_write_json(path, payload):
    temporary = temporary_path(path)
    try:
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(payload, file, indent=2, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def open_read_only_database(path):
    if not path.is_file():
        raise RuntimeError("Monitor database does not exist: {}".format(path))
    uri = "file:{}?mode=ro".format(path.resolve())
    connection = sqlite3.connect(uri, uri=True, timeout=60)
    connection.execute("PRAGMA busy_timeout = 60000")
    return connection


def load_database_state(connection):
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    required = {"metadata", "original_shards"}
    missing = required.difference(tables)
    if missing:
        raise RuntimeError(
            "Monitor database is missing tables: {}".format(
                ", ".join(sorted(missing))
            )
        )

    metadata = dict(connection.execute("SELECT key, value FROM metadata"))
    if metadata.get("schema_version") != "1.0":
        raise RuntimeError("Unsupported monitor database schema")

    total_shards, accounted_shards = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(accounted), 0) FROM original_shards"
    ).fetchone()
    remaining_rows = list(
        connection.execute(
            """
            SELECT path, original_wave
            FROM original_shards
            WHERE accounted = 0
            ORDER BY original_wave, path
            """
        )
    )
    if total_shards != accounted_shards + len(remaining_rows):
        raise RuntimeError("Monitor shard totals are inconsistent")
    return metadata, int(total_shards), int(accounted_shards), remaining_rows


def export_snapshot(database_path, output_dir, overwrite):
    output_dir.mkdir(parents=True, exist_ok=True)
    output_paths = [output_dir / name for name in OUTPUT_FILES]
    if not overwrite and any(path.exists() for path in output_paths):
        raise RuntimeError(
            "Snapshot output already exists in {}. Use --overwrite or a new "
            "directory.".format(output_dir)
        )

    records_path = output_dir / OUTPUT_FILES[0]
    manifest_path = output_dir / OUTPUT_FILES[1]
    summary_path = output_dir / OUTPUT_FILES[2]
    records_temporary = temporary_path(records_path)
    manifest_temporary = temporary_path(manifest_path)

    connection = open_read_only_database(database_path)
    try:
        metadata, total_shards, accounted_shards, remaining_rows = (
            load_database_state(connection)
        )
    finally:
        connection.close()

    remaining_records = 0
    try:
        with records_temporary.open(
            "w", encoding="utf-8", newline=""
        ) as records_file, manifest_temporary.open(
            "w", encoding="utf-8", newline=""
        ) as manifest_file:
            records_writer = csv.writer(
                records_file, delimiter="\t", lineterminator="\n"
            )
            records_writer.writerow(["htid", "lang"])

            for shard_number, (path_value, original_wave) in enumerate(
                remaining_rows, start=1
            ):
                shard_path = Path(path_value)
                if not shard_path.is_file():
                    raise RuntimeError(
                        "Remaining shard does not exist: {}".format(shard_path)
                    )

                manifest_file.write(
                    "{}\t{}\n".format(original_wave, shard_path.resolve())
                )
                with shard_path.open(
                    "r", encoding="utf-8", newline=""
                ) as shard_file:
                    reader = csv.DictReader(shard_file, delimiter="\t")
                    fields = set(reader.fieldnames or [])
                    if not {"htid", "language"}.issubset(fields):
                        raise RuntimeError(
                            "Unexpected shard header in {}: {}".format(
                                shard_path, reader.fieldnames
                            )
                        )
                    for row_number, row in enumerate(reader, start=2):
                        htid = (row.get("htid") or "").strip()
                        language = (row.get("language") or "").strip().lower()
                        if not htid:
                            raise RuntimeError(
                                "Empty HTID in {}:{}".format(
                                    shard_path, row_number
                                )
                            )
                        records_writer.writerow([htid, language])
                        remaining_records += 1

                if shard_number % PROGRESS_INTERVAL == 0:
                    print(
                        "Snapshot progress: {:,}/{:,} shard(s), {:,} "
                        "record(s)".format(
                            shard_number,
                            len(remaining_rows),
                            remaining_records,
                        ),
                        flush=True,
                    )

            records_file.flush()
            os.fsync(records_file.fileno())
            manifest_file.flush()
            os.fsync(manifest_file.fileno())

        os.replace(records_temporary, records_path)
        os.replace(manifest_temporary, manifest_path)
    finally:
        if records_temporary.exists():
            records_temporary.unlink()
        if manifest_temporary.exists():
            manifest_temporary.unlink()

    atomic_write_json(
        summary_path,
        {
            "schema_version": "1.0",
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "monitor_database": str(database_path.resolve()),
            "monitor_database_mtime_ns": database_path.stat().st_mtime_ns,
            "original_campaign_manifest": metadata.get(
                "original_campaign_manifest"
            ),
            "total_shards": total_shards,
            "accounted_shards": accounted_shards,
            "remaining_shards": len(remaining_rows),
            "remaining_records": remaining_records,
            "records_output": str(records_path.resolve()),
            "shard_manifest_output": str(manifest_path.resolve()),
        },
    )

    print("Total original shards: {:,}".format(total_shards))
    print("Accounted shards: {:,}".format(accounted_shards))
    print("Remaining shards: {:,}".format(len(remaining_rows)))
    print("Remaining records: {:,}".format(remaining_records))
    print("HTID snapshot: {}".format(records_path.resolve()))
    print("Snapshot summary: {}".format(summary_path.resolve()))


def main():
    args = parse_args()
    export_snapshot(args.database, args.output_dir, args.overwrite)


if __name__ == "__main__":
    main()
