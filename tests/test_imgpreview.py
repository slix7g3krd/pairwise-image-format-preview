import pytest
import web.imgpreview as mod

CASES = [
    ("img_capability_probe", (1,)),
    ("img_animated_frames", (1,)),
    ("img_tiled_load", (1,)),
    ("img_format_fallback", (1,)),
    ("img_offscreen_release", (1,)),
    ("img_placeholder_hint", (1,)),
    ("load_imgpreview", (1,)),
    ("build_imgpreview", (1,)),
    ("render_imgpreview", (1,)),
    ("validate_imgpreview", (1,)),
    ("metrics_imgpreview", (1,)),
    ("audit_imgpreview", (1,)),
    ("fallback_imgpreview", (1,)),
    ("determinism_imgpreview", (1,)),
    ("replay_imgpreview", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
