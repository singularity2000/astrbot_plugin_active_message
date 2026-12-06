"""Optional second-pass policy and short-lived media, independent of Agent sending."""
from __future__ import annotations

import re
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from .diagnostics import sanitize_http_response
from .scoring import in_gray_zone


def extract_images(event) -> tuple[str, ...]:
    """Top-level ordinary images only; bound inline media to a short-lived batch."""
    from astrbot.api.message_components import Image

    refs, inline_chars = [], 0
    for component in event.get_messages():
        if not isinstance(component, Image):
            continue
        ref = str(getattr(component, "url", "") or getattr(component, "file", "") or "").strip()
        inline = ref.startswith(("base64://", "data:"))
        if not ref or len(ref) > (4 * 1024 * 1024 if inline else 2048) or ref in refs:
            continue
        if inline:
            inline_chars += len(ref)
            if inline_chars > 4 * 1024 * 1024:
                continue
        refs.append(ref)
        if len(refs) == 10:
            break
    return tuple(refs)


def collect_batch(state, message_id: str, refs: tuple[str, ...], max_images: int) -> None:
    if not refs:
        return
    state.batch_images[:] = list(dict.fromkeys([*state.batch_images, *refs]))[-max(10, max_images):]
    # Bound inline references across the whole batch as well as individual events.
    used, selected = 0, []
    for ref in reversed(state.batch_images):
        if ref.startswith(("base64://", "data:")):
            used += len(ref)
            if used > 4 * 1024 * 1024:
                continue
        selected.append(ref)
    state.batch_images[:] = reversed(selected)
    state.batch_image_counts[message_id] = len(refs)
    while len(state.batch_image_counts) > 10:
        old = next(iter(state.batch_image_counts))
        state.batch_image_counts.pop(old)
        state.batch_captions.pop(old, None)


async def current_caption(context, event) -> str:
    """Read the native record for this event without consuming the native queue.

    Supported versions expose opaque record IDs. If an older environment only
    exposes ordered strings, the newest sender and current text must agree.
    Unknown associations deliberately require review instead of borrowing old captions.
    """
    getter = getattr(context, "get_registered_star", None)
    meta = getter("astrbot") if callable(getter) else None
    instance = getattr(meta, "star_cls", None) if getattr(meta, "activated", False) else None
    manager = getattr(instance, "group_chat_context", None)
    sid = event.unified_msg_origin

    def read():
        records = list(getattr(manager, "raw_records", {}).get(sid, ()))
        record_id = event.get_extra("_group_context_record_id")
        ids = list(getattr(manager, "_record_ids", {}).get(sid, ()))
        if record_id and len(ids) == len(records):
            return records[ids.index(record_id)] if record_id in ids else ""
        if not records or not isinstance(records[-1], str):
            return ""
        row = records[-1]
        name = event.get_sender_name()
        text = event.get_message_str().strip()
        if name and row.startswith("[" + name + "/") and (not text or text in row):
            return row
        return ""

    lock = getattr(manager, "_get_lock", None)
    try:
        if callable(lock):
            async with lock(sid):
                return read()
        return read()
    except Exception:
        return ""


def caption_status(config, native_config: dict, counts: dict, captions: dict) -> str:
    native = native_config.get("provider_ltm_settings", {})
    if not (config.reuse_image_descriptions and native.get("group_icl_enable") and native.get("image_caption")):
        return "missing_caption"
    if not counts:
        return "missing_caption"
    for message_id, count in counts.items():
        text = captions.get(message_id, "")
        # Quoted historical media is not a caption for this message's ordinary images.
        text = re.sub(r"\[Quote\(.*", "", text, flags=re.S)
        described = [value for value in re.findall(r"\[Image:\s*([^\]]*)\]", text) if value.strip()]
        if "[Image]" in text or len(described) < count:
            return "missing_caption"
    return "has_caption"


def review_reasons(config, score: float, threshold: float, refs, caption: str) -> list[str]:
    review = config.decision.review
    if not review.enabled or config.model_weight == 0:
        return []
    reasons = ["gray_zone"] if in_gray_zone(score, threshold, review.gray_margin) else []
    if refs and review.image_mode == "always":
        reasons.append("image_attached")
    elif refs and review.image_mode == "missing_description" and caption == "missing_caption":
        reasons.append("missing_image_description")
    return reasons


def safe_review_text(value, secrets=(), limit: int = 300) -> str:
    """Never retain image payloads, media references or absolute paths in review traces."""
    if not isinstance(value, str):
        return ""
    value = sanitize_http_response(value, secrets)
    value = re.sub(r"(?i)(?:base64://|data:)[^\s\"<>]*", "[媒体已隐藏]", value)
    value = re.sub(r"(?i)(?:https?://|file://|[A-Za-z]:[\\/]|\\\\|(?<![\w:])/(?!/))[^\s\"<>]*", "[引用已隐藏]", value)
    value = re.sub(r"[A-Za-z0-9+/=]{256,}", "[编码已隐藏]", value)
    return value[:limit]


@asynccontextmanager
async def _legacy_image(ref):
    from astrbot.api.message_components import Image

    path = await Image(file=ref).convert_to_file_path()
    # Only remote/inline materialization is ours. Never delete original local media.
    owned = ref.startswith(("http://", "https://", "base64://", "data:"))
    try:
        yield path
    finally:
        if owned:
            Path(path).unlink(missing_ok=True)


@asynccontextmanager
async def resolve_images(refs, config, stats: dict, report=None):
    """Keep resolver-owned files alive through all model retries, then release them."""
    try:
        from astrbot.core.utils.media_utils import MediaResolver
    except ImportError:
        MediaResolver = None
    refs = list(dict.fromkeys(refs))
    stats.update(images_candidate=len(refs), images_submitted=0, images_skipped=0)
    paths = []
    async with AsyncExitStack() as stack:
        for index, ref in enumerate(refs):
            reason = None
            if index >= config.max_images:
                reason = "image_limit"
            else:
                try:
                    resolved = await stack.enter_async_context(
                        MediaResolver(ref, media_type="image").as_path() if MediaResolver else _legacy_image(ref))
                    path = Path(getattr(resolved, "path", resolved))
                    if not path.is_file():
                        reason = "file_missing"
                    elif path.stat().st_size > config.max_image_mb * 1024 * 1024:
                        reason = "image_too_large"
                    else:
                        paths.append(str(path))
                except Exception:
                    # Exception bodies may contain URLs, local paths or inline image bytes.
                    reason = "resolve_failed"
            if reason:
                stats["images_skipped"] += 1
                if report:
                    report(reason)
            else:
                stats["images_submitted"] += 1
        yield paths
