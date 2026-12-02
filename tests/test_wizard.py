"""The guided setup, driven by scripted answers against the mock FOLIO."""
import pytest
import yaml
from sitekit import FOLIO_TEST_PASSWORD

from folio_exchange.cli import main
from folio_exchange.wizard import ScriptedPrompter, run_wizard


def answers_until_delivery(url, date_format=None):
    return [url, "diku", "fx_reader",           # FOLIO connection (password from FOLIO_PASSWORD)
            None, None,                         # recipe (the only one), feed name (default chq)
            ["ONLINE"], [],                     # locations and statuses to leave out
            True, "Legacy circ count", "Legacy created date", "",   # legacy note types
            date_format,                        # how their dates are written (blank: no pattern needed)
            True]                               # preview


def test_wizard_sets_up_a_working_feed(tmp_path, folio, monkeypatch):
    monkeypatch.setenv("FOLIO_PASSWORD", FOLIO_TEST_PASSWORD)
    root = tmp_path / "site"
    drop = tmp_path / "drop"
    p = ScriptedPrompter(answers_until_delivery(folio.url) + ["local", str(drop), None, "none"])
    assert run_wizard(root, p) == 0, "\n".join(p.transcript)
    site = yaml.safe_load((root / "site.yaml").read_text(encoding="utf-8"))
    feed = yaml.safe_load((root / "feeds" / "chq.yaml").read_text(encoding="utf-8"))
    assert site["folio"] == {"base_url": folio.url, "tenant": "diku", "username": "fx_reader",
                            "secret": "env:FOLIO_PASSWORD"}   # no keyring here: it says where the password is
    assert feed["uses"] == "chq-academic@^1.0" and feed["enabled"] is True
    assert feed["filters"] == {"exclude_location_codes": ["ONLINE"]}
    assert feed["legacy"] == {"circ_count_note_type": "Legacy circ count",
                              "created_date_note_type": "Legacy created date"}
    assert feed["delivery"] == {"transport": "local", "directory": str(drop)}
    assert feed["schedule"] == "weekly"
    text = "\n".join(p.transcript)
    assert "Preview:" in text and "release chq" in text
    assert "password:" not in (root / "site.yaml").read_text(encoding="utf-8").lower()
    assert main(["-s", str(root), "run", "chq"]) == 2                # first delivery held
    assert main(["-s", str(root), "release", "chq", "--yes"]) == 0
    assert any(drop.iterdir())


def test_init_takes_the_date_pattern_of_migrated_notes(tmp_path, folio, monkeypatch):
    """Notes like "Migrated 2020-07-07" need a pattern: init refuses one that can't read dates, saves a good one,
    offers it again when run again, and clears it on "none"."""
    monkeypatch.setenv("FOLIO_PASSWORD", FOLIO_TEST_PASSWORD)
    tail = ["local", str(tmp_path / "drop"), None, "none"]
    bad = tmp_path / "bad"
    with pytest.raises(AssertionError, match="'Migrated' has no day or month or year; use a pattern such as"):
        run_wizard(bad, ScriptedPrompter(answers_until_delivery(folio.url, "Migrated") + tail))
    assert "legacy" not in yaml.safe_load((bad / "feeds" / "chq.yaml").read_text(encoding="utf-8"))

    root = tmp_path / "site"
    p = ScriptedPrompter(answers_until_delivery(folio.url, " Migrated %Y-%m-%d ") + tail)
    assert run_wizard(root, p) == 0, "\n".join(p.transcript)
    assert "? Date pattern for those notes (blank if none is needed)" in p.transcript
    assert any('"Migrated 2020-07-07", give one: Migrated %Y-%m-%d' in line for line in p.transcript)
    feed_file = root / "feeds" / "chq.yaml"
    assert yaml.safe_load(feed_file.read_text(encoding="utf-8"))["legacy"] == {
        "circ_count_note_type": "Legacy circ count", "created_date_note_type": "Legacy created date",
        "date_format": "Migrated %Y-%m-%d"}

    def rerun(pattern):   # connection, recipe, name, filters, "migrated?" and note types kept; no preview
        p = ScriptedPrompter([False, None, None, None, None, None, None, None, None, pattern, False,
                              None, None, None, "none"])
        assert run_wizard(root, p) == 0, "\n".join(p.transcript)
        return p, yaml.safe_load(feed_file.read_text(encoding="utf-8"))["legacy"]

    p, legacy = rerun(None)
    assert "? Date pattern for those notes (none to clear it)" in p.transcript
    assert legacy["date_format"] == "Migrated %Y-%m-%d"
    p, legacy = rerun("none")
    assert legacy == {"circ_count_note_type": "Legacy circ count", "created_date_note_type": "Legacy created date"}


def test_init_asks_for_a_date_pattern_only_for_date_notes(tmp_path, folio, monkeypatch):
    monkeypatch.setenv("FOLIO_PASSWORD", FOLIO_TEST_PASSWORD)
    root = tmp_path / "site"
    answers = answers_until_delivery(folio.url)
    at = answers.index("Legacy created date")
    answers[at:at + 3] = ["", ""]                         # only the loan count: no dates to read, no pattern asked
    p = ScriptedPrompter(answers + ["local", str(tmp_path / "drop"), None, "none"])
    assert run_wizard(root, p) == 0, "\n".join(p.transcript)
    assert not any("Date pattern" in line for line in p.transcript)
    feed = yaml.safe_load((root / "feeds" / "chq.yaml").read_text(encoding="utf-8"))
    assert feed["legacy"] == {"circ_count_note_type": "Legacy circ count"}


def test_wizard_saves_progress_and_stops_on_a_host_key_mismatch(tmp_path, folio, monkeypatch):
    monkeypatch.setenv("FOLIO_PASSWORD", FOLIO_TEST_PASSWORD)
    root = tmp_path / "site"
    p = ScriptedPrompter(answers_until_delivery(folio.url)[:-1] + [False, "sftp", "sftp.vendor.example", "22",
                                                                    "library", ".", "no"])
    code = run_wizard(root, p, read_host_key=lambda host, port: "SHA256:" + "k" * 43)
    assert code == 1
    feed = yaml.safe_load((root / "feeds" / "chq.yaml").read_text(encoding="utf-8"))
    assert feed["enabled"] is False and feed["delivery"]["transport"] == "none"
    assert "host_key_fingerprint" not in feed["delivery"]
    assert "wrong server" in "\n".join(p.transcript)


def test_wizard_stops_before_saving_on_a_bad_login(tmp_path, folio, monkeypatch):
    monkeypatch.setenv("FOLIO_PASSWORD", "wrong")
    p = ScriptedPrompter([folio.url, "diku", "fx_reader"])
    assert run_wizard(tmp_path / "site", p) == 1
    assert not (tmp_path / "site" / "site.yaml").exists()
    assert "Could not log in" in "\n".join(p.transcript)
