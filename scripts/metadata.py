#!/usr/bin/env python3
"""Generate conversion inputs and a minimal BIA RO-Crate from an IDR study.txt URL.

The script downloads an IDR study.txt file, parses its tab-delimited metadata,
derives the OMERO project/screen name(s), fetches the image/plate list from
the IDR OMERO JSON API, and writes three files to --output-dir:

- ``filepaths.tsv`` — a 3-column, no-header TSV consumed by ``convert.sh`` to
  drive the bioformats2raw conversion. Columns: ``experiment<A/B/...>`` or
  ``experiment<A/B/...>/<Dataset name>`` (screens/projects respectively), the
  real filesystem path of the source image/plate file, and the
  ``<OMERO image/plate name>.ome.zarr`` name to convert it to.
- ``ro-crate-metadata.json`` — a minimal BIA RO-Crate for the study.
- ``file_list.tsv`` — the RO-Crate's file list
"""

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent

from idr_client import (
    find_containers,
    get_children,
    get_child_files,
    get_client_path,
    get_container,
    get_images,
    idr_get,
    ncbi_taxon,
)

BIA_CONTEXT_PATH = Path(__file__).resolve().parent / "bia_context.json"
DEFAULT_LICENSE = "https://creativecommons.org/licenses/by/4.0/"
IDR_STUDY_URL = "https://idr.openmicroscopy.org/study/"


def load_bia_context() -> list | dict:
    with open(BIA_CONTEXT_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch_study_txt(url: str) -> str:
    resp = requests.get(url, timeout=60)
    resp.raise_for_status()
    return resp.text


def normalise_key(key: str) -> str:
    return key.strip().strip("#")


def parse_study_txt(text: str) -> tuple[dict, list]:
    """Parse an IDR study.txt into top-level metadata and component sections.

    Component sections start with a line like ``Experiment Number\t1`` or
    ``Screen Number\t1`` and contain per-component metadata such as
    ``Comment[IDR Experiment Name]``.

    Values may span multiple lines (e.g. free-text descriptions), so lines
    that do not begin with a non-comment key are treated as continuations
    of the current row's value.
    """
    top = {}
    components = []
    current = None

    def _is_new_row(parts: list[str]) -> bool:
        if not parts:
            return False
        first = parts[0].strip()
        return bool(first) and not first.startswith("#")

    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].rstrip("\r")
        row = line.split("\t")
        if not _is_new_row(row):
            i += 1
            continue

        # Absorb continuation lines that do not start a new key/value row.
        while i + 1 < len(lines):
            next_line = lines[i + 1].rstrip("\r")
            next_row = next_line.split("\t")
            protocol_continuation = (
                row[0].strip() == "Protocol Description" and "\t" not in next_line
            )
            if next_line.lstrip().startswith("#") or (
                _is_new_row(next_row) and not protocol_continuation
            ):
                break
            if len(row) >= 2 and next_line.strip():
                row[1] += "\n" + next_line.strip()
            i += 1

        key = normalise_key(row[0])
        value = row[1].strip() if len(row) > 1 else ""
        if not key:
            i += 1
            continue

        m = re.match(r"^(Experiment|Screen) Number$", key, re.I)
        if m:
            current = {
                "type": m.group(1).lower(),
                "number": value,
                "data": {},
            }
            components.append(current)
            i += 1
            continue

        # A study/experiment/screen can list more than one imaging method on
        # the same row (extra tab-separated columns), e.g.
        # "Experiment Imaging Method\tlight sheet fluorescence microscopy\tSPIM".
        if re.match(
            r"^(Study|Experiment|Screen) Imaging Method( Term Accession)?$",
            key,
            re.I,
        ):
            value = ", ".join(v.strip() for v in row[1:] if v.strip())

        # A study can list more than one organism on the same row (extra
        # tab-separated columns).
        if key == "Protocol Description":
            value = "\n\n".join(v.strip() for v in row[1:] if v.strip())

        if re.match(r"^Study Organism$", key, re.I):
            value = [v.strip() for v in row[1:] if v.strip()]

        # Study Person * rows (Last Name, First Name, Address, Email, ...)
        # carry one tab-separated value per person; keep them all so they
        # stay aligned by position.
        if re.match(r"^Study Person ", key, re.I):
            value = [v.strip() for v in row[1:] if v.strip()]

        if current is not None:
            current["data"][key] = value
        else:
            top[key] = value

        i += 1

    return top, components


def extract_url(value: str) -> str:
    """Return the first URL in a string, or the original string if none."""
    if not value:
        return ""
    m = re.search(r"https?://\S+", value)
    if m:
        return m.group(0).rstrip(".")
    return value


def component_name(component: dict) -> str | None:
    """Return the OMERO container name for a parsed component."""
    if component["type"] == "screen":
        return component["data"].get("Comment[IDR Screen Name]", "").strip() or None
    return component["data"].get("Comment[IDR Experiment Name]", "").strip() or None


def select_components(components: list) -> list[tuple[dict, str]]:
    """Return the (component, container_name) pairs to process.

    Every named experiment/screen component in the study is processed (a
    study can have several, e.g. idr0038 has experimentA/B/C, each backed
    by its own OMERO project/screen).
    """
    named = [(c, component_name(c)) for c in components]
    return [(c, name) for c, name in named if name]


def derive_fallback_container_name(study: dict) -> str:
    """Derive a single OMERO project/screen name for studies with no
    Experiment/Screen Number sections in study.txt."""
    for key in ("Comment[IDR Experiment Name]", "Comment[IDR Screen Name]"):
        value = study.get(key, "").strip()
        if value:
            return value

    accession = study.get("Comment[IDR Study Accession]", "").strip()
    if accession:
        experiments = study.get("Study Experiments Number", "1").strip() or "1"
        screens = study.get("Study Screens Number", "0").strip() or "0"
        if int(experiments or 0) > 1 or int(screens or 0) > 1:
            raise ValueError(
                "Study has multiple experiments/screens but no component name; "
                "cannot derive a single container name"
            )
        if int(screens or 0) > 0:
            return f"{accession}/screenA"
        return f"{accession}/experimentA"
    raise ValueError(
        "Could not derive OMERO container name from study.txt. "
        "Expected Comment[IDR Experiment Name] or Comment[IDR Screen Name]."
    )


def derive_accession_id(study: dict, container_name: str) -> str:
    """Return the study's plain IDR accession, e.g. 'IDR0027' (not 'IDR0027A')."""
    accession = study.get("Comment[IDR Study Accession]", "").strip()
    if accession:
        return accession.upper()
    return container_name.split("/")[0].split("-")[0].upper()


def idr_study_link(accession_id: str) -> str:
    return f"{IDR_STUDY_URL}{accession_id.lower()}"


def collect_imaging_methods(study: dict, containers_info: list) -> list[str]:
    """Gather every distinct imaging method across all processed components,
    falling back to the top-level Study Type if none are found."""
    methods = []
    for entry in containers_info:
        component = entry["component"]
        if not component:
            continue
        is_screen = component["type"] == "screen"
        value = component["data"].get(
            "Screen Imaging Method" if is_screen else "Experiment Imaging Method", ""
        )
        for method in value.split(","):
            method = method.strip()
            if method and method not in methods:
                methods.append(method)
    if not methods:
        study_type = study.get("Study Type", "").strip()
        if study_type:
            methods.append(study_type)
    return methods


def _as_list(value) -> list:
    if isinstance(value, list):
        return value
    return [value] if value else []


def build_authors(authors_str: str, study: dict) -> tuple[list, list]:
    """Build bia:Contributor entities plus bia:Affiliation entities for
    each distinct ``Study Person Address``.

    Authors (``Study Author List``, "Surname INITIALS" format) are matched
    to ``Study Person *`` rows by surname; the matching row's address
    becomes a memberOf affiliation.
    """
    persons_last = _as_list(study.get("Study Person Last Name"))
    persons_addr = _as_list(study.get("Study Person Address"))

    affiliations = []
    aff_ids = {}
    authors = []
    for i, name in enumerate(authors_str.split(",")):
        name = name.strip()
        if not name:
            continue
        member_of = []
        surname = name.split()[0]
        if surname in persons_last:
            idx = persons_last.index(surname)
            if idx < len(persons_addr):
                addr = persons_addr[idx]
                if addr not in aff_ids:
                    aff_id = f"#affiliation-{slugify(addr)}"
                    aff_ids[addr] = aff_id
                    affiliations.append({
                        "@id": aff_id,
                        "@type": ["Organisation", "bia:Affiliation"],
                        "name": addr,
                    })
                member_of.append({"@id": aff_ids[addr]})
        authors.append({
            "@id": f"#author-{i}",
            "@type": ["Person", "bia:Contributor"],
            "name": name,
            "memberOf": member_of,
            "role": ["author"],
        })
    return authors, affiliations


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def remove_empty_values(value):
    if isinstance(value, dict):
        return {
            key: cleaned
            for key, item in value.items()
            if (cleaned := remove_empty_values(item)) not in (None, "", [], {})
        }
    if isinstance(value, list):
        return [
            cleaned
            for item in value
            if (cleaned := remove_empty_values(item)) not in (None, "", [], {})
        ]
    return value


def container_letter_dir(container_name: str) -> str:
    """Return the last path segment of an OMERO container name.

    IDR containers are named ``<study accession>/<experiment|screen><Letter>``
    (e.g. ``idr0038-held-kidneylightsheet/experimentA``), so this is simply
    ``experimentA`` or ``screenA``.
    """
    return container_name.rsplit("/", 1)[-1]


def filepaths_rows(containers_info: list):
    """Yield (target_dir, source_path, zarr_name) rows for convert.sh.

    `target_dir` is rooted at the IDR study accession, e.g.
    ``<study>/<experimentX>/<dataset>`` for projects or
    ``<study>/<screenX>`` for screens, so `convert.sh` can write directly
    under a shared output root without a separate ``--id``. Rows are
    derived from the same records used to build the RO-Crate file list;
    images/plates whose path can't be resolved are skipped, as are exact
    duplicate rows (multiple OMERO images can point at the same underlying
    file). OME-Zarr URL sources are also skipped, because they do not need
    to be converted.
    """
    seen = set()
    for entry in containers_info:
        container_type = entry["container_type"]
        container_name = entry["container_name"]
        container_id = entry["container"]["@id"]

        for child in get_children(container_type, container_id):
            child_id = child["@id"]
            child_name = child.get("Name", "")
            letter_dir = container_letter_dir(container_name)

            for f in get_child_files(
                container_type, child_id, child_name, letter_dir
            ):
                source_path = f.get("source_path")
                if source_path is None or f.get("is_zarr_source") or not f.get("zarr_name"):
                    continue
                if container_type == "screen":
                    target_dir = container_name
                else:
                    target_dir = f"{container_name}/{child_name}"
                row = (target_dir, f["zarr_name"])
                if row in seen:
                    continue
                seen.add(row)
                yield target_dir, source_path, f["zarr_name"]


def build_crate(
    study: dict,
    containers_info: list,
    output_dir: str,
):
    """Build the RO-Crate covering every container in `containers_info`.

    Each entry is a dict with keys ``component`` (parsed component dict or
    None), ``container_type``, ``container_name`` and ``container`` (the
    OMERO project/screen data).
    """
    title = study.get("Study Title", "").strip()
    description = study.get("Study Description", "").strip()
    raw_organisms = study.get("Study Organism", [])
    if isinstance(raw_organisms, str):
        raw_organisms = [raw_organisms] if raw_organisms.strip() else []
    organisms = [o.strip() for o in raw_organisms if o.strip()]
    keywords = [k.strip() for k in study.get("Study Key Words", "").split(",") if k.strip()]

    imaging_methods = collect_imaging_methods(study, containers_info)
    for method in reversed(imaging_methods):
        if method not in keywords:
            keywords.insert(0, method)

    license_url = extract_url(study.get("Study License URL", study.get("Study License", ""))) or DEFAULT_LICENSE
    release_date = study.get("Study Public Release Date", "").strip()
    data_doi = extract_url(study.get("Study Data DOI", "").strip()) or None
    pub_doi = extract_url(study.get("Study DOI", "").strip()) or None
    pubmed_id = study.get("Study PubMed ID", "").strip() or None
    pub_title = study.get("Study Publication Title", "").strip()
    authors_str = study.get("Study Author List", "").strip()

    author_entities, affiliation_entities = build_authors(authors_str, study)
    author_refs = [{"@id": a["@id"]} for a in author_entities]
    accession_id = derive_accession_id(study, containers_info[0]["container_name"])
    idr_study_url = idr_study_link(accession_id)

    graph = []

    # RO-Crate metadata descriptor
    graph.append({
        "@id": "ro-crate-metadata.json",
        "@type": "CreativeWork",
        "conformsTo": {"@id": "https://w3id.org/ro/crate/1.1"},
        "about": {"@id": "./"},
    })

    has_part = []
    dataset_entities = []
    file_list_rows = []
    seen_file_paths = set()

    # Taxon entities from Study Organism
    organism_to_taxon: dict[str, str] = {}
    seen_taxon_ids: set[str] = set()
    for organism in organisms:
        taxon = ncbi_taxon(organism)
        if taxon and taxon.get("taxid"):
            taxon_id = f"NCBI:txid{taxon['taxid']}"
            scientific_name = taxon.get("scientificName") or organism
            common_name = taxon.get("commonName")
        else:
            taxon_id = "NCBI:txid000000"
            if taxon_id in seen_taxon_ids:
                taxon_id = f"NCBI:txid000000-{len(seen_taxon_ids)}"
            scientific_name = organism
            common_name = None
            print(
                f"Warning: unresolved taxonomy for {organism!r}; "
                f"replace placeholder {taxon_id} manually in ro-crate-metadata.json",
                file=sys.stderr,
            )

        organism_to_taxon[organism] = taxon_id
        if taxon_id not in seen_taxon_ids:
            seen_taxon_ids.add(taxon_id)
            graph.append({
                "@id": taxon_id,
                "@type": "bia:Taxon",
                "scientificName": scientific_name,
                "commonName": common_name,
            })

    default_organism = organisms[0] if organisms else None
    default_taxon_id = organism_to_taxon.get(default_organism) if default_organism else None

    # BioSample entities, one per distinct Experiment/Screen Sample Type
    biosample_keys: list[tuple[str, str | None]] = []
    biosample_ids: dict[tuple[str, str | None], str] = {}
    container_biosample_ref: dict[str, list[dict]] = {}

    for entry in containers_info:
        container_name = entry["container_name"]
        component = entry.get("component")
        is_screen = entry["container_type"] == "screen"
        sample_key = "Screen Sample Type" if is_screen else "Experiment Sample Type"
        if component:
            sample_type = component["data"].get(sample_key, "").strip()
        else:
            sample_type = ""
        if not sample_type:
            sample_type = "unknown sample type"

        taxon_id = default_taxon_id
        key = (sample_type, taxon_id)
        if key not in biosample_ids:
            biosample_ids[key] = f"#biosample-{len(biosample_keys) + 1}"
            biosample_keys.append(key)
        bio_sample_id = biosample_ids[key]
        container_biosample_ref[container_name] = [{"@id": bio_sample_id}]

    for sample_type, taxon_id in biosample_keys:
        bio_sample_entity = {
            "@id": biosample_ids[(sample_type, taxon_id)],
            "@type": "bia:BioSample",
            "name": sample_type,
            "description": sample_type,
        }
        if taxon_id:
            bio_sample_entity["organismClassification"] = [{"@id": taxon_id}]
        graph.append(bio_sample_entity)

    # Imaging protocol entities, one per distinct Experiment/Screen Imaging Method
    container_protocol_refs: dict[str, list[dict]] = {}
    container_preparation_refs: dict[str, list[dict]] = {}
    protocol_ids: dict[str, str] = {}
    for entry in containers_info:
        container_name = entry["container_name"]
        component = entry.get("component")
        is_screen = entry["container_type"] == "screen"
        method_key = "Screen Imaging Method" if is_screen else "Experiment Imaging Method"
        accession_key = f"{method_key} Term Accession"
        if component:
            raw_methods = component["data"].get(method_key, "")
            methods = [m.strip() for m in raw_methods.split(",") if m.strip()]
            raw_accessions = component["data"].get(accession_key, "")
            accessions = [a.strip() for a in raw_accessions.split(",") if a.strip()]
        else:
            methods = []
            accessions = []
        refs = []
        for i, method in enumerate(methods):
            if method not in protocol_ids:
                protocol_id = f"#image-acquisition-protocol-{slugify(method)}"
                # Pair method/accession by position when counts match;
                # otherwise attach all accessions to each protocol.
                fbbi_ids = (
                    [accessions[i]]
                    if len(accessions) == len(methods)
                    else accessions
                )
                graph.append({
                    "@id": protocol_id,
                    "@type": "bia:ImageAcquisitionProtocol",
                    "name": method,
                    "description": method,
                    "imagingInstrumentDescription": method,
                    "imagingMethodName": [method],
                    "fbbiId": fbbi_ids,
                })
                protocol_ids[method] = protocol_id
            refs.append({"@id": protocol_ids[method]})
        container_protocol_refs[container_name] = refs
        protocol_description = (
            component["data"].get("Protocol Description", "") if component
            else study.get("Protocol Description", "")
        ).strip()
        preparation_id = f"#specimen-imaging-preparation-protocol-{slugify(container_name)}"
        graph.append({
            "@id": preparation_id,
            "@type": "bia:SpecimenImagingPreparationProtocol",
            "name": "Specimen imaging preparation protocol",
            "description": protocol_description or "TODO!",
        })
        container_preparation_refs[container_name] = [{"@id": preparation_id}]

    # Datasets / plates, across every container in the study
    for entry in containers_info:
        container_type = entry["container_type"]
        container_name = entry["container_name"]
        container_id = entry["container"]["@id"]

        children = get_children(container_type, container_id)
        for child in children:
            child_id = child["@id"]
            child_name = child.get("Name", "")
            dataset_name = (
                child_name
                if container_type == "screen"
                else f"{container_letter_dir(container_name)}/{child_name}"
            )
            ds_id = f"#{'Plate' if container_type == 'screen' else 'Dataset'}-{child_id}"

            dataset_entity = {
                "@id": ds_id,
                "@type": ["Dataset", "bia:Dataset"],
                "name": dataset_name,
                "description": child.get("Description", ""),
                "associatedBiologicalEntity": container_biosample_ref.get(container_name, []),
                "associatedSpecimenImagingPreparationProtocol": container_preparation_refs.get(container_name, []),
                "associatedSpecimen": None,
                "associatedCreationProcess": None,
                "associatedSourceImage": [],
                "associatedImageAcquisitionProtocol": container_protocol_refs.get(container_name, []),
                "associatedAnnotationMethod": [],
                "associatedImageAnalysisMethod": [],
                "associatedImageCorrelationMethod": [],
                "associatedProtocol": [],
            }
            dataset_entities.append(dataset_entity)
            has_part.append({"@id": ds_id})

            for f in get_child_files(container_type, child_id, child_name, container_letter_dir(container_name)):
                if f["path"] in seen_file_paths:
                    continue
                seen_file_paths.add(f["path"])
                # The file list points to the final zipped OME-Zarr, not the
                # unpacked directory.
                if f.get("is_zarr_source"):
                    file_list_path = f["path"]
                else:
                    file_list_path = f"{f['path']}.zip"
                file_list_rows.append({
                    "file_path": file_list_path,
                    "dataset": ds_id,
                    "type": "http://bia/Image",
                    "size_in_bytes": -1,
                })
                # URL-backed OME-Zarr sources have no local conversion log.
                if not f.get("is_zarr_source"):
                    file_list_rows.append({
                        "file_path": f"{f['path']}.log",
                        "dataset": ds_id,
                        "type": "http://bia/File",
                        "size_in_bytes": -1,
                    })

    # Root Study entity
    root_entity = {
        "@id": "./",
        "@type": ["Dataset", "bia:Study"],
        "name": title or accession_id,
        "description": description,
        "license": license_url,
        "datePublished": release_date,
        "author": author_refs,
        "keywords": keywords,
        "acknowledgement": None,
        "hasPart": has_part,
        "accessionId": accession_id,
        "funding": [],
        "seeAlso": [{"@id": idr_study_url}],
    }
    if data_doi:
        root_entity["doi"] = data_doi
    if pubmed_id:
        root_entity["pubmedId"] = pubmed_id
    if imaging_methods:
        root_entity["imagingMethodName"] = imaging_methods

    if pub_doi:
        root_entity["relatedPublication"] = [{"@id": pub_doi}]
        graph.append({
            "@id": pub_doi,
            "@type": "bia:Publication",
            "name": pub_title,
            "doi": pub_doi,
            "pubmedId": pubmed_id,
            "authorNames": authors_str,
        })

    graph.extend(affiliation_entities)
    graph.extend(author_entities)
    graph.extend(dataset_entities)
    graph.append(root_entity)
    graph.append({
        "@id": idr_study_url,
        "@type": "bia:ExternalReference",
        "description": "Original study in the Image Data Resource (IDR)",
    })

    # File list schema and entity (only if files exist)
    if file_list_rows:
        graph.append({
            "@id": "_:ts0",
            "@type": ["csvw:Schema"],
            "column": [
                {"@id": "_:col0"},
                {"@id": "_:col1"},
                {"@id": "_:col2"},
                {"@id": "_:col3"},
            ],
        })
        graph.append({
            "@id": "_:col0",
            "@type": ["csvw:Column"],
            "columnName": "file_path",
            "propertyUrl": "http://bia/filePath",
        })
        graph.append({
            "@id": "_:col1",
            "@type": ["csvw:Column"],
            "columnName": "dataset",
            "propertyUrl": "http://schema.org/isPartOf",
        })
        graph.append({
            "@id": "_:col2",
            "@type": ["csvw:Column"],
            "columnName": "type",
            "propertyUrl": "http://www.w3.org/1999/02/22-rdf-syntax-ns#type",
        })
        graph.append({
            "@id": "_:col3",
            "@type": ["csvw:Column"],
            "columnName": "size_in_bytes",
            "propertyUrl": "http://bia/fileSize",
        })
        graph.append({
            "@id": "file_list.tsv",
            "@type": ["File", "bia:FileList", "csvw:Table"],
            "tableSchema": {"@id": "_:ts0"},
        })
        root_entity["hasPart"].append({"@id": "file_list.tsv"})

    crate_doc = {
        "@context": load_bia_context(),
        "@graph": [remove_empty_values(entity) for entity in graph],
    }

    os.makedirs(output_dir, exist_ok=True)

    tsv_path = Path(output_dir) / "file_list.tsv"
    with open(tsv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["file_path", "dataset", "type", "size_in_bytes"],
            delimiter="\t",
        )
        writer.writeheader()
        writer.writerows(file_list_rows)

    out_path = Path(output_dir) / "ro-crate-metadata.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(crate_doc, f, indent=2, ensure_ascii=False)

    print(f"RO-Crate written to {out_path}")
    print(f"File list written to {tsv_path}")
    return len(file_list_rows)


def write_filepaths_tsv(containers_info: list, output_dir: str) -> int:
    path = Path(output_dir) / "filepaths.tsv"
    count = 0
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        for row in filepaths_rows(containers_info):
            writer.writerow(row)
            count += 1
    print(f"Filepaths written to {path} ({count} rows)")
    return count


def main():
    parser = argparse.ArgumentParser(
        description="Generate filepaths.tsv, a minimal BIA RO-Crate, and file_list.tsv "
        "from an IDR study.txt URL."
    )
    parser.add_argument(
        "study_url",
        help="URL of the IDR study.txt file (e.g. a GitHub raw URL).",
    )
    parser.add_argument(
        "--output-dir",
        "-o",
        default="/data/output",
        help="Root output directory. Files are written under "
             "<output_dir>/<study_name>/ (default: /data/output).",
    )
    args = parser.parse_args()

    if urlparse(args.study_url).scheme not in ("http", "https"):
        print("Error: study_url must be an http(s) URL", file=sys.stderr)
        sys.exit(1)

    study, components = parse_study_txt(fetch_study_txt(args.study_url))

    if components:
        pairs = select_components(components)
    else:
        pairs = [(None, derive_fallback_container_name(study))]

    containers_info = []
    for component, container_name in pairs:
        matches = find_containers(container_name)
        if len(matches) != 1:
            print(
                f"Expected exactly one IDR project or screen named '{container_name}', "
                f"found {len(matches)}",
                file=sys.stderr,
            )
            sys.exit(1)

        container_type, matched = matches[0]
        container_id = matched["@id"]
        container = get_container(container_type, container_id).get("data", {})

        print(f"Found {container_type}: {container.get('Name', container_id)}")
        containers_info.append({
            "component": component,
            "container_type": container_type,
            "container_name": container_name,
            "container": container,
        })

    study_name = containers_info[0]["container_name"].split("/")[0]
    output_dir = str(Path(args.output_dir) / study_name)

    os.makedirs(output_dir, exist_ok=True)
    file_list_count = build_crate(study, containers_info, output_dir)
    filepaths_count = write_filepaths_tsv(containers_info, output_dir)
    print(f"Total entries: file_list.tsv={file_list_count}, filepaths.tsv={filepaths_count}")


if __name__ == "__main__":
    main()
