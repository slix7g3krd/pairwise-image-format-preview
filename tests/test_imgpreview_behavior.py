"""imgpreview 六个修复点、核心引擎与管线/CLI 的行为测试。

原 ``test_imgpreview.py`` 的 15 个参数化冒烟用例保持不变；本文件按
``*_selfcheck/behavior_check.py`` 的家族契约补充深层不变量，并用真实
Pillow 夹具验证帧枚举 / 瓦片裁剪 / 格式转码 / 位图 close。
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

import web.imgpreview as m

REPO_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_ENTRY_POINTS = (
    "img_capability_probe", "img_animated_frames", "img_tiled_load",
    "img_format_fallback", "img_offscreen_release", "img_placeholder_hint",
    "load_imgpreview", "build_imgpreview", "render_imgpreview",
    "validate_imgpreview", "metrics_imgpreview", "audit_imgpreview",
    "fallback_imgpreview", "determinism_imgpreview", "replay_imgpreview",
)


# ---------------------------------------------------------------------------
# 0. 契约表面
# ---------------------------------------------------------------------------

def test_entry_points_order_matches_contract_cases():
    assert m.ENTRY_POINTS == EXPECTED_ENTRY_POINTS
    assert m.FIX_FUNCTIONS == EXPECTED_ENTRY_POINTS[:6]
    assert m.LIFECYCLE_FUNCTIONS == EXPECTED_ENTRY_POINTS[6:]
    assert m.FIX_SLUGS == (
        "capability_probe", "animated_frames", "tiled_load",
        "format_fallback", "offscreen_release", "placeholder_hint")
    assert len(m.DIRTY_PAYLOADS) >= 10
    assert len(m.HASH_TARGETS) == 13


@pytest.mark.parametrize("name", EXPECTED_ENTRY_POINTS)
def test_entry_1_is_green_jsonable_report(name):
    r = getattr(m, name)(1)
    assert isinstance(r, dict)
    assert r["ok"] is True
    assert r["all_requirements_met"] is True
    assert r["failed_checks"] == [] if "failed_checks" in r else True
    json.dumps(m._jsonable(r), ensure_ascii=False)
    assert len(m.canonical_hash(r)) == 16


def test_canonical_hashes_are_stable_across_calls():
    for name in m.FIX_FUNCTIONS:
        h1 = m.canonical_hash(getattr(m, name)(1))
        h2 = m.canonical_hash(getattr(m, name)(1))
        assert h1 == h2, name


@pytest.mark.parametrize("name", EXPECTED_ENTRY_POINTS)
@pytest.mark.parametrize("payload", m.DIRTY_PAYLOADS,
                         ids=[f"{i}:{type(p).__name__}" for i, p in enumerate(m.DIRTY_PAYLOADS)])
def test_entries_tolerate_dirty_payloads(name, payload):
    r = getattr(m, name)(payload)
    assert isinstance(r, dict) and r.get("ok") is True
    json.dumps(m._jsonable(r), ensure_ascii=False)
    m.canonical_hash(r)


# ---------------------------------------------------------------------------
# 1. 解码按能力探测（HEIC 黑帧）
# ---------------------------------------------------------------------------

def test_capability_probe_heic_report():
    r = m.img_capability_probe(1)
    assert r["all_requirements_met"] is True
    f, n, c = r["fixed"], r["naive"], r["counters"]
    assert f["sniffed_format"] == "heic"
    assert f["detected_brand"] == "heic"
    assert set(f["capability_matrix"]) == set(m.FORMAT_MIME)
    assert f["magic_probes_passed"] == len(m.MAGIC_SAMPLES) == 9
    # 决策必须由运行时能力推导：可解码走原生/插件，否则走转码兜底。
    heic = f["capability_matrix"]["heic"]
    if heic["decodable"]:
        assert f["capability_decision"] in (m.DECISION_NATIVE, m.DECISION_PLUGIN)
    else:
        assert f["capability_decision"] == m.DECISION_TRANSCODE
        assert f["render_target"] == "jpeg"
        assert f["preview_src"].endswith(".jpeg")
    assert f["black_preview"] is False and f["renderable"] is True
    assert f["probe_before_render"] is True
    assert n["black_preview"] is True and n["capability_probed"] is False
    assert c == {"naive": {"heic_black_previews": 1},
                 "fixed": {"heic_black_previews": 0}}
    assert len(r["evidence_fingerprint"]) == 16


def test_sniff_format_magic_and_extension():
    assert m.sniff_format(m.MAGIC_SAMPLES["heic"])["format"] == "heic"
    assert m.sniff_format(m.MAGIC_SAMPLES["avif"])["format"] == "avif"
    assert m.sniff_format(m.MAGIC_SAMPLES["gif"])["format"] == "gif"
    assert m.sniff_format(m.MAGIC_SAMPLES["webp"])["format"] == "webp"
    assert m.sniff_format("photo.HEIC")["format"] == "heic"
    assert m.sniff_format(b"not an image at all")["format"] is None


# ---------------------------------------------------------------------------
# 2. 动图按逐帧播放
# ---------------------------------------------------------------------------

def test_animated_frames_report():
    r = m.img_animated_frames(1)
    assert r["all_requirements_met"] is True
    f, n, c = r["fixed"], r["naive"], r["counters"]
    assert f["frame_count"] == 24
    assert f["total_duration_ms"] == sum(m.CANONICAL_GIF_DURATIONS) == 2016
    assert all(d > 0 for d in f["durations_ms"])
    pb = f["playback"]
    assert pb["every_frame_shown"] is True
    assert pb["frames_observed"] == list(range(24))
    assert pb["wraps_to_first"] is True
    assert f["detail_page_plays_all_frames"] is True
    assert n == {"mode": "static_first_frame_decode", "frames_detected": 1,
                 "shown_frames": [0], "frame_durations_used": [], "frozen": True,
                 "detail_page_only_first_frame": True, "player": None}
    assert c["naive"]["gif_frozen_first_frames"] == 1
    assert c["fixed"]["gif_frozen_first_frames"] == 0


def test_frame_schedule_and_player_loop():
    asset = m.ASSET_BY_ID[m.CANONICAL_GIF_ID]
    schedule = m.frames_from_asset(asset)
    assert schedule.total_duration_ms == 2016
    player = m.AnimatedFramePlayer(schedule)
    assert player.seek(0) == 0
    assert player.seek(2016) == 0  # 走完一个循环整点回到首帧
    assert player.loop_count == 1
    assert player.seek(2016 * 3) == 0  # 多个循环后仍回到首帧
    assert player.loop_count == 3
    assert player.seek(99999) == schedule.frame_at(99999 % 2016)
    result = player.play_full_loop()
    assert result["frames_observed"] == list(range(24))
    assert result["frame_at_loop_end"] == 0


# ---------------------------------------------------------------------------
# 3. 长图按分块加载
# ---------------------------------------------------------------------------

def test_tiled_load_report_geometry_and_bounds():
    r = m.img_tiled_load(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    f, n, c = r["fixed"], r["naive"], r["counters"]
    assert f["total_tiles"] == 16 and f["cols"] == 2 and f["rows"] == 8
    assert all(t["height"] == 832 for t in f["tiles"] if t["row"] == 7)
    assert f["unique_tiles_loaded"] == 16 and f["load_calls"] == 16
    assert 0 < f["max_resident_tiles"] <= 8 < 16
    assert 0 < f["peak_resident_bytes"] < f["full_image_bytes_rgba"] == 1080 * 8000 * 4
    assert len(f["scroll_trace"]) == 12
    assert n["peak_resident_bytes"] == 34_560_000
    assert n["main_thread_blocking"] is True and n["scroll_freeze"] is True
    assert c["naive"]["long_image_full_decode_freezes"] == 1
    assert c["fixed"]["long_image_full_decode_freezes"] == 0


def test_tile_window_selection_and_eviction():
    plan = m.plan_tiles(1080, 8000, 1024)
    assert m.tiles_intersecting_viewport(plan, 0, 900, 1)
    loader = m.TileLoader(plan, buffer_rows=1)
    e0 = loader.update_viewport(0, 900)
    assert e0["loaded_now"] == [0, 1, 2, 3]
    e1 = loader.update_viewport(7100, 900)
    assert 15 in e1["visible_tiles"]
    assert set(e1["evicted_now"]) == {0, 1, 2, 3} or set(e1["evicted_now"]).issubset(
        {0, 1, 2, 3, 4, 5, 6, 7})
    assert loader.close_all()["released_tiles"] >= 1


# ---------------------------------------------------------------------------
# 4. 格式按兜底转换
# ---------------------------------------------------------------------------

def test_format_fallback_report_client_negotiation_and_picture():
    r = m.img_format_fallback(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    f, n, c = r["fixed"], r["naive"], r["counters"]
    decisions = f["client_decisions"]
    assert decisions["legacy-webview"] == "jpeg"
    assert decisions["old-chrome-70"] == "webp"
    assert decisions["old-safari-14"] == "webp"
    assert decisions["modern-browser"] == "avif"
    assert f["selected_format"] == "jpeg" and f["needs_transcode"] is True
    html = f["picture_html"]
    assert '<picture' in html and 'type="image/avif"' in html
    assert 'type="image/webp"' in html and '<img' in html and ".jpeg" in html
    assert "&" not in html or "&amp;" in html  # 属性已转义
    assert n["broken_image"] is True and n["picture_sources"] == 0
    assert c["naive"]["avif_broken_images"] == 1
    assert c["fixed"]["avif_broken_images"] == 0


def test_negotiate_chain_and_custom_client():
    neg = m.negotiate_format("avif", {"supports": {"avif": False, "webp": False,
                                                    "jpeg": True}})
    assert neg["selected_format"] == "jpeg"
    neg2 = m.negotiate_format("jpeg", "legacy-webview")
    assert neg2["selected_format"] == "jpeg" and neg2["needs_transcode"] is False


# ---------------------------------------------------------------------------
# 5. 内存按离屏释放
# ---------------------------------------------------------------------------

def test_offscreen_release_report_ten_switches():
    r = m.img_offscreen_release(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    f, n, c = r["fixed"], r["naive"], r["counters"]
    assert len(f["sequence"]) == 10
    assert f["peak_resident_bytes"] == 96_000_000
    assert f["peak_resident_count"] == 2
    assert len(f["released_on_switch"]) == 9
    assert f["closed_at_close"] == [m.BIG_IMAGE_IDS[-1]]
    assert f["all_bitmaps_closed"] is True
    assert f["final_resident_bytes"] == 0
    assert f["memory_returns_to_zero_on_close"] is True
    assert n["resident_bytes_after_all"] == 480_000_000
    assert n["retained_count"] == 10 and n["released_after_close"] == 0
    assert c == {"naive": {"offscreen_bitmaps_retained": 10},
                 "fixed": {"offscreen_bitmaps_retained": 0}}
    # 每条切换轨迹都记录了驻留集合与释放动作。
    assert all("resident_bytes" in e and "released" in e for e in f["switch_trace"])


class _FakeBitmap:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_bitmap_pool_closes_real_and_fake_bitmaps():
    pool = m.BitmapPool(max_resident=2, max_bytes=10 ** 9)
    b1, b2, b3 = _FakeBitmap(), _FakeBitmap(), _FakeBitmap()
    pool.acquire("a", bitmap=b1, bytes_estimate=10)
    pool.acquire("b", bitmap=b2, bytes_estimate=10)
    pool.acquire("c", bitmap=b3, bytes_estimate=10)  # LRU 淘汰 a
    assert b1.closed is True and b2.closed is False and b3.closed is False
    assert pool.resident_keys() == ["b", "c"]
    released = pool.release_offscreen({"c"})
    assert released == ["b"] and b2.closed is True
    assert pool.close_all() == ["c"] and b3.closed is True
    assert pool.bytes_resident == 0


# ---------------------------------------------------------------------------
# 6. 失败按占位提示
# ---------------------------------------------------------------------------

def test_placeholder_hint_report():
    r = m.img_placeholder_hint(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    f, n, c = r["fixed"], r["naive"], r["counters"]
    spec = f["placeholder"]
    assert f["final_status"] == m.ST_PLACEHOLDER
    assert f["max_attempts"] == 3 and len(f["retry_trace"]) == 3
    assert spec["width"] == 1200 and spec["height"] == 900
    assert spec["aspect_ratio"] == round(4 / 3, 6)
    assert spec["blank"] is False and spec["same_size"] is True
    assert "图片无法显示" in spec["html"] and "重试" in spec["html"]
    assert spec["code"] == "img_decode_failed"
    assert [a["id"] for a in spec["actions"]] == ["retry", "transcode", "reselect"]
    assert len(f["reason_specs"]) == 5
    assert all(s["has_html"] and s["title_zh"] for s in f["reason_specs"])
    assert n["blank_cell"] is True and n["user_hint"] is None
    assert c["naive"]["missing_placeholder_hints"] == 1
    assert c["fixed"]["missing_placeholder_hints"] == 0


def test_placeholder_escapes_asset_id_and_covers_reasons():
    spec = m.build_placeholder({"id": "<script>x</script>", "width": 100, "height": 50},
                               reason="network_error")
    assert "&lt;script&gt;" in spec["html"]
    assert "<script>x</script>" not in spec["html"]
    assert "网络" in spec["title_zh"] or "加载失败" in spec["title_zh"]
    for reason in m.PLACEHOLDER_REASONS:
        s = m.build_placeholder(reason=reason)
        assert s["html"] and s["title_zh"] and not s["blank"]


def test_retry_recovers_before_exhaustion():
    ok = m.run_retry_then_placeholder(
        m.ASSET_BY_ID[m.CANONICAL_BROKEN_ID], max_attempts=3, fail_times=2)
    assert ok["status"] == "loaded" and ok["attempts"] == 3
    dead = m.run_retry_then_placeholder(
        m.ASSET_BY_ID[m.CANONICAL_BROKEN_ID], max_attempts=2, always_fail=True)
    assert dead["status"] == m.ST_PLACEHOLDER and dead["placeholder"]["blank"] is False


# ---------------------------------------------------------------------------
# 7. 真实 Pillow 后端（环境有 Pillow 时验证真实编解码；无则跳过）
# ---------------------------------------------------------------------------

PIL = pytest.importorskip("PIL")
from PIL import Image, ImageDraw  # noqa: E402


def _make_gif_bytes(durations=(100, 80, 120)):
    frames = []
    for color in ((220, 40, 40), (40, 180, 70), (40, 90, 220)):
        frame = Image.new("P", (48, 36), 0)
        frame.putpalette([color[0], color[1], color[2]] + [0] * (256 * 3 - 3))
        frame.putpixel((10, 10), 1)
        frames.append(frame)
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                    duration=list(durations), loop=0)
    return buf.getvalue()


def test_real_gif_frame_extraction():
    decoded = m.extract_animated_frames(_make_gif_bytes())
    assert decoded["ok"] is True
    assert decoded["format"] == "gif"
    assert decoded["frame_count"] == 3
    assert [f["duration_ms"] for f in decoded["frames"]] == [100, 80, 120]
    assert all(f["width"] == 48 and f["height"] == 36 for f in decoded["frames"])


def test_real_tall_jpeg_tile_slicing():
    tall = Image.new("RGB", (1080, 8000), (240, 240, 245))
    draw = ImageDraw.Draw(tall)
    for y in range(0, 8000, 64):
        draw.rectangle([0, y, 1079, y + 63],
                       fill=(y // 8 % 256, 120, 200))
    buf = io.BytesIO()
    tall.save(buf, format="JPEG", quality=80)
    jpeg_bytes = buf.getvalue()
    assert m.sniff_format(jpeg_bytes)["format"] == "jpeg"

    plan = m.plan_tiles(1080, 8000, 1024)
    loader = m.TileLoader(plan, buffer_rows=1, image_source=jpeg_bytes)
    for top in (0, 7100):
        loader.update_viewport(top, 900)
    # 直接真实裁剪全部 16 块，每块都必须解码成功且尺寸符合计划。
    for tile in plan["tiles"]:
        result = m.slice_image_tile(
            jpeg_bytes, tile["x"], tile["y"], tile["width"], tile["height"])
        assert result["ok"] is True, result
        assert (result["width"], result["height"]) == (tile["width"], tile["height"])
        result["image"].close()

    snapshot = m.simulate_long_image_scroll(
        m.ASSET_BY_ID[m.CANONICAL_LONG_ID], (0, 700, 1400, 2100, 2800, 3500,
                                             4200, 4900, 5600, 6300, 7000, 7100),
        image_source=jpeg_bytes)
    assert snapshot["unique_tiles_loaded"] == 16
    assert all(rec["real_decode_ok"] is not False
               for rec in loader.loaded.values())


def test_real_avif_to_jpeg_conversion_and_capability():
    caps = m.probe_decoder_capabilities()
    assert caps["pillow_available"] is True
    # 本环境 Pillow 13 注册了 AVIF 插件并可真实编解码。
    avif_row = caps["formats"]["avif"]
    assert avif_row["pil_registered"] is True
    img = Image.new("RGB", (24, 24), (12, 198, 92))
    avif_buf = io.BytesIO()
    img.save(avif_buf, format="AVIF")
    avif_bytes = avif_buf.getvalue()
    assert m.sniff_format(avif_bytes)["format"] == "avif"

    converted = m.convert_image(avif_bytes, "jpeg", quality=88)
    assert converted["ok"] is True, converted
    assert converted["sniffed_format"] == "jpeg"
    assert converted["bytes"][:3] == b"\xff\xd8\xff"
    assert converted["bytes_len"] > 0


def test_heic_probe_honestly_reports_missing_decoder_in_sandbox():
    caps = m.probe_decoder_capabilities()
    heic = caps["formats"]["heic"]
    # 沙箱未装 pillow_heif / 外部转换器：能力探测必须如实标记不可解码，
    # 修复路径因此选择转码兜底，而不是谎称原生可解。
    if not caps["pillow_heif_available"]:
        assert heic["decodable"] is False
        assert heic["recommended_strategy"] == m.DECISION_TRANSCODE
    missing = m.convert_image(m.MAGIC_SAMPLES["heic"], "jpeg")
    assert missing["ok"] is False and missing["code"] in (
        "decoder_missing", "convert_failed", "decode_failed")


# ---------------------------------------------------------------------------
# 8. 生命周期管线
# ---------------------------------------------------------------------------

def test_load_report_canonical_and_file_json(tmp_path):
    r = m.load_imgpreview(1)
    assert r["ok"] is True and r["all_requirements_met"] is True
    assert r["source_kind"] == "canonical"
    assert r["asset_count"] == 15
    assert r["format_counts"] == {"avif": 1, "gif": 1, "heic": 1, "jpeg": 11,
                                  "png": 1}
    assert r["scenario_asset_ids"]["switch_ten_big"] == list(m.BIG_IMAGE_IDS)
    assert r["config"]["tile_size"] == 1024
    assert r["config_valid"] is True
    assert r["main_script_event_count"] == 15
    assert r["fallback_script_event_count"] == 8

    cfg_file = tmp_path / "preview.json"
    cfg_file.write_text(json.dumps({"config": {"tile_size": 512,
                                               "max_attempts": 5}}),
                        encoding="utf-8")
    lf = m.load_imgpreview(str(cfg_file))
    assert lf["ok"] is True and lf["source_kind"] == "file"
    assert lf["config"]["tile_size"] == 512
    assert lf["config"]["max_attempts"] == 5

    lj = m.load_imgpreview(json.dumps({"config": {"tile_buffer_rows": 3}}))
    assert lj["source_kind"] == "json"
    assert lj["config"]["tile_buffer_rows"] == 3

    assert m.load_imgpreview(object())["ok"] is True


def test_build_report_timeline_follows_fix_slugs():
    r = m.build_imgpreview(1)
    assert r["timeline_length"] == 6
    assert [t["id"] for t in r["timeline"]] == list(m.FIX_SLUGS)
    assert r["timeline_order"] == list(m.FIX_SLUGS)
    assert r["all_ok"] is True
    assert all(t["ok"] and t["checks_passed"] == t["checks_total"]
               for t in r["timeline"])


def test_render_report_six_screens_with_view_models():
    r = m.render_imgpreview(1)
    assert r["screen_count"] == 6
    assert [s["screen_id"] for s in r["screens"]] == list(m.FIX_SLUGS)
    by_id = {s["screen_id"]: s["view_model"] for s in r["screens"]}
    assert by_id["capability_probe"]["decision"] == "transcode_fallback"
    assert by_id["animated_frames"]["frame_count"] == 24
    assert by_id["tiled_load"]["total_tiles"] == 16
    assert by_id["format_fallback"]["selected_format"] == "jpeg"
    assert "<picture" in by_id["format_fallback"]["picture_html"]
    assert by_id["offscreen_release"]["all_bitmaps_closed"] is True
    assert by_id["placeholder_hint"]["code"] == "img_decode_failed"


def test_validate_rejects_all_bad_configs_and_states():
    r = m.validate_imgpreview(1)
    assert r["rejected_config_count"] == len(m.BAD_CONFIG_CASES) == 13
    assert r["all_bad_configs_rejected"] is True
    assert all(c["matches_expectation"] for c in r["rejected_configs"])
    assert r["rejected_state_count"] == len(m.BAD_STATE_CASES) == 5
    assert r["all_bad_states_detected"] is True
    assert r["good_default_config_ok"] is True
    assert m.validate_config(m.ImgPreviewConfig().to_dict())["ok"] is True
    assert m.validate_config({"tile_size": 0})["ok"] is False
    codes = m.validate_preview_state(m.BAD_STATE_CASES[0][1])
    assert "duplicate_asset_id" in codes


def test_metrics_exact_naive_and_zero_fixed():
    r = m.metrics_imgpreview(1)
    assert r["fixed"] == {k: 0 for k in m.INCIDENT_KEYS}
    assert r["naive"] == dict(m.NAIVE_INCIDENT_COUNTS)
    assert r["naive"]["offscreen_bitmaps_retained"] == 10


def test_audit_report_rows_and_legacy_polymorphism():
    r = m.audit_imgpreview(1)
    assert r["ok"] is True and r["all_requirements_met"] is True
    assert [row["slug"] for row in r["rows"]] == list(m.FIX_SLUGS)
    assert r["summary"]["passed"] == 6 and r["summary"]["total"] == 6
    assert all(row["all_requirements_met"] and row["has_fixed"]
               and row["has_naive"] and len(row["evidence_fingerprint"]) == 16
               for row in r["rows"])
    assert all(r["summary"]["lifecycle_entries_ok"].values())
    assert r["findings"] == []

    legacy = m.audit_imgpreview(m.LEGACY_PREVIEW_CONFIG)
    assert legacy["ok"] is False
    assert len(legacy["findings"]) == 6
    assert {f["rule"] for f in legacy["findings"]} == {
        "capability_probe_missing", "animated_first_frame_only",
        "long_image_full_decode", "format_fallback_missing",
        "offscreen_memory_retained", "placeholder_hint_missing"}
    assert m.audit_imgpreview({})["findings"] == []
    assert m.audit_imgpreview({"unknown_top_level_key": object()})["ok"] is True


def test_fallback_report_cases_and_dirty_sweep():
    r = m.fallback_imgpreview(1)
    assert r["policy"] == "graceful_image_preview"
    assert r["case_count"] == 6
    assert all(c["safe"] and c["recovered"] and c["photo_count"] > 0
               for c in r["cases"])
    sweep = r["dirty_sweep"]
    assert sweep["total"] == len(m.FIX_FUNCTIONS) * len(m.DIRTY_PAYLOADS) == 96
    assert sweep["passed"] == 96 and sweep["ok"] is True
    assert m.fallback_imgpreview(object())["ok"] is True


def test_determinism_report_hashes_and_sensitivity():
    d1 = m.determinism_imgpreview(1)
    d2 = m.determinism_imgpreview(1)
    assert d1["stable"] is True and d1["all_requirements_met"] is True
    assert d1["hashes"] == d2["hashes"]
    assert len(d1["hashes"]) == len(m.HASH_TARGETS) + 1 == 14
    assert all(len(h) == 16 for h in d1["hashes"].values())
    sens = d1["config_sensitivity"]
    assert sens["tile_changes_with_config"] is True
    assert sens["client_changes_with_config"] is True
    assert sens["retry_sensitive"] is True


def test_replay_canonical_scripts_and_custom_events():
    r = m.replay_imgpreview(1)
    assert r["mode"] == "canonical"
    assert r["summary"]["all_checks_met"] is True
    for key in m.REPLAY_FLAG_KEYS:
        assert r["summary"][key] is True, key
    assert len(r["main_trace"]) == 15
    assert len(r["fallback_trace"]) == 8
    assert r["main_event_count"] == 15 and r["fallback_event_count"] == 8
    assert r["main_final_status"] == m.ST_PREVIEW_READY
    assert r["fallback_final_status"] == m.ST_FALLBACK_WORKING

    custom = m.replay_imgpreview({"events": [
        {"t": 0, "kind": "app_start"}, {"t": 1, "kind": "app_background"}]})
    assert custom["mode"] == "custom" and custom["events_applied"] == 2
    assert len(custom["trace"]) == 2 and all("status" in t for t in custom["trace"])

    bad = m.replay_imgpreview({"events": [{"kind": "unknown_xyz"}, 42]})
    assert bad["mode"] == "custom" and bad["events_applied"] == 2
    assert [t["status"] for t in bad["trace"]] == ["ignored_unknown", "malformed"]
    assert all("status" in t for t in bad["trace"])


# ---------------------------------------------------------------------------
# 9. CLI 子进程契约
# ---------------------------------------------------------------------------

def test_cli_check_reports_15_of_15():
    proc = subprocess.run([sys.executable, str(REPO_ROOT / "web" / "imgpreview.py"),
                           "check"], capture_output=True, text=True, timeout=120,
                          cwd=str(REPO_ROOT))
    assert proc.returncode == 0, proc.stderr
    assert "15/15 entries ok" in proc.stdout
    assert "[FAIL]" not in proc.stdout


@pytest.mark.parametrize("cmd", ["audit", "replay", "load", "build", "render",
                                 "validate", "metrics", "fallback",
                                 "determinism"])
def test_cli_json_commands_green(cmd):
    proc = subprocess.run([sys.executable, str(REPO_ROOT / "web" / "imgpreview.py"),
                           cmd], capture_output=True, text=True, timeout=120,
                          cwd=str(REPO_ROOT))
    assert proc.returncode == 0, proc.stderr[-500:]
    data = json.loads(proc.stdout)
    assert data["ok"] is True and data["all_requirements_met"] is True


def test_cli_unknown_command_rc2_json_error():
    proc = subprocess.run([sys.executable, str(REPO_ROOT / "web" / "imgpreview.py"),
                           "nope"], capture_output=True, text=True, timeout=30,
                          cwd=str(REPO_ROOT))
    assert proc.returncode == 2
    err = json.loads(proc.stderr)
    assert err["error"]["code"] == "unknown_command"


def test_cli_module_invocation():
    proc = subprocess.run([sys.executable, "-m", "web.imgpreview", "check"],
                           capture_output=True, text=True, timeout=120,
                           cwd=str(REPO_ROOT))
    assert proc.returncode == 0, proc.stderr
    assert "15/15 entries ok" in proc.stdout

