#!/usr/bin/env python3
"""Generate a minimal BIA RO-Crate for idr0169 (not published in IDR/OMERO).

Like ``metadata.py``, but the plate list comes from the screen annotation CSV
(``Plate`` column) instead of the IDR OMERO API. Each distinct plate becomes a
``#Plate-<name>`` dataset with a single ``file_list.tsv`` entry
``screenA/<plate>.ome.zarr.zip``. No ``filepaths.tsv`` is written.

Both inputs can be a local path or an http(s) URL.

Usage:
    idr0169.py <study.txt> <annotation.csv> [--output-dir /data/output]
"""

import argparse
import csv
import io
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import requests

import metadata

TODO_FIELDS = [
    "Study Title",
    "Study Description",
    "Study Public Release Date",
    "Study Data DOI",
    "Study Author List",
]


def read_text(source: str) -> str:
    if urlparse(source).scheme in ("http", "https"):
        resp = requests.get(source, timeout=60)
        resp.raise_for_status()
        return resp.content.decode("utf-8-sig")
    return Path(source).read_text(encoding="utf-8-sig")


def plate_names(annotation_csv: str, column: str) -> list[str]:
    reader = csv.DictReader(io.StringIO(read_text(annotation_csv)))
    if column not in (reader.fieldnames or []):
        raise ValueError(
            f"Column {column!r} not found in annotation CSV "
            f"(columns: {reader.fieldnames})"
        )
    return list(dict.fromkeys(
        row[column].strip() for row in reader if row[column].strip()
    ))


def main():
    parser = argparse.ArgumentParser(
        description="Generate a minimal BIA RO-Crate and file_list.tsv for "
        "idr0169 from its study.txt and screen annotation CSV."
    )
    parser.add_argument("study", help="idr0169 study.txt (path or URL)")
    parser.add_argument("annotation", help="screenA annotation CSV (path or URL)")
    parser.add_argument(
        "--plate-column",
        default="Plate",
        help="Annotation CSV column with the plate names (default: %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        "-o",
        default="/data/output",
        help="Root output directory. Files are written under "
             "<output_dir>/<study_name>/ (default: %(default)s).",
    )
    args = parser.parse_args()

    study, components = metadata.parse_study_txt(read_text(args.study))
    for key in TODO_FIELDS:
        if not study.get(key, "").strip():
            print(f"Missing {key!r} in study.txt, set to TODO")
            study[key] = "TODO"
    screens = [
        (c, name) for c, name in metadata.select_components(components)
        if c["type"] == "screen"
    ]
    if len(screens) != 1:
        print(f"Expected exactly one named screen in study.txt, found {len(screens)}",
              file=sys.stderr)
        sys.exit(1)
    component, container_name = screens[0]

    plates = plate_names(args.annotation, args.plate_column)
    if not plates:
        print("No plates found in annotation CSV", file=sys.stderr)
        sys.exit(1)
    print(f"Found {len(plates)} plates in {args.annotation}")

    # Replace the OMERO lookups used by build_crate with the annotation plates.
    # The files are flagged as is_zarr_source so build_crate uses the path as
    # is (no extra ".zip" suffix and no ".log" entry).
    metadata.get_children = lambda container_type, container_id: [
        {"@id": name, "Name": name} for name in plates
    ]
    metadata.get_child_files = lambda container_type, child_id, child_name, prefix_dir: [
        {"path": f"{prefix_dir}/{child_name}.ome.zarr.zip", "is_zarr_source": True}
    ]

    containers_info = [{
        "component": component,
        "container_type": "screen",
        "container_name": container_name,
        "container": {"@id": container_name},
    }]
    output_dir = str(Path(args.output_dir) / container_name.split("/")[0])
    os.makedirs(output_dir, exist_ok=True)
    count = metadata.build_crate(study, containers_info, output_dir)
    print(f"Total entries: file_list.tsv={count}")


if __name__ == "__main__":
    main()
