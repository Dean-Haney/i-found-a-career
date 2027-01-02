from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from .storage import now_iso, read_json, write_json_atomic


MIN_FULL_DESCRIPTION_CHARACTERS = 500


def snapshot_folder(root: Path, job_id: str) -> Path:
    return root / "03_job_queue" / "records" / job_id


def capture_job_snapshot(root: Path, job: dict, description: str, capture_source: str,
                         scheduler_summary: str = "", fetch_error: str = "", capture_method: str = "") -> Path:
    """Create the first immutable evidence snapshot; later sightings never rewrite it."""
    folder = snapshot_folder(root, job["job_id"])
    metadata_path = folder / "source_snapshot_metadata.json"
    if metadata_path.exists():
        return folder
    if folder.exists():
        raise RuntimeError(f"Incomplete job snapshot requires attention: {folder}")
    text = (description or "").strip()
    if not text:
        raise ValueError("A job snapshot requires a description or scheduler summary.")
    work_folder = folder.with_name(f".{folder.name}.building")
    if work_folder.exists():
        shutil.rmtree(work_folder)
    work_folder.mkdir(parents=True, exist_ok=False)
    (work_folder / "job_description.txt").write_text(text + "\n", encoding="utf-8")
    (work_folder / "source_url.txt").write_text((job.get("source_url") or "Not provided") + "\n", encoding="utf-8")
    if scheduler_summary.strip() and scheduler_summary.strip() != text:
        (work_folder / "scheduler_summary.txt").write_text(scheduler_summary.strip() + "\n", encoding="utf-8")
    snapshot_job = dict(job)
    snapshot_job["description"] = text
    write_json_atomic(work_folder / "job_metadata.json", snapshot_job)
    metadata = {
        "schema_version": 1,
        "job_id": job["job_id"],
        "captured_at": now_iso(),
        "capture_source": capture_source,
        "description_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "description_characters": len(text),
        "completeness": "full_page_text" if capture_source in {"source_url_fetch", "source_url_import", "description_file", "pasted_description"}
                        or (capture_source == "scheduler_payload" and job.get("discovered_by") in {"usajobs_api", "local_board_search"}) else "summary_only",
        "fetch_error": fetch_error,
        "immutable": True,
    }
    if capture_method:  # http | json_ld | browser_rendered | manual; absent on older snapshots
        metadata["capture_method"] = capture_method
    write_json_atomic(work_folder / "source_snapshot_metadata.json", metadata)
    work_folder.rename(folder)
    from .job_packet import ensure_job_packet
    ensure_job_packet(root, snapshot_job)
    return folder


def snapshot_description(root: Path, job: dict) -> str:
    folder = snapshot_folder(root, job["job_id"])
    enriched = folder / "job_description_full.txt"
    if enriched.exists():
        return enriched.read_text(encoding="utf-8").strip()
    path = folder / "job_description.txt"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return (job.get("description") or "").strip()


def posting_closed_reason(root: Path, job: dict) -> str:
    """Closure evidence recorded at capture time, or found in the captured description."""
    from .fetcher import closed_posting_indicator
    return job.get("closed_indicator") or closed_posting_indicator(snapshot_description(root, job))


def ensure_legacy_snapshot(root: Path, job: dict, capture_source: str = "legacy_queue_migration") -> Path:
    folder = snapshot_folder(root, job["job_id"])
    if (folder / "source_snapshot_metadata.json").exists():
        from .job_packet import ensure_job_packet
        ensure_job_packet(root, job)
        return folder
    return capture_job_snapshot(root, job, job.get("description") or "Description unavailable.", capture_source)


def read_snapshot_metadata(root: Path, job_id: str) -> dict | None:
    path = snapshot_folder(root, job_id) / "source_snapshot_metadata.json"
    if not path.exists():
        return None
    metadata = read_json(path)
    enrichment_path = path.parent / "description_enrichment.json"
    if enrichment_path.exists():
        enrichment = read_json(enrichment_path)
        metadata.update({
            "description_characters": enrichment["description_characters"],
            "description_sha256": enrichment["description_sha256"],
            "completeness": "full_page_text",
            "enriched_at": enrichment["enriched_at"],
            "enrichment_source": enrichment["source"],
        })
        if enrichment.get("capture_method"):
            metadata["capture_method"] = enrichment["capture_method"]
    return metadata


def description_is_complete(root: Path, job: dict) -> bool:
    metadata = read_snapshot_metadata(root, job["job_id"])
    description = snapshot_description(root, job)
    return bool(
        metadata
        and (metadata.get("capture_source") != "scheduler_payload" or metadata.get("enriched_at")
             or job.get("discovered_by") in {"usajobs_api", "local_board_search"})
        and metadata.get("completeness") == "full_page_text"
        and len(description) >= MIN_FULL_DESCRIPTION_CHARACTERS
    )


def score_is_stale(root: Path, job: dict) -> bool:
    """Preserve an old score, but never treat it as a judgement of different evidence."""
    if not job.get("pre_application_match"):
        return False
    metadata = read_snapshot_metadata(root, job["job_id"]) or {}
    if metadata.get("capture_source") == "scheduler_payload" and not description_is_complete(root, job):
        return True
    scored_hash = job.get("pre_application_description_sha256")
    if scored_hash:
        return scored_hash != hashlib.sha256(snapshot_description(root, job).encode("utf-8")).hexdigest()
    # Older scheduled scores have no evidence hash. Enrichment replaced their summary.
    return bool(metadata.get("capture_source") == "scheduler_payload" and metadata.get("enriched_at")
                and job.get("pre_application_scored_at", "") <= metadata["enriched_at"])


def enrich_job_snapshot(root: Path, job: dict, description: str, source: str, capture_method: str = "") -> Path:
    """Add a reviewed full description while preserving the first-seen evidence."""
    text = (description or "").strip()
    if len(text) < MIN_FULL_DESCRIPTION_CHARACTERS:
        raise ValueError(
            f"The full job description must contain at least {MIN_FULL_DESCRIPTION_CHARACTERS} characters."
        )
    folder = ensure_legacy_snapshot(root, job)
    full_path = folder / "job_description_full.txt"
    history = folder / "description_history"
    unchanged = False
    if full_path.exists():
        prior = full_path.read_text(encoding="utf-8").strip()
        prior_hash = hashlib.sha256(prior.encode("utf-8")).hexdigest()
        if prior == text:
            unchanged = True
        else:
            history.mkdir(parents=True, exist_ok=True)
            shutil.copy2(full_path, history / f"{now_iso().replace(':', '-')}_{prior_hash[:12]}.txt")
    if not unchanged:
        full_path.write_text(text + "\n", encoding="utf-8", newline="\n")
    enrichment = {
        "schema_version": 1,
        "job_id": job["job_id"],
        "enriched_at": now_iso(),
        "source": source,
        "description_characters": len(text),
        "description_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "original_snapshot_preserved": True,
    }
    if capture_method:
        enrichment["capture_method"] = capture_method
    write_json_atomic(folder / "description_enrichment.json", enrichment)

    from .job_packet import rebuild_job_packet
    rebuild_job_packet(root, job, text)
    return full_path
