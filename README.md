# pairwise-image-format-preview

## 领域

应用开发

## 主题

多格式图片预览兼容

## 说明

解码按探测、动图按逐帧、长图按分块、格式按兜底、内存按释放、失败按占位。

## 目录

- `web/__init__.py`
- `web/imgpreview.py`：15 个入口全部已实现（六个修复领域入口 + 九个生命周期入口），
  另含可复用核心引擎与 CLI
- `tests/test_imgpreview.py`：15 个参数化冒烟用例（题目自带契约，未改动）
- `tests/test_imgpreview_behavior.py`：六个修复点、核心引擎、生命周期与 CLI
  的 295 项深层行为用例（含真实 Pillow 帧枚举/瓦片裁剪/AVIF→JPEG/位图 close）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
python web/imgpreview.py check          # 15/15 entries ok
python web/imgpreview.py audit          # 任意生命周期子命令输出绿色 JSON
python web/imgpreview.py <未知命令>     # rc=2，stderr 输出 unknown_command JSON
```

模块仅在顶层依赖标准库；环境中存在 Pillow 时自动启用真实图像后端
（GIF 帧枚举、长图瓦片裁剪、AVIF/WebP/JPEG/PNG 转码、位图 `close()`），
缺失时退化为纯标准库的确定性内存模型，六条修复契约依旧成立
（`python3 -I web/imgpreview.py check` 同样 15/15）。

## 六个故障 → 六条修复方针 → 入口

| 题面故障 | 修复方针 | 领域入口 | 核心引擎/API | 关键不变量 |
| --- | --- | --- | --- | --- |
| 相册选 HEIC，预览区一片黑 | 解码按能力探测 | `img_capability_probe` | `sniff_format`（魔数/ftyp brand）、`probe_decoder_capabilities`（Pillow 插件/pillow_heif/cv2） | 先嗅探再探测；HEIC 不可解码时决策 `transcode_fallback` 到 JPEG，修复路径 `black_preview=False`；naive 复现黑帧事故 1 vs 0 |
| 上传动图，详情页只显示第一帧 | 动图按逐帧播放 | `img_animated_frames` | `FrameSchedule`、`AnimatedFramePlayer`、`extract_animated_frames`（真实 Pillow） | 规范 GIF 24 帧、时长合计 2016ms；一个循环逐帧到达全部 24 帧并回绕；真实 3 帧 GIF 枚举通过；naive 仅 1 帧 |
| 8000 像素长图，滚动卡死 | 长图按分块加载 | `img_tiled_load` | `plan_tiles`、`tiles_intersecting_viewport`、`TileLoader`、`simulate_long_image_scroll` | 1080×8000 按 1024 切 2×8=16 块（末行高 832）；12 个滚动位置全部加载、每块只解一次；驻留 ≤8 块、峰值 16.9MiB < 整图 RGBA 33MiB；naive 整图 34,560,000 字节同步解码 |
| AVIF 在旧版浏览器裂图 | 格式按兜底转换 | `img_format_fallback` | `negotiate_format`、`format_fallback_plan`、`render_picture_html`、`convert_image` | 旧 WebView→JPEG、Chrome70/Safari14→WebP、现代浏览器→AVIF；`<picture>` 含 avif/webp source + jpeg img；真实 AVIF→JPEG 转码自检通过 |
| 连切十张大图，内存只涨不落 | 内存按离屏释放 | `img_offscreen_release` | `BitmapPool`（LRU/字节预算/close）、`PreviewSwitchSession`、`naive_retain_all` | 十张 4000×3000 位图各 48MiB；naive 全保留 480MiB；修复峰值 96MiB（当前+预取），切换释放 9 张、关闭释放最后 1 张，驻留归零且全部 `close` |
| 失败只有裂图/空白 | 失败按占位提示 | `img_placeholder_hint` | `build_placeholder`、`run_retry_then_placeholder` | 3 次尝试耗尽后渲染 1200×900 同尺寸占位，含中文标题/提示与重试/转码/重选动作、内联 SVG、HTML 转义；五种原因码全覆盖；`blank=False` |

## 生命周期入口与契约

- `load_imgpreview`：装载 15 个规范资产目录（heic/gif/长 jpeg/avif/10 张大图/
  损坏 png）与默认配置；接受 `1`、dict、JSON 字符串、配置文件路径与任意脏输入。
- `build_imgpreview`：按 `FIX_SLUGS` 顺序产出 6 步时间线，每步检查全过。
- `render_imgpreview`：6 个屏的视图模型（含 `<picture>` HTML、占位 HTML 等）。
- `validate_imgpreview`：报告 13 个坏配置（未知键/越界/类型错/未知客户端）与
  5 个坏状态（重复 id/缺格式/非法尺寸/未知切换目标/无界内存）全部被识别；
  直接校验 API 为 `validate_config` / `validate_preview_state`。
- `metrics_imgpreview`：`fixed` 六类事故全 0；`naive` 精确为
  `{heic_black_previews:1, gif_frozen_first_frames:1,
  long_image_full_decode_freezes:1, avif_broken_images:1,
  offscreen_bitmaps_retained:10, missing_placeholder_hints:1}`。
- `audit_imgpreview`：`(1)` 返回 6 行带 16 位证据指纹的审计报告且
  `findings==[]`；传入旧六模式配置 dict 时多态返回恰好 6 条 findings。
- `fallback_imgpreview`：6 个恢复案例全部 safe/recovered；对
  `6 × 16 = 96` 次（六个修复入口 × `DIRTY_PAYLOADS`）脏输入扫荡全绿。
- `determinism_imgpreview`：14 个 16 位 sha256 指纹跨调用完全一致，
  并给出瓦片粒度/客户端画像/重试次数的配置敏感性。
- `replay_imgpreview`：15 事件主脚本（十个不变量标志全 True）+ 8 事件失败
  兜底脚本（终态 `placeholder_fallback_working`）；支持 `{"events":[...]}`
  自定义流，未知事件记 `ignored_unknown`、非映射记 `malformed`，均不抛异常。

所有 15 个公开入口经 `safe_entry` 收敛，任意输入都返回可 `json.dumps` 的
dict；`canonical_hash` / `_jsonable` 为公开的规范序列化与指纹工具。
