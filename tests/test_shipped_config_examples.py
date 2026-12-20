"""The examples in the shipped configs work once uncommented (4.0.1-F10, 4.0.1-DOC2)."""
import re
import tomllib
from pathlib import Path

import pytest

from sysforge.pipeline.stages._bootstrap import load_bootstrap
from sysforge.primitives.profile import match_rules, resolve_profile

_SHIPPED = Path(__file__).resolve().parent.parent / "etc" / "sysforge"


def _with_rules_uncommented(toolchain):
    text = (_SHIPPED / "profiles.toml").read_text()
    head, rules = text.split("# Rules — add your own below", 1)
    rules, tail = rules.split("# Append conflict groups", 1)
    rules = re.sub(r"^#(?=\S)(?!=)", "", rules, flags=re.M)
    cfg = tomllib.loads(head + "#" + rules + "#" + tail)
    cfg["defaults"]["toolchain"] = toolchain
    return cfg


@pytest.mark.parametrize("toolchain", ["gcc", "llvm"])
def test_lib32_rule_example_builds_with_gcc(toolchain):
    cfg = _with_rules_uncommented(toolchain)
    # cmake + ninja also matches the broader example rule: lib32 must outrank it.
    meta = {"globals": {"pkgname": "lib32-foo", "makedepends": ["cmake", "ninja"]}}
    matched = match_rules(meta, cfg["rules"])
    assert {r["profile"] for r in matched} == {"lib32", "optimized"}
    prof = resolve_profile(meta, matched, cfg)
    assert prof["CC"] == "gcc"
    assert "-fuse-ld=" not in prof["LDFLAGS"]
    # The profile picks the compiler only: every flag is standard's (4.1.0-B1).
    cfg["defaults"]["toolchain"] = "gcc"
    standard = resolve_profile(meta, [{"profile": "standard"}], cfg)
    for key in ("CFLAGS", "CXXFLAGS", "LDFLAGS"):
        assert prof[key] == standard[key]


def test_lib32_rule_ships_inactive():
    cfg = tomllib.loads((_SHIPPED / "profiles.toml").read_text())
    assert "lib32" in cfg["profiles"]
    assert not cfg.get("rules")


def test_bootstrap_required_keys_are_the_ones_marked(tmp_path):
    text = (_SHIPPED / "bootstrap.toml").read_text()
    dst = tmp_path / "bootstrap.toml"
    required = ("device", "hostname", "locale", "timezone")
    uncommented = text
    for key in required:
        uncommented = re.sub(rf"^#(?={key}\s*=)", "", uncommented, flags=re.M)
    dst.write_text(uncommented)
    load_bootstrap(dst)
    for key in required:
        dst.write_text(re.sub(rf"^(?={key}\s*=)", "#", uncommented, flags=re.M))
        with pytest.raises(RuntimeError, match=key):
            load_bootstrap(dst)
