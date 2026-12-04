import importlib.util
import json
from pathlib import Path


def load_compare_bytecode():
    script_path = Path(__file__).parents[3] / ".github" / "scripts" / "compare_bytecode.py"
    spec = importlib.util.spec_from_file_location("compare_bytecode", script_path)
    compare_bytecode = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compare_bytecode)
    return compare_bytecode


def write_size_report(tmp_path, name, contracts):
    path = tmp_path / name
    path.write_text(json.dumps({"contracts": contracts}))
    return path


def sizes(legacy_o2, legacy_os, venom_o2, venom_o3, venom_os):
    return {
        "legacy": {
            "O2": {"size": legacy_o2, "error": None},
            "Os": {"size": legacy_os, "error": None},
        },
        "venom": {
            "O2": {"size": venom_o2, "error": None},
            "O3": {"size": venom_o3, "error": None},
            "Os": {"size": venom_os, "error": None},
        },
    }


def test_generate_report_lists_legacy_only_changes(tmp_path):
    compare_bytecode = load_compare_bytecode()
    base_path = write_size_report(
        tmp_path,
        "base.json",
        {
            "legacy_only.vy": sizes(100, 90, 80, 70, 60),
            "venom_only.vy": sizes(200, 190, 180, 170, 160),
            "unchanged.vy": sizes(300, 290, 280, 270, 260),
        },
    )
    head_path = write_size_report(
        tmp_path,
        "head.json",
        {
            "legacy_only.vy": sizes(89, 90, 80, 70, 60),
            "venom_only.vy": sizes(200, 190, 185, 170, 160),
            "unchanged.vy": sizes(300, 290, 280, 270, 260),
        },
    )

    report = compare_bytecode.generate_report(base_path, head_path)
    changes, full = report.split("## Full bytecode sizes")

    assert "| legacy_only.vy | **89** (🟢-11) | **90** | **80** | **70** | **60** |" in changes
    assert "| venom_only.vy | **200** | **190** | **185** (🔴+5) | **170** | **160** |" in changes
    assert "unchanged.vy" not in changes
    assert "| unchanged.vy | **300** | **290** | **280** | **270** | **260** |" in full
