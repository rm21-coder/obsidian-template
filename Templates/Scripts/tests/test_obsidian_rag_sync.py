"""test_obsidian_rag_sync.py — regression cover for the RAG sync client.

Every test here pins behaviour that was, at some point, wrong in a way that
silently removed notes from the Open WebUI index while the vault on disk
looked perfectly healthy. That is the failure mode worth guarding: the sync
reports PASS, the notes are gone, and nothing surfaces it until someone asks
the model a question it should have been able to answer.

The module under test is hyphenated (`obsidian-rag-sync.py`), so it cannot be
`import`ed by name and is loaded via spec_from_file_location instead.

Import-time side effects it has, all of which the fixture must neutralise
BEFORE the module executes:
  - reads OPEN_WEBUI_API_KEY from the real Keychain via secret_store
  - mkdir's the real ~/.local/share/obsidian-rag-sync/
  - attaches a logging FileHandler to a real sync.log
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import requests


# ---------------------------------------------------------------------------
# Fixtures.
# ---------------------------------------------------------------------------

@pytest.fixture
def rag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scripts_dir: Path):
    """Import obsidian-rag-sync.py against a throwaway HOME, vault and state.

    STATE_DIR is derived at import time, so the environment it reads has to be
    redirected before the module executes — after that it is baked in.
    """
    home = tmp_path / "home"
    vault = home / "Obsidian"
    vault.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    # Windows derives Path.home() from USERPROFILE, not HOME, and the module
    # puts its state under %LOCALAPPDATA% there rather than ~/.local/share.
    # Redirect all three or the guard below trips on Windows and every test
    # in this file errors out rather than running.
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("OBSIDIAN_VAULT", str(vault))
    monkeypatch.setenv("OPEN_WEBUI_URL", "http://webui.invalid")
    monkeypatch.setenv("OLLAMA_URL", "")  # never probe the real Ollama
    monkeypatch.setenv("OBSIDIAN_COLLECTION_ID", "test-collection")

    # Never touch the real Keychain: secret_store is imported by the module
    # at exec time, so patch the attribute it will bind to.
    import secret_store
    monkeypatch.setattr(secret_store, "get_secret", lambda name: "test-key")

    path = scripts_dir / "obsidian-rag-sync.py"
    spec = importlib.util.spec_from_file_location("obsidian_rag_sync", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["obsidian_rag_sync"] = mod
    spec.loader.exec_module(mod)

    assert Path(mod.STATE_DIR).is_relative_to(home), (
        "state dir escaped the tmp HOME — test would pollute real state")
    yield mod
    sys.modules.pop("obsidian_rag_sync", None)


class FakeResponse:
    """Minimal stand-in for requests.Response."""

    def __init__(self, status_code: int = 200, text: str = "",
                 payload: dict | None = None):
        self.status_code = status_code
        self.text = text
        self._payload = payload if payload is not None else {}

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.HTTPError(f"{self.status_code} error")


# ---------------------------------------------------------------------------
# The quarantine rule.
#
# The bug: record_failure() writes an entry on failure #1, and the skip filter
# only checked that an entry existed. MAX_FAILURES gated nothing but a log
# line, so one dropped connection removed a note from the index until its
# content happened to change.
# ---------------------------------------------------------------------------

def test_single_failure_does_not_block(rag):
    """The regression. One transient failure must NOT exile a note."""
    entry = {"hash": "abc", "failures": 1}
    assert rag.quarantine_blocks(entry, "abc") is False


def test_blocks_only_at_max_failures(rag):
    """The threshold is MAX_FAILURES, and it is inclusive."""
    for n in range(1, rag.MAX_FAILURES):
        assert rag.quarantine_blocks({"hash": "abc", "failures": n}, "abc") is False, (
            f"blocked at {n} failures; MAX_FAILURES is {rag.MAX_FAILURES}")
    assert rag.quarantine_blocks(
        {"hash": "abc", "failures": rag.MAX_FAILURES}, "abc") is True


def test_changed_content_clears_the_block(rag):
    """A quarantine entry is bound to the content that failed. Edit the note
    and it earns a fresh attempt even past the failure ceiling."""
    entry = {"hash": "old", "failures": rag.MAX_FAILURES + 5}
    assert rag.quarantine_blocks(entry, "new") is False


def test_no_entry_never_blocks(rag):
    assert rag.quarantine_blocks(None, "abc") is False
    assert rag.quarantine_blocks({}, "abc") is False


def test_missing_failures_key_does_not_block(rag):
    """A malformed entry must fail open, not silently exile a note."""
    assert rag.quarantine_blocks({"hash": "abc"}, "abc") is False


# ---------------------------------------------------------------------------
# wait_for_processing — Open WebUI 0.11.0 made uploads asynchronous.
# ---------------------------------------------------------------------------

def test_wait_polls_until_status_settles(rag, monkeypatch):
    statuses = iter(["pending", "pending", "completed"])
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        return FakeResponse(payload={"data": {"status": next(statuses)}})

    monkeypatch.setattr(rag.session, "get", fake_get)
    monkeypatch.setattr(rag.time, "sleep", lambda s: None)

    assert rag.wait_for_processing("file-1") == "completed"
    assert len(calls) == 3
    assert "file-1" in calls[0]


def test_wait_returns_immediately_when_already_done(rag, monkeypatch):
    monkeypatch.setattr(rag.session, "get",
                        lambda url, **kw: FakeResponse(
                            payload={"data": {"status": "completed"}}))
    monkeypatch.setattr(rag.time, "sleep",
                        lambda s: pytest.fail("slept despite a settled status"))
    assert rag.wait_for_processing("file-1") == "completed"


def test_wait_times_out_with_the_file_id_in_the_message(rag, monkeypatch):
    """The timeout must name the file and the ceiling — a bare TimeoutError
    in a 2000-file run tells the operator nothing."""
    monkeypatch.setattr(rag.session, "get",
                        lambda url, **kw: FakeResponse(
                            payload={"data": {"status": "pending"}}))
    monkeypatch.setattr(rag.time, "sleep", lambda s: None)
    clock = iter([0.0] + [float(i) for i in range(1, 10_000)])
    monkeypatch.setattr(rag.time, "monotonic", lambda: next(clock))

    with pytest.raises(TimeoutError) as exc:
        rag.wait_for_processing("file-42")
    assert "file-42" in str(exc.value)
    assert str(rag.PROCESSING_TIMEOUT_SECONDS) in str(exc.value)


# ---------------------------------------------------------------------------
# add_to_collection — the two 400s that look identical in a stock traceback.
# ---------------------------------------------------------------------------

def test_duplicate_content_raises_its_own_exception(rag, monkeypatch):
    """Distinguishable from a real failure: the caller treats it as
    already-indexed rather than dropping the note."""
    monkeypatch.setattr(rag.session, "post",
                        lambda url, **kw: FakeResponse(
                            400, '{"detail":"400: Duplicate content detected."}'))
    with pytest.raises(rag.DuplicateContent):
        rag.add_to_collection("file-1")


def test_empty_content_400_keeps_the_server_message(rag, monkeypatch):
    """The other 400. requests' HTTPError carries only the status line, which
    is exactly what made these two indistinguishable in the logs — so the
    body must survive into the exception text."""
    monkeypatch.setattr(rag.session, "post",
                        lambda url, **kw: FakeResponse(
                            400, '{"detail":"400: The content provided is empty."}'))
    with pytest.raises(requests.HTTPError) as exc:
        rag.add_to_collection("file-1")
    assert "The content provided is empty" in str(exc.value)
    assert not isinstance(exc.value, rag.DuplicateContent)


def test_server_error_keeps_the_server_message(rag, monkeypatch):
    monkeypatch.setattr(rag.session, "post",
                        lambda url, **kw: FakeResponse(500, "upstream exploded"))
    with pytest.raises(requests.HTTPError) as exc:
        rag.add_to_collection("file-1")
    assert "upstream exploded" in str(exc.value)


def test_successful_add_raises_nothing(rag, monkeypatch):
    monkeypatch.setattr(rag.session, "post", lambda url, **kw: FakeResponse(200))
    rag.add_to_collection("file-1")


# ---------------------------------------------------------------------------
# push_file — upload, wait, add; clean up the orphan if the add fails.
# ---------------------------------------------------------------------------

def test_push_file_waits_before_adding(rag, monkeypatch, tmp_path):
    """Ordering is the whole point: adding before extraction finishes is the
    400 that started this."""
    order = []
    monkeypatch.setattr(rag, "upload_file", lambda p, r: order.append("upload") or "fid")
    monkeypatch.setattr(rag, "wait_for_processing", lambda f: order.append("wait"))
    monkeypatch.setattr(rag, "add_to_collection", lambda f: order.append("add"))

    note = tmp_path / "n.md"
    note.write_text("body")
    assert rag.push_file(note, "n.md") == "fid"
    assert order == ["upload", "wait", "add"]


def test_push_file_deletes_the_orphan_when_add_fails(rag, monkeypatch, tmp_path):
    """A failed add must not leave an unreferenced file row behind."""
    deleted = []
    monkeypatch.setattr(rag, "upload_file", lambda p, r: "fid")
    monkeypatch.setattr(rag, "wait_for_processing", lambda f: "completed")
    monkeypatch.setattr(rag, "add_to_collection",
                        lambda f: (_ for _ in ()).throw(requests.HTTPError("boom")))
    monkeypatch.setattr(rag, "delete_file", lambda f: deleted.append(f))

    note = tmp_path / "n.md"
    note.write_text("body")
    with pytest.raises(requests.HTTPError):
        rag.push_file(note, "n.md")
    assert deleted == ["fid"]


def test_push_file_propagates_duplicate_content(rag, monkeypatch, tmp_path):
    """DuplicateContent has to survive push_file so the modified path can
    recognise an already-current note instead of counting it as a failure."""
    monkeypatch.setattr(rag, "upload_file", lambda p, r: "fid")
    monkeypatch.setattr(rag, "wait_for_processing", lambda f: "completed")
    monkeypatch.setattr(rag, "add_to_collection",
                        lambda f: (_ for _ in ()).throw(rag.DuplicateContent("dup")))
    monkeypatch.setattr(rag, "delete_file", lambda f: None)

    note = tmp_path / "n.md"
    note.write_text("body")
    with pytest.raises(rag.DuplicateContent):
        rag.push_file(note, "n.md")


# ---------------------------------------------------------------------------
# remove_from_collection — already-gone is success, real errors are not.
# ---------------------------------------------------------------------------

# Open WebUI v0.11.3's ERROR_MESSAGES.NOT_FOUND, as /file/remove sends it.
OWUI_NOT_FOUND = '{"detail":"We could not find what you\'re looking for :/"}'


@pytest.mark.parametrize("code, body", [
    (400, OWUI_NOT_FOUND),
    (400, '{"detail":"We could not find what you\\u0027re looking for :/"}'),  # escaped
])
def test_remove_treats_already_gone_as_success(rag, monkeypatch, code, body):
    monkeypatch.setattr(rag.session, "post",
                        lambda url, **kw: FakeResponse(code, body))
    rag.remove_from_collection("file-1")


@pytest.mark.parametrize("code, body", [
    (500, ""),
    (400, '{"detail":"[ERROR: Something went wrong]"}'),
    (400, '{"detail":"You do not have permission to access this resource."}'),
    (404, ""),                                   # a bare 404 proves nothing
    (404, '{"detail":"Not Found"}'),             # FastAPI: the route moved
    (400, "We could not find what you're looking for :/"),  # not a JSON detail
])
def test_remove_still_raises_on_a_real_error(rag, monkeypatch, code, body):
    monkeypatch.setattr(rag.session, "post",
                        lambda url, **kw: FakeResponse(code, body))
    with pytest.raises(requests.HTTPError, match=f"{code} from /file/remove"):
        rag.remove_from_collection("file-1")


def test_delete_treats_404_as_gone(rag, monkeypatch):
    monkeypatch.setattr(rag.session, "delete",
                        lambda url, **kw: FakeResponse(404, OWUI_NOT_FOUND))
    rag.delete_file("file-1")


@pytest.mark.parametrize("body", ["", '{"detail":"Not Found"}', "<html>404</html>"])
def test_delete_404_without_open_webuis_detail_is_a_failure(rag, monkeypatch, body):
    """A proxy or an upgrade that moves the route also answers 404. Read as
    gone, a deindex-only run would clear restricted copies still indexed."""
    monkeypatch.setattr(rag.session, "delete",
                        lambda url, **kw: FakeResponse(404, body))
    with pytest.raises(requests.HTTPError, match="404 from /files/"):
        rag.delete_file("file-1")


def test_delete_400_is_a_failure_not_gone(rag, monkeypatch):
    """DELETE /files/{id} sends 400 "Error deleting files" when the delete
    itself failed; reading that as gone dropped copies still indexed."""
    monkeypatch.setattr(rag.session, "delete", lambda url, **kw: FakeResponse(
        400, '{"detail":"[ERROR: Error deleting files]"}'))
    with pytest.raises(requests.HTTPError, match="400 from /files/"):
        rag.delete_file("file-1")


@pytest.mark.parametrize("fm, excluded", [
    ('classification: public\nclassification: restricted', True),      # most restrictive wins
    ('classification: restricted   # PHI', True),                      # comment
    ('{"classification": "restricted"}', True),                        # flow mapping: unreadable
    ('"classification": restricted', True),                            # quoted key: unreadable
    ('classification: confidential', False),
])
def test_upload_gate_reads_the_tier_the_way_every_gate_does(rag, fm: str, excluded: bool) -> None:
    """A restricted note must never reach the RAG index because of how its
    frontmatter is spelled. Adversarial review, 2026-09-25."""
    value = rag.parse_classification(f"---\n{fm}\n---\nbody\n")
    # None means "no tier" -- which rag-sync INDEXES (missing -> default
    # internal-use-only). Only a known-excluded or unknown value is excluded.
    is_excluded = value is not None and (value in rag.EXCLUDED_CLASSIFICATIONS
                                         or value not in rag.KNOWN_CLASSIFICATIONS)
    assert is_excluded == excluded, value


# ---------------------------------------------------------------------------
# The template's own files stay out of the index (Windows tester, 2026-10-12).
# The repo IS the vault: a dry run would have indexed docs/, installers/, the
# root CLAUDE.md / ONBOARDING.md / README.md and .pytest_cache/README.md.
# ---------------------------------------------------------------------------

def _note(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nclassification: public\n---\n" + "body text " * 30,
                    encoding="utf-8")


def test_template_files_and_dot_folders_are_not_indexed(rag):
    vault = rag.VAULT_PATH
    excluded = ["docs/Setup.md", "installers/README.md", "CLAUDE.md",
                "ONBOARDING.md", "README.md", "LICENSE.md",
                ".pytest_cache/README.md", "Knowledge/.cache/x.md"]
    for rel in excluded:
        _note(vault / rel)
    _note(vault / "Notes" / "kept.md")
    all_files, _ = rag.scan_vault()
    assert "Notes/kept.md" in all_files
    leaked = [rel for rel in excluded if rel in all_files]
    assert leaked == [], f"template / dot-folder files indexed: {leaked}"


def test_user_docs_and_readmes_below_the_root_are_still_indexed(rag):
    vault = rag.VAULT_PATH
    kept = ["Knowledge/docs/Runbook.md", "Notes/installers/Plan.md",
            "Creations/Project/README.md", "Knowledge/CLAUDE.md"]
    for rel in kept:
        _note(vault / rel)
    all_files, _ = rag.scan_vault()
    assert sorted(rel for rel in kept if rel in all_files) == sorted(kept)


# ---------------------------------------------------------------------------
# Extraction regexes are linear (5278610); oversize notes are not uploaded.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pump", ["[[" * 250000, "![" * 250000, "![](" * 125000,
                                  "![[" * 160000])
def test_body_extraction_is_linear_on_unclosed_brackets(rag, pump):
    import time
    t = time.perf_counter()
    rag.extractable_body_chars(pump)
    assert time.perf_counter() - t < 1.0


def test_body_extraction_still_strips_links_and_images(rag):
    text = ("---\nclassification: public\n---\nkeep [[Some Note|alias]] one "
            "![[pic.png]] two ![alt text](https://example.invalid/a.png) three")
    assert rag.extractable_body_chars(text) == len("keep one two three")


def test_an_oversize_note_is_excluded_not_uploaded(rag, caplog):
    import classification_tier
    vault = rag.VAULT_PATH
    _note(vault / "Notes" / "kept.md")
    big = vault / "Notes" / "huge.md"
    big.write_text("---\nclassification: public\n---\n"
                   + "word " * (classification_tier.MAX_NOTE_BYTES // 5 + 1),
                   encoding="utf-8")
    with caplog.at_level("WARNING"):
        all_files, excluded = rag.scan_vault()
    assert "Notes/kept.md" in all_files
    assert "Notes/huge.md" not in all_files
    assert excluded == {"Notes/huge.md": rag.OVERSIZE_MARKER}
    assert "Notes/huge.md is over the" in caplog.text
    assert "-byte note read cap; excluding from index" in caplog.text


# ---------------------------------------------------------------------------
# Embedding backend pre-flight: a dead Ollama must stop the run with ONE clear
# error, not 25 per-file "Cannot connect" failures.
# ---------------------------------------------------------------------------

def test_preflight_disabled_when_url_empty(rag, monkeypatch):
    monkeypatch.setattr(rag, "OLLAMA_URL", "")
    monkeypatch.setattr(rag.requests, "get", lambda *a, **k: pytest.fail("probed"))
    assert rag.ensure_embedding_backend() is True


def test_preflight_passes_when_ollama_answers(rag, monkeypatch):
    monkeypatch.setattr(rag, "OLLAMA_URL", "http://ollama.invalid")
    monkeypatch.setattr(rag.requests, "get", lambda *a, **k: FakeResponse(200))
    assert rag.ensure_embedding_backend() is True


def test_preflight_fails_with_clear_message_when_down(rag, monkeypatch, caplog):
    monkeypatch.setattr(rag, "OLLAMA_URL", "http://ollama.invalid")
    monkeypatch.setattr(rag, "OLLAMA_START_WAIT_S", 0)

    def boom(*a, **k):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(rag.requests, "get", boom)
    monkeypatch.setattr(rag.sys, "platform", "linux")  # no launch attempt
    assert rag.ensure_embedding_backend() is False
    assert "Ollama is not running at http://ollama.invalid" in caplog.text


# ---------------------------------------------------------------------------
# A run that dies before it starts must still leave a FAIL report, or the last
# PASS stays newest in Creations/ and reads as current (12/9: Key Vault refused
# the connection off VPN at 03:15).
# ---------------------------------------------------------------------------

class TestStartupFailureReport:
    def _reports(self, rag):
        return sorted((rag.VAULT_PATH / "Creations").glob("RAG-Sync-*.md"))

    def test_missing_api_key_leaves_a_fail_report(self, rag, monkeypatch) -> None:
        monkeypatch.setattr(rag, "WEBUI_API_KEY", "")
        monkeypatch.setattr(sys, "argv", ["obsidian-rag-sync.py"])
        assert rag.main() == 1
        reports = self._reports(rag)
        assert len(reports) == 1
        text = reports[0].read_text(encoding="utf-8")
        assert "sync_status: FAIL" in text
        assert "## Startup failure" in text
        assert "OPEN_WEBUI_API_KEY is not available" in text
        assert "The sync did not start" in text
        assert "## Scan" not in text  # no zero counts posing as a scan

    def test_dry_run_leaves_no_report(self, rag, monkeypatch) -> None:
        monkeypatch.setattr(rag, "WEBUI_API_KEY", "")
        monkeypatch.setattr(sys, "argv", ["obsidian-rag-sync.py", "--dry-run"])
        assert rag.main() == 1
        assert self._reports(rag) == []

    def test_missing_collection_id_leaves_a_fail_report(self, rag, monkeypatch) -> None:
        monkeypatch.setattr(rag, "COLLECTION_ID", "")
        monkeypatch.setattr(sys, "argv", ["obsidian-rag-sync.py"])
        assert rag.main() == 1
        text = self._reports(rag)[0].read_text(encoding="utf-8")
        assert "OBSIDIAN_COLLECTION_ID env var not set" in text

    def test_embedding_backend_failure_leaves_a_fail_report(self, rag, monkeypatch) -> None:
        monkeypatch.setattr(rag, "ensure_embedding_backend", lambda: False)
        monkeypatch.setattr(sys, "argv", ["obsidian-rag-sync.py"])
        assert rag.main() == 1
        text = self._reports(rag)[0].read_text(encoding="utf-8")
        assert "embedding backend (Ollama) pre-flight failed" in text
