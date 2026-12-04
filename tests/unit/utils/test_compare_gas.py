import importlib.util
import json
from pathlib import Path


def load_compare_gas():
    script_path = Path(__file__).parents[3] / ".github" / "scripts" / "compare_gas.py"
    spec = importlib.util.spec_from_file_location("compare_gas", script_path)
    compare_gas = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compare_gas)
    return compare_gas


def write_gas_report(tmp_path, name, tests):
    path = tmp_path / name
    path.write_text(json.dumps({"tests": tests}))
    return path


def success(gas):
    return {"gas": gas, "status": "Success"}


FAILURE = {"gas": None, "status": "Failure"}


def test_generate_report_puts_gas_deltas_before_test_names(tmp_path):
    compare_gas = load_compare_gas()
    long_test = "test_very_long_name_" * 8
    base_path = write_gas_report(
        tmp_path,
        "base.json",
        {
            long_test: {
                "legacy": {"O2": success(300), "Os": success(310)},
                "venom": {"O2": success(100), "O3": success(90), "Os": success(110)},
            },
            "test_unchanged": {"legacy": {"O2": success(10)}, "venom": {"O2": success(10)}},
        },
    )
    head_path = write_gas_report(
        tmp_path,
        "head.json",
        {
            long_test: {
                "legacy": {"O2": success(300), "Os": success(310)},
                "venom": {"O2": success(125), "O3": success(90), "Os": success(99)},
            },
            "test_unchanged": {"legacy": {"O2": success(10)}, "venom": {"O2": success(10)}},
        },
    )

    report = compare_gas.generate_report(base_path, head_path)

    assert "| legacy-O2 | legacy-Os | -O2 | -O3 | -Os | Test |" in report
    assert (
        "| **300** | **310** | **125** (🔴+25, +25.00%) | **90** | **99** (🟢-11, -10.00%) "
        f"| {long_test} |"
    ) in report
    assert "test_unchanged" not in report
    assert "| Regressions (gas up) | 0 | 0 | 1 | 0 | 0 |" in report
    assert "| Improvements (gas down) | 0 | 0 | 0 | 0 | 1 |" in report


def test_generate_report_keeps_status_rows_in_compact_column_order(tmp_path):
    compare_gas = load_compare_gas()
    base_path = write_gas_report(
        tmp_path,
        "base.json",
        {
            "test_deleted": {"venom": {"O2": success(100)}},
            "test_broke": {"venom": {"O2": success(50)}},
            "test_fixed": {"venom": {"O2": FAILURE}},
            "test_new_level": {"venom": {"O2": success(20)}},
        },
    )
    head_path = write_gas_report(
        tmp_path,
        "head.json",
        {
            "test_new": {"venom": {"O2": success(10)}},
            "test_new_failing": {"venom": {"O2": FAILURE}},
            "test_broke": {"venom": {"O2": FAILURE}},
            "test_fixed": {"venom": {"O2": success(40)}},
            "test_new_level": {"venom": {"O2": success(20), "O3": success(30)}},
        },
    )

    report = compare_gas.generate_report(base_path, head_path)

    assert "| - | - | 🗑️ | - | - | test_deleted |" in report
    assert "| - | - | 💥 | - | - | test_broke |" in report
    assert "| - | - | 🔧 **40** | - | - | test_fixed |" in report
    assert "| - | - | ➕ **10** | - | - | test_new |" in report
    assert "| - | - | 💥 | - | - | test_new_failing |" in report
    assert "| - | - | **20** | ➕ **30** | - | test_new_level |" in report


def test_generate_report_fits_in_a_comment(tmp_path):
    compare_gas = load_compare_gas()
    names = [f"test_{i:04d}_" + "long_name_" * 10 for i in range(1000)]
    base = {name: {"venom": {"O2": success(1000)}} for name in names}
    head = {name: {"venom": {"O2": success(1001 + i)}} for i, name in enumerate(names)}
    base["test_broke"] = {"venom": {"O2": success(50)}}
    head["test_broke"] = {"venom": {"O2": FAILURE}}
    base_path = write_gas_report(tmp_path, "base.json", base)
    head_path = write_gas_report(tmp_path, "head.json", head)

    report = compare_gas.generate_report(base_path, head_path)

    assert len(report) < 65536
    assert "| - | - | 💥 | - | - | test_broke |" in report
    assert names[-1] in report
    assert names[0] not in report
    assert "more changed tests not shown." in report
    assert "- Changed: 1001" in report
