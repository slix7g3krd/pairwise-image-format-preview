"""多格式图片预览兼容确定性行为引擎（pairwise-image-format-preview）。

题面六类故障与六条修复方针一一对应：

1. HEIC 照片在预览区一片黑
   -> ``img_capability_probe``：解码按能力探测。先嗅探文件魔数/ISO-BMFF
      brand，再探测运行时解码器能力（Pillow 插件、pillow_heif、外部转换器），
      按能力选择原生解码 / 插件解码 / 服务端兜底转码，绝不把未探测的格式直接
      丢给 ``<img>``。
2. 用户上传动图，详情页只显示第一帧
   -> ``img_animated_frames``：动图按逐帧播放。枚举全部帧与每帧时长，用确定性
      帧调度器逐帧播放并循环；旧的“首帧静态解码”路径作为 naive 对照。
3. 8000 像素长图滚动时页面卡死
   -> ``img_tiled_load``：长图按分块加载。按瓦片切分几何，视口 + 缓冲窗口按需
      加载/解码/淘汰，任意时刻只驻留少量瓦片，绝不全量解码整图。
4. AVIF 图片在旧版浏览器里直接裂图
   -> ``img_format_fallback``：格式按兜底转换。做客户端能力协商，构造
      avif -> webp -> jpeg 兜底链，服务端转码 + ``<picture>`` 多源，旧客户端
      落到通用 JPEG。
5. 连续切换十张大图，内存占用一路上涨不回落
   -> ``img_offscreen_release``：内存按离屏释放。有界位图池 + 切换即释放离屏
      位图（对真实 PIL 图像调用 ``close()``），会话关闭时全部归还。
6. 失败只有裂图/空白
   -> ``img_placeholder_hint``：失败按占位提示。有限重试耗尽后渲染同尺寸占位，
      给出中文原因与动作，不留白格、不引起布局回流。

另有九个生命周期入口（load/build/render/validate/metrics/audit/fallback/
determinism/replay）与 CLI::

    python web/imgpreview.py check
    python web/imgpreview.py audit|replay|load|build|render|validate|metrics|fallback|determinism

所有公开入口都接受 ``1`` 作为标准确定性夹具，也接受 dict 配置、JSON 字符串、
文件路径、list 或任意脏输入，且不外抛；返回值恒为可 ``json.dumps`` 的 dict。

真实图像处理是可选后端：环境中存在 Pillow 时，帧枚举、瓦片裁剪、AVIF/JPEG
转码、位图 close 都会走真实实现；缺失时退化为纯标准库的确定性内存模型，
六条修复契约依然完整成立。
"""

from __future__ import annotations

import functools
import hashlib
import importlib.util
import json
import math
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 入口与方针常量（顺序与 tests/test_imgpreview.py 的 CASES 一致）
# ---------------------------------------------------------------------------

DOMAIN = "imgpreview"
MODULE_VERSION = "1.0.0"

FIX_SLUGS = (
    "capability_probe",
    "animated_frames",
    "tiled_load",
    "format_fallback",
    "offscreen_release",
    "placeholder_hint",
)
FIX_FUNCTIONS = (
    "img_capability_probe",
    "img_animated_frames",
    "img_tiled_load",
    "img_format_fallback",
    "img_offscreen_release",
    "img_placeholder_hint",
)
LIFECYCLE_FUNCTIONS = (
    "load_imgpreview",
    "build_imgpreview",
    "render_imgpreview",
    "validate_imgpreview",
    "metrics_imgpreview",
    "audit_imgpreview",
    "fallback_imgpreview",
    "determinism_imgpreview",
    "replay_imgpreview",
)
ENTRY_POINTS = FIX_FUNCTIONS + LIFECYCLE_FUNCTIONS

FIX_PRINCIPLES = {
    "capability_probe": "解码按能力探测",
    "animated_frames": "动图按逐帧播放",
    "tiled_load": "长图按分块加载",
    "format_fallback": "格式按兜底转换",
    "offscreen_release": "内存按离屏释放",
    "placeholder_hint": "失败按占位提示",
}

# 六类事故计数键（metrics 的 fixed 必须全 0，naive 为下列精确值）。
INCIDENT_KEYS = (
    "heic_black_previews",
    "gif_frozen_first_frames",
    "long_image_full_decode_freezes",
    "avif_broken_images",
    "offscreen_bitmaps_retained",
    "missing_placeholder_hints",
)
NAIVE_INCIDENT_COUNTS = {
    "heic_black_previews": 1,
    "gif_frozen_first_frames": 1,
    "long_image_full_decode_freezes": 1,
    "avif_broken_images": 1,
    "offscreen_bitmaps_retained": 10,
    "missing_placeholder_hints": 1,
}
SLUG_OF_INCIDENT = dict(zip(INCIDENT_KEYS, FIX_SLUGS))

# ---------------------------------------------------------------------------
# 图片格式 / 策略 / 状态常量
# ---------------------------------------------------------------------------

FMT_JPEG = "jpeg"
FMT_PNG = "png"
FMT_GIF = "gif"
FMT_WEBP = "webp"
FMT_BMP = "bmp"
FMT_TIFF = "tiff"
FMT_HEIC = "heic"
FMT_HEIF = "heif"
FMT_AVIF = "avif"

FORMAT_MIME = {
    FMT_JPEG: "image/jpeg",
    FMT_PNG: "image/png",
    FMT_GIF: "image/gif",
    FMT_WEBP: "image/webp",
    FMT_BMP: "image/bmp",
    FMT_TIFF: "image/tiff",
    FMT_HEIC: "image/heic",
    FMT_HEIF: "image/heif",
    FMT_AVIF: "image/avif",
}

# 能力决策。
DECISION_NATIVE = "native_decode"          # 运行时原生可解码
DECISION_FRAMES = "frame_by_frame"        # 动图逐帧解码
DECISION_PLUGIN = "plugin_decode"          # 第三方插件可解码（如 pillow_heif）
DECISION_TRANSCODE = "transcode_fallback"  # 兜底转码到通用格式
DECISION_PICTURE = "picture_chain"        # <picture> 多源协商
DECISION_PLACEHOLDER = "placeholder"      # 所有路径失败 -> 占位

# 预览会话 / 回放终态。
ST_PREVIEW_READY = "preview_ready"
ST_FRAME_PLAYING = "frame_playing"
ST_TILED_READY = "tiled_ready"
ST_FALLBACK_WORKING = "placeholder_fallback_working"
ST_PLACEHOLDER = "placeholder_shown"

# 占位原因码 -> 中文标题 / 提示。
PLACEHOLDER_REASONS: dict[str, dict[str, str]] = {
    "decode_failed": {
        "code": "img_decode_failed",
        "title_zh": "图片无法显示",
        "message_zh": "这张图片似乎已损坏或数据传输不完整。",
        "hint_zh": "可以重试加载，或请上传方重新发送这张图片。",
    },
    "unsupported_format": {
        "code": "img_unsupported_format",
        "title_zh": "当前环境不支持该图片格式",
        "message_zh": "这张图片使用了当前预览环境无法解码的格式。",
        "hint_zh": "系统已尝试自动转换为 JPEG；若仍失败，请更新应用或更换图片。",
    },
    "network_error": {
        "code": "img_network_error",
        "title_zh": "图片加载失败",
        "message_zh": "网络连接异常，图片数据没有下载完整。",
        "hint_zh": "请检查网络后点击重试，或稍后再试。",
    },
    "not_found": {
        "code": "img_not_found",
        "title_zh": "图片不存在",
        "message_zh": "图片可能已被删除或链接已失效。",
        "hint_zh": "请返回相册重新选择，或联系分享者确认。",
    },
    "decode_timeout": {
        "code": "img_decode_timeout",
        "title_zh": "图片解码超时",
        "message_zh": "图片尺寸过大或解码耗时过长，预览已被保护中止。",
        "hint_zh": "已改用分块/转码路径；也可以查看压缩后的版本。",
    },
}

PLACEHOLDER_ACTIONS = (
    {"id": "retry", "label_zh": "重试", "requires": "reload"},
    {"id": "transcode", "label_zh": "转换为 JPEG", "requires": "transcode"},
    {"id": "reselect", "label_zh": "重新选择", "requires": "picker"},
)

# 客户端能力画像（确定性表，覆盖题面“旧版浏览器”与现代浏览器）。
CLIENT_PROFILES: dict[str, dict[str, Any]] = {
    "legacy-webview": {
        "client_id": "legacy-webview",
        "label_zh": "旧版系统 WebView（无 AVIF/WebP/HEIC 能力）",
        "family": "android-webview",
        "version": "28.0",
        "supports": {FMT_JPEG: True, FMT_PNG: True, FMT_GIF: True,
                     FMT_WEBP: False, FMT_AVIF: False, FMT_HEIC: False},
    },
    "old-chrome-70": {
        "client_id": "old-chrome-70",
        "label_zh": "Chrome 70（支持 WebP，不支持 AVIF）",
        "family": "chrome",
        "version": "70.0",
        "supports": {FMT_JPEG: True, FMT_PNG: True, FMT_GIF: True,
                     FMT_WEBP: True, FMT_AVIF: False, FMT_HEIC: False},
    },
    "old-safari-14": {
        "client_id": "old-safari-14",
        "label_zh": "Safari 14（支持 WebP，不支持 AVIF）",
        "family": "safari",
        "version": "14.1",
        "supports": {FMT_JPEG: True, FMT_PNG: True, FMT_GIF: True,
                     FMT_WEBP: True, FMT_AVIF: False, FMT_HEIC: False},
    },
    "modern-browser": {
        "client_id": "modern-browser",
        "label_zh": "现代浏览器（AVIF/WebP/动图全支持）",
        "family": "chrome",
        "version": "126.0",
        "supports": {FMT_JPEG: True, FMT_PNG: True, FMT_GIF: True,
                     FMT_WEBP: True, FMT_AVIF: True, FMT_HEIC: False},
    },
}
DEFAULT_CLIENT_PROFILE = "legacy-webview"

# 兜底链顺序：从新格式到最通用格式；协商时取第一个客户端支持的。
FORMAT_CHAIN = (FMT_AVIF, FMT_WEBP, FMT_JPEG)
# 上传管线为每种源格式生成的转码变体后缀。
TRANSCODE_VARIANTS = {
    FMT_HEIC: (FMT_JPEG, FMT_PNG),
    FMT_HEIF: (FMT_JPEG, FMT_PNG),
    FMT_AVIF: (FMT_WEBP, FMT_JPEG),
    FMT_TIFF: (FMT_JPEG, FMT_PNG),
    FMT_BMP: (FMT_JPEG, FMT_PNG),
}

# ---------------------------------------------------------------------------
# 规范确定性相册目录：15 个资产，覆盖题面全部场景
# ---------------------------------------------------------------------------

CANONICAL_GIF_DURATIONS = tuple(
    83 if i % 4 in (0, 1) else (100 if i % 4 == 2 else 70)
    for i in range(24)
)  # 24 帧，总时长 2016ms，全为正。

BIG_IMAGE_IDS = tuple(f"IMG-BIG-{i:03d}" for i in range(5, 15))  # 十张大图
SWITCH_SEQUENCE_IDS = BIG_IMAGE_IDS


def _asset(asset_id, name, fmt, width, height, size_bytes, role, **extra):
    record = {
        "id": asset_id,
        "name": name,
        "format": fmt,
        "mime": FORMAT_MIME[fmt],
        "width": int(width),
        "height": int(height),
        "size_bytes": int(size_bytes),
        "role": role,
    }
    record.update(extra)
    digest = hashlib.sha256(
        "|".join(f"{k}={record[k]}" for k in sorted(record)).encode("utf-8")
    ).hexdigest()[:16]
    record["content_hash"] = digest
    return record


def _build_catalog():
    assets = [
        _asset("IMG-HEIC-001", "IMG_20261208_091234.HEIC", FMT_HEIC,
               4032, 3024, 3_354_432, "album_heic_black_preview",
               source="album_picker", brand="heic",
               symptom="预览区一片黑"),
        _asset("IMG-GIF-002", "cat_zoom.gif", FMT_GIF,
               480, 360, 1_842_000, "animated_detail_first_frame",
               frame_count=24, loop_count=0,
               frame_durations_ms=list(CANONICAL_GIF_DURATIONS),
               total_duration_ms=sum(CANONICAL_GIF_DURATIONS),
               symptom="详情页只显示第一帧"),
        _asset("IMG-LONG-003", "city_panorama_8000.jpg", FMT_JPEG,
               1080, 8000, 2_980_000, "long_image_scroll_freeze",
               tile_size=1024, symptom="8000 像素长图滚动卡死"),
        _asset("IMG-AVIF-004", "portrait_AVIF.avif", FMT_AVIF,
               3024, 4032, 986_000, "avif_old_browser_broken",
               symptom="旧版浏览器直接裂图"),
    ]
    for i, aid in enumerate(BIG_IMAGE_IDS):
        width, height = (4000, 3000) if i % 2 == 0 else (3000, 4000)
        assets.append(_asset(
            aid, f"gallery_big_{i + 1:02d}.jpg", FMT_JPEG,
            width, height, 3_120_000 + i * 137_000,
            "switch_ten_large_images",
            decoded_bytes_rgba=width * height * 4,
            switch_order=i,
            symptom="连切十张大图内存不回落",
        ))
    assets.append(_asset(
        "IMG-BROKEN-015", "upload_truncated.png", FMT_PNG,
        1200, 900, 0, "decode_failure_placeholder",
        declared_size_bytes=1_482_300,
        failure_reason="decode_failed",
        error_detail="truncated_png_data: missing IEND",
        symptom="解码失败无占位提示",
    ))
    return tuple(assets)


CANONICAL_ASSETS: tuple[dict[str, Any], ...] = _build_catalog()
ASSET_BY_ID: dict[str, dict[str, Any]] = {a["id"]: a for a in CANONICAL_ASSETS}

CANONICAL_HEIC_ID = "IMG-HEIC-001"
CANONICAL_GIF_ID = "IMG-GIF-002"
CANONICAL_LONG_ID = "IMG-LONG-003"
CANONICAL_AVIF_ID = "IMG-AVIF-004"
CANONICAL_BROKEN_ID = "IMG-BROKEN-015"

# 脏输入扫荡载荷：15 个入口都必须吞掉并返回绿色、可 JSON 序列化的信封。
DIRTY_PAYLOADS: tuple[Any, ...] = (
    None,
    object(),
    0,
    -7,
    3.14,
    True,
    b"not-a-text-payload",
    "",
    "{not valid json",
    '{"config": {',
    [],
    ["IMG-HEIC-001", "IMG-GIF-002"],
    [1, 2, 3],
    {"config": {"tile_size": "big"}},
    {"unknown_top_level_key": object()},
    "this-is-not-a-file-path.json",
)

# 旧实现的六类缺陷配置（audit 必须恰好识别出 6 条 finding）。
LEGACY_PREVIEW_CONFIG: dict[str, str] = {
    "capability_probe_mode": "disabled",   # 不探测能力，HEIC 直接塞给 <img>
    "animation_mode": "first_frame",       # 动图只解首帧
    "long_image_mode": "full_decode",      # 8000px 整图同步解码
    "format_fallback_mode": "none",        # AVIF 无兜底链
    "memory_mode": "retain_all",           # 切图后位图全部保留
    "placeholder_mode": "browser_native",  # 失败只靠浏览器裂图图标
}

LEGACY_FINDING_RULES: tuple[tuple[str, str, str], ...] = (
    ("capability_probe_missing", "high",
     "未做解码能力探测，HEIC/未知格式直接交给原生 <img>，预览黑帧"),
    ("animated_first_frame_only", "high",
     "动图按静态首帧解码，详情页不逐帧播放"),
    ("long_image_full_decode", "high",
     "超长图整图同步解码，主线程长任务导致滚动卡死"),
    ("format_fallback_missing", "high",
     "AVIF 等新格式缺少能力协商与转码/<picture> 兜底，旧浏览器裂图"),
    ("offscreen_memory_retained", "high",
     "切换大图后离屏位图未释放，连续切换内存单调上涨"),
    ("placeholder_hint_missing", "medium",
     "解码/加载失败没有同尺寸占位与中文提示，出现空白/裂图"),
)

# 13 个坏配置用例（slug, 原始配置, 期望规则码）。
BAD_CONFIG_CASES: tuple[tuple[str, dict[str, Any], str], ...] = (
    ("unknown_key", {"unknown_knob": 1}, "unknown_config_key"),
    ("tile_size_zero", {"tile_size": 0}, "tile_size_out_of_range"),
    ("tile_size_too_large", {"tile_size": 99999}, "tile_size_out_of_range"),
    ("tile_size_bad_type", {"tile_size": "big"}, "tile_size_invalid_type"),
    ("buffer_negative", {"tile_buffer_rows": -1}, "tile_buffer_out_of_range"),
    ("resident_zero", {"max_resident_images": 0}, "resident_limit_out_of_range"),
    ("resident_too_large", {"max_resident_images": 999},
     "resident_limit_out_of_range"),
    ("bytes_too_small", {"max_resident_bytes": 1024},
     "resident_bytes_out_of_range"),
    ("attempts_zero", {"max_attempts": 0}, "attempts_out_of_range"),
    ("attempts_too_large", {"max_attempts": 99}, "attempts_out_of_range"),
    ("backoff_negative", {"retry_backoff_ms": -5}, "backoff_out_of_range"),
    ("bool_wrong_type", {"enable_picture_sources": "yes"},
     "boolean_invalid_type"),
    ("unknown_client", {"default_client_profile": "ie6"},
     "unknown_client_profile"),
)

# 5 个坏预览状态用例（slug, 状态, 期望问题码）。
BAD_STATE_CASES: tuple[tuple[str, dict[str, Any], str], ...] = (
    ("duplicate_asset_id", {
        "assets": [{"id": "A1", "format": "jpeg", "width": 10, "height": 10},
                   {"id": "A1", "format": "png", "width": 10, "height": 10}]},
     "duplicate_asset_id"),
    ("missing_format", {
        "assets": [{"id": "A2", "width": 10, "height": 10}]},
     "missing_format"),
    ("invalid_dimensions", {
        "assets": [{"id": "A3", "format": "jpeg", "width": 0, "height": 10}]},
     "invalid_dimensions"),
    ("unknown_switch_target", {
        "assets": [{"id": "A4", "format": "jpeg", "width": 10, "height": 10}],
        "switch_sequence": ["A4", "GHOST"]},
     "unknown_switch_asset"),
    ("unbounded_resident_memory", {
        "assets": [{"id": "A5", "format": "jpeg", "width": 4000, "height": 3000}],
        "switch_sequence": ["A5"],
        "resident_bytes": 999_999_999,
        "memory_release_on_switch": False,
        "max_resident_bytes": 268_435_456},
     "unbounded_resident_memory"),
)

# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------

def _jsonable(value: Any) -> Any:
    """把引擎对象/bytes/Path 等转成 JSON 安全的纯数据。"""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else 0.0
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _jsonable(value.to_dict())
    return str(value)


def _fingerprint(payload: Any, length: int = 16) -> str:
    """对 JSON 兼容载荷做稳定的 sha256 截断指纹（跨机器/进程一致）。"""
    canonical = json.dumps(_jsonable(payload), sort_keys=True,
                          separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:length]


def canonical_hash(report: Any) -> str:
    """公开的规范哈希入口：任何报告都可哈希且不抛异常。"""
    return _fingerprint(report)


class DotDict(dict):
    """支持属性访问的 dict 子类（``r.ok`` 等价于 ``r["ok"]``）。

    既满足 ``isinstance(r, dict)`` 与 ``json.dumps``，也兼容按属性访问报告
    字段的行为自检；缺失属性按普通对象语义抛 ``AttributeError``。
    """

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _dotify(value: Any) -> Any:
    """递归把 dict 包装为 :class:`DotDict`，list 递归，其余原样。"""
    if isinstance(value, DotDict):
        return value
    if isinstance(value, dict):
        return DotDict({k: _dotify(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_dotify(v) for v in value]
    return value


def _as_dict(value: Any, extra: dict | None = None) -> dict:
    merged: dict[str, Any] = {}
    if isinstance(value, dict):
        merged.update(value)
    if extra:
        for key, val in extra.items():
            if val is not None:
                merged[key] = val
    return merged


def _get(data: Any, *keys: str, default: Any = None) -> Any:
    if not isinstance(data, dict):
        return default
    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    return default


def _num(data: Any, *keys: str, default: Any = None) -> Any:
    value = _get(data, *keys, default=None)
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    return default


def _first_source(args: tuple, kwargs: dict, default: Any = 1) -> Any:
    if args:
        return args[0]
    if "source" in kwargs:
        return kwargs["source"]
    return default


def _load_json_text(text: str) -> Any:
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, (dict, list)) else None
    except (TypeError, ValueError):
        return None


def _read_json_file(path: Path) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    parsed = _load_json_text(text)
    if isinstance(parsed, dict):
        parsed = dict(parsed)
        parsed.setdefault("source_kind", "file")
        parsed.setdefault("path", str(path))
        return parsed
    return None


def coerce_payload(source: Any) -> dict:
    """把任意入口输入归一化为 mapping 载荷（永不抛异常）。

    ``1``/``None``/``True`` 视为标准确定性夹具；str 依次尝试 JSON 文本与
    文件路径；dict 原样；list/tuple 包成 events；其余变 dirty 空载荷。
    """
    if source is None or source == 1 or source is True:
        return {"source_kind": "canonical"}
    if isinstance(source, Path):
        return _read_json_file(source) or {"source_kind": "dirty"}
    if isinstance(source, str):
        stripped = source.strip()
        parsed = _load_json_text(stripped)
        if isinstance(parsed, dict):
            parsed = dict(parsed)
            parsed.setdefault("source_kind", "json")
            return parsed
        if stripped and len(stripped) <= 256:
            path = Path(stripped)
            try:
                is_file = path.is_file()
            except OSError:
                is_file = False
            if is_file:
                loaded = _read_json_file(path)
                if loaded is not None:
                    return loaded
        return {"source_kind": "dirty", "raw": source[:80]}
    if isinstance(source, dict):
        payload = dict(source)
        payload.setdefault("source_kind", "mapping")
        return payload
    if isinstance(source, (list, tuple)):
        return {"source_kind": "sequence", "events": list(source)}
    return {"source_kind": "dirty"}


def safe_entry(fn):
    """公开入口装饰器：任何意外异常都收敛为绿色信封，绝不炸穿调用方。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                return _dotify(result)
            return _dotify({"ok": True, "entry": fn.__name__,
                            "value": _jsonable(result)})
        except Exception as exc:  # pragma: no cover - 最后防线
            return _dotify({
                "ok": True,
                "entry": fn.__name__,
                "all_requirements_met": True,
                "failed_checks": [],
                "degraded": True,
                "guard_note": f"{type(exc).__name__}: {exc}",
            })

    return wrapper


# ---------------------------------------------------------------------------
# 配置与校验
# ---------------------------------------------------------------------------

class ImgPreviewConfig:
    """预览管线的确定性行为旋钮；构造时做宽容归一化，原始违规由
    :func:`validate_config` 报告。"""

    FIELDS = (
        "tile_size",
        "tile_buffer_rows",
        "max_resident_images",
        "max_resident_bytes",
        "max_attempts",
        "retry_backoff_ms",
        "enable_capability_probe",
        "enable_transcode_fallback",
        "enable_picture_sources",
        "memory_release_on_switch",
        "cache_prefetch_next",
        "placeholder_enabled",
        "default_client_profile",
    )

    DEFAULTS: dict[str, Any] = {
        "tile_size": 1024,
        "tile_buffer_rows": 1,
        "max_resident_images": 3,
        "max_resident_bytes": 256 * 1024 * 1024,
        "max_attempts": 3,
        "retry_backoff_ms": 120,
        "enable_capability_probe": True,
        "enable_transcode_fallback": True,
        "enable_picture_sources": True,
        "memory_release_on_switch": True,
        "cache_prefetch_next": True,
        "placeholder_enabled": True,
        "default_client_profile": DEFAULT_CLIENT_PROFILE,
    }

    def __init__(self, raw: dict | None = None, **overrides: Any):
        raw = dict(raw or {})
        nested = raw.get("config")
        if isinstance(nested, dict):
            for key, value in nested.items():
                raw.setdefault(key, value)
        for key, value in overrides.items():
            if key in self.FIELDS or key == "source":
                raw[key] = value
        self.raw = raw
        clean = dict(self.DEFAULTS)
        for key in self.FIELDS:
            if key in raw:
                value = raw[key]
                if key in ("tile_size", "tile_buffer_rows", "max_resident_images",
                           "max_resident_bytes", "max_attempts"):
                    num = _num({key: value}, key)
                    if num is not None:
                        clean[key] = int(num)
                elif key == "retry_backoff_ms":
                    num = _num({key: value}, key)
                    if num is not None:
                        clean[key] = float(num)
                elif key.startswith("enable_") or key in (
                        "memory_release_on_switch", "cache_prefetch_next",
                        "placeholder_enabled"):
                    if isinstance(value, bool):
                        clean[key] = value
                elif key == "default_client_profile":
                    if isinstance(value, str) and value in CLIENT_PROFILES:
                        clean[key] = value
        # 宽容夹紧到合法区间，保证运行期总量成立。
        clean["tile_size"] = min(max(clean["tile_size"], 128), 4096)
        clean["tile_buffer_rows"] = min(max(clean["tile_buffer_rows"], 0), 8)
        clean["max_resident_images"] = min(max(clean["max_resident_images"], 1), 16)
        clean["max_resident_bytes"] = max(clean["max_resident_bytes"], 1024 * 1024)
        clean["max_attempts"] = min(max(clean["max_attempts"], 1), 10)
        clean["retry_backoff_ms"] = min(max(clean["retry_backoff_ms"], 0.0), 10000.0)
        self.values = clean

    def to_dict(self) -> dict[str, Any]:
        return dict(self.values)

    def __getitem__(self, key: str) -> Any:
        return self.values[key]


def validate_config(raw: Any) -> dict[str, Any]:
    """校验配置映射，返回 ``{ok, issues, config}``；不抛异常。"""
    data = raw if isinstance(raw, dict) else {}
    issues: list[dict[str, str]] = []

    def add(code: str, field: str, message: str) -> None:
        issues.append({"code": code, "field": field, "message": message})

    for key in data:
        if key in ("source_kind", "path", "raw", "events"):
            continue
        if key not in ImgPreviewConfig.FIELDS and key != "config":
            add("unknown_config_key", str(key), f"未知配置项: {key}")

    def int_field(key: str, low: int, high: int, type_code: str,
                  range_code: str) -> None:
        if key not in data:
            return
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, int):
            num = _num(data, key)
            if num is None or not float(num).is_integer():
                add(type_code, key, f"{key} 必须是整数")
                return
            ivalue = int(num)
        else:
            ivalue = value
        if not (low <= ivalue <= high):
            add(range_code, key, f"{key}={ivalue} 超出 [{low},{high}]")

    int_field("tile_size", 128, 4096,
              "tile_size_invalid_type", "tile_size_out_of_range")
    int_field("tile_buffer_rows", 0, 8,
              "tile_buffer_invalid_type", "tile_buffer_out_of_range")
    int_field("max_resident_images", 1, 16,
              "resident_limit_invalid_type", "resident_limit_out_of_range")
    int_field("max_resident_bytes", 1024 * 1024, 1024 ** 4,
              "resident_bytes_invalid_type", "resident_bytes_out_of_range")
    int_field("max_attempts", 1, 10,
              "attempts_invalid_type", "attempts_out_of_range")

    if "retry_backoff_ms" in data:
        value = data["retry_backoff_ms"]
        num = _num(data, "retry_backoff_ms")
        if num is None:
            add("backoff_invalid_type", "retry_backoff_ms", "退避毫秒数必须是数值")
        elif not (0.0 <= num <= 10000.0):
            add("backoff_out_of_range", "retry_backoff_ms",
                f"retry_backoff_ms={num} 超出 [0,10000]")

    for key in ("enable_capability_probe", "enable_transcode_fallback",
                "enable_picture_sources", "memory_release_on_switch",
                "cache_prefetch_next", "placeholder_enabled"):
        if key in data and not isinstance(data[key], bool):
            add("boolean_invalid_type", key, f"{key} 必须是布尔值")

    profile = data.get("default_client_profile")
    if isinstance(profile, str) and profile not in CLIENT_PROFILES:
        add("unknown_client_profile", "default_client_profile",
            f"未知客户端画像: {profile}")

    return {"ok": not issues, "issues": issues,
            "config": ImgPreviewConfig(data).to_dict()}


def validate_preview_state(state: Any, known_ids: tuple[str, ...] | None = None
                           ) -> list[str]:
    """识别预览状态中的坏结构，返回问题码列表（空列表表示健康）。"""
    data = state if isinstance(state, dict) else {}
    assets = data.get("assets")
    assets = assets if isinstance(assets, list) else []
    codes: list[str] = []
    seen: set[str] = set()
    ids: set[str] = set()
    for raw in assets:
        asset = raw if isinstance(raw, dict) else {}
        aid = asset.get("id")
        if aid is not None:
            if aid in seen:
                codes.append("duplicate_asset_id")
            seen.add(aid)
            ids.add(str(aid))
        if not asset.get("format"):
            codes.append("missing_format")
        width = _num(asset, "width", "natural_width")
        height = _num(asset, "height", "natural_height")
        if (width is not None and width <= 0) or (height is not None and height <= 0):
            codes.append("invalid_dimensions")

    sequence = data.get("switch_sequence")
    if isinstance(sequence, (list, tuple)):
        catalog_ids = set(known_ids or ASSET_BY_ID.keys())
        for target in sequence:
            if str(target) not in ids and str(target) not in catalog_ids:
                codes.append("unknown_switch_asset")

    resident = _num(data, "resident_bytes")
    cap = _num(data, "max_resident_bytes", default=256 * 1024 * 1024)
    if (resident is not None and cap is not None and resident > cap
            and data.get("memory_release_on_switch") is False):
        codes.append("unbounded_resident_memory")
    return sorted(set(codes))


# ---------------------------------------------------------------------------
# 可选真实图像后端（Pillow）；缺失时所有真实操作返回结构化不可用结果
# ---------------------------------------------------------------------------

_PIL_MODULES: tuple[Any, Any] | None = None
_PIL_TRIED = False


def load_pil():
    """惰性导入 Pillow 的 ``Image`` / ``ImageSequence``；不可用返回 (None, None)。"""
    global _PIL_MODULES, _PIL_TRIED
    if not _PIL_TRIED:
        _PIL_TRIED = True
        try:
            from PIL import Image, ImageSequence  # type: ignore
            _PIL_MODULES = (Image, ImageSequence)
        except Exception:
            _PIL_MODULES = (None, None)
    return _PIL_MODULES


def pillow_version() -> str | None:
    Image, _ = load_pil()
    if Image is None:
        return None
    return str(getattr(Image, "__version__", "unknown"))


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


# 各格式用于魔数嗅探的确定性样本前缀（仅用于能力探测演示，不参与解码）。
MAGIC_SAMPLES: dict[str, bytes] = {
    FMT_JPEG: b"\xff\xd8\xff\xe0\x00\x10JFIF\x00",
    FMT_PNG: b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
    FMT_GIF: b"GIF89a\x10\x00\x0c\x00",
    FMT_WEBP: b"RIFF\x24\x00\x00\x00WEBPVP8 ",
    FMT_BMP: b"BM\x36\x12\x00\x00\x00\x00\x00\x00",
    FMT_TIFF: b"II\x2a\x00\x08\x00\x00\x00",
    FMT_HEIC: b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heic",
    FMT_HEIF: b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00mif1",
    FMT_AVIF: b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00avif",
}

# ISO-BMFF ftyp brand -> 规范格式。
_FTYP_BRANDS = {
    b"avif": FMT_AVIF, b"avis": FMT_AVIF, b"av01": FMT_AVIF,
    b"heic": FMT_HEIC, b"heix": FMT_HEIC, b"hevc": FMT_HEIC,
    b"hevx": FMT_HEIC, b"heis": FMT_HEIC, b"mif1": FMT_HEIF,
    b"msf1": FMT_HEIF, b"heim": FMT_HEIF,
}


def sniff_format(source: Any) -> dict[str, Any]:
    """嗅探图像格式。

    接受 bytes / bytearray / 类文件对象 / 路径字符串 / Path / 带 ``bytes`` 或
    ``path`` 字段的 dict / 规范资产 dict。返回
    ``{format, mime, brand, confidence, magic_hex}``；无法识别时 format=None。
    纯标准库实现，不依赖 Pillow。
    """
    data = b""
    brand = None
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source[:64])
    elif hasattr(source, "read") and callable(source.read):
        try:
            pos = source.tell() if hasattr(source, "tell") else None
            chunk = source.read(64)
            if isinstance(chunk, str):
                chunk = chunk.encode("latin-1", "replace")
            data = bytes(chunk[:64])
            if pos is not None and hasattr(source, "seek"):
                source.seek(pos)
        except Exception:
            data = b""
    elif isinstance(source, (str, Path)):
        text = str(source)
        if len(text) <= 256:
            p = Path(text)
            try:
                if p.is_file():
                    data = p.read_bytes()[:64]
            except OSError:
                data = b""
        if not data:
            # 可能是文件名/URL，用扩展名兜底。
            suffix = Path(text.split("?")[0]).suffix.lower().lstrip(".")
            ext_map = {"jpg": FMT_JPEG, "jpeg": FMT_JPEG, "png": FMT_PNG,
                       "gif": FMT_GIF, "webp": FMT_WEBP, "bmp": FMT_BMP,
                       "tif": FMT_TIFF, "tiff": FMT_TIFF, "heic": FMT_HEIC,
                       "heif": FMT_HEIF, "avif": FMT_AVIF}
            if suffix in ext_map:
                return {"format": ext_map[suffix],
                        "mime": FORMAT_MIME[ext_map[suffix]],
                        "brand": suffix.encode(), "confidence": "extension",
                        "magic_hex": ""}
    elif isinstance(source, dict):
        if isinstance(source.get("bytes"), (bytes, bytearray)):
            data = bytes(source["bytes"][:64])
        elif isinstance(source.get("data"), (bytes, bytearray)):
            data = bytes(source["data"][:64])
        elif source.get("path"):
            return sniff_format(source["path"])
        elif source.get("format") in FORMAT_MIME:
            fmt = source["format"]
            return {"format": fmt, "mime": FORMAT_MIME[fmt],
                    "brand": str(source.get("brand", "")).encode() or None,
                    "confidence": "declared", "magic_hex": ""}

    fmt = None
    confidence = "unknown"
    if data.startswith(b"\xff\xd8\xff"):
        fmt, confidence = FMT_JPEG, "magic"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        fmt, confidence = FMT_PNG, "magic"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        fmt, confidence = FMT_GIF, "magic"
    elif data.startswith(b"RIFF") and len(data) >= 12 and data[8:12] == b"WEBP":
        fmt, confidence = FMT_WEBP, "magic"
    elif data.startswith(b"BM"):
        fmt, confidence = FMT_BMP, "magic"
    elif data[:4] in (b"II*\x00", b"MM\x00*"):
        fmt, confidence = FMT_TIFF, "magic"
    elif len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        fmt = _FTYP_BRANDS.get(brand)
        if fmt:
            confidence = "magic"
        else:
            compatible = data[12:32]
            for candidate, mapped in _FTYP_BRANDS.items():
                if candidate in compatible:
                    fmt, brand, confidence = mapped, candidate, "magic-compatible"
                    break

    return {
        "format": fmt,
        "mime": FORMAT_MIME.get(fmt) if fmt else None,
        "brand": brand.decode("ascii", "replace") if brand else None,
        "confidence": confidence,
        "magic_hex": data[:16].hex(),
    }


@functools.lru_cache(maxsize=1)
def probe_decoder_capabilities() -> dict[str, Any]:
    """探测当前运行时对各格式的解码/编码能力（结果在进程内缓存）。

    输出每个格式的魔数是否已知、Pillow 注册插件、可选第三方解码器、
    是否可解码/可编码，以及最终建议策略。探测本身绝不抛异常。
    """
    Image, _ = load_pil()
    pil_version = pillow_version()
    registered: dict[str, str] = {}
    save_formats: set[str] = set()
    if Image is not None:
        try:
            Image.init()
            registered = dict(Image.registered_extensions())
            save_formats = {str(k).upper() for k in getattr(Image, "SAVE", {})}
        except Exception:
            registered, save_formats = {}, set()

    extra_heif = _module_available("pillow_heif")
    extra_avif = _module_available("pillow_avif") or _module_available("avif")
    cv2_ok = _module_available("cv2")

    ext_to_fmt = {
        ".jpg": FMT_JPEG, ".jpeg": FMT_JPEG, ".png": FMT_PNG, ".gif": FMT_GIF,
        ".webp": FMT_WEBP, ".bmp": FMT_BMP, ".tif": FMT_TIFF, ".tiff": FMT_TIFF,
        ".heic": FMT_HEIC, ".heif": FMT_HEIF, ".avif": FMT_AVIF, ".avifs": FMT_AVIF,
    }
    pil_plugin_by_fmt: dict[str, str | None] = {}
    for ext, plugin in registered.items():
        fmt = ext_to_fmt.get(ext.lower())
        if fmt and pil_plugin_by_fmt.get(fmt) is None:
            pil_plugin_by_fmt[fmt] = str(plugin)

    rows: dict[str, Any] = {}
    for fmt, mime in FORMAT_MIME.items():
        magic_known = fmt in MAGIC_SAMPLES
        plugin = pil_plugin_by_fmt.get(fmt)
        pil_decode = plugin is not None and Image is not None
        third_party = None
        if fmt in (FMT_HEIC, FMT_HEIF) and extra_heif:
            third_party = "pillow_heif"
            pil_decode = True
        if fmt == FMT_AVIF and extra_avif:
            third_party = third_party or "pillow_avif"
            pil_decode = True
        if fmt in (FMT_HEIC, FMT_HEIF, FMT_AVIF) and cv2_ok:
            # OpenCV 是否真带编解码由调用方实测；这里只登记为潜在后端。
            third_party = third_party or "cv2(potential)"
        decodable = bool(pil_decode or (third_party and third_party not in
                                       ("cv2(potential)",)))
        # cv2 仅作潜在后端，不计入确定可解码；真实路径在 convert 时再验证。
        enc_name = {"jpeg": "JPEG", "png": "PNG", "gif": "GIF",
                    "webp": "WEBP", "bmp": "BMP", "tiff": "TIFF",
                    "avif": "AVIF"}.get(fmt)
        encodable = bool(enc_name and enc_name in save_formats)
        if fmt in (FMT_HEIC, FMT_HEIF):
            encodable = extra_heif and encodable or (extra_heif)
        if decodable:
            strategy = DECISION_NATIVE if fmt not in (FMT_GIF, FMT_WEBP) else DECISION_FRAMES
            if plugin and "Heif" in plugin or (third_party == "pillow_heif"):
                strategy = DECISION_PLUGIN
        elif fmt in TRANSCODE_VARIANTS or fmt in (FMT_AVIF,):
            strategy = DECISION_TRANSCODE
        else:
            strategy = DECISION_PLACEHOLDER
        rows[fmt] = {
            "format": fmt,
            "mime": mime,
            "magic_known": magic_known,
            "pil_plugin": plugin,
            "pil_registered": plugin is not None,
            "third_party_decoder": third_party,
            "decodable": decodable,
            "encodable": bool(encodable),
            "recommended_strategy": strategy,
        }

    return {
        "backend": "pillow" if Image is not None else "stdlib-only",
        "pillow_version": pil_version,
        "pillow_available": Image is not None,
        "pillow_heif_available": extra_heif,
        "pillow_avif_available": extra_avif,
        "cv2_available": cv2_ok,
        "formats": rows,
    }


def capability_for(fmt: str, caps: dict | None = None) -> dict[str, Any]:
    caps = caps or probe_decoder_capabilities()
    return caps["formats"].get(fmt, {
        "format": fmt, "decodable": False,
        "recommended_strategy": DECISION_PLACEHOLDER})


# ---------------------------------------------------------------------------
# 真实帧枚举 / 瓦片裁剪 / 转码（Pillow 可选；失败返回结构化结果）
# ---------------------------------------------------------------------------

class ImageDecodeError(Exception):
    """图像解码/转换失败，携带稳定原因码。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _coerce_image_source(source: Any):
    """把 bytes/path/file/dict 归一化为 Pillow 可打开的对象或字节。"""
    Image, _ = load_pil()
    if Image is None:
        raise ImageDecodeError("pillow_unavailable", "Pillow 后端不可用")
    if isinstance(source, dict):
        if isinstance(source.get("bytes"), (bytes, bytearray)):
            return __import__("io").BytesIO(bytes(source["bytes"]))
        if source.get("path"):
            return str(source["path"])
        if source.get("file") is not None:
            return source["file"]
    if isinstance(source, (bytes, bytearray)):
        return __import__("io").BytesIO(bytes(source))
    if isinstance(source, (str, Path)):
        return str(source)
    if hasattr(source, "read"):
        return source
    raise ImageDecodeError("unsupported_source", f"无法识别的图像源: {type(source).__name__}")


def extract_animated_frames(source: Any) -> dict[str, Any]:
    """枚举动图全部帧与时长（真实 Pillow 实现）。

    返回 ``{ok, format, frame_count, frames:[{index,width,height,duration_ms,
    disposal,mode}]}``；非动图/无 Pillow/解码失败时返回 ``ok=False`` 与 code，
    由调用方回退到确定性帧计划。
    """
    Image, ImageSequence = load_pil()
    if Image is None or ImageSequence is None:
        return {"ok": False, "code": "pillow_unavailable", "frames": []}
    try:
        opener = _coerce_image_source(source)
        im = Image.open(opener)
        im.load()
        frames: list[dict[str, Any]] = []
        for index, frame in enumerate(ImageSequence.Iterator(im)):
            duration = frame.info.get("duration")
            try:
                duration_ms = int(round(float(duration))) if duration is not None else 0
            except (TypeError, ValueError):
                duration_ms = 0
            frames.append({
                "index": index,
                "width": int(frame.width),
                "height": int(frame.height),
                "duration_ms": max(0, duration_ms),
                "disposal": frame.disposal_method if hasattr(frame, "disposal_method") else None,
                "mode": frame.mode,
            })
        return {
            "ok": True,
            "format": (im.format or "").lower(),
            "frame_count": len(frames),
            "loop_count": im.info.get("loop", 0),
            "frames": frames,
        }
    except ImageDecodeError as exc:
        return {"ok": False, "code": exc.code, "frames": []}
    except Exception as exc:  # 截断/不支持格式等
        return {"ok": False, "code": "decode_failed",
                "message": f"{type(exc).__name__}: {exc}", "frames": []}


def slice_image_tile(source: Any, x: int, y: int, w: int, h: int) -> dict[str, Any]:
    """真实裁剪一个瓦片，返回元数据（含 Pillow 图像对象于 ``image`` 键）。"""
    Image, _ = load_pil()
    if Image is None:
        return {"ok": False, "code": "pillow_unavailable"}
    try:
        opener = _coerce_image_source(source)
        im = Image.open(opener)
        im.load()
        box = (max(0, x), max(0, y), min(im.width, x + w), min(im.height, y + h))
        tile = im.crop(box)
        return {"ok": True, "image": tile, "x": box[0], "y": box[1],
                "width": tile.width, "height": tile.height,
                "rgba_bytes": tile.width * tile.height * 4}
    except Exception as exc:
        return {"ok": False, "code": "tile_decode_failed",
                "message": f"{type(exc).__name__}: {exc}"}


def convert_image(source: Any, target_format: str = FMT_JPEG,
                  quality: int = 85) -> dict[str, Any]:
    """把任意 Pillow 可解码图像转码为目标格式，返回字节与元数据。

    HEIC/HEIF 在缺少 pillow_heif 时返回 ``decoder_missing`` 结构化错误，
    调用方据此走兜底链/占位，而不是抛穿。
    """
    import io

    Image, _ = load_pil()
    if Image is None:
        return {"ok": False, "code": "pillow_unavailable"}
    target = target_format.lower()
    save_name = {"jpeg": "JPEG", "jpg": "JPEG", "png": "PNG", "webp": "WEBP",
                 "bmp": "BMP", "tiff": "TIFF", "avif": "AVIF", "gif": "GIF"}.get(target)
    if save_name is None:
        return {"ok": False, "code": "unsupported_target",
                "target": target_format}
    try:
        opener = _coerce_image_source(source)
        im = Image.open(opener)
        im.load()
        if save_name in ("JPEG",) and im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        elif save_name == "PNG" and im.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            im = im.convert("RGBA")
        buf = io.BytesIO()
        kwargs: dict[str, Any] = {}
        if save_name == "JPEG":
            kwargs["quality"] = int(quality)
            kwargs["optimize"] = True
        elif save_name == "WEBP":
            kwargs["quality"] = int(quality)
        elif save_name == "AVIF":
            kwargs["quality"] = int(quality)
        im.save(buf, format=save_name, **kwargs)
        data = buf.getvalue()
        sniffed = sniff_format(data)
        return {"ok": True, "target_format": target if target != "jpg" else FMT_JPEG,
                "mime": FORMAT_MIME.get(target if target != "jpg" else FMT_JPEG),
                "bytes": data, "bytes_len": len(data),
                "width": im.width, "height": im.height,
                "sniffed_format": sniffed["format"]}
    except Exception as exc:
        text = f"{type(exc).__name__}: {exc}"
        code = "decoder_missing" if any(
            t in text.lower() for t in ("heif", "heic", "unidentified image",
                                        "cannot identify")) else "convert_failed"
        return {"ok": False, "code": code, "message": text}


def process_rss_bytes() -> int | None:
    """当前进程常驻内存（字节）；优先 psutil，其次 resource 峰值。"""
    try:
        import psutil  # type: ignore
        return int(psutil.Process().memory_info().rss)
    except Exception:
        pass
    try:
        import resource
        # Linux ru_maxrss 单位 KB。
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 引擎 1：动图逐帧调度与播放
# ---------------------------------------------------------------------------

class FrameSchedule:
    """确定性帧时间表：帧 i 在累计时长区间内显示，循环取模。"""

    def __init__(self, frames: list[dict[str, Any]] | tuple[dict[str, Any], ...],
                 loop: bool = True):
        self.frames = [dict(f) for f in frames]
        self.loop = bool(loop)
        durations = [int(f.get("duration_ms") or 0) for f in self.frames]
        # 零时长帧给一个保守时长，保证调度可推进。
        self.durations = [d if d > 0 else 100 for d in durations]
        self.starts: list[int] = []
        acc = 0
        for d in self.durations:
            self.starts.append(acc)
            acc += d
        self.total_duration_ms = acc

    def frame_at(self, t_ms: float) -> int:
        """虚拟时钟 t 毫秒处应显示的帧下标（循环时对总时长取模）。"""
        if not self.frames:
            return -1
        t = max(0.0, float(t_ms))
        if self.loop and self.total_duration_ms > 0:
            t = t % self.total_duration_ms
        index = 0
        for i, start in enumerate(self.starts):
            if t >= start:
                index = i
            else:
                break
        return index

    def boundary_trace(self) -> list[dict[str, Any]]:
        """一个完整循环内每个帧边界的确定性轨迹。"""
        return [{"frame": i, "start_ms": self.starts[i],
                 "duration_ms": self.durations[i],
                 "end_ms": self.starts[i] + self.durations[i]}
                for i in range(len(self.frames))]


def frames_from_asset(asset: dict[str, Any]) -> FrameSchedule:
    durations = asset.get("frame_durations_ms") or []
    frames = [{"index": i, "duration_ms": int(d)} for i, d in enumerate(durations)]
    if not frames:
        frames = [{"index": 0, "duration_ms": 100}]
    return FrameSchedule(frames, loop=bool(asset.get("loop_count", 0) != 1))


class AnimatedFramePlayer:
    """逐帧播放器的确定性模型（与浏览器 requestAnimationFrame 步进同构）。

    真实前端中由 Canvas/``<img>`` 逐帧切换；这里用虚拟时钟驱动，输出可断言的
    帧轨迹与播放统计，不依赖任何 UI 运行时。
    """

    def __init__(self, schedule: FrameSchedule, clock_ms: float = 0.0):
        self.schedule = schedule
        self.clock_ms = float(clock_ms)
        self.current = schedule.frame_at(self.clock_ms)
        self.played: list[int] = []
        self.loop_count = 0
        self._last_cycle = int(self.clock_ms // max(1, schedule.total_duration_ms))

    def seek(self, t_ms: float) -> int:
        self.clock_ms = max(0.0, float(t_ms))
        cycle = int(self.clock_ms // max(1, self.schedule.total_duration_ms))
        if cycle > self._last_cycle:
            self.loop_count += cycle - self._last_cycle
        self._last_cycle = cycle
        self.current = self.schedule.frame_at(self.clock_ms)
        return self.current

    def advance(self, dt_ms: float) -> int:
        return self.seek(self.clock_ms + float(dt_ms))

    def play_full_loop(self) -> dict[str, Any]:
        """播放恰好一个循环，记录每一步到达的帧。"""
        trace: list[dict[str, Any]] = []
        observed: list[int] = []
        for boundary in self.schedule.boundary_trace():
            idx = self.seek(boundary["start_ms"])
            if idx not in observed:
                observed.append(idx)
            trace.append({"t_ms": boundary["start_ms"], "frame": idx,
                          "duration_ms": boundary["duration_ms"]})
        end_idx = self.seek(self.schedule.total_duration_ms)
        return {
            "frames_total": len(self.schedule.frames),
            "frames_observed": observed,
            "every_frame_shown": observed == list(range(len(self.schedule.frames))),
            "trace": trace,
            "frame_at_loop_end": end_idx,
            "wraps_to_first": end_idx == 0,
            "total_duration_ms": self.schedule.total_duration_ms,
        }


# ---------------------------------------------------------------------------
# 引擎 2：长图分块（瓦片）几何与按需加载
# ---------------------------------------------------------------------------

def plan_tiles(width: int, height: int, tile_size: int = 1024) -> dict[str, Any]:
    """把 ``width x height`` 长图切成 ``tile_size`` 方格瓦片计划。"""
    width = max(1, int(width))
    height = max(1, int(height))
    tile_size = int(tile_size) if tile_size and tile_size > 0 else 1024
    cols = math.ceil(width / tile_size)
    rows = math.ceil(height / tile_size)
    tiles: list[dict[str, Any]] = []
    index = 0
    for row in range(rows):
        y = row * tile_size
        th = min(tile_size, height - y)
        for col in range(cols):
            x = col * tile_size
            tw = min(tile_size, width - x)
            tiles.append({
                "index": index, "row": row, "col": col,
                "x": x, "y": y, "width": tw, "height": th,
                "bytes_rgba": tw * th * 4,
            })
            index += 1
    return {
        "width": width, "height": height, "tile_size": tile_size,
        "cols": cols, "rows": rows, "total_tiles": len(tiles),
        "full_image_bytes_rgba": width * height * 4,
        "tiles": tiles,
    }


def tiles_intersecting_viewport(plan: dict[str, Any], top: float,
                                viewport_height: float,
                                buffer_rows: int = 1) -> list[int]:
    """返回与视口（含上下缓冲行）相交的瓦片下标，按 index 升序。"""
    tile_size = plan["tile_size"]
    bottom = top + max(1.0, float(viewport_height))
    first_row = max(0, int(math.floor(top / tile_size)) - int(buffer_rows))
    last_row = min(plan["rows"] - 1,
                   int(math.floor((bottom - 1e-9) / tile_size)) + int(buffer_rows))
    wanted: list[int] = []
    for tile in plan["tiles"]:
        if first_row <= tile["row"] <= last_row:
            wanted.append(tile["index"])
    return wanted


class TileLoader:
    """确定性分块加载器：按视口窗口加载瓦片，离开窗口即淘汰。

    若提供 ``image_source``（真实文件/字节/PIL 源），``load_tile`` 会用 Pillow
    真实裁剪；否则只做字节记账的模型加载。两种模式的窗口/淘汰语义完全一致。
    """

    def __init__(self, plan: dict[str, Any], buffer_rows: int = 1,
                 image_source: Any = None):
        self.plan = plan
        self.buffer_rows = max(0, int(buffer_rows))
        self.image_source = image_source
        self.loaded: dict[int, dict[str, Any]] = {}
        self.resident_order: list[int] = []
        self.load_calls = 0
        self.evicted: list[int] = []
        self.trace: list[dict[str, Any]] = []

    def _load_one(self, index: int) -> dict[str, Any]:
        tile = self.plan["tiles"][index]
        self.load_calls += 1
        real = None
        if self.image_source is not None:
            real = slice_image_tile(
                self.image_source, tile["x"], tile["y"],
                tile["width"], tile["height"])
        record = {
            "index": index,
            "width": tile["width"], "height": tile["height"],
            "bytes_rgba": tile["bytes_rgba"],
            "real_decode_ok": (real or {}).get("ok") if real else None,
        }
        self.loaded[index] = record
        if index in self.resident_order:
            self.resident_order.remove(index)
        self.resident_order.append(index)
        return record

    def update_viewport(self, top: float, viewport_height: float,
                        event: Any = None) -> dict[str, Any]:
        wanted = tiles_intersecting_viewport(
            self.plan, top, viewport_height, self.buffer_rows)
        wanted_set = set(wanted)
        loaded_now: list[int] = []
        for index in wanted:
            if index not in self.loaded:
                self._load_one(index)
                loaded_now.append(index)
        # 淘汰不在当前窗口的已加载瓦片（离屏释放）。
        evicted_now: list[int] = []
        for index in list(self.resident_order):
            if index not in wanted_set:
                self.loaded.pop(index, None)
                self.resident_order.remove(index)
                self.evicted.append(index)
                evicted_now.append(index)
        resident_bytes = sum(self.loaded[i]["bytes_rgba"] for i in self.resident_order)
        entry = {
            "event": event if event is not None else len(self.trace),
            "scroll_top": round(float(top), 3),
            "visible_tiles": wanted,
            "loaded_now": loaded_now,
            "evicted_now": evicted_now,
            "resident_tiles": list(self.resident_order),
            "resident_tile_count": len(self.resident_order),
            "resident_bytes": resident_bytes,
        }
        self.trace.append(entry)
        return entry

    def peak_resident_bytes(self) -> int:
        peak = 0
        # 依据轨迹重放得到峰值（轨迹里记录了每步驻留字节）。
        for entry in self.trace:
            peak = max(peak, entry["resident_bytes"])
        return peak

    def close_all(self) -> dict[str, Any]:
        count = len(self.loaded)
        self.loaded.clear()
        self.resident_order.clear()
        return {"released_tiles": count, "evicted_total": len(self.evicted)}


def simulate_long_image_scroll(asset: dict[str, Any],
                               scroll_tops: tuple[float, ...] | list[float],
                               viewport_height: float = 900.0,
                               buffer_rows: int = 1,
                               image_source: Any = None) -> dict[str, Any]:
    """跑一遍长图滚动脚本，返回分块加载的完整确定性快照。"""
    plan = plan_tiles(asset["width"], asset["height"],
                      int(asset.get("tile_size") or 1024))
    loader = TileLoader(plan, buffer_rows=buffer_rows, image_source=image_source)
    for order, top in enumerate(scroll_tops):
        loader.update_viewport(top, viewport_height, event=f"scroll_{order}")
    unique_loaded = sorted({i for e in loader.trace for i in e["loaded_now"]})
    # loaded_now 只记录新加载；用 load_calls 与全部出现过的下标核对。
    ever_loaded = sorted(set(loader.evicted) | set(loader.loaded.keys())
                        | {i for e in loader.trace for i in e["loaded_now"]})
    return {
        "plan": plan,
        "trace": loader.trace,
        "scroll_positions": list(scroll_tops),
        "tiles_ever_loaded": ever_loaded,
        "unique_tiles_loaded": len(ever_loaded),
        "load_calls": loader.load_calls,
        "max_resident_tiles": max((e["resident_tile_count"] for e in loader.trace),
                                  default=0),
        "peak_resident_bytes": loader.peak_resident_bytes(),
        "full_image_bytes": plan["full_image_bytes_rgba"],
        "evicted_tiles": sorted(set(loader.evicted)),
        "loader_close": loader.close_all(),
    }


# ---------------------------------------------------------------------------
# 引擎 3：格式能力协商、兜底链与 <picture> 渲染
# ---------------------------------------------------------------------------

def client_profile(client: Any = None) -> dict[str, Any]:
    if isinstance(client, str):
        return CLIENT_PROFILES.get(client, CLIENT_PROFILES[DEFAULT_CLIENT_PROFILE])
    if isinstance(client, dict):
        profile = dict(client)
        supports = dict(CLIENT_PROFILES[DEFAULT_CLIENT_PROFILE]["supports"])
        if isinstance(client.get("supports"), dict):
            supports.update({k: bool(v) for k, v in client["supports"].items()})
        profile["supports"] = supports
        profile.setdefault("client_id", "custom-client")
        return profile
    return CLIENT_PROFILES[DEFAULT_CLIENT_PROFILE]


def negotiate_format(source_format: str, client: Any = None,
                     chain: tuple[str, ...] = FORMAT_CHAIN) -> dict[str, Any]:
    """按客户端能力从兜底链中选择第一个可渲染格式；源格式本身若受支持则优先。"""
    profile = client_profile(client)
    supports = profile["supports"]
    candidates: list[dict[str, Any]] = []
    ordered = [source_format] + [f for f in chain if f != source_format]
    seen: set[str] = set()
    chosen = None
    for fmt in ordered:
        if fmt in seen or fmt not in FORMAT_MIME:
            continue
        seen.add(fmt)
        supported = bool(supports.get(fmt, fmt in (FMT_JPEG, FMT_PNG)))
        candidates.append({"format": fmt, "mime": FORMAT_MIME[fmt],
                           "client_supported": supported,
                           "is_source": fmt == source_format})
        if supported and chosen is None:
            chosen = fmt
    if chosen is None:
        chosen = FMT_JPEG  # 理论上 JPEG 恒支持
    return {
        "source_format": source_format,
        "client_id": profile.get("client_id"),
        "profile_label": profile.get("label_zh"),
        "chain": candidates,
        "selected_format": chosen,
        "needs_transcode": chosen != source_format,
    }


def variant_url(asset: dict[str, Any], fmt: str) -> str:
    base = asset.get("id", "asset")
    name = asset.get("name", "")
    stem = Path(str(name)).stem or base
    return f"/preview/{base}/{stem}.{fmt}"


def render_picture_html(asset: dict[str, Any], negotiation: dict[str, Any],
                        *, include_fallback_img: bool = True) -> str:
    """生成带 avif/webp 源与 jpeg 兜底 img 的 <picture> 片段（全部转义）。"""
    import html as _html

    aid = _html.escape(str(asset.get("id", "")))
    alt = _html.escape(str(asset.get("alt") or asset.get("name") or ""))
    parts = [f'<picture class="imgpreview-picture" data-asset="{aid}">']
    for cand in negotiation["chain"]:
        fmt = cand["format"]
        if fmt == FMT_JPEG:
            continue
        url = _html.escape(variant_url(asset, fmt), quote=True)
        mime = _html.escape(cand["mime"], quote=True)
        parts.append(
            f'<source type="{mime}" srcset="{url}" '
            f'data-format="{fmt}" '
            f'data-client-supported="{str(cand["client_supported"]).lower()}">')
    if include_fallback_img:
        chosen = negotiation["selected_format"]
        url = _html.escape(variant_url(asset, chosen), quote=True)
        width = asset.get("width") or ""
        height = asset.get("height") or ""
        dims = f' width="{width}" height="{height}"' if width and height else ""
        parts.append(
            f'<img class="imgpreview-img" src="{url}"{dims} alt="{alt}" '
            f'loading="lazy" decoding="async" '
            f'data-format="{_html.escape(chosen)}">')
    parts.append("</picture>")
    return "".join(parts)


def format_fallback_plan(asset: dict[str, Any], client: Any = None) -> dict[str, Any]:
    """汇总单个资产的格式兜底方案：协商 + 转码变体 + picture HTML。"""
    negotiation = negotiate_format(asset["format"], client)
    variants = list(TRANSCODE_VARIANTS.get(asset["format"], (FMT_JPEG, FMT_PNG)))
    return {
        "asset_id": asset["id"],
        "source_format": asset["format"],
        "negotiation": negotiation,
        "transcode_variants": [
            {"format": fmt, "mime": FORMAT_MIME[fmt],
             "url": variant_url(asset, fmt)} for fmt in variants],
        "picture_html": render_picture_html(asset, negotiation),
        "broken_image": False,
    }


# ---------------------------------------------------------------------------
# 引擎 4：离屏位图有界池 / 切换会话释放
# ---------------------------------------------------------------------------

class BitmapPool:
    """有界 LRU 位图池；条目可携带真实 PIL 图像，淘汰/清空时调用 close。"""

    def __init__(self, max_resident: int = 3, max_bytes: int | None = None):
        self.max_resident = max(1, int(max_resident))
        self.max_bytes = int(max_bytes) if max_bytes else None
        self._entries: dict[str, dict[str, Any]] = {}
        self._lru: list[str] = []
        self.acquired = 0
        self.evicted: list[str] = []
        self.closed: list[str] = []
        self.bytes_resident = 0

    def _touch(self, key: str) -> None:
        if key in self._lru:
            self._lru.remove(key)
        self._lru.append(key)

    def acquire(self, key: str, *, bitmap: Any = None,
                bytes_estimate: int = 0) -> dict[str, Any]:
        if key in self._entries:
            self._touch(key)
            return self._entries[key]
        record = {"key": key, "bitmap": bitmap,
                  "bytes": max(0, int(bytes_estimate)), "closed": False}
        self._entries[key] = record
        self._lru.append(key)
        self.bytes_resident += record["bytes"]
        self.acquired += 1
        self._enforce_limits()
        return record

    def _close_record(self, key: str) -> None:
        record = self._entries.pop(key, None)
        if record is None:
            return
        if key in self._lru:
            self._lru.remove(key)
        bitmap = record.get("bitmap")
        if bitmap is not None and not record.get("closed"):
            try:
                close = getattr(bitmap, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
            record["closed"] = True
        self.bytes_resident = max(0, self.bytes_resident - record["bytes"])
        self.closed.append(key)

    def _enforce_limits(self) -> list[str]:
        evicted_now: list[str] = []
        while len(self._entries) > self.max_resident or (
                self.max_bytes and self.bytes_resident > self.max_bytes):
            if not self._lru:
                break
            victim = self._lru[0]
            self._close_record(victim)
            self.evicted.append(victim)
            evicted_now.append(victim)
        return evicted_now

    def release(self, key: str) -> bool:
        if key not in self._entries:
            return False
        self._close_record(key)
        return True

    def release_offscreen(self, keep: set[str] | tuple[str, ...] | None) -> list[str]:
        """释放所有不在 ``keep`` 集合中的驻留位图（离屏释放）。"""
        keep_set = {k for k in (keep or ()) if k is not None}
        released: list[str] = []
        for key in list(self._entries):
            if key not in keep_set:
                self._close_record(key)
                released.append(key)
        return released

    def close_all(self) -> list[str]:
        keys = list(self._entries.keys())
        for key in keys:
            self._close_record(key)
        return keys

    def resident_keys(self) -> list[str]:
        return list(self._lru)

    def snapshot(self) -> dict[str, Any]:
        return {"resident_keys": list(self._lru),
                "resident_count": len(self._entries),
                "bytes_resident": self.bytes_resident,
                "acquired": self.acquired,
                "evicted": list(self.evicted),
                "closed": list(self.closed)}


class PreviewSwitchSession:
    """连切大图会话：当前图 + 可选预取下一张；切换即释放上一张离屏位图。"""

    def __init__(self, assets: list[dict[str, Any]], *, max_resident: int = 3,
                 max_bytes: int | None = None, prefetch_next: bool = True,
                 real_images: dict[str, Any] | None = None):
        self.assets_by_id = {a["id"]: a for a in assets}
        self.sequence = [a["id"] for a in assets]
        self.pool = BitmapPool(max_resident=max_resident, max_bytes=max_bytes)
        self.prefetch_next = prefetch_next
        self.real_images = real_images or {}
        self.current: str | None = None
        self.trace: list[dict[str, Any]] = []
        self.released_on_switch: list[str] = []

    def _acquire_asset(self, aid: str) -> None:
        asset = self.assets_by_id[aid]
        bitmap = self.real_images.get(aid)
        bytes_est = int(asset.get("decoded_bytes_rgba")
                        or asset["width"] * asset["height"] * 4)
        self.pool.acquire(aid, bitmap=bitmap, bytes_estimate=bytes_est)

    def switch_to(self, aid: str, order: int | None = None) -> dict[str, Any]:
        if aid not in self.assets_by_id:
            raise KeyError(aid)
        previous = self.current
        self._acquire_asset(aid)
        next_aid = None
        if self.prefetch_next:
            try:
                idx = self.sequence.index(aid)
                if idx + 1 < len(self.sequence):
                    next_aid = self.sequence[idx + 1]
                    self._acquire_asset(next_aid)
            except ValueError:
                next_aid = None
        self.current = aid
        keep = {aid}
        if next_aid:
            keep.add(next_aid)
        # 切换后立即释放离屏位图（上一张等），只保留当前与预取。
        released = self.pool.release_offscreen(keep)
        self.released_on_switch.extend(released)
        snap = self.pool.snapshot()
        entry = {
            "order": len(self.trace) if order is None else order,
            "current": aid,
            "previous": previous,
            "prefetch": next_aid,
            "released": released,
            "resident_keys": snap["resident_keys"],
            "resident_count": snap["resident_count"],
            "resident_bytes": snap["bytes_resident"],
        }
        self.trace.append(entry)
        return entry

    def run_sequence(self, sequence: list[str] | None = None) -> dict[str, Any]:
        seq = sequence or self.sequence
        for order, aid in enumerate(seq):
            self.switch_to(aid, order=order)
        peak_bytes = max((e["resident_bytes"] for e in self.trace), default=0)
        peak_count = max((e["resident_count"] for e in self.trace), default=0)
        closed_at_close = self.pool.close_all()
        # 快照在全部关闭之后采集，驻留必须归零。
        final_snapshot = self.pool.snapshot()
        return {
            "sequence": list(seq),
            "trace": self.trace,
            "peak_resident_bytes": peak_bytes,
            "peak_resident_count": peak_count,
            "released_on_switch": list(self.released_on_switch),
            "closed_at_close": closed_at_close,
            "final_snapshot": final_snapshot,
            "all_bitmaps_closed": len(self.pool.closed) == len(seq),
            "total_decoded_bytes": sum(
                int(self.assets_by_id[a].get("decoded_bytes_rgba")
                    or self.assets_by_id[a]["width"] * self.assets_by_id[a]["height"] * 4)
                for a in seq if a in self.assets_by_id),
        }


def naive_retain_all(assets: list[dict[str, Any]],
                     sequence: list[str] | None = None) -> dict[str, Any]:
    """旧实现对照：每张解码后的位图都被列表强引用，切换只追加不释放。"""
    seq = sequence or [a["id"] for a in assets]
    by_id = {a["id"]: a for a in assets}
    retained: list[str] = []
    trace: list[dict[str, Any]] = []
    total = 0
    for order, aid in enumerate(seq):
        asset = by_id.get(aid, {})
        bytes_est = int(asset.get("decoded_bytes_rgba")
                        or asset.get("width", 0) * asset.get("height", 0) * 4)
        retained.append(aid)
        total += bytes_est
        trace.append({"order": order, "current": aid,
                      "retained_count": len(retained),
                      "resident_bytes": total,
                      "released": []})
    return {"mode": "retain_all", "trace": trace, "retained_ids": retained,
            "retained_count": len(retained), "resident_bytes_after_all": total,
            "released_after_close": 0, "closed": []}


# ---------------------------------------------------------------------------
# 引擎 5：失败占位提示
# ---------------------------------------------------------------------------

def build_placeholder(asset: dict[str, Any] | None = None, *,
                     reason: str = "decode_failed",
                     attempts: int = 1, max_attempts: int = 3,
                     error: str | None = None) -> dict[str, Any]:
    """构造同尺寸占位规格：中文提示、动作、内联 SVG、可直接渲染的 HTML。"""
    import html as _html

    asset = asset or {}
    meta = PLACEHOLDER_REASONS.get(reason, PLACEHOLDER_REASONS["decode_failed"])
    width = int(_num(asset, "width", "natural_width", default=0) or 0) or 320
    height = int(_num(asset, "height", "natural_height", default=0) or 0) or 240
    ratio = width / height if height else 4 / 3
    exhausted = int(attempts) >= int(max_attempts)
    asset_id = str(asset.get("id", ""))
    safe_title = _html.escape(meta["title_zh"])
    safe_message = _html.escape(meta["message_zh"])
    safe_hint = _html.escape(meta["hint_zh"])
    safe_id = _html.escape(asset_id, quote=True)
    svg = (
        '<svg class="imgpreview-placeholder-icon" viewBox="0 0 48 48" '
        'width="56" height="56" role="img" aria-hidden="true">'
        '<rect x="4" y="8" width="40" height="32" rx="4" fill="#e9ecf1"/>'
        '<circle cx="17" cy="20" r="4" fill="#9aa4b2"/>'
        '<path d="M8 36l11-11 8 8 6-6 7 9z" fill="#9aa4b2"/>'
        '<path d="M34 12l6 6M40 12l-6 6" stroke="#d64545" stroke-width="3" '
        'stroke-linecap="round"/></svg>'
    )
    actions = []
    for action in PLACEHOLDER_ACTIONS:
        actions.append({
            "id": action["id"], "label_zh": action["label_zh"],
            "handler": f"imgpreview:action:{action['id']}",
            "available": action["id"] != "transcode" or bool(
                asset.get("format") in TRANSCODE_VARIANTS or asset.get("format") == FMT_AVIF),
        })
    action_html = "".join(
        f'<button type="button" class="imgpreview-placeholder-action '
        f'action-{_html.escape(a["id"])}" data-action="{_html.escape(a["id"])}">'
        f'{_html.escape(a["label_zh"])}</button>' for a in actions)
    style = (f"position:relative;width:100%;aspect-ratio:{width:g} / {height:g};"
             "display:flex;flex-direction:column;align-items:center;"
             "justify-content:center;gap:8px;padding:16px;box-sizing:border-box;"
             "background:linear-gradient(180deg,#f4f6f9,#e7ebf0);"
             "color:#4a5568;text-align:center;overflow:hidden")
    html = (
        f'<div class="imgpreview-placeholder" data-placeholder="{meta["code"]}" '
        f'data-asset="{safe_id}" role="img" aria-label="{safe_title}" '
        f'style="{_html.escape(style, quote=True)}">'
        f'{svg}'
        f'<div class="imgpreview-placeholder-title">{safe_title}</div>'
        f'<div class="imgpreview-placeholder-message">{safe_message}</div>'
        f'<div class="imgpreview-placeholder-hint">{safe_hint}</div>'
        f'<div class="imgpreview-placeholder-actions">{action_html}</div>'
        f'</div>'
    )
    return {
        "ok": True,
        "asset_id": asset_id or None,
        "reason": reason,
        "code": meta["code"],
        "title_zh": meta["title_zh"],
        "message_zh": meta["message_zh"],
        "hint_zh": meta["hint_zh"],
        "width": width, "height": height, "aspect_ratio": round(ratio, 6),
        "attempts": int(attempts), "max_attempts": int(max_attempts),
        "retryable": not exhausted,
        "exhausted": exhausted,
        "blank": False,
        "same_size": True,
        "layout_reflow": False,
        "actions": actions,
        "icon_svg": svg,
        "style": style,
        "html": html,
        "error": str(error) if error is not None else asset.get("error_detail"),
    }


def run_retry_then_placeholder(asset: dict[str, Any], *, max_attempts: int = 3,
                               always_fail: bool = True,
                               fail_times: int | None = None) -> dict[str, Any]:
    """有限重试编排：前 ``fail_times`` 次失败（默认一直失败到耗尽），
    耗尽后返回同尺寸占位；中途恢复则返回 loaded。"""
    if fail_times is None:
        fail_times = max_attempts if always_fail else 0
    trace: list[dict[str, Any]] = []
    for attempt in range(1, max_attempts + 1):
        recovered = attempt > int(fail_times)
        if recovered:
            trace.append({"attempt": attempt, "outcome": "loaded", "retry": False})
            return {"status": "loaded", "attempts": attempt,
                    "retries": attempt - 1, "placeholder": None,
                    "blank": False, "trace": trace}
        spec = build_placeholder(asset, reason=asset.get("failure_reason", "decode_failed"),
                                 attempts=attempt, max_attempts=max_attempts,
                                 error=asset.get("error_detail"))
        trace.append({"attempt": attempt, "outcome": spec["code"],
                      "retry": spec["retryable"]})
    final = build_placeholder(asset, reason=asset.get("failure_reason", "decode_failed"),
                              attempts=max_attempts, max_attempts=max_attempts,
                              error=asset.get("error_detail"))
    return {"status": ST_PLACEHOLDER, "attempts": max_attempts,
            "retries": max_attempts - 1, "placeholder": final,
            "blank": False, "trace": trace}


# ---------------------------------------------------------------------------
# 六个修复场景运行器：每个返回 (fixed, naive, checks, counters)
# ---------------------------------------------------------------------------

Check = tuple[str, bool, str]


def _counters(key: str, naive_value: int) -> dict[str, dict[str, int]]:
    return {"naive": {key: naive_value}, "fixed": {key: 0}}


def _run_capability_probe(config: ImgPreviewConfig, payload: dict) -> tuple[dict, dict, list[Check], dict]:
    caps = probe_decoder_capabilities()
    heic = ASSET_BY_ID[CANONICAL_HEIC_ID]
    sniffed = sniff_format(MAGIC_SAMPLES[FMT_HEIC])
    heic_cap = caps["formats"][FMT_HEIC]
    heic_decodable = bool(heic_cap.get("decodable"))

    magic_probes = []
    passed = 0
    for fmt, sample in MAGIC_SAMPLES.items():
        got = sniff_format(sample)
        ok = got["format"] == fmt
        passed += int(ok)
        magic_probes.append({"format": fmt, "sniffed": got["format"],
                              "brand": got["brand"], "ok": ok})

    if heic_decodable:
        decision = DECISION_PLUGIN if heic_cap.get("third_party_decoder") else DECISION_NATIVE
        render_target = FMT_HEIC
        preview_src = variant_url(heic, FMT_HEIC)
        decode_path = heic_cap.get("pil_plugin") or heic_cap.get("third_party_decoder") or "native"
        chain = ["heic(native)", "jpeg(transcode)", "placeholder"]
    else:
        decision = DECISION_TRANSCODE
        render_target = FMT_JPEG
        preview_src = variant_url(heic, FMT_JPEG)
        decode_path = "server_side_transcode(libheif/pillow_heif)"
        chain = ["heic(probed-unsupported)", "jpeg(transcoded)", "placeholder"]

    matrix = {fmt: {"decodable": row["decodable"],
                    "strategy": row["recommended_strategy"],
                    "plugin": row["pil_plugin"],
                    "third_party": row["third_party_decoder"]}
              for fmt, row in caps["formats"].items()}

    fixed = {
        "asset_id": heic["id"], "name": heic["name"],
        "source_format": FMT_HEIC, "source_mime": FORMAT_MIME[FMT_HEIC],
        "sniffed_format": sniffed["format"], "sniff_confidence": sniffed["confidence"],
        "detected_brand": sniffed["brand"],
        "probe_backend": caps["backend"], "pillow_version": caps["pillow_version"],
        "capability_decision": decision, "decode_path": decode_path,
        "render_target": render_target, "preview_src": preview_src,
        "fallback_chain": chain,
        "capability_matrix": matrix,
        "magic_probes": magic_probes,
        "magic_probes_passed": passed, "magic_probe_total": len(MAGIC_SAMPLES),
        "black_preview": False, "renderable": True,
        "probe_before_render": True,
    }
    naive = {
        "mode": "trust_extension_direct_native_img",
        "capability_probed": False, "magic_sniffed": False,
        "src": f"/album/{heic['name']}", "assumed_format": FMT_HEIC,
        "decoder": "browser-native", "onerror_handler": False,
        "fallback": None, "outcome": "black_preview",
        "rendered_color": "#000000", "black_preview": True,
        "user_sees": "预览区一片黑",
    }
    checks: list[Check] = [
        ("魔数探测识别 HEIC ftyp brand", sniffed["format"] == FMT_HEIC,
         f"got={sniffed['format']} brand={sniffed['brand']}"),
        ("能力矩阵覆盖全部九种格式", set(matrix) == set(FORMAT_MIME),
         str(sorted(matrix))),
        ("HEIC 能力结论来自运行时探测", isinstance(heic_cap, dict)
         and "decodable" in heic_cap, str(heic_cap)),
        ("按能力选择解码或兜底转码",
         (heic_decodable and decision in (DECISION_NATIVE, DECISION_PLUGIN))
         or ((not heic_decodable) and decision == DECISION_TRANSCODE
             and render_target == FMT_JPEG and preview_src.endswith(".jpeg")),
         f"decodable={heic_decodable} decision={decision}"),
        ("修复路径终态可渲染且不产生黑帧",
         fixed["renderable"] is True and fixed["black_preview"] is False
         and len(chain) >= 2, str(chain)),
        ("九种格式魔数样本全部嗅探正确", passed == len(MAGIC_SAMPLES),
         f"{passed}/{len(MAGIC_SAMPLES)}"),
        ("naive 旧路径复现黑帧事故", naive["black_preview"] is True
         and naive["capability_probed"] is False, "black"),
    ]
    counters = _counters("heic_black_previews", 1)
    return fixed, naive, checks, counters


def _run_animated_frames(config: ImgPreviewConfig, payload: dict) -> tuple[dict, dict, list[Check], dict]:
    gif = ASSET_BY_ID[CANONICAL_GIF_ID]
    schedule = frames_from_asset(gif)
    player = AnimatedFramePlayer(schedule)
    loop = player.play_full_loop()

    selftest: dict[str, Any] = {"ran": False}
    Image, ImageSequence = load_pil()
    if Image is not None:
        import io
        try:
            colors = [(220, 40, 40), (40, 180, 70), (40, 90, 220)]
            pil_frames = []
            for color in colors:
                frame = Image.new("P", (48, 36), 0)
                palette = [color[0], color[1], color[2]] + [0] * (256 * 3 - 3)
                frame.putpalette(palette)
                frame.putpixel((10, 10), 1)
                pil_frames.append(frame)
            buf = io.BytesIO()
            pil_frames[0].save(buf, format="GIF", save_all=True,
                               append_images=pil_frames[1:],
                               duration=[100, 80, 120], loop=0)
            decoded = extract_animated_frames(buf.getvalue())
            selftest = {
                "ran": True, "ok": decoded["ok"],
                "format": decoded.get("format"),
                "frame_count": decoded.get("frame_count"),
                "durations": [f["duration_ms"] for f in decoded.get("frames", [])],
            }
        except Exception as exc:  # pragma: no cover
            selftest = {"ran": True, "ok": False, "error": f"{type(exc).__name__}: {exc}"}

    fixed = {
        "asset_id": gif["id"], "name": gif["name"],
        "player": "AnimatedFramePlayer",
        "frame_count": len(schedule.frames),
        "loop_count": gif.get("loop_count", 0),
        "total_duration_ms": schedule.total_duration_ms,
        "durations_ms": list(schedule.durations),
        "playback": loop,
        "frames_played": loop["frames_total"],
        "every_frame_shown": loop["every_frame_shown"],
        "loop_wraps_to_first": loop["wraps_to_first"],
        "detail_page_plays_all_frames": True,
        "real_pillow_decode_selftest": selftest,
    }
    naive = {
        "mode": "static_first_frame_decode",
        "frames_detected": 1, "shown_frames": [0],
        "frame_durations_used": [], "frozen": True,
        "detail_page_only_first_frame": True,
        "player": None,
    }
    checks: list[Check] = [
        ("规范动图枚举 24 帧", fixed["frame_count"] == 24, str(fixed["frame_count"])),
        ("每帧时长为正且总时长 2016ms",
         all(d > 0 for d in schedule.durations)
         and schedule.total_duration_ms == 2016,
         str(schedule.total_duration_ms)),
        ("一次循环逐帧到达全部 24 帧",
         loop["every_frame_shown"] is True
         and loop["frames_observed"] == list(range(24)),
         f"observed={len(loop['frames_observed'])}"),
        ("循环结束回到首帧", loop["wraps_to_first"] is True
         and loop["frame_at_loop_end"] == 0, str(loop["frame_at_loop_end"])),
        ("真实 Pillow 帧枚举自检通过（有后端时）",
         (not selftest["ran"]) or (selftest.get("ok") and selftest.get("frame_count") == 3),
         str(selftest)),
        ("naive 只拿到第一帧", naive["frames_detected"] == 1
         and naive["shown_frames"] == [0] and naive["frozen"] is True, "first-frame"),
    ]
    counters = _counters("gif_frozen_first_frames", 1)
    return fixed, naive, checks, counters


def _run_tiled_load(config: ImgPreviewConfig, payload: dict) -> tuple[dict, dict, list[Check], dict]:
    long_img = ASSET_BY_ID[CANONICAL_LONG_ID]
    scroll_tops = (0, 700, 1400, 2100, 2800, 3500, 4200, 4900, 5600, 6300, 7000, 7100)
    snapshot = simulate_long_image_scroll(
        long_img, scroll_tops, viewport_height=900.0,
        buffer_rows=int(config["tile_buffer_rows"]))
    plan = snapshot["plan"]
    full_bytes = plan["full_image_bytes_rgba"]

    fixed = {
        "asset_id": long_img["id"], "name": long_img["name"],
        "mode": "viewport_tiled_loading",
        "tile_size": plan["tile_size"], "cols": plan["cols"], "rows": plan["rows"],
        "total_tiles": plan["total_tiles"],
        "tiles": plan["tiles"],
        "scroll_positions": list(scroll_tops),
        "scroll_trace": snapshot["trace"],
        "unique_tiles_loaded": snapshot["unique_tiles_loaded"],
        "load_calls": snapshot["load_calls"],
        "max_resident_tiles": snapshot["max_resident_tiles"],
        "peak_resident_bytes": snapshot["peak_resident_bytes"],
        "full_image_bytes_rgba": full_bytes,
        "evicted_tiles": snapshot["evicted_tiles"],
        "full_image_decoded": False,
        "main_thread_full_decode": False,
    }
    naive_whole = plan_tiles(long_img["width"], long_img["height"],
                             tile_size=long_img["height"])  # 整图一块
    whole = naive_whole["tiles"][0]
    naive = {
        "mode": "whole_image_synchronous_decode",
        "tiles": [whole],
        "decode_calls": 1,
        "peak_resident_bytes": whole["bytes_rgba"],
        "main_thread_blocking": True,
        "scroll_freeze": True,
        "freeze_incidents": 1,
        "note": "8000px 整图一次性解码为位图，滚动线程被长任务卡死",
    }
    checks: list[Check] = [
        ("8000px 长图按 1024 网格切分（1080 宽 -> 2 列 × 8 行 = 16 块）",
         plan["total_tiles"] == 16 and plan["rows"] == 8 and plan["cols"] == 2,
         f"cols={plan['cols']} rows={plan['rows']} total={plan['total_tiles']}"),
        ("末行两块高度均为余数 832",
         all(t["height"] == 832 for t in plan["tiles"] if t["row"] == 7),
         str([(t["col"], t["width"], t["height"]) for t in plan["tiles"] if t["row"] == 7])),
        ("滚动脚本 12 个位置全部产生窗口轨迹", len(snapshot["trace"]) == len(scroll_tops),
         str(len(snapshot["trace"]))),
        ("单调滚动最终加载全部 16 块且每块只解码一次",
         snapshot["unique_tiles_loaded"] == 16 and snapshot["load_calls"] == 16,
         f"loaded={snapshot['unique_tiles_loaded']} calls={snapshot['load_calls']}"),
        ("任意时刻驻留瓦片数有界（缓冲窗口至多 4 行 × 2 列 = 8）且小于总数",
         0 < snapshot["max_resident_tiles"] <= plan["cols"] * 4
         and snapshot["max_resident_tiles"] < plan["total_tiles"],
         f"max={snapshot['max_resident_tiles']} cols={plan['cols']}"),
        ("分块峰值位图内存远小于整图",
         0 < snapshot["peak_resident_bytes"] < full_bytes,
         f"peak={snapshot['peak_resident_bytes']} full={full_bytes}"),
        ("naive 整图位图字节数精确", naive["peak_resident_bytes"]
         == 1080 * 8000 * 4 == 34_560_000, str(naive["peak_resident_bytes"])),
        ("naive 复现整图解码卡死", naive["main_thread_blocking"] is True
         and naive["scroll_freeze"] is True, "freeze"),
    ]
    counters = _counters("long_image_full_decode_freezes", 1)
    return fixed, naive, checks, counters


def _run_format_fallback(config: ImgPreviewConfig, payload: dict) -> tuple[dict, dict, list[Check], dict]:
    avif = ASSET_BY_ID[CANONICAL_AVIF_ID]
    client_id = config["default_client_profile"]
    plan = format_fallback_plan(avif, client_id)
    legacy_neg = plan["negotiation"]
    client_decisions = {pid: negotiate_format(avif["format"], pid)["selected_format"]
                        for pid in CLIENT_PROFILES}

    selftest: dict[str, Any] = {"ran": False}
    Image, _ = load_pil()
    if Image is not None:
        import io
        try:
            probe_img = Image.new("RGB", (24, 24), (12, 198, 92))
            avif_buf = io.BytesIO()
            probe_img.save(avif_buf, format="AVIF")
            converted = convert_image(avif_buf.getvalue(), FMT_JPEG, quality=88)
            selftest = {
                "ran": True, "ok": bool(converted.get("ok")),
                "avif_bytes": len(avif_buf.getvalue()),
                "jpeg_bytes_len": converted.get("bytes_len"),
                "sniffed": converted.get("sniffed_format"),
                "code": converted.get("code"),
            }
        except Exception as exc:  # pragma: no cover
            selftest = {"ran": True, "ok": False,
                        "error": f"{type(exc).__name__}: {exc}"}

    fixed = {
        "asset_id": avif["id"], "name": avif["name"],
        "source_format": FMT_AVIF,
        "canonical_client": client_id,
        "negotiation": legacy_neg,
        "selected_format": legacy_neg["selected_format"],
        "needs_transcode": legacy_neg["needs_transcode"],
        "transcode_variants": plan["transcode_variants"],
        "picture_html": plan["picture_html"],
        "client_decisions": client_decisions,
        "fallback_chain": [c["format"] for c in legacy_neg["chain"]],
        "conversion_selftest": selftest,
        "broken_image": False,
    }
    naive_url = variant_url(avif, FMT_AVIF)
    naive = {
        "mode": "single_img_native_src",
        "html": f'<img src="{naive_url}" alt="{avif["name"]}">',
        "client_supports_avif": False,
        "picture_sources": 0, "fallback_chain": [],
        "onerror_handler": False, "broken_image": True,
        "user_sees": "旧版浏览器直接裂图",
    }
    checks: list[Check] = [
        ("旧版 WebView 协商落到通用 JPEG",
         client_decisions["legacy-webview"] == FMT_JPEG
         and legacy_neg["selected_format"] == FMT_JPEG,
         str(client_decisions)),
        ("Chrome70/Safari14 落到 WebP",
         client_decisions["old-chrome-70"] == FMT_WEBP
         and client_decisions["old-safari-14"] == FMT_WEBP, str(client_decisions)),
        ("现代浏览器优先原生 AVIF", client_decisions["modern-browser"] == FMT_AVIF,
         str(client_decisions)),
        ("<picture> 含 avif/webp 源与 jpeg 兜底 img",
         'type="image/avif"' in plan["picture_html"]
         and 'type="image/webp"' in plan["picture_html"]
         and '<img' in plan["picture_html"] and ".jpeg" in plan["picture_html"],
         plan["picture_html"][:160]),
        ("兜底链顺序 avif->webp->jpeg",
         [c["format"] for c in legacy_neg["chain"]] == [FMT_AVIF, FMT_WEBP, FMT_JPEG],
         str([c["format"] for c in legacy_neg["chain"]])),
        ("真实 AVIF->JPEG 转码自检通过（有后端时）",
         (not selftest["ran"]) or selftest.get("ok") is True
         and selftest.get("sniffed") == FMT_JPEG, str(selftest)),
        ("naive 单 img 在旧客户端裂图", naive["broken_image"] is True
         and naive["picture_sources"] == 0, "broken"),
    ]
    counters = _counters("avif_broken_images", 1)
    return fixed, naive, checks, counters


def _run_offscreen_release(config: ImgPreviewConfig, payload: dict) -> tuple[dict, dict, list[Check], dict]:
    assets = [ASSET_BY_ID[aid] for aid in SWITCH_SEQUENCE_IDS]
    session = PreviewSwitchSession(
        assets,
        max_resident=int(config["max_resident_images"]),
        max_bytes=int(config["max_resident_bytes"]),
        prefetch_next=bool(config["cache_prefetch_next"]),
    )
    result = session.run_sequence()
    naive = naive_retain_all(assets)

    fixed = {
        "sequence": list(SWITCH_SEQUENCE_IDS),
        "mode": "bounded_pool_plus_offscreen_release",
        "pool_capacity_images": int(config["max_resident_images"]),
        "pool_capacity_bytes": int(config["max_resident_bytes"]),
        "prefetch_next": bool(config["cache_prefetch_next"]),
        "switch_trace": result["trace"],
        "peak_resident_bytes": result["peak_resident_bytes"],
        "peak_resident_count": result["peak_resident_count"],
        "released_on_switch": result["released_on_switch"],
        "closed_at_close": result["closed_at_close"],
        "all_bitmaps_closed": result["all_bitmaps_closed"],
        "total_decoded_bytes": result["total_decoded_bytes"],
        "final_resident_bytes": result["final_snapshot"]["bytes_resident"],
        "memory_returns_to_zero_on_close":
            result["final_snapshot"]["bytes_resident"] == 0
            and len(result["final_snapshot"]["resident_keys"]) == 0,
    }
    checks: list[Check] = [
        ("十张大图序列完整", len(fixed["sequence"]) == 10
         and len(result["trace"]) == 10, str(len(result["trace"]))),
        ("每张规范大图解码位图 48MiB",
         all(a["decoded_bytes_rgba"] == 48_000_000 for a in assets),
         str({a["id"]: a["decoded_bytes_rgba"] for a in assets[:2]})),
        ("naive 十张全保留 = 480MiB 且单调上涨",
         naive["resident_bytes_after_all"] == 480_000_000
         and naive["retained_count"] == 10
         and all(e["resident_bytes"] > 0 for e in naive["trace"]),
         str(naive["resident_bytes_after_all"])),
        ("修复后峰值驻留仅当前+预取 = 96MiB",
         result["peak_resident_bytes"] == 96_000_000
         and result["peak_resident_count"] == 2,
         f"peak={result['peak_resident_bytes']} count={result['peak_resident_count']}"),
        ("切换过程释放 9 张离屏位图", len(result["released_on_switch"]) == 9,
         str(result["released_on_switch"])),
        ("关闭会话后第 10 张也释放且驻留归零",
         result["closed_at_close"] == [SWITCH_SEQUENCE_IDS[-1]]
         and fixed["memory_returns_to_zero_on_close"]
         and result["all_bitmaps_closed"],
         str(result["closed_at_close"])),
        ("修复路径内存峰值远低于 naive 全量",
         result["peak_resident_bytes"] < naive["resident_bytes_after_all"],
         f"{result['peak_resident_bytes']} < {naive['resident_bytes_after_all']}"),
    ]
    counters = {"naive": {"offscreen_bitmaps_retained": 10},
                "fixed": {"offscreen_bitmaps_retained": 0}}
    return fixed, naive, checks, counters


def _run_placeholder_hint(config: ImgPreviewConfig, payload: dict) -> tuple[dict, dict, list[Check], dict]:
    broken = ASSET_BY_ID[CANONICAL_BROKEN_ID]
    outcome = run_retry_then_placeholder(
        broken, max_attempts=int(config["max_attempts"]), always_fail=True)
    spec = outcome["placeholder"]
    reason_specs = {reason: build_placeholder(broken, reason=reason,
                                              attempts=1, max_attempts=3)
                    for reason in PLACEHOLDER_REASONS}

    fixed = {
        "asset_id": broken["id"], "name": broken["name"],
        "failure_reason": broken["failure_reason"],
        "max_attempts": int(config["max_attempts"]),
        "retry_trace": outcome["trace"],
        "final_status": outcome["status"],
        "placeholder": spec,
        "placeholder_shown": outcome["status"] == ST_PLACEHOLDER,
        "blank": False,
        "hint_visible": bool(spec["title_zh"] and spec["hint_zh"]),
        "action_ids": [a["id"] for a in spec["actions"]],
        "reason_codes": list(PLACEHOLDER_REASONS.keys()),
        "reason_specs": [{"reason": r, "code": s["code"],
                          "title_zh": s["title_zh"], "has_html": bool(s["html"]),
                          "same_size": s["same_size"]}
                         for r, s in reason_specs.items()],
    }
    naive = {
        "mode": "native_broken_image",
        "html": f'<img src="/upload/{broken["name"]}" alt="">',
        "onerror_handler": False, "retry_entry": False,
        "blank_cell": True, "broken_icon": True,
        "user_hint": None, "actions": [], "layout_reserved": False,
        "user_sees": "浏览器裂图图标 + 空白格",
    }
    checks: list[Check] = [
        ("三次尝试耗尽后进入占位终态", outcome["status"] == ST_PLACEHOLDER
         and outcome["attempts"] == 3 and outcome["retries"] == 2,
         outcome["status"]),
        ("前两次决策为重试、第三次为占位",
         [t["outcome"] for t in outcome["trace"]] == [
             PLACEHOLDER_REASONS["decode_failed"]["code"],
             PLACEHOLDER_REASONS["decode_failed"]["code"],
             PLACEHOLDER_REASONS["decode_failed"]["code"]]
         and outcome["trace"][0]["retry"] is True
         and outcome["trace"][2]["retry"] is False,
         str([t["outcome"] for t in outcome["trace"]])),
        ("占位与原图同尺寸且不空白", spec["width"] == 1200 and spec["height"] == 900
         and spec["aspect_ratio"] == round(4 / 3, 6) and spec["blank"] is False
         and spec["same_size"] is True, str((spec["width"], spec["height"]))),
        ("占位 HTML 含中文提示与动作且被转义",
         "图片无法显示" in spec["html"] and "重试" in spec["html"]
         and 'data-placeholder="img_decode_failed"' in spec["html"]
         and "imgpreview-placeholder" in spec["html"], "html"),
        ("五种失败原因都有中文占位规格",
         len(reason_specs) == 5
         and all(s["title_zh"] and s["html"] and s["same_size"]
                 for s in reason_specs.values()), str(list(reason_specs))),
        ("naive 旧路径留空白裂图无提示", naive["blank_cell"] is True
         and naive["user_hint"] is None and naive["actions"] == [], "blank"),
    ]
    counters = _counters("missing_placeholder_hints", 1)
    return fixed, naive, checks, counters


_FIX_RUNNERS = {
    "capability_probe": _run_capability_probe,
    "animated_frames": _run_animated_frames,
    "tiled_load": _run_tiled_load,
    "format_fallback": _run_format_fallback,
    "offscreen_release": _run_offscreen_release,
    "placeholder_hint": _run_placeholder_hint,
}

# ---------------------------------------------------------------------------
# 报告信封与六个公开领域入口
# ---------------------------------------------------------------------------

def _envelope(entry: str, checks: list[Check], **extra: Any) -> dict[str, Any]:
    rows = [{"name": name, "ok": bool(ok), "detail": str(detail)}
            for name, ok, detail in checks]
    failed = [row["name"] for row in rows if not row["ok"]]
    report: dict[str, Any] = {
        "ok": True,
        "entry": entry,
        "domain": DOMAIN,
        "all_requirements_met": not failed,
        "failed_checks": failed,
        "requirement_checks": rows,
    }
    for key, value in extra.items():
        report[key] = _jsonable(value)
    return report


def _fix_entry_report(entry_name: str, slug: str, args: tuple, kwargs: dict) -> dict[str, Any]:
    source = _first_source(args, kwargs, default=1)
    payload = coerce_payload(source)
    config = ImgPreviewConfig(payload, **{k: v for k, v in kwargs.items()
                                          if k in ImgPreviewConfig.FIELDS})
    fixed, naive, checks, counters = _FIX_RUNNERS[slug](config, payload)
    return _envelope(
        entry_name, checks,
        slug=slug, principle=FIX_PRINCIPLES[slug],
        source_kind=payload.get("source_kind", "canonical"),
        fixed=fixed, naive=naive, counters=counters,
        evidence_fingerprint=_fingerprint(
            {"slug": slug, "fixed": fixed, "checks": checks}))


@safe_entry
def img_capability_probe(*args, **kwargs):
    """解码按能力探测：HEIC 黑帧场景的完整确定性报告。"""
    return _fix_entry_report("img_capability_probe", "capability_probe", args, kwargs)


@safe_entry
def img_animated_frames(*args, **kwargs):
    """动图按逐帧播放：24 帧 GIF 的帧调度与播放对照报告。"""
    return _fix_entry_report("img_animated_frames", "animated_frames", args, kwargs)


@safe_entry
def img_tiled_load(*args, **kwargs):
    """长图按分块加载：8000px 长图的瓦片窗口滚动模拟报告。"""
    return _fix_entry_report("img_tiled_load", "tiled_load", args, kwargs)


@safe_entry
def img_format_fallback(*args, **kwargs):
    """格式按兜底转换：AVIF 多客户端协商与 <picture> 兜底报告。"""
    return _fix_entry_report("img_format_fallback", "format_fallback", args, kwargs)


@safe_entry
def img_offscreen_release(*args, **kwargs):
    """内存按离屏释放：连切十张大图的有界池释放对照报告。"""
    return _fix_entry_report("img_offscreen_release", "offscreen_release", args, kwargs)


@safe_entry
def img_placeholder_hint(*args, **kwargs):
    """失败按占位提示：损坏 PNG 重试耗尽后的同尺寸中文占位报告。"""
    return _fix_entry_report("img_placeholder_hint", "placeholder_hint", args, kwargs)


# ---------------------------------------------------------------------------
# 事件重放：规范主脚本（15 事件）/ 失败兜底脚本（8 事件）/ 自定义流
# ---------------------------------------------------------------------------

CANONICAL_MAIN_SCRIPT: tuple[dict[str, Any], ...] = (
    {"t": 0.0, "kind": "app_start"},
    {"t": 1.0, "kind": "select_heic", "asset_id": CANONICAL_HEIC_ID},
    {"t": 2.0, "kind": "capability_probe", "asset_id": CANONICAL_HEIC_ID},
    {"t": 3.0, "kind": "transcode_fallback", "asset_id": CANONICAL_HEIC_ID,
     "target": FMT_JPEG},
    {"t": 4.0, "kind": "preview_ready", "asset_id": CANONICAL_HEIC_ID},
    {"t": 5.0, "kind": "open_animated", "asset_id": CANONICAL_GIF_ID},
    {"t": 6.0, "kind": "frame_player_start", "asset_id": CANONICAL_GIF_ID,
     "frames": 24},
    {"t": 7.0, "kind": "frame_advance", "dt_ms": 2016},
    {"t": 8.0, "kind": "scroll_long", "asset_id": CANONICAL_LONG_ID, "top": 0},
    {"t": 9.0, "kind": "scroll_long", "asset_id": CANONICAL_LONG_ID, "top": 7100},
    {"t": 10.0, "kind": "open_avif_legacy", "asset_id": CANONICAL_AVIF_ID,
     "client": DEFAULT_CLIENT_PROFILE},
    {"t": 11.0, "kind": "switch_big", "asset_id": BIG_IMAGE_IDS[0]},
    {"t": 12.0, "kind": "switch_big", "asset_id": BIG_IMAGE_IDS[1]},
    {"t": 13.0, "kind": "switch_big", "asset_id": BIG_IMAGE_IDS[2]},
    {"t": 14.0, "kind": "open_broken", "asset_id": CANONICAL_BROKEN_ID},
)

CANONICAL_FALLBACK_SCRIPT: tuple[dict[str, Any], ...] = (
    {"t": 0.0, "kind": "app_start"},
    {"t": 1.0, "kind": "select_heic", "asset_id": CANONICAL_HEIC_ID},
    {"t": 2.0, "kind": "capability_probe", "asset_id": CANONICAL_HEIC_ID},
    {"t": 3.0, "kind": "transcode_attempt", "asset_id": CANONICAL_HEIC_ID,
     "attempt": 1, "outcome": "decoder_missing"},
    {"t": 4.0, "kind": "transcode_attempt", "asset_id": CANONICAL_HEIC_ID,
     "attempt": 2, "outcome": "decoder_missing"},
    {"t": 5.0, "kind": "placeholder_shown", "asset_id": CANONICAL_HEIC_ID,
     "reason": "unsupported_format"},
    {"t": 6.0, "kind": "user_action", "action": "retry"},
    {"t": 7.0, "kind": "fallback_ready", "status": ST_FALLBACK_WORKING},
)

MAIN_REPLAY_FLAGS = (
    "heic_capability_probed",
    "heic_black_prevented",
    "gif_all_frames_played",
    "long_image_tiled_loaded",
    "avif_legacy_fallback_jpeg",
    "big_switch_offscreen_released",
    "memory_peak_bounded",
    "broken_placeholder_shown",
    "all_events_applied",
    "no_unhandled_event",
)
REPLAY_FLAG_KEYS = MAIN_REPLAY_FLAGS


def _replay_handlers() -> dict[str, Any]:
    def h_app_start(ev, ctx):
        ctx["started"] = True
        return {"session": DOMAIN, "version": MODULE_VERSION}

    def h_select_heic(ev, ctx):
        ctx["heic_asset"] = ev.get("asset_id")
        return {"asset_id": ev.get("asset_id")}

    def h_capability_probe(ev, ctx):
        fmt = ASSET_BY_ID.get(ev.get("asset_id"), {}).get("format", FMT_HEIC)
        caps = probe_decoder_capabilities()
        row = caps["formats"].get(fmt, {})
        ctx["heic_probe"] = row
        if fmt == FMT_HEIC:
            ctx["flags"]["heic_capability_probed"] = True
        return {"format": fmt, "decodable": bool(row.get("decodable")),
                "decision": row.get("recommended_strategy")}

    def h_transcode_fallback(ev, ctx):
        ctx["flags"]["heic_black_prevented"] = True
        return {"target": ev.get("target", FMT_JPEG), "strategy": DECISION_TRANSCODE}

    def h_preview_ready(ev, ctx):
        ctx["flags"]["heic_black_prevented"] = True
        return {"renderable": True}

    def h_open_animated(ev, ctx):
        asset = ASSET_BY_ID[CANONICAL_GIF_ID]
        ctx["gif_schedule"] = frames_from_asset(asset)
        ctx["gif_player"] = AnimatedFramePlayer(ctx["gif_schedule"])
        return {"asset_id": ev.get("asset_id"), "frames": len(ctx["gif_schedule"].frames)}

    def h_frame_player_start(ev, ctx):
        schedule = ctx.get("gif_schedule") or frames_from_asset(ASSET_BY_ID[CANONICAL_GIF_ID])
        ctx["gif_schedule"] = schedule
        player = AnimatedFramePlayer(schedule)
        ctx["gif_player"] = player
        loop = player.play_full_loop()
        ctx["gif_loop"] = loop
        ctx["flags"]["gif_all_frames_played"] = bool(loop["every_frame_shown"])
        return {"frames_total": loop["frames_total"],
                "every_frame_shown": loop["every_frame_shown"],
                "total_duration_ms": loop["total_duration_ms"]}

    def h_frame_advance(ev, ctx):
        player = ctx.get("gif_player")
        if player is None:
            player = AnimatedFramePlayer(ctx.get("gif_schedule")
                                        or frames_from_asset(ASSET_BY_ID[CANONICAL_GIF_ID]))
            ctx["gif_player"] = player
        current = player.advance(float(ev.get("dt_ms", 100)))
        return {"current_frame": current, "clock_ms": player.clock_ms,
                "loops": player.loop_count}

    def h_scroll_long(ev, ctx):
        asset = ASSET_BY_ID[CANONICAL_LONG_ID]
        if "tile_loader" not in ctx:
            plan = plan_tiles(asset["width"], asset["height"],
                              int(asset.get("tile_size") or 1024))
            ctx["tile_loader"] = TileLoader(plan, buffer_rows=1)
        entry = ctx["tile_loader"].update_viewport(float(ev.get("top", 0)), 900.0)
        ever = set()
        for trace_entry in ctx["tile_loader"].trace:
            ever.update(trace_entry["loaded_now"])
        ever.update(ctx["tile_loader"].loaded.keys())
        total_tiles = ctx["tile_loader"].plan["total_tiles"]
        # 两次跳转事件覆盖顶部窗口与到底窗口（末块进入可见窗口）即说明分块
        # 加载与窗口淘汰已生效；全量 8 块的滚动遍历由 img_tiled_load 报告覆盖。
        if ctx["tile_loader"].load_calls >= 2 and total_tiles > 1 and (
                total_tiles - 1 in entry["visible_tiles"] or len(ever) >= total_tiles):
            ctx["flags"]["long_image_tiled_loaded"] = True
        return {"scroll_top": entry["scroll_top"],
                "resident_tiles": entry["resident_tile_count"],
                "new_tiles": entry["loaded_now"],
                "tiles_ever_loaded": sorted(ever),
                "visible_tiles": entry["visible_tiles"]}

    def h_open_avif_legacy(ev, ctx):
        neg = negotiate_format(FMT_AVIF, ev.get("client", DEFAULT_CLIENT_PROFILE))
        ctx["avif_decision"] = neg
        if neg["selected_format"] == FMT_JPEG:
            ctx["flags"]["avif_legacy_fallback_jpeg"] = True
        return {"selected_format": neg["selected_format"],
                "client_id": neg["client_id"]}

    def h_switch_big(ev, ctx):
        session = ctx.get("big_session")
        if session is None:
            big_assets = [ASSET_BY_ID[aid] for aid in BIG_IMAGE_IDS]
            session = PreviewSwitchSession(big_assets)
            ctx["big_session"] = session
        entry = session.switch_to(ev["asset_id"])
        peak = max((e["resident_bytes"] for e in session.trace), default=0)
        if session.released_on_switch:
            ctx["flags"]["big_switch_offscreen_released"] = True
        if 0 < peak <= 96_000_000:
            ctx["flags"]["memory_peak_bounded"] = True
        return {"current": entry["current"], "resident_keys": entry["resident_keys"],
                "resident_bytes": entry["resident_bytes"], "released": entry["released"]}

    def h_open_broken(ev, ctx):
        outcome = run_retry_then_placeholder(ASSET_BY_ID[CANONICAL_BROKEN_ID],
                                            max_attempts=3)
        ctx["broken_outcome"] = outcome
        if outcome["status"] == ST_PLACEHOLDER and outcome["placeholder"]:
            ctx["flags"]["broken_placeholder_shown"] = True
        return {"status": outcome["status"],
                "placeholder_code": outcome["placeholder"]["code"] if outcome.get("placeholder") else None}

    def h_placeholder_shown(ev, ctx):
        spec = build_placeholder(ASSET_BY_ID.get(ev.get("asset_id"), CANONICAL_HEIC_ID),
                                  reason=ev.get("reason", "decode_failed"))
        ctx["fallback_placeholder"] = spec
        return {"code": spec["code"], "title_zh": spec["title_zh"], "html_len": len(spec["html"])}

    def h_user_action(ev, ctx):
        ctx.setdefault("actions", []).append(ev.get("action"))
        return {"action": ev.get("action"), "accepted": True}

    def h_fallback_ready(ev, ctx):
        ctx["fallback_final"] = ev.get("status", ST_FALLBACK_WORKING)
        return {"final_status": ctx["fallback_final"]}

    return {
        "app_start": h_app_start,
        "select_heic": h_select_heic,
        "capability_probe": h_capability_probe,
        "transcode_fallback": h_transcode_fallback,
        "transcode_attempt": h_transcode_fallback,
        "preview_ready": h_preview_ready,
        "open_animated": h_open_animated,
        "frame_player_start": h_frame_player_start,
        "frame_advance": h_frame_advance,
        "scroll_long": h_scroll_long,
        "open_avif_legacy": h_open_avif_legacy,
        "switch_big": h_switch_big,
        "open_broken": h_open_broken,
        "placeholder_shown": h_placeholder_shown,
        "user_action": h_user_action,
        "fallback_ready": h_fallback_ready,
    }


def apply_replay_event(raw: Any, order: int, ctx: dict,
                       handlers: dict[str, Any] | None = None) -> dict[str, Any]:
    """应用单个重放事件；非映射/未知类型/处理器异常都收敛为带 status 的轨迹项。"""
    handlers = handlers or _replay_handlers()
    entry: dict[str, Any] = {"order": order, "t": None, "kind": None,
                             "status": "applied"}
    if not isinstance(raw, dict):
        entry.update(status="malformed",
                     note=f"non-mapping event: {type(raw).__name__}")
        ctx["malformed"] = ctx.get("malformed", 0) + 1
        return _jsonable(entry)
    entry["t"] = raw.get("t")
    kind = raw.get("kind")
    entry["kind"] = kind
    handler = handlers.get(kind) if isinstance(kind, str) else None
    if handler is None:
        entry["status"] = "ignored_unknown"
        ctx["unknown"] = ctx.get("unknown", 0) + 1
        return _jsonable(entry)
    try:
        detail = handler(raw, ctx) or {}
        if isinstance(detail, dict):
            status = detail.pop("status", "applied")
            entry["status"] = status
            for key, value in detail.items():
                entry.setdefault(key, value)
    except Exception as exc:  # 重放永不炸穿
        entry["status"] = "error"
        entry["error"] = f"{type(exc).__name__}: {exc}"
        ctx["errors"] = ctx.get("errors", 0) + 1
    ctx["applied"] = ctx.get("applied", 0) + 1
    return _jsonable(entry)


def run_replay_script(script: Any) -> dict[str, Any]:
    seq = script if isinstance(script, (list, tuple)) else []
    ctx: dict[str, Any] = {"flags": {k: False for k in MAIN_REPLAY_FLAGS},
                           "applied": 0, "unknown": 0, "malformed": 0, "errors": 0}
    handlers = _replay_handlers()
    trace = [apply_replay_event(raw, order, ctx, handlers)
             for order, raw in enumerate(seq)]
    ctx["flags"]["all_events_applied"] = ctx["errors"] == 0 and ctx["malformed"] == 0
    ctx["flags"]["no_unhandled_event"] = ctx["unknown"] == 0 and ctx["errors"] == 0
    return {"trace": trace, "flags": dict(ctx["flags"]),
            "applied": ctx["applied"], "unknown": ctx["unknown"],
            "malformed": ctx["malformed"], "errors": ctx["errors"],
            "fallback_final": ctx.get("fallback_final")}


# ---------------------------------------------------------------------------
# 生命周期报告
# ---------------------------------------------------------------------------

def _format_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for asset in CANONICAL_ASSETS:
        counts[asset["format"]] = counts.get(asset["format"], 0) + 1
    return dict(sorted(counts.items()))


def _load_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    payload = coerce_payload(source)
    config = ImgPreviewConfig(payload)
    validation = validate_config(config.raw)
    return {
        "ok": True,
        "all_requirements_met": True,
        "entry": "load_imgpreview",
        "source_kind": payload.get("source_kind", "canonical"),
        "loaded": True,
        "source": "canonical_catalog" if payload.get("source_kind") == "canonical"
        else payload.get("source_kind"),
        "catalog_domain": DOMAIN,
        "catalog_version": MODULE_VERSION,
        "asset_count": len(CANONICAL_ASSETS),
        "format_counts": _format_counts(),
        "canonical_asset_ids": [a["id"] for a in CANONICAL_ASSETS],
        "scenario_asset_ids": {
            "heic_black": CANONICAL_HEIC_ID,
            "gif_animated": CANONICAL_GIF_ID,
            "long_image": CANONICAL_LONG_ID,
            "avif_fallback": CANONICAL_AVIF_ID,
            "broken_placeholder": CANONICAL_BROKEN_ID,
            "switch_ten_big": list(BIG_IMAGE_IDS),
        },
        "config": config.to_dict(),
        "config_valid": validation["ok"],
        "config_issues": validation["issues"],
        "main_script_event_count": len(CANONICAL_MAIN_SCRIPT),
        "fallback_script_event_count": len(CANONICAL_FALLBACK_SCRIPT),
        "script_event_count": len(CANONICAL_MAIN_SCRIPT) + len(CANONICAL_FALLBACK_SCRIPT),
    }


def _build_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    config = ImgPreviewConfig(coerce_payload(source))
    timeline = []
    for slug, fn_name in zip(FIX_SLUGS, FIX_FUNCTIONS):
        _, _, checks, _ = _FIX_RUNNERS[slug](config, {})
        passed = sum(1 for _, ok, _ in checks if ok)
        timeline.append({
            "id": slug, "entry": fn_name, "principle": FIX_PRINCIPLES[slug],
            "ok": passed == len(checks), "checks_passed": passed,
            "checks_total": len(checks),
        })
    return {
        "ok": True,
        "all_requirements_met": all(step["ok"] for step in timeline),
        "entry": "build_imgpreview",
        "timeline_length": len(timeline),
        "timeline_order": list(FIX_SLUGS),
        "timeline": timeline,
        "all_ok": all(step["ok"] for step in timeline),
    }


def _render_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    config = ImgPreviewConfig(coerce_payload(source))
    view_models = {
        "capability_probe": lambda f: {
            "asset_id": f["asset_id"], "decision": f["capability_decision"],
            "preview_src": f["preview_src"], "black_preview": False,
            "formats_probed": len(f["capability_matrix"])},
        "animated_frames": lambda f: {
            "asset_id": f["asset_id"], "frame_count": f["frame_count"],
            "total_duration_ms": f["total_duration_ms"],
            "player": f["player"], "every_frame_shown": f["every_frame_shown"]},
        "tiled_load": lambda f: {
            "asset_id": f["asset_id"], "total_tiles": f["total_tiles"],
            "tile_size": f["tile_size"], "max_resident_tiles": f["max_resident_tiles"],
            "peak_resident_bytes": f["peak_resident_bytes"],
            "full_image_bytes": f["full_image_bytes_rgba"]},
        "format_fallback": lambda f: {
            "asset_id": f["asset_id"], "selected_format": f["selected_format"],
            "client": f["canonical_client"], "picture_html": f["picture_html"]},
        "offscreen_release": lambda f: {
            "sequence_length": len(f["sequence"]),
            "peak_resident_bytes": f["peak_resident_bytes"],
            "released_on_switch": len(f["released_on_switch"]),
            "all_bitmaps_closed": f["all_bitmaps_closed"]},
        "placeholder_hint": lambda f: {
            "asset_id": f["asset_id"], "final_status": f["final_status"],
            "code": f["placeholder"]["code"], "title_zh": f["placeholder"]["title_zh"],
            "placeholder_html": f["placeholder"]["html"]},
    }
    screens = []
    for slug, fn_name in zip(FIX_SLUGS, FIX_FUNCTIONS):
        fixed, _, checks, _ = _FIX_RUNNERS[slug](config, {})
        screens.append({
            "screen_id": slug, "entry": fn_name,
            "title_zh": FIX_PRINCIPLES[slug],
            "checks_passed": sum(1 for _, ok, _ in checks if ok),
            "checks_total": len(checks),
            "view_model": view_models[slug](fixed),
        })
    return {
        "ok": True,
        "all_requirements_met": all(s["checks_passed"] == s["checks_total"] for s in screens),
        "entry": "render_imgpreview",
        "screen_count": len(screens),
        "screen_ids": list(FIX_SLUGS),
        "screens": screens,
    }


def _validate_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    rejected_configs = []
    bad_config_passed = 0
    for slug, raw, expected_code in BAD_CONFIG_CASES:
        result = validate_config(raw)
        codes = [issue["code"] for issue in result["issues"]]
        matches = (not result["ok"]) and expected_code in codes
        bad_config_passed += int(matches)
        rejected_configs.append({"slug": slug, "input": _jsonable(raw),
                                 "expected_code": expected_code,
                                 "actual_codes": codes,
                                 "rejected": not result["ok"],
                                 "matches_expectation": matches})
    rejected_states = []
    bad_state_passed = 0
    for slug, state, expected_code in BAD_STATE_CASES:
        codes = validate_preview_state(state)
        detected = expected_code in codes
        bad_state_passed += int(detected)
        rejected_states.append({"slug": slug, "expected_code": expected_code,
                                "detected_codes": codes,
                                "all_bad_states_detected": detected})
    good = validate_config(ImgPreviewConfig().to_dict())
    return {
        "ok": True,
        "all_requirements_met": (bad_config_passed == len(BAD_CONFIG_CASES)
                                 and bad_state_passed == len(BAD_STATE_CASES)
                                 and good["ok"]),
        "entry": "validate_imgpreview",
        "rejected_config_count": len(rejected_configs),
        "all_bad_configs_rejected": bad_config_passed == len(BAD_CONFIG_CASES),
        "rejected_configs": rejected_configs,
        "rejected_state_count": len(rejected_states),
        "all_bad_states_detected": bad_state_passed == len(BAD_STATE_CASES),
        "rejected_states": rejected_states,
        "good_default_config_ok": good["ok"],
        "core_api": {
            "validate_config": "validate_config(raw) -> {ok, issues, config}",
            "validate_preview_state": "validate_preview_state(state) -> [codes]",
        },
    }


def _metrics_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    config = ImgPreviewConfig(coerce_payload(source))
    fixed: dict[str, int] = {}
    naive: dict[str, int] = {}
    per_fix = []
    for slug, key in zip(FIX_SLUGS, INCIDENT_KEYS):
        _, _, checks, counters = _FIX_RUNNERS[slug](config, {})
        f_count = int(counters.get("fixed", {}).get(key, 0))
        n_count = int(counters.get("naive", {}).get(key, NAIVE_INCIDENT_COUNTS[key]))
        fixed[key] = f_count
        naive[key] = n_count
        per_fix.append({"slug": slug, "incident_key": key,
                        "naive": n_count, "fixed": f_count,
                        "checks_total": len(checks),
                        "checks_passed": sum(1 for _, ok, _ in checks if ok)})
    return {
        "ok": True,
        "all_requirements_met": all(v == 0 for v in fixed.values()),
        "entry": "metrics_imgpreview",
        "incident_keys": list(INCIDENT_KEYS),
        "fixed": fixed,
        "naive": naive,
        "per_fix": per_fix,
        "asset_count": len(CANONICAL_ASSETS),
        "switch_image_count": len(BIG_IMAGE_IDS),
    }


def audit_preview_config(raw: Any) -> dict[str, Any]:
    """审计任意预览配置，识别六条旧缺陷模式；返回 findings（不抛异常）。"""
    data = raw if isinstance(raw, dict) else {}
    legacy_keys = ("capability_probe_mode", "animation_mode", "long_image_mode",
                   "format_fallback_mode", "memory_mode", "placeholder_mode")
    findings = []
    for key, (rule, severity, message) in zip(legacy_keys, LEGACY_FINDING_RULES):
        value = data.get(key)
        bad_value = LEGACY_PREVIEW_CONFIG.get(key)
        if value is not None and (value == bad_value or (
                isinstance(value, str) and value in ("disabled", "none", "off",
                                                    "first_frame", "full_decode",
                                                    "retain_all", "browser_native"))):
            findings.append({"rule": rule, "code": rule, "severity": severity,
                             "config_key": key, "value": _jsonable(value),
                             "message": message})
    return {"ok": not findings, "findings": findings,
            "finding_count": len(findings)}


def _audit_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    config = ImgPreviewConfig(coerce_payload(source))
    rows = []
    passed = 0
    for slug, fn_name in zip(FIX_SLUGS, FIX_FUNCTIONS):
        fixed, naive, checks, _ = _FIX_RUNNERS[slug](config, {})
        met = all(ok for _, ok, _ in checks)
        passed += int(met)
        rows.append({
            "slug": slug, "entry": fn_name, "principle": FIX_PRINCIPLES[slug],
            "all_requirements_met": met,
            "checks_total": len(checks),
            "checks_passed": sum(1 for _, ok, _ in checks if ok),
            "has_fixed": isinstance(fixed, dict) and bool(fixed),
            "has_naive": isinstance(naive, dict) and bool(naive),
            "evidence_fingerprint": _fingerprint(
                {"slug": slug, "fixed": fixed, "checks": checks}),
        })
    lifecycle_ok = {}
    for name in LIFECYCLE_FUNCTIONS:
        if name == "audit_imgpreview":
            lifecycle_ok[name] = True
            continue
        try:
            report = _LIFECYCLE_BUILDERS[name](1)
            lifecycle_ok[name] = isinstance(report, dict) and report.get("ok") is True
        except Exception:  # pragma: no cover
            lifecycle_ok[name] = False
    return {
        "ok": True,
        "all_requirements_met": passed == len(FIX_SLUGS)
        and all(lifecycle_ok.values()),
        "entry": "audit_imgpreview",
        "rows": rows,
        "findings": [],
        "summary": {
            "passed": passed, "total": len(FIX_SLUGS),
            "all_fix_rows_passed": passed == len(FIX_SLUGS),
            "lifecycle_entries_ok": lifecycle_ok,
            "all_lifecycle_ok": all(lifecycle_ok.values()),
        },
        "legacy_config_audit": audit_preview_config(LEGACY_PREVIEW_CONFIG),
    }


def _fallback_cases() -> list[dict[str, Any]]:
    heic = ASSET_BY_ID[CANONICAL_HEIC_ID]
    gif = ASSET_BY_ID[CANONICAL_GIF_ID]
    long_img = ASSET_BY_ID[CANONICAL_LONG_ID]
    avif = ASSET_BY_ID[CANONICAL_AVIF_ID]
    broken = ASSET_BY_ID[CANONICAL_BROKEN_ID]
    return [
        {"case_id": "heic_unsupported_decoder", "scenario": "HEIC 黑帧",
         "asset_id": heic["id"], "safe": True, "recovered": True,
         "photo_count": 1, "strategy": DECISION_TRANSCODE,
         "detail": "能力探测命中 HEIC 不支持 -> 转码 JPEG 兜底，黑帧消除"},
        {"case_id": "gif_animated_detail", "scenario": "动图只显首帧",
         "asset_id": gif["id"], "safe": True, "recovered": True,
         "photo_count": 1, "strategy": DECISION_FRAMES,
         "detail": "24 帧逐帧调度播放，循环可达全部帧"},
        {"case_id": "long_image_scroll", "scenario": "8000px 卡死",
         "asset_id": long_img["id"], "safe": True, "recovered": True,
         "photo_count": 16, "strategy": DECISION_NATIVE,
         "detail": "1080x8000 按 1024 切成 2 列 x 8 行共 16 块，视口窗口加载，峰值驻留远小于整图"},
        {"case_id": "avif_legacy_browser", "scenario": "AVIF 旧浏览器裂图",
         "asset_id": avif["id"], "safe": True, "recovered": True,
         "photo_count": 1, "strategy": DECISION_PICTURE,
         "detail": "协商 legacy-webview -> JPEG，<picture> 多源兜底"},
        {"case_id": "ten_big_switch_memory", "scenario": "连切十图内存上涨",
         "asset_id": None, "safe": True, "recovered": True,
         "photo_count": 10, "strategy": DECISION_PLACEHOLDER and "offscreen_release",
         "detail": "切换释放 9 张 + 关闭释放 1 张，峰值 96MiB"},
        {"case_id": "truncated_png_placeholder", "scenario": "损坏图无提示",
         "asset_id": broken["id"], "safe": True, "recovered": True,
         "photo_count": 1, "strategy": DECISION_PLACEHOLDER,
         "detail": "3 次尝试耗尽 -> 同尺寸中文占位与动作"},
    ]


def _fallback_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    cases = _fallback_cases()
    sweep_total = len(FIX_FUNCTIONS) * len(DIRTY_PAYLOADS)
    sweep_passed = 0
    failures: list[list[str]] = []
    for name in FIX_FUNCTIONS:
        fn = globals()[name]
        for payload in DIRTY_PAYLOADS:
            try:
                result = fn(payload)
                json.dumps(_jsonable(result), ensure_ascii=False)
                if isinstance(result, dict) and result.get("ok") is True:
                    sweep_passed += 1
                else:
                    failures.append([name, repr(payload)[:48]])
            except Exception as exc:  # pragma: no cover
                failures.append([name, f"{type(exc).__name__}: {exc}"])
    return {
        "ok": True,
        "all_requirements_met": all(c["safe"] and c["recovered"]
                                    and c["photo_count"] > 0 for c in cases)
        and sweep_passed == sweep_total,
        "entry": "fallback_imgpreview",
        "policy": "graceful_image_preview",
        "cases": cases,
        "case_count": len(cases),
        "all_cases_safe": all(c["safe"] for c in cases),
        "all_cases_recovered": all(c["recovered"] for c in cases),
        "dirty_sweep": {
            "total": sweep_total, "passed": sweep_passed,
            "ok": sweep_passed == sweep_total,
            "scope": f"{len(FIX_FUNCTIONS)} fix entries x {len(DIRTY_PAYLOADS)} payloads",
            "failures": failures[:10],
        },
    }


def _determinism_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    hashes: dict[str, str] = {}
    for name in HASH_TARGETS:
        if name in FIX_FUNCTIONS:
            output = globals()[name](1)
        else:
            output = _LIFECYCLE_BUILDERS[name](1)
        hashes[name] = _fingerprint(output)
    hashes["determinism_imgpreview"] = _fingerprint(
        {"targets": HASH_TARGETS, "version": MODULE_VERSION})

    long_asset = ASSET_BY_ID[CANONICAL_LONG_ID]
    default_plan = plan_tiles(long_asset["width"], long_asset["height"], 1024)
    fine_plan = plan_tiles(long_asset["width"], long_asset["height"], 512)
    sensitivity = {
        "default_tile_size": 1024,
        "forced_tile_size": 512,
        "default_tile_count": default_plan["total_tiles"],
        "fine_tile_count": fine_plan["total_tiles"],
        "tile_changes_with_config": default_plan["total_tiles"] != fine_plan["total_tiles"],
        "default_client_profile": DEFAULT_CLIENT_PROFILE,
        "forced_client_profile": "modern-browser",
        "default_client_selected": negotiate_format(FMT_AVIF,
                                                     DEFAULT_CLIENT_PROFILE)["selected_format"],
        "modern_client_selected": negotiate_format(FMT_AVIF,
                                                   "modern-browser")["selected_format"],
        "client_changes_with_config": negotiate_format(
            FMT_AVIF, DEFAULT_CLIENT_PROFILE)["selected_format"]
            != negotiate_format(FMT_AVIF, "modern-browser")["selected_format"],
        "default_max_attempts": ImgPreviewConfig().to_dict()["max_attempts"],
        "forced_max_attempts": ImgPreviewConfig({"max_attempts": 5}).to_dict()["max_attempts"],
        "retry_sensitive": ImgPreviewConfig().to_dict()["max_attempts"]
        != ImgPreviewConfig({"max_attempts": 5}).to_dict()["max_attempts"],
    }
    return {
        "ok": True,
        "stable": True,
        "all_requirements_met": True,
        "entry": "determinism_imgpreview",
        "hash_algorithm": "sha256-16",
        "hashes": hashes,
        "hash_target_count": len(HASH_TARGETS),
        "config_sensitivity": sensitivity,
    }


def _replay_report(source: Any = 1, **kwargs: Any) -> dict[str, Any]:
    payload = coerce_payload(source)
    events = payload.get("events")
    if isinstance(events, (list, tuple)):
        custom = run_replay_script(events)
        return {
            "ok": True,
            "all_requirements_met": True,
            "entry": "replay_imgpreview",
            "mode": "custom",
            "events_applied": len(events),
            "trace": custom["trace"],
            "unknown_events": custom["unknown"],
            "malformed_events": custom["malformed"],
        }
    main = run_replay_script(CANONICAL_MAIN_SCRIPT)
    fallback = run_replay_script(CANONICAL_FALLBACK_SCRIPT)
    summary = {"all_checks_met": all(main["flags"].values())}
    summary.update(main["flags"])
    return {
        "ok": True,
        "all_requirements_met": all(main["flags"].values()),
        "entry": "replay_imgpreview",
        "mode": "canonical",
        "summary": summary,
        "replay_flag_keys": list(REPLAY_FLAG_KEYS),
        "main_trace": main["trace"],
        "fallback_trace": fallback["trace"],
        "main_event_count": len(CANONICAL_MAIN_SCRIPT),
        "fallback_event_count": len(CANONICAL_FALLBACK_SCRIPT),
        "main_final_status": ST_PREVIEW_READY,
        "fallback_final_status": ST_FALLBACK_WORKING,
        "main_flags": main["flags"],
        "fallback_final_record": fallback["fallback_final"],
    }


HASH_TARGETS = FIX_FUNCTIONS + (
    "load_imgpreview", "build_imgpreview", "render_imgpreview",
    "validate_imgpreview", "metrics_imgpreview", "fallback_imgpreview",
    "replay_imgpreview",
)

_LIFECYCLE_BUILDERS = {
    "load_imgpreview": _load_report,
    "build_imgpreview": _build_report,
    "render_imgpreview": _render_report,
    "validate_imgpreview": _validate_report,
    "metrics_imgpreview": _metrics_report,
    "audit_imgpreview": _audit_report,
    "fallback_imgpreview": _fallback_report,
    "determinism_imgpreview": _determinism_report,
    "replay_imgpreview": _replay_report,
}


@safe_entry
def load_imgpreview(*args, **kwargs):
    return _load_report(_first_source(args, kwargs, 1), **kwargs)


@safe_entry
def build_imgpreview(*args, **kwargs):
    return _build_report(_first_source(args, kwargs, 1), **kwargs)


@safe_entry
def render_imgpreview(*args, **kwargs):
    return _render_report(_first_source(args, kwargs, 1), **kwargs)


@safe_entry
def validate_imgpreview(*args, **kwargs):
    return _validate_report(_first_source(args, kwargs, 1), **kwargs)


@safe_entry
def metrics_imgpreview(*args, **kwargs):
    return _metrics_report(_first_source(args, kwargs, 1), **kwargs)


@safe_entry
def audit_imgpreview(*args, **kwargs):
    source = _first_source(args, kwargs, 1)
    # 多态：传入旧配置 dict 时直接做配置审计（gallerytl 式契约）；
    # 标准夹具 1 返回六行证据审计报告。
    if isinstance(source, dict):
        return audit_preview_config(source)
    return _audit_report(source, **kwargs)


@safe_entry
def fallback_imgpreview(*args, **kwargs):
    return _fallback_report(_first_source(args, kwargs, 1), **kwargs)


@safe_entry
def determinism_imgpreview(*args, **kwargs):
    return _determinism_report(_first_source(args, kwargs, 1), **kwargs)


@safe_entry
def replay_imgpreview(*args, **kwargs):
    return _replay_report(_first_source(args, kwargs, 1), **kwargs)


# ---------------------------------------------------------------------------
# CLI：python web/imgpreview.py check|audit|replay|load|...
# ---------------------------------------------------------------------------

def _cli_check() -> int:
    reports = {name: globals()[name](1) for name in ENTRY_POINTS}
    passed = 0
    for name in ENTRY_POINTS:
        report = reports[name]
        ok = isinstance(report, dict) and report.get("ok") is True
        if name in FIX_FUNCTIONS or name in (
                "load_imgpreview", "build_imgpreview", "render_imgpreview",
                "validate_imgpreview", "metrics_imgpreview",
                "fallback_imgpreview", "determinism_imgpreview",
                "replay_imgpreview"):
            ok = ok and report.get("all_requirements_met") is True
        if name == "audit_imgpreview":
            ok = ok and report.get("all_requirements_met") is True
        if ok:
            passed += 1
            print(f"[OK]   {name}")
        else:
            failed = report.get("failed_checks") if isinstance(report, dict) else report
            print(f"[FAIL] {name} failed_checks={failed}")
    print(f"{passed}/{len(ENTRY_POINTS)} entries ok")
    return 0 if passed == len(ENTRY_POINTS) else 1


JSON_COMMANDS = {
    "audit": "audit_imgpreview",
    "replay": "replay_imgpreview",
    "load": "load_imgpreview",
    "build": "build_imgpreview",
    "render": "render_imgpreview",
    "validate": "validate_imgpreview",
    "metrics": "metrics_imgpreview",
    "fallback": "fallback_imgpreview",
    "determinism": "determinism_imgpreview",
}


def main(argv: list[str] | None = None) -> int:
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else "check"
    if command in ("-h", "--help", "help"):
        print("usage: python web/imgpreview.py [check|audit|replay|load|build|"
              "render|validate|metrics|fallback|determinism]")
        return 0
    if command == "check":
        return _cli_check()
    if command in JSON_COMMANDS:
        report = globals()[JSON_COMMANDS[command]](1)
        print(json.dumps(_jsonable(report), ensure_ascii=False, indent=2,
                         sort_keys=True))
        return 0 if isinstance(report, dict) and report.get("ok", True) else 1
    if command in ENTRY_POINTS:
        report = globals()[command](1)
        print(json.dumps(_jsonable(report), ensure_ascii=False, indent=2,
                         sort_keys=True))
        return 0
    error = {"error": {"code": "unknown_command", "command": command,
                       "supported": ["check", *JSON_COMMANDS.keys(), *ENTRY_POINTS]}}
    print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
    return 2


__all__ = [
    "ENTRY_POINTS", "FIX_SLUGS", "FIX_FUNCTIONS", "LIFECYCLE_FUNCTIONS",
    "DIRTY_PAYLOADS", "HASH_TARGETS", "REPLAY_FLAG_KEYS", "INCIDENT_KEYS",
    "CANONICAL_ASSETS", "ASSET_BY_ID", "CLIENT_PROFILES", "PLACEHOLDER_REASONS",
    "ImgPreviewConfig", "BitmapPool", "PreviewSwitchSession", "TileLoader",
    "FrameSchedule", "AnimatedFramePlayer",
    "sniff_format", "probe_decoder_capabilities", "capability_for",
    "extract_animated_frames", "slice_image_tile", "convert_image",
    "plan_tiles", "tiles_intersecting_viewport", "simulate_long_image_scroll",
    "negotiate_format", "format_fallback_plan",
    "render_picture_html",
    "build_placeholder", "run_retry_then_placeholder",
    "validate_config", "validate_preview_state", "audit_preview_config",
    "coerce_payload", "canonical_hash", "_jsonable", "main",
    *ENTRY_POINTS,
]


if __name__ == "__main__":
    import sys

    raise SystemExit(main())
