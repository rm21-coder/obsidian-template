"""Generated notes carry no structural tags, and lint can accept the ones a
vault really depends on.

The vault lint reported `actions`, `classification`, `drift-review` and the
folder-mirror tags as strays: tags that restate a note's folder or the script
that wrote it. Nothing queried them; they were noise in the tag pane and in
every lint run (2026-11-29). The writers now emit `tags: []`, and a tag that a
vault's own page does filter on (a Bases view on file.hasTag) is declared in
vault_lint's STRUCTURAL_TAGS instead of on the topical allowlist.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

import yaml

import classify_notes as C
import email_task_transform as T
import vault_lint as L

HERE = Path(__file__).resolve().parent.parent
LIB = HERE.parent.parent / "installers" / "lib"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fm_tags(text: str):
    return yaml.safe_load(text.split("---\n", 2)[1])["tags"]


def test_email_tasks_note_has_no_tags():
    assert _fm_tags(T.NOTE_HEADER) == []


def test_drift_review_note_has_no_tags():
    dr = _load("drift_review", LIB / "drift_review.py")
    assert _fm_tags(dr.NOTE_HEADER) == []


def test_classification_review_note_has_no_tags():
    assert _fm_tags(C.render_review_note([], datetime(2026, 11, 29, 9, 0))) == []


def test_add_frontmatter_writes_no_folder_mirror_tags():
    af = _load("add_frontmatter", HERE / "add-frontmatter.py")
    assert all(rule["tags"] == [] for rule in af.FOLDER_RULES.values())
    assert _fm_tags(af.make_frontmatter("Title", [], None)) == []
    assert _fm_tags(af.make_frontmatter("Title", ["Strategy"], None)) == ["Strategy"]


def _note(*tags):
    return (None, "n.md", "", {"tags": list(tags)}, "", list(tags))


def test_declared_structural_tag_is_accepted_not_a_stray(monkeypatch):
    monkeypatch.setattr(L, "STRUCTURAL_TAGS", {"syntheses"})
    r = L.check_taxonomy([_note("syntheses", "AI"), _note("syntheses"), _note("actions")], ["AI"])
    assert r["structural"] == {"syntheses": 2}
    assert "syntheses" not in r["strays"]
    assert r["strays"] == {"actions": 1}
    assert r["off_allowlist_uses"] == 1


def test_undeclared_structural_tag_is_still_a_stray():
    r = L.check_taxonomy([_note("syntheses")], ["AI"])
    assert r["structural"] == {}
    assert r["strays"] == {"syntheses": 1}
