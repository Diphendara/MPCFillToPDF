"""Pipeline for processing MPC XMLs into printable PDFs."""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from src.app_settings import (
    DEFAULT_CUT_LINE_COLOR,
    DEFAULT_CUT_LINE_OVER_BACKS,
    DEFAULT_CUT_LINE_OVER_CARDS,
    DEFAULT_CUT_LINE_OVER_FRONTS,
    DEFAULT_CUT_LINE_STYLE,
    DEFAULT_CUT_LINE_WIDTH,
)
from src.cache_key import crop_cache_path
from src.cancellation import Cancelled
from src.constants import JobPdfStartCallback, SpeedCallback, Stage, StageCallback
from src.cropper import process_for_pdf
from src.deck_importer import fetch_deck
from src.downloader import (
    DownloadPartialError,
    DownloadPermissionError,
    DownloadTimeoutError,
    download_all,
)
from src.parser import CardOrder, parse
from src.pdf_generator import MAX_PDF_BYTES, STANDARD_LAYOUT, CardLayout, generate
from src.print_batch import PrintBatch
from src.scraper_utils import resources_dir
from src.scryfall import ScryfallError, download_deck_images

CROP_THREADS = 5
_log = logging.getLogger(__name__)


def _check_cancel(cancel_event: Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled()


def _build_crop_tasks(
    id_to_raw: dict[str, Path],
    bled_dir: Path,
    local_id_to_path: dict[str, Path],
    crop_map: dict[Path, bool],
    layout: CardLayout = STANDARD_LAYOUT,
) -> list[tuple[str, Path, Path, bool]]:
    """Return (drive_id, raw_path, bled_path, crop_borders) for each image."""
    tasks = []
    for drive_id, raw_path in id_to_raw.items():
        if drive_id in local_id_to_path:
            local_path = local_id_to_path[drive_id]
            crop_borders = crop_map.get(local_path, False)
        else:
            crop_borders = True
        bled_path = crop_cache_path(bled_dir, drive_id, raw_path, crop_borders, layout.trim_size_mm)
        tasks.append((drive_id, raw_path, bled_path, crop_borders))
    return tasks


def _run_crop_parallel(
    tasks: list[tuple[str, Path, Path, bool]],
    cancel_event: Event | None,
    on_done: StageCallback = None,
    layout: CardLayout = STANDARD_LAYOUT,
) -> dict[str, Path]:
    """Crop images in parallel using CROP_THREADS workers."""
    total = len(tasks)
    id_to_bled: dict[str, Path] = {}
    done = 0
    if not tasks:
        return id_to_bled

    with ThreadPoolExecutor(max_workers=CROP_THREADS) as executor:
        futures = {
            executor.submit(process_for_pdf, raw, bled, crop, *layout.trim_size_mm): did
            for did, raw, bled, crop in tasks
        }
        for future in as_completed(futures):
            if cancel_event is not None and cancel_event.is_set():
                for f in futures:
                    f.cancel()
                raise Cancelled()
            drive_id = futures[future]
            id_to_bled[drive_id] = future.result()
            done += 1
            if on_done:
                on_done(drive_id, done, total)

    return id_to_bled


def run(
    xml_path: str | Path,
    output_dir: str | Path,
    work_dir: str | Path = "workdir",
    progress_callback: StageCallback = None,
    cancel_event: Event | None = None,
    extra_fronts: list[str | Path] | None = None,
    extra_backs: list[str | Path | None] | None = None,
    local_crop_map: dict[Path, bool] | None = None,
    fronts_only: bool = False,
    max_pdf_bytes: int = MAX_PDF_BYTES,
) -> list[Path]:
    """Single-XML pipeline: XML → one or more PDFs named after the XML stem.

    `extra_fronts` and `extra_backs` are optional local image paths. The fronts
    are appended after the XML cards; each pairs with the back at the same
    index, or falls back to the XML's default cardback when no paired back is
    supplied.

    `local_crop_map` lets each local image choose whether to apply the MPC
    bleed crop. Missing entries default to `False` (no crop).
    """
    xml_path = Path(xml_path)
    return _run_xmls(
        [xml_path],
        xml_path.stem,
        output_dir,
        work_dir,
        progress_callback,
        cancel_event,
        extra_fronts=extra_fronts,
        extra_backs=extra_backs,
        local_crop_map=local_crop_map,
        fronts_only=fronts_only,
        max_pdf_bytes=max_pdf_bytes,
    )


def run_merged(
    xml_paths: list[str | Path],
    output_dir: str | Path,
    base_name: str,
    work_dir: str | Path = "workdir",
    progress_callback: StageCallback = None,
    cancel_event: Event | None = None,
    extra_fronts: list[str | Path] | None = None,
    extra_backs: list[str | Path | None] | None = None,
    local_crop_map: dict[Path, bool] | None = None,
    fronts_only: bool = False,
    max_pdf_bytes: int = MAX_PDF_BYTES,
) -> list[Path]:
    """Multi-XML pipeline: concatenate the XMLs' fronts in order.

    Emits one or more PDFs named `<base_name>.pdf` (or `<base_name>_1.pdf`, …
    when split). Each card keeps its own back (from its own XML).

    `extra_fronts` / `extra_backs` behave as in `run`; the first XML's
    cardback is the fallback when no paired back is supplied.
    """
    paths = [Path(p) for p in xml_paths]
    return _run_xmls(
        paths,
        base_name,
        output_dir,
        work_dir,
        progress_callback,
        cancel_event,
        extra_fronts=extra_fronts,
        extra_backs=extra_backs,
        local_crop_map=local_crop_map,
        fronts_only=fronts_only,
        max_pdf_bytes=max_pdf_bytes,
    )


def run_locals_only(
    extra_fronts: list[str | Path],
    local_cardback: str | Path,
    output_dir: str | Path,
    base_name: str,
    work_dir: str | Path = "workdir",
    progress_callback: StageCallback = None,
    cancel_event: Event | None = None,
    extra_backs: list[str | Path | None] | None = None,
    local_crop_map: dict[Path, bool] | None = None,
    fronts_only: bool = False,
    cut_line_color: str = DEFAULT_CUT_LINE_COLOR,
    cut_line_style: str = DEFAULT_CUT_LINE_STYLE,
    cut_line_width: float = DEFAULT_CUT_LINE_WIDTH,
    cut_line_over_cards: bool = DEFAULT_CUT_LINE_OVER_CARDS,
    cut_line_over_fronts: bool = DEFAULT_CUT_LINE_OVER_FRONTS,
    cut_line_over_backs: bool = DEFAULT_CUT_LINE_OVER_BACKS,
    max_pdf_bytes: int = MAX_PDF_BYTES,
    layout: CardLayout = STANDARD_LAYOUT,
    watermark_text: str = "",
) -> list[Path]:
    """Generate PDF(s) only from local images (no XML).

    A `local_cardback` image is required — it's used for every front that
    doesn't have a paired back in `extra_backs`.
    """
    if not extra_fronts:
        raise ValueError("run_locals_only requires at least one front image.")
    return _run_xmls(
        [],
        base_name,
        output_dir,
        work_dir,
        progress_callback,
        cancel_event,
        extra_fronts=extra_fronts,
        extra_backs=extra_backs,
        local_cardback=local_cardback,
        local_crop_map=local_crop_map,
        fronts_only=fronts_only,
        cut_line_color=cut_line_color,
        cut_line_style=cut_line_style,
        cut_line_width=cut_line_width,
        cut_line_over_cards=cut_line_over_cards,
        cut_line_over_fronts=cut_line_over_fronts,
        cut_line_over_backs=cut_line_over_backs,
        max_pdf_bytes=max_pdf_bytes,
        layout=layout,
        watermark_text=watermark_text,
    )


def run_print_batch(
    batch: PrintBatch,
    output_dir: str | Path,
    work_dir: str | Path = "workdir",
    progress_callback: StageCallback = None,
    cancel_event: Event | None = None,
    **pdf_options: object,
) -> list[Path]:
    """Render any fully prepared batch through the shared local-image pipeline."""
    if batch.default_back is None:
        raise ValueError("El lote imprimible necesita un reverso predeterminado.")
    return run_locals_only(
        batch.fronts,
        batch.default_back,
        output_dir,
        batch.name,
        work_dir,
        progress_callback,
        cancel_event=cancel_event,
        extra_backs=batch.backs,
        local_crop_map=batch.crop_map,
        layout=batch.layout or STANDARD_LAYOUT,
        **pdf_options,
    )


def _build_slot_maps(
    xml_paths: list[Path],
    orders: list[CardOrder],
    next_slot: int,
) -> tuple[
    dict[int, str],
    dict[int, str],
    dict[str, str],
    dict[str, tuple[str, int]],
    dict[str, set[str]],
    int,
]:
    """Build slot→driveID maps for a list of parsed XMLs.

    Returns (front_slot_to_id, back_slot_to_id, id_name_map,
             drive_id_context, xml_needed_ids, updated_next_slot).
    Callers that don't need xml_needed_ids can discard it with _.
    """
    front_slot_to_id: dict[int, str] = {}
    back_slot_to_id: dict[int, str] = {}
    id_name_map: dict[str, str] = {}
    drive_id_context: dict[str, tuple[str, int]] = {}
    xml_needed_ids: dict[str, set[str]] = {}

    for path, order in zip(xml_paths, orders):
        xml_name = path.name
        entries = sorted(
            (
                (c.name.casefold(), orig_slot, c.drive_id)
                for c in order.fronts
                for orig_slot in c.slots
            ),
            key=lambda e: (e[0], e[1]),
        )
        needed: set[str] = set()
        for _, orig_slot, fid in entries:
            ns = next_slot
            next_slot += 1
            bid = order.back_for_slot(orig_slot)
            front_slot_to_id[ns] = fid
            back_slot_to_id[ns] = bid
            needed.add(fid)
            needed.add(bid)
            if fid not in drive_id_context:
                drive_id_context[fid] = (xml_name, ns + 1)
            if bid not in drive_id_context:
                drive_id_context[bid] = (xml_name, ns + 1)
        needed.add(order.cardback_id)
        xml_needed_ids[xml_name] = needed
        for card in order.fronts + order.backs:
            id_name_map[card.drive_id] = card.name
        id_name_map[order.cardback_id] = "cardback.jpg"
        if order.cardback_id not in drive_id_context:
            drive_id_context[order.cardback_id] = (xml_name, 0)

    return (
        front_slot_to_id,
        back_slot_to_id,
        id_name_map,
        drive_id_context,
        xml_needed_ids,
        next_slot,
    )


_local_id_cache: dict[str, str] = {}


def _local_synthetic_id(path: Path) -> str:
    """Return a stable synthetic 'drive ID' for a local file.

    Derived from its absolute path. The hash keeps it short, filesystem-safe,
    and cache-friendly across re-runs of the same file. Results are cached
    in-process to avoid repeated resolve() syscalls.
    """
    key = str(path)
    cached = _local_id_cache.get(key)
    if cached is not None:
        return cached
    h = hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:12]
    sid = f"local_{h}"
    _local_id_cache[key] = sid
    return sid


def _render_pdf_job(
    output_dir: Path,
    base_name: str,
    ordered_slots: list[int],
    front_slot_to_id: dict[int, str],
    back_slot_to_id: dict[int, str],
    id_to_bled: dict[str, Path],
    progress_callback: StageCallback,
    cancel_event: Event | None,
    fronts_only: bool,
    cut_line_color: str,
    cut_line_style: str,
    cut_line_width: float,
    cut_line_over_cards: bool,
    cut_line_over_fronts: bool,
    cut_line_over_backs: bool,
    max_pdf_bytes: int,
    layout: CardLayout = STANDARD_LAYOUT,
    fallback_base_name: str | None = None,
    watermark_text: str = "",
) -> list[Path]:
    """Render one normalized slot job through the sole PDF-generation seam."""
    return generate(
        output_dir,
        base_name,
        ordered_slots,
        front_slot_to_id,
        back_slot_to_id,
        id_to_bled,
        max_bytes=max_pdf_bytes,
        progress_callback=progress_callback,
        cancel_event=cancel_event,
        fronts_only=fronts_only,
        cut_line_color=cut_line_color,
        cut_line_style=cut_line_style,
        cut_line_width=cut_line_width,
        cut_line_over_cards=cut_line_over_cards,
        cut_line_over_fronts=cut_line_over_fronts,
        cut_line_over_backs=cut_line_over_backs,
        layout=layout,
        fallback_base_name=fallback_base_name,
        watermark_text=watermark_text,
    )


def _run_xmls(
    xml_paths: list[Path],
    base_name: str,
    output_dir: str | Path,
    work_dir: str | Path,
    progress_callback: StageCallback = None,
    cancel_event: Event | None = None,
    extra_fronts: list[str | Path] | None = None,
    extra_backs: list[str | Path | None] | None = None,
    local_cardback: str | Path | None = None,
    local_crop_map: dict[Path, bool] | None = None,
    fronts_only: bool = False,
    cut_line_color: str = DEFAULT_CUT_LINE_COLOR,
    cut_line_style: str = DEFAULT_CUT_LINE_STYLE,
    cut_line_width: float = DEFAULT_CUT_LINE_WIDTH,
    cut_line_over_cards: bool = DEFAULT_CUT_LINE_OVER_CARDS,
    cut_line_over_fronts: bool = DEFAULT_CUT_LINE_OVER_FRONTS,
    cut_line_over_backs: bool = DEFAULT_CUT_LINE_OVER_BACKS,
    max_pdf_bytes: int = MAX_PDF_BYTES,
    layout: CardLayout = STANDARD_LAYOUT,
    watermark_text: str = "",
) -> list[Path]:
    extra_fronts = [Path(p) for p in (extra_fronts or [])]
    # extra_backs is parallel to extra_fronts; entries may be None to mean
    # "use the fallback cardback" (so GUI/CLI callers can mix explicit per-front
    # backs with implicit defaults).
    extra_backs_raw = list(extra_backs or [])
    extra_backs = [Path(p) if p is not None else None for p in extra_backs_raw]
    local_cardback_path = Path(local_cardback) if local_cardback else None
    crop_map: dict[Path, bool] = {Path(k): bool(v) for k, v in (local_crop_map or {}).items()}

    output_dir = Path(output_dir)
    work_dir = Path(work_dir)
    raw_dir = work_dir / "raw"
    bled_dir = work_dir / "bled"

    def _cb(stage: str) -> StageCallback:
        def _inner(done: int, total: int) -> None:
            if progress_callback:
                progress_callback(stage, done, total)

        return _inner

    # 1. Parse all XMLs and concatenate slots into one global numbering.
    orders: list[CardOrder] = [parse(p) for p in xml_paths]

    if not orders and not extra_fronts:
        raise ValueError("Se requiere al menos un XML o imágenes locales.")
    if not orders and local_cardback_path is None:
        raise ValueError("Sin XML se requiere un cardback local (--local-cardback).")

    local_id_to_path: dict[str, Path] = {}
    front_slot_to_id, back_slot_to_id, id_name_map, drive_id_context, _, next_slot = (
        _build_slot_maps(xml_paths, orders, 0)
    )

    # Cardback fallback used for local fronts without a paired back.
    if local_cardback_path is not None:
        fallback_cardback_id = _local_synthetic_id(local_cardback_path)
        local_id_to_path[fallback_cardback_id] = local_cardback_path
    else:
        fallback_cardback_id = orders[0].cardback_id

    for i, fp in enumerate(extra_fronts):
        sid = _local_synthetic_id(fp)
        local_id_to_path[sid] = fp
        new_slot = next_slot
        next_slot += 1
        front_slot_to_id[new_slot] = sid
        bp = extra_backs[i] if i < len(extra_backs) else None
        if bp is not None:
            bsid = _local_synthetic_id(bp)
            local_id_to_path[bsid] = bp
            back_slot_to_id[new_slot] = bsid
        else:
            back_slot_to_id[new_slot] = fallback_cardback_id

    _check_cancel(cancel_event)

    # 2. Download (skip local IDs — they're already on disk).
    download_pairs = [
        (did, name) for did, name in id_name_map.items() if did not in local_id_to_path
    ]
    _log.info(
        "Phase 2 — download: %d images (%d local)", len(download_pairs), len(local_id_to_path)
    )

    if progress_callback and download_pairs:
        progress_callback(Stage.DOWNLOAD, 0, len(download_pairs))
    try:
        id_to_raw = download_all(
            download_pairs,
            raw_dir,
            _cb(Stage.DOWNLOAD),
            cancel_event=cancel_event,
        )
    except DownloadPartialError as e:
        for drive_id, _ in e.permission_errors + e.timeout_errors:
            ctx = drive_id_context.get(drive_id)
            if ctx:
                e.xml_context[drive_id] = ctx
        raise
    except (DownloadPermissionError, DownloadTimeoutError) as e:
        ctx = drive_id_context.get(e.drive_id)
        if ctx:
            e.xml_name, e.position = ctx
        raise
    id_to_raw.update(local_id_to_path)

    # 3. Crop + mirror bleed (parallel)
    _log.info("Phase 3 — crop: %d images", len(id_to_raw))
    crop_tasks = _build_crop_tasks(id_to_raw, bled_dir, local_id_to_path, crop_map, layout)

    def _on_crop(drive_id: str, done: int, total: int) -> None:
        if progress_callback:
            progress_callback(Stage.CROP, done, total)

    if progress_callback and crop_tasks:
        progress_callback(Stage.CROP, 0, len(crop_tasks))
    id_to_bled = _run_crop_parallel(crop_tasks, cancel_event, on_done=_on_crop, layout=layout)

    _check_cancel(cancel_event)

    # 4. Generate PDF(s)
    _log.info("Phase 4 — generate PDF: %s (%d slots)", base_name, len(front_slot_to_id))
    ordered_slots = sorted(front_slot_to_id.keys())
    return _render_pdf_job(
        output_dir,
        base_name,
        ordered_slots,
        front_slot_to_id,
        back_slot_to_id,
        id_to_bled,
        max_pdf_bytes=max_pdf_bytes,
        progress_callback=_cb(Stage.PDF),
        cancel_event=cancel_event,
        fronts_only=fronts_only,
        cut_line_color=cut_line_color,
        cut_line_style=cut_line_style,
        cut_line_width=cut_line_width,
        cut_line_over_cards=cut_line_over_cards,
        cut_line_over_fronts=cut_line_over_fronts,
        cut_line_over_backs=cut_line_over_backs,
        layout=layout,
        watermark_text=watermark_text,
    )


# ---------------------------------------------------------------------------
# run_plan — download-first multi-job orchestration
# ---------------------------------------------------------------------------


@dataclass
class _JobData:
    base_name: str
    fallback_base_name: str | None
    ordered_slots: list[int]
    front_slot_to_id: dict[int, str]
    back_slot_to_id: dict[int, str]
    local_id_to_path: dict[str, Path]
    id_name_map: dict[str, str]
    drive_id_context: dict[str, tuple[str, int]]
    xml_needed_ids: dict[str, set[str]]


def _build_job_data(
    xml_paths: list[Path],
    base_name: str,
    fallback_base_name: str | None,
    next_slot: int,
    extra_fronts: list[Path],
    extra_backs: list[Path | None],
) -> tuple[_JobData, int]:
    """Parse XMLs and build all slot maps for one job.

    Returns:
        (job_data, updated next_slot). Does not download or crop anything.

    """
    orders = [parse(p) for p in xml_paths]
    fallback_cardback_id = orders[0].cardback_id if orders else ""

    local_id_to_path: dict[str, Path] = {}
    front_slot_to_id, back_slot_to_id, id_name_map, drive_id_context, xml_needed_ids, next_slot = (
        _build_slot_maps(xml_paths, orders, next_slot)
    )

    for i, fp in enumerate(extra_fronts):
        sid = _local_synthetic_id(fp)
        local_id_to_path[sid] = fp
        ns = next_slot
        next_slot += 1
        front_slot_to_id[ns] = sid
        bp = extra_backs[i] if i < len(extra_backs) else None
        if bp is not None:
            bsid = _local_synthetic_id(bp)
            local_id_to_path[bsid] = bp
            back_slot_to_id[ns] = bsid
        else:
            back_slot_to_id[ns] = fallback_cardback_id

    return _JobData(
        base_name=base_name,
        fallback_base_name=fallback_base_name,
        ordered_slots=sorted(front_slot_to_id.keys()),
        front_slot_to_id=front_slot_to_id,
        back_slot_to_id=back_slot_to_id,
        local_id_to_path=local_id_to_path,
        id_name_map=id_name_map,
        drive_id_context=drive_id_context,
        xml_needed_ids=xml_needed_ids,
    ), next_slot


def run_plan(
    jobs: list,
    output_dir: str | Path,
    work_dir: str | Path = "workdir",
    progress_callback: StageCallback = None,
    cancel_event: Event | None = None,
    extra_fronts: list[str | Path] | None = None,
    extra_backs: list[str | Path | None] | None = None,
    local_crop_map: dict[Path, bool] | None = None,
    on_job_pdf_start: JobPdfStartCallback = None,
    on_xml_download_progress: StageCallback = None,
    on_xml_crop_progress: StageCallback = None,
    fronts_only: bool = False,
    on_speed_update: SpeedCallback = None,
    cut_line_color: str = DEFAULT_CUT_LINE_COLOR,
    cut_line_style: str = DEFAULT_CUT_LINE_STYLE,
    cut_line_width: float = DEFAULT_CUT_LINE_WIDTH,
    cut_line_over_cards: bool = DEFAULT_CUT_LINE_OVER_CARDS,
    cut_line_over_fronts: bool = DEFAULT_CUT_LINE_OVER_FRONTS,
    cut_line_over_backs: bool = DEFAULT_CUT_LINE_OVER_BACKS,
    max_pdf_bytes: int = MAX_PDF_BYTES,
    watermark_text: str = "",
) -> list[Path]:
    """Download ALL images first, then crop all, then generate each job's PDFs.

    on_job_pdf_start(job_idx, total_jobs, job_name) is called just before
    starting PDF generation for each job so callers can update their UI label.
    on_xml_download_progress(xml_name, done, total) is called after each image
    download completes, with the per-XML running totals.
    on_xml_crop_progress(xml_name, done, total) is called after each image
    crop completes, with the per-XML running totals.
    """
    output_dir = Path(output_dir)
    work_dir = Path(work_dir)
    raw_dir = work_dir / "raw"
    bled_dir = work_dir / "bled"

    extra_fronts_p = [Path(p) for p in (extra_fronts or [])]
    extra_backs_p = [Path(p) if p is not None else None for p in (extra_backs or [])]
    crop_map: dict[Path, bool] = {Path(k): bool(v) for k, v in (local_crop_map or {}).items()}

    def _cb(stage: str) -> StageCallback:
        def _inner(done: int, total: int) -> None:
            if progress_callback:
                progress_callback(stage, done, total)

        return _inner

    # --- Phase 1: parse all jobs ------------------------------------------------
    job_data_list: list[_JobData] = []
    combined_id_name: dict[str, str] = {}
    combined_locals: dict[str, Path] = {}
    combined_context: dict[str, tuple[str, int]] = {}
    combined_xml_ids: dict[str, set[str]] = {}
    next_slot = 0
    last_idx = len(jobs) - 1

    for i, job in enumerate(jobs):
        is_last = i == last_idx
        ef = extra_fronts_p if is_last else []
        eb = extra_backs_p if is_last else []

        jd, next_slot = _build_job_data(
            xml_paths=[Path(p) for p in job.xml_paths],
            base_name=job.base_name,
            fallback_base_name=getattr(job, "fallback_base_name", None),
            next_slot=next_slot,
            extra_fronts=ef,
            extra_backs=eb,
        )
        job_data_list.append(jd)
        combined_id_name.update(jd.id_name_map)
        combined_locals.update(jd.local_id_to_path)
        combined_context.update(jd.drive_id_context)
        for xml_name, ids in jd.xml_needed_ids.items():
            combined_xml_ids.setdefault(xml_name, set()).update(ids)

    _check_cancel(cancel_event)

    # --- Phase 2: download all images -------------------------------------------
    download_pairs = [
        (did, name) for did, name in combined_id_name.items() if did not in combined_locals
    ]

    # Per-XML download progress tracking
    _dl_ids_set = {did for did, _ in download_pairs}
    _xml_totals = {
        name: len(ids & _dl_ids_set) for name, ids in combined_xml_ids.items() if ids & _dl_ids_set
    }
    _xml_done: dict[str, int] = {name: 0 for name in _xml_totals}
    # Precompute reverse map: drive_id → xml_names that track it (O(1) dispatch)
    _dl_id_to_xml: dict[str, list[str]] = {}
    for _xname, _xids in combined_xml_ids.items():
        if _xname in _xml_totals:
            for _did in _xids & _dl_ids_set:
                _dl_id_to_xml.setdefault(_did, []).append(_xname)

    def _on_image_done(drive_id: str) -> None:
        if not on_xml_download_progress:
            return
        for xml_name in _dl_id_to_xml.get(drive_id, []):
            _xml_done[xml_name] += 1
            on_xml_download_progress(xml_name, _xml_done[xml_name], _xml_totals[xml_name])

    if progress_callback and download_pairs:
        progress_callback(Stage.DOWNLOAD, 0, len(download_pairs))
    try:
        id_to_raw = download_all(
            download_pairs,
            raw_dir,
            _cb(Stage.DOWNLOAD),
            cancel_event=cancel_event,
            on_image_done=_on_image_done,
            on_speed_update=on_speed_update,
        )
    except DownloadPartialError as e:
        for drive_id, _ in e.permission_errors + e.timeout_errors:
            ctx = combined_context.get(drive_id)
            if ctx:
                e.xml_context[drive_id] = ctx
        raise
    except (DownloadPermissionError, DownloadTimeoutError) as e:
        ctx = combined_context.get(e.drive_id)
        if ctx:
            e.xml_name, e.position = ctx
        raise
    id_to_raw.update(combined_locals)

    _check_cancel(cancel_event)

    # --- Phase 3: crop all images (parallel) ------------------------------------
    # Per-XML crop progress tracking
    _raw_ids_set = set(id_to_raw.keys())
    _xml_crop_totals = {
        name: len(ids & _raw_ids_set)
        for name, ids in combined_xml_ids.items()
        if ids & _raw_ids_set
    }
    _xml_crop_done: dict[str, int] = {name: 0 for name in _xml_crop_totals}
    _crop_id_to_xml: dict[str, list[str]] = {}
    for _xname, _xids in combined_xml_ids.items():
        if _xname in _xml_crop_totals:
            for _did in _xids & _raw_ids_set:
                _crop_id_to_xml.setdefault(_did, []).append(_xname)

    crop_tasks = _build_crop_tasks(id_to_raw, bled_dir, combined_locals, crop_map, STANDARD_LAYOUT)

    def _on_crop_plan(drive_id: str, done: int, total: int) -> None:
        if progress_callback:
            progress_callback(Stage.CROP, done, total)
        if on_xml_crop_progress:
            for xml_name in _crop_id_to_xml.get(drive_id, []):
                _xml_crop_done[xml_name] += 1
                on_xml_crop_progress(xml_name, _xml_crop_done[xml_name], _xml_crop_totals[xml_name])

    if progress_callback and crop_tasks:
        progress_callback(Stage.CROP, 0, len(crop_tasks))
    id_to_bled = _run_crop_parallel(
        crop_tasks, cancel_event, on_done=_on_crop_plan, layout=STANDARD_LAYOUT
    )

    _check_cancel(cancel_event)

    # --- Phase 4: generate PDFs for each job ------------------------------------
    all_outputs: list[Path] = []
    total_jobs = len(job_data_list)
    for job_idx, jd in enumerate(job_data_list, start=1):
        _check_cancel(cancel_event)
        if on_job_pdf_start:
            on_job_pdf_start(job_idx, total_jobs, jd.base_name)
        outputs = _render_pdf_job(
            output_dir,
            jd.base_name,
            jd.ordered_slots,
            jd.front_slot_to_id,
            jd.back_slot_to_id,
            id_to_bled,
            max_pdf_bytes=max_pdf_bytes,
            progress_callback=_cb(Stage.PDF),
            cancel_event=cancel_event,
            fronts_only=fronts_only,
            cut_line_color=cut_line_color,
            cut_line_style=cut_line_style,
            cut_line_width=cut_line_width,
            cut_line_over_cards=cut_line_over_cards,
            cut_line_over_fronts=cut_line_over_fronts,
            cut_line_over_backs=cut_line_over_backs,
            fallback_base_name=jd.fallback_base_name,
            watermark_text=watermark_text,
        )
        all_outputs.extend(outputs)

    return all_outputs


def run_deck_url(
    url: str,
    output_dir: str | Path,
    work_dir: str | Path,
    base_name: str,
    progress_callback: StageCallback = None,
    cancel_event: Event | None = None,
    include_sideboard: bool = False,
    fronts_only: bool = False,
) -> list[Path]:
    """Fetch a deck from Moxfield/Archidekt, download images from Scryfall, generate PDF(s).

    MDFCs use card_faces[0] as front and card_faces[1] as back.
    Normal cards use resources/backs/mtg/back.jpg as their back.
    No MPC bleed crop is applied (Scryfall images have no bleed).
    """
    output_dir = Path(output_dir)
    work_dir = Path(work_dir)
    scryfall_dir = work_dir / "scryfall"

    fetched = fetch_deck(url)

    cards = [
        c for c in fetched.cards if c.zone == "main" or (include_sideboard and c.zone == "side")
    ]
    if not cards:
        raise ValueError("El mazo importado no contiene cartas.")

    def _dl_progress(done: int, total: int) -> None:
        if progress_callback:
            progress_callback(Stage.DOWNLOAD, done, total)

    if progress_callback:
        progress_callback(Stage.DOWNLOAD, 0, len(cards))

    try:
        dl_results = download_deck_images(cards, scryfall_dir, _dl_progress, cancel_event)
    except ScryfallError as exc:
        raise ValueError(f"Error al descargar imágenes de Scryfall: {exc}") from exc

    _check_cancel(cancel_event)

    mtg_back = resources_dir() / "backs" / "mtg" / "back.jpg"

    extra_fronts: list[Path] = []
    extra_backs: list[Path | None] = []
    local_crop_map: dict[Path, bool] = {}

    for card, front_path, back_path in dl_results:
        local_crop_map[front_path] = False
        if back_path:
            local_crop_map[back_path] = False
        for _ in range(card.quantity):
            extra_fronts.append(front_path)
            extra_backs.append(back_path)

    return run_locals_only(
        extra_fronts=extra_fronts,
        local_cardback=mtg_back,
        output_dir=output_dir,
        base_name=base_name,
        work_dir=work_dir,
        progress_callback=progress_callback,
        cancel_event=cancel_event,
        extra_backs=extra_backs,
        local_crop_map=local_crop_map,
        fronts_only=fronts_only,
    )
