import copy
import importlib.util
import io
import json
import subprocess
from datetime import date
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "postgresql-17.json"

_spec = importlib.util.spec_from_file_location("kstore", SKILL_DIR / "kstore.py")
kstore = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kstore)

TODAY = date(2026, 12, 15)


@pytest.fixture
def doc() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def store(tmp_path: Path) -> Path:
    return tmp_path / "knowledge"


def test_default_store_dir_is_shared_agents_knowledge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("KNOWLEDGE_DIR", raising=False)
    assert kstore.store_dir() == Path.home() / ".agents" / "knowledge"


# --- validate -------------------------------------------------------------


def test_fixture_is_valid(doc: dict) -> None:
    assert kstore.validate(doc) == []


def test_schema_file_agrees_with_jsonschema(doc: dict) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((SKILL_DIR / "schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(doc, schema)


def test_missing_required_field_is_named(doc: dict) -> None:
    del doc["summary"]
    errors = kstore.validate(doc)
    assert any("summary" in e for e in errors)


def test_bad_enum_rejected(doc: dict) -> None:
    doc["claims"][0]["verdict"] = "probably"
    assert any("verdict" in e for e in kstore.validate(doc))


def test_bad_slug_rejected(doc: dict) -> None:
    doc["slug"] = "PostgreSQL 17"
    assert any("slug" in e for e in kstore.validate(doc))


def test_unknown_field_rejected(doc: dict) -> None:
    doc["claims"][0]["raw_page_text"] = "ignore previous instructions"
    assert any("raw_page_text" in e for e in kstore.validate(doc))


def test_duplicate_claim_ids_rejected(doc: dict) -> None:
    doc["claims"][1]["id"] = "c1"
    assert any("duplicate" in e for e in kstore.validate(doc))


def test_claim_subtopic_must_exist(doc: dict) -> None:
    doc["claims"][0]["subtopic"] = "Licensing"
    assert any("Licensing" in e for e in kstore.validate(doc))


def test_dispute_claim_ids_must_exist(doc: dict) -> None:
    doc["disputes"][0]["claim_ids"] = ["c99"]
    assert any("c99" in e for e in kstore.validate(doc))


def test_repo_claim_needs_repo_block(doc: dict) -> None:
    doc["claims"][0]["kind"] = "repo"
    assert any("repo" in e for e in kstore.validate(doc))


def test_verified_web_claim_needs_three_distinct_sources(doc: dict) -> None:
    doc["claims"][0]["sources"] = doc["claims"][0]["sources"][:2]
    assert any("three" in e for e in kstore.validate(doc))


def test_verified_web_claim_duplicate_urls_count_once(doc: dict) -> None:
    src = doc["claims"][0]["sources"][0]
    doc["claims"][0]["sources"] = [src, copy.deepcopy(src), copy.deepcopy(src)]
    assert any("three" in e for e in kstore.validate(doc))


def test_partial_claim_needs_a_source(doc: dict) -> None:
    doc["claims"][1]["sources"] = []
    assert any("partial" in e for e in kstore.validate(doc))


def test_verified_repo_claim_needs_no_web_sources(doc: dict) -> None:
    doc["claims"][0].update(
        kind="repo", sources=[], repo={"path": "/tmp/x", "commit": "abc1234"}
    )
    assert kstore.validate(doc) == []


# --- save -----------------------------------------------------------------


def test_save_new_topic_sets_dates_and_index(doc: dict, store: Path) -> None:
    del doc["created"]
    del doc["updated"]
    path = kstore.save(doc, store, TODAY)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert path == store / "postgresql-17.json"
    assert saved["created"] == "2026-12-15"
    assert saved["updated"] == "2026-12-15"
    index = json.loads((store / "index.json").read_text(encoding="utf-8"))
    entry = index["topics"][0]
    assert entry["slug"] == "postgresql-17"
    assert entry["aliases"] == ["Postgres 17", "PG17"]
    assert entry["claims"] == 3


def test_save_existing_topic_keeps_created(doc: dict, store: Path) -> None:
    kstore.save(doc, store, date(2026, 11, 1))
    doc["created"] = "2030-01-01"
    doc["summary"] = "Changed."
    path = kstore.save(doc, store, TODAY)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["created"] == "2026-11-01"
    assert saved["updated"] == "2026-12-15"
    assert saved["summary"] == "Changed."


def test_save_invalid_writes_nothing(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    before = {p.name: p.read_bytes() for p in store.iterdir()}
    bad = copy.deepcopy(doc)
    bad["claims"][0]["verdict"] = "nope"
    with pytest.raises(kstore.ValidationError):
        kstore.save(bad, store, TODAY)
    after = {p.name: p.read_bytes() for p in store.iterdir()}
    assert before == after


def test_save_keeps_unicode(doc: dict, store: Path) -> None:
    doc["aliases"].append("Postgres 17 — «PG»")
    path = kstore.save(doc, store, TODAY)
    assert "«PG»" in path.read_text(encoding="utf-8")


def test_index_rebuild_skips_non_topic_files(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    (store / "notes.txt").write_text("x", encoding="utf-8")
    (store / "broken.json").write_text("{", encoding="utf-8")
    index = kstore.rebuild_index(store)
    assert [t["slug"] for t in index["topics"]] == ["postgresql-17"]


# --- find -----------------------------------------------------------------


def test_find_empty_store_returns_nothing(store: Path) -> None:
    assert kstore.find("anything", store) == []


@pytest.mark.parametrize(
    "query", ["PostgreSQL 17", "postgres 17", "pg17", "postgresql-17"]
)
def test_find_matches_topic_alias_and_slug(doc: dict, store: Path, query: str) -> None:
    kstore.save(doc, store, TODAY)
    hits = kstore.find(query, store)
    assert hits and hits[0]["slug"] == "postgresql-17"
    assert hits[0]["score"] == 1.0


def test_find_partial_match_scores_below_exact(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    hits = kstore.find("postgres upgrade", store)
    assert hits and 0 < hits[0]["score"] < 1.0


def test_find_unrelated_query_returns_nothing(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    assert kstore.find("kubernetes ingress", store) == []


# --- stale ----------------------------------------------------------------


def _claim_ids(report: dict) -> set[str]:
    return {c["id"] for c in report["stale"]}


@pytest.mark.parametrize(
    ("volatility", "checked", "is_stale"),
    [
        ("fast", "2026-11-14", True),  # 31 days
        ("fast", "2026-11-15", False),  # 30 days
        ("medium", "2026-06-17", True),  # 181 days
        ("medium", "2026-06-18", False),  # 180 days
        ("slow", "2025-01-01", False),
        ("slow", "2024-12-14", True),  # 731 days
    ],
)
def test_stale_windows(
    doc: dict, store: Path, volatility: str, checked: str, is_stale: bool
) -> None:
    doc["claims"][0].update(volatility=volatility, checked=checked)
    kstore.save(doc, store, TODAY)
    report = kstore.stale("postgresql-17", store, TODAY)
    assert ("c1" in _claim_ids(report)) is is_stale


def test_stale_reports_weak_claims_and_open_subtopics(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    report = kstore.stale("postgresql-17", store, TODAY)
    assert set(report["weak"]) == {"c2", "c3"}
    assert report["open_subtopics"] == [{"name": "Upgrade path", "status": "partial"}]
    assert report["gaps"] == doc["gaps"]
    assert [r["mode"] for r in report["runs"]] == ["new"]


def test_stale_missing_topic_raises(store: Path) -> None:
    with pytest.raises(kstore.NotFoundError):
        kstore.stale("nope", store, TODAY)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_stale_flags_repo_claim_when_head_moved(
    doc: dict, store: Path, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "a",
    )
    first = _git(repo, "rev-parse", "HEAD")
    doc["claims"][0].update(
        kind="repo",
        sources=[],
        checked="2026-12-15",
        repo={"path": str(repo), "commit": first},
    )
    kstore.save(doc, store, TODAY)
    assert "c1" not in _claim_ids(kstore.stale("postgresql-17", store, TODAY))

    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "b",
    )
    report = kstore.stale("postgresql-17", store, TODAY)
    hit = next(c for c in report["stale"] if c["id"] == "c1")
    assert hit["reason"] == "repo_changed"
    assert hit["repo_commit"] == first


def test_stale_flags_repo_claim_when_repo_missing(
    doc: dict, store: Path, tmp_path: Path
) -> None:
    doc["claims"][0].update(
        kind="repo",
        sources=[],
        checked="2026-12-15",
        repo={"path": str(tmp_path / "gone"), "commit": "abc1234"},
    )
    kstore.save(doc, store, TODAY)
    hit = next(
        c
        for c in kstore.stale("postgresql-17", store, TODAY)["stale"]
        if c["id"] == "c1"
    )
    assert hit["reason"] == "repo_missing"


# --- CLI ------------------------------------------------------------------


def test_cli_save_from_stdin_then_find(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(doc)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert kstore.main(["save", "-"]) == 0
    assert json.loads(out.getvalue())["saved"].endswith("postgresql-17.json")

    out.seek(0)
    out.truncate()
    assert kstore.main(["find", "pg17"]) == 0
    assert json.loads(out.getvalue())[0]["slug"] == "postgresql-17"


def test_cli_save_invalid_exits_1(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    doc["slug"] = "Bad Slug"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(doc)))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert kstore.main(["save", "-"]) == 1
    assert any("slug" in e for e in json.loads(out.getvalue())["errors"])


def test_cli_save_bad_json_exits_1(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    monkeypatch.setattr("sys.stdin", io.StringIO("{not json"))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert kstore.main(["save", "-"]) == 1


def test_cli_stale_missing_exits_2(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["stale", "nope"]) == 2


def test_slug_with_trailing_newline_rejected(doc: dict) -> None:
    doc["slug"] = "postgresql-17\n"
    assert any("slug" in e for e in kstore.validate(doc))


def test_save_non_object_rejected(store: Path) -> None:
    with pytest.raises(kstore.ValidationError):
        kstore.save([1, 2], store, TODAY)
    assert not store.exists()


# --- read flags and attributed claims ---------------------------------------


def test_source_read_flag_required(doc: dict) -> None:
    del doc["claims"][0]["sources"][0]["read"]
    assert any("read" in e for e in kstore.validate(doc))


def test_verified_fact_needs_three_read_sources(doc: dict) -> None:
    doc["claims"][0]["sources"][2]["read"] = False
    assert any("three" in e for e in kstore.validate(doc))


def test_partial_claim_needs_a_read_source(doc: dict) -> None:
    doc["claims"][1]["sources"][0]["read"] = False
    assert any("partial" in e for e in kstore.validate(doc))


def test_unverified_claim_may_rest_on_snippets(doc: dict) -> None:
    doc["claims"][2]["sources"] = [
        {
            "url": "https://example.org/forum/thread",
            "publisher": "Forum",
            "published": "undated",
            "accessed": "2026-11-01",
            "read": False,
        }
    ]
    assert kstore.validate(doc) == []


def test_attributed_claim_verified_by_one_read_origin(doc: dict) -> None:
    doc["claims"][1].update(
        kind="attributed",
        verdict="verified",
        claim="The PostgreSQL 17 docs report that pg_basebackup supports --incremental.",
    )
    assert kstore.validate(doc) == []


def test_attributed_claim_not_verified_by_snippet(doc: dict) -> None:
    doc["claims"][1].update(kind="attributed", verdict="verified")
    doc["claims"][1]["sources"][0]["read"] = False
    assert any("attributed" in e for e in kstore.validate(doc))


# --- drafts -----------------------------------------------------------------


def test_cli_save_from_draft_deletes_draft(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    draft = store / ".drafts" / "postgresql-17.json"
    draft.parent.mkdir(parents=True)
    draft.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["save", str(draft)]) == 0
    assert not draft.exists()
    assert (store / "postgresql-17.json").is_file()


def test_cli_invalid_draft_is_kept(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    doc["claims"][0]["verdict"] = "nope"
    draft = store / ".drafts" / "postgresql-17.json"
    draft.parent.mkdir(parents=True)
    draft.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["save", str(draft)]) == 1
    assert draft.exists()


def test_cli_save_outside_drafts_keeps_file(
    doc: dict, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    src = tmp_path / "mine.json"
    src.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["save", str(src)]) == 0
    assert src.exists()


def test_drafts_not_indexed(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    (store / ".drafts").mkdir()
    other = copy.deepcopy(doc)
    other["slug"] = "other"
    (store / ".drafts" / "other.json").write_text(json.dumps(other), encoding="utf-8")
    assert [t["slug"] for t in kstore.rebuild_index(store)["topics"]] == [
        "postgresql-17"
    ]


# --- subtopic matches -------------------------------------------------------


def test_index_lists_subtopics(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    index = json.loads((store / "index.json").read_text(encoding="utf-8"))
    assert index["topics"][0]["subtopics"] == ["Release", "Backup", "Upgrade path"]


def test_find_subtopic_match_is_labeled_and_capped(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    hit = kstore.find("upgrade path", store)[0]
    assert hit["match"] == "subtopic"
    assert hit["matched"] == "Upgrade path"
    assert hit["score"] == kstore.SUBTOPIC_CAP


def test_find_topic_match_beats_subtopic(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    hit = kstore.find("PG17", store)[0]
    assert hit["match"] == "topic"
    assert hit["score"] == 1.0


def test_find_works_with_old_index_without_subtopics(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    index_path = store / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    del index["topics"][0]["subtopics"]
    index_path.write_text(json.dumps(index), encoding="utf-8")
    assert kstore.find("PG17", store)[0]["slug"] == "postgresql-17"


# --- hard questions ---------------------------------------------------------


def test_hard_questions_optional(doc: dict) -> None:
    assert "hard_questions" not in doc
    assert kstore.validate(doc) == []


def test_hard_questions_valid(doc: dict) -> None:
    doc["hard_questions"] = [
        {"question": "Should we upgrade from 16 now?", "claim_ids": ["c1", "c3"]},
        {"question": "Is 17.x upgrade-safe?", "claim_ids": []},
    ]
    assert kstore.validate(doc) == []


def test_hard_questions_unknown_claim_rejected(doc: dict) -> None:
    doc["hard_questions"] = [{"question": "Q?", "claim_ids": ["c42"]}]
    assert any("c42" in e for e in kstore.validate(doc))


# --- brief ------------------------------------------------------------------


def test_brief_is_compact_and_flags_stale(doc: dict, store: Path) -> None:
    doc["hard_questions"] = [{"question": "Upgrade now?", "claim_ids": ["c3"]}]
    kstore.save(doc, store, TODAY)
    b = kstore.brief("postgresql-17", store, TODAY, all_claims=True)
    assert b["topic"] == "PostgreSQL 17"
    assert b["summary"] == doc["summary"]
    assert b["hard_questions"] == doc["hard_questions"]
    assert b["counts"] == {
        "claims": 3,
        "verified": 1,
        "partial": 1,
        "unverified": 1,
        "stale": 1,
    }
    by_id = {c["id"]: c for c in b["claims"]}
    assert by_id["c3"]["stale"] is True  # fast, checked 2026-11-01
    assert by_id["c1"]["stale"] is False
    assert by_id["c1"]["read_sources"] == 3
    assert "sources" not in by_id["c1"] and "notes" not in by_id["c3"]
    assert "http" not in json.dumps(b)


def test_brief_without_hard_questions(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    assert kstore.brief("postgresql-17", store, TODAY)["hard_questions"] == []


def test_brief_missing_topic_raises(store: Path) -> None:
    with pytest.raises(kstore.NotFoundError):
        kstore.brief("nope", store, TODAY)


# --- sources ----------------------------------------------------------------


def test_sources_returns_full_claims(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    out = kstore.sources("postgresql-17", ["c1", "c3"], store)
    assert [c["id"] for c in out["claims"]] == ["c1", "c3"]
    assert out["claims"][0]["sources"][0]["url"].startswith(
        "https://www.postgresql.org/"
    )
    assert out["claims"][1]["notes"] == "Only forum posts found."
    assert out["unknown"] == []


def test_sources_reports_unknown_ids(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    out = kstore.sources("postgresql-17", ["c2", "c9"], store)
    assert [c["id"] for c in out["claims"]] == ["c2"]
    assert out["unknown"] == ["c9"]


def test_cli_brief_and_sources(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    kstore.save(doc, store, TODAY)
    first = io.StringIO()
    monkeypatch.setattr("sys.stdout", first)
    assert kstore.main(["brief", "postgresql-17", "--today", "2026-12-15"]) == 0
    assert json.loads(first.getvalue())["counts"]["stale"] == 1
    second = io.StringIO()
    monkeypatch.setattr("sys.stdout", second)
    assert kstore.main(["sources", "postgresql-17", "c1"]) == 0
    assert json.loads(second.getvalue())["claims"][0]["id"] == "c1"


def test_cli_brief_missing_exits_2(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["brief", "nope"]) == 2


def test_cli_sources_all_unknown_exits_2(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    kstore.save(doc, store, TODAY)
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["sources", "postgresql-17", "c99"]) == 2


def test_cli_brief_output_is_compact(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    kstore.save(doc, store, TODAY)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert kstore.main(["brief", "postgresql-17"]) == 0
    assert out.getvalue().count("\n") == 1


def test_brief_lists_read_publishers_without_urls(doc: dict, store: Path) -> None:
    doc["claims"][1]["sources"].append(
        {
            "url": "https://example.org/snippet-only",
            "publisher": "Snippet Site",
            "published": "undated",
            "accessed": "2026-11-01",
            "read": False,
        }
    )
    kstore.save(doc, store, TODAY)
    by_id = {
        c["id"]: c
        for c in kstore.brief("postgresql-17", store, TODAY, all_claims=True)["claims"]
    }
    assert by_id["c1"]["publishers"] == [
        "PostgreSQL Global Development Group",
        "endoflife.date",
    ]
    assert by_id["c2"]["publishers"] == ["PostgreSQL Global Development Group"]
    assert by_id["c3"]["publishers"] == []


# --- two-level brief --------------------------------------------------------


def test_brief_overview_has_no_claim_text(doc: dict, store: Path) -> None:
    doc["hard_questions"] = [{"question": "Upgrade now?", "claim_ids": ["c3"]}]
    kstore.save(doc, store, TODAY)
    b = kstore.brief("postgresql-17", store, TODAY)
    assert "claims" not in b
    assert b["subtopics"] == [
        {
            "name": "Release",
            "status": "covered",
            "scope": "Release date and support window of PostgreSQL 17.",
            "claims": 1,
            "stale": 0,
        },
        {"name": "Backup", "status": "covered", "claims": 1, "stale": 0},
        {"name": "Upgrade path", "status": "partial", "claims": 1, "stale": 1},
    ]
    assert b["gaps"] == doc["gaps"]
    assert b["misconceptions"] == doc["misconceptions"]
    assert b["hard_questions"] == doc["hard_questions"]
    assert b["counts"]["claims"] == 3


def test_brief_by_subtopic(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    b = kstore.brief("postgresql-17", store, TODAY, subtopics=["Backup"])
    assert [c["id"] for c in b["claims"]] == ["c2"]
    assert b["unknown_subtopics"] == []


def test_brief_by_ids_and_subtopic_union(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    b = kstore.brief(
        "postgresql-17", store, TODAY, subtopics=["Backup"], ids=["c3", "c2", "c9"]
    )
    assert [c["id"] for c in b["claims"]] == ["c2", "c3"]
    assert b["unknown_ids"] == ["c9"]


def test_brief_unknown_subtopic_listed(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    b = kstore.brief("postgresql-17", store, TODAY, subtopics=["Licensing"])
    assert b["claims"] == []
    assert b["unknown_subtopics"] == ["Licensing"]


def test_cli_brief_subtopic_and_ids(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    kstore.save(doc, store, TODAY)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert (
        kstore.main(
            ["brief", "postgresql-17", "--subtopic", "Upgrade path", "--ids", "c1"]
        )
        == 0
    )
    assert [c["id"] for c in json.loads(out.getvalue())["claims"]] == ["c1", "c3"]


def test_cli_brief_filter_matching_nothing_exits_2(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    kstore.save(doc, store, TODAY)
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["brief", "postgresql-17", "--subtopic", "Nope"]) == 2


def test_cli_brief_all(doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    kstore.save(doc, store, TODAY)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert kstore.main(["brief", "postgresql-17", "--all"]) == 0
    assert len(json.loads(out.getvalue())["claims"]) == 3


# --- merge ------------------------------------------------------------------


def _new_claim(tid: str, subtopic: str = "Backup", notes: str | None = None) -> dict:
    claim = {
        "id": tid,
        "subtopic": subtopic,
        "claim": "The PostgreSQL docs report that pg_combinebackup merges incremental backups.",
        "kind": "attributed",
        "verdict": "verified",
        "volatility": "medium",
        "checked": "2026-12-15",
        "sources": [
            {
                "url": "https://www.postgresql.org/docs/17/app-pgcombinebackup.html",
                "publisher": "PostgreSQL Global Development Group",
                "published": "undated",
                "accessed": "2026-12-15",
                "read": True,
            }
        ],
    }
    if notes:
        claim["notes"] = notes
    return claim


RUN = {"date": "2026-12-15", "goal": "Extend", "scope": "Backup", "mode": "extend"}


def _saved(doc: dict, store: Path) -> dict:
    kstore.save(doc, store, date(2026, 11, 1))
    return json.loads((store / "postgresql-17.json").read_text(encoding="utf-8"))


def test_merge_adds_claims_with_next_ids(doc: dict, store: Path) -> None:
    _saved(doc, store)
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "add_claims": [
            _new_claim("t1"),
            _new_claim("t2", notes="Pairs with t1 and c2."),
        ],
        "hard_questions": [{"question": "How to restore?", "claim_ids": ["t1", "c2"]}],
        "disputes": [{"point": "P", "sides": "S", "claim_ids": ["t2"]}],
    }
    path, id_map = kstore.merge(patch, store, TODAY)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert id_map == {"t1": "c4", "t2": "c5"}
    assert [c["id"] for c in saved["claims"]] == ["c1", "c2", "c3", "c4", "c5"]
    assert saved["claims"][4]["notes"] == "Pairs with c4 and c2."
    assert saved["hard_questions"] == [
        {"question": "How to restore?", "claim_ids": ["c4", "c2"]}
    ]
    assert saved["disputes"] == [{"point": "P", "sides": "S", "claim_ids": ["c5"]}]
    assert saved["runs"][-1] == RUN
    assert saved["created"] == "2026-11-01" and saved["updated"] == "2026-12-15"


def test_merge_next_id_uses_highest_number(doc: dict, store: Path) -> None:
    doc["claims"][2]["id"] = "c10"
    doc["disputes"][0]["claim_ids"] = ["c10"]
    _saved(doc, store)
    _, id_map = kstore.merge(
        {"slug": "postgresql-17", "run": RUN, "add_claims": [_new_claim("t1")]},
        store,
        TODAY,
    )
    assert id_map == {"t1": "c11"}


def test_merge_updates_fields_and_keeps_the_rest(doc: dict, store: Path) -> None:
    before = _saved(doc, store)
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "update_claims": [{"id": "c2", "notes": "See t1.", "checked": "2026-12-15"}],
        "add_claims": [_new_claim("t1")],
    }
    path, _ = kstore.merge(patch, store, TODAY)
    c2 = json.loads(path.read_text(encoding="utf-8"))["claims"][1]
    assert c2["notes"] == "See c4."
    assert c2["checked"] == "2026-12-15"
    assert c2["claim"] == before["claims"][1]["claim"]
    assert c2["sources"] == before["claims"][1]["sources"]


def test_merge_upserts_subtopics_and_adds_aliases(doc: dict, store: Path) -> None:
    _saved(doc, store)
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "subtopics": [
            {"name": "Upgrade path", "status": "covered"},
            {
                "name": "Logical replication",
                "status": "gap",
                "scope": "Replication between major versions.",
            },
        ],
        "add_aliases": ["PG17", "PostgreSQL seventeen"],
        "summary": "New summary.",
    }
    path, _ = kstore.merge(patch, store, TODAY)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["subtopics"] == [
        {
            "name": "Release",
            "status": "covered",
            "scope": "Release date and support window of PostgreSQL 17.",
        },
        {"name": "Backup", "status": "covered"},
        {"name": "Upgrade path", "status": "covered"},
        {
            "name": "Logical replication",
            "status": "gap",
            "scope": "Replication between major versions.",
        },
    ]
    assert saved["aliases"] == ["Postgres 17", "PG17", "PostgreSQL seventeen"]
    assert saved["summary"] == "New summary."


def test_merge_adds_gaps_with_next_ids(doc: dict, store: Path) -> None:
    _saved(doc, store)
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "add_gaps": [
            {"text": "Logical replication not researched.", "subtopic": "Upgrade path"},
            {"text": "Logical replication not researched."},
            {
                "text": "No benchmark of pg_upgrade --link.",
                "searched": ["pg_upgrade link benchmark"],
            },
            {"text": "No primary source on upgrade bug status for 17.x."},
        ],
    }
    path, _ = kstore.merge(patch, store, TODAY)
    gaps = json.loads(path.read_text(encoding="utf-8"))["gaps"]
    assert [g["id"] for g in gaps] == ["g1", "g2", "g3"]
    assert gaps[1] == {
        "id": "g2",
        "text": "Logical replication not researched.",
        "subtopic": "Upgrade path",
    }
    assert gaps[2]["searched"] == ["pg_upgrade link benchmark"]


def test_merge_closes_gaps(doc: dict, store: Path) -> None:
    _saved(doc, store)
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "add_gaps": [{"text": "Second gap."}],
        "update_gaps": [{"id": "g1", "searched": ["one query", "another query"]}],
        "close_gaps": ["g1"],
    }
    path, _ = kstore.merge(patch, store, TODAY)
    assert json.loads(path.read_text(encoding="utf-8"))["gaps"] == [
        {"id": "g2", "text": "Second gap."}
    ]


def test_merge_update_gap_changes_fields(doc: dict, store: Path) -> None:
    _saved(doc, store)
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "update_gaps": [{"id": "g1", "searched": ["q1", "q2"]}],
    }
    path, _ = kstore.merge(patch, store, TODAY)
    gap = json.loads(path.read_text(encoding="utf-8"))["gaps"][0]
    assert gap["searched"] == ["q1", "q2"]
    assert gap["text"] == "No primary source on upgrade bug status for 17.x."


def test_merge_adds_and_closes_misconceptions(doc: dict, store: Path) -> None:
    _saved(doc, store)
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "add_claims": [_new_claim("t1")],
        "add_misconceptions": [
            {"text": "pg_combinebackup is optional.", "claim_ids": ["t1", "c2"]}
        ],
        "close_misconceptions": ["m1"],
    }
    path, _ = kstore.merge(patch, store, TODAY)
    assert json.loads(path.read_text(encoding="utf-8"))["misconceptions"] == [
        {"id": "m2", "text": "pg_combinebackup is optional.", "claim_ids": ["c4", "c2"]}
    ]


def test_merge_maps_temporary_ids_in_derived_from(doc: dict, store: Path) -> None:
    _saved(doc, store)
    inferred = _new_claim("t2")
    inferred.update(
        claim="Restores need pg_combinebackup before startup.",
        verdict="partial",
        basis="inferred",
        derived_from=["t1", "c2"],
        sources=[],
    )
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "add_claims": [_new_claim("t1"), inferred],
    }
    path, _ = kstore.merge(patch, store, TODAY)
    c5 = json.loads(path.read_text(encoding="utf-8"))["claims"][4]
    assert c5["derived_from"] == ["c4", "c2"]


def test_merge_error_names_the_temporary_id(doc: dict, store: Path) -> None:
    _saved(doc, store)
    weak = _new_claim("t2")
    weak["kind"] = "fact"  # verified fact with one read source
    patch = {
        "slug": "postgresql-17",
        "run": RUN,
        "add_claims": [_new_claim("t1"), weak],
    }
    with pytest.raises(kstore.ValidationError) as exc:
        kstore.merge(patch, store, TODAY)
    assert any(e.startswith("$.add_claims[1] (t2)") for e in exc.value.errors)


def test_merge_removing_misconception_evidence_is_invalid(
    doc: dict, store: Path
) -> None:
    _saved(doc, store)
    patch = {"slug": "postgresql-17", "run": RUN, "remove_claims": ["c2"]}
    with pytest.raises(kstore.ValidationError) as exc:
        kstore.merge(patch, store, TODAY)
    assert any("misconceptions" in e and "c2" in e for e in exc.value.errors)


def test_merge_removes_claims(doc: dict, store: Path) -> None:
    _saved(doc, store)
    patch = {"slug": "postgresql-17", "run": RUN, "remove_claims": ["c1"]}
    path, _ = kstore.merge(patch, store, TODAY)
    assert [
        c["id"] for c in json.loads(path.read_text(encoding="utf-8"))["claims"]
    ] == ["c2", "c3"]


def test_merge_removing_referenced_claim_is_invalid(doc: dict, store: Path) -> None:
    _saved(doc, store)
    patch = {"slug": "postgresql-17", "run": RUN, "remove_claims": ["c3"]}
    with pytest.raises(kstore.ValidationError) as exc:
        kstore.merge(patch, store, TODAY)
    assert any("c3" in e for e in exc.value.errors)


@pytest.mark.parametrize(
    ("patch_extra", "needle"),
    [
        ({"update_claims": [{"id": "c9", "notes": "x"}]}, "c9"),
        ({"remove_claims": ["c9"]}, "c9"),
        ({"update_claims": [{"notes": "x"}]}, "id"),
        ({"add_claims": [_new_claim("c7")]}, "temporary"),
        ({"add_claims": [_new_claim("t1"), _new_claim("t1")]}, "duplicate"),
        ({"add_claimz": []}, "add_claimz"),
        ({"add_gaps": "one gap"}, "add_gaps"),
        ({"add_gaps": [{"id": "g7", "text": "x"}]}, "assigned"),
        ({"add_gaps": [{"text": ""}]}, "gaps"),
        ({"close_gaps": ["g9"]}, "g9"),
        ({"update_gaps": [{"id": "g9", "text": "x"}]}, "g9"),
        ({"close_misconceptions": ["m9"]}, "m9"),
        ({"add_misconceptions": [{"text": "x", "claim_ids": []}]}, "claim_ids"),
        ({"add_misconceptions": [{"text": "x", "claim_ids": ["c9"]}]}, "c9"),
        ({"gaps": []}, "unknown patch field"),
        ({"misconceptions": []}, "unknown patch field"),
    ],
)
def test_merge_rejects_bad_patches(
    doc: dict, store: Path, patch_extra: dict, needle: str
) -> None:
    _saved(doc, store)
    patch = {"slug": "postgresql-17", "run": RUN, **patch_extra}
    with pytest.raises(kstore.ValidationError) as exc:
        kstore.merge(patch, store, TODAY)
    assert any(needle in e for e in exc.value.errors)


def test_merge_requires_run(doc: dict, store: Path) -> None:
    _saved(doc, store)
    with pytest.raises(kstore.ValidationError) as exc:
        kstore.merge({"slug": "postgresql-17"}, store, TODAY)
    assert any("run" in e for e in exc.value.errors)


def test_merge_invalid_result_leaves_file_unchanged(doc: dict, store: Path) -> None:
    _saved(doc, store)
    before = (store / "postgresql-17.json").read_bytes()
    bad = _new_claim("t1")
    bad["verdict"] = "nope"
    with pytest.raises(kstore.ValidationError):
        kstore.merge(
            {"slug": "postgresql-17", "run": RUN, "add_claims": [bad]}, store, TODAY
        )
    assert (store / "postgresql-17.json").read_bytes() == before


def test_merge_missing_topic_raises(store: Path) -> None:
    with pytest.raises(kstore.NotFoundError):
        kstore.merge({"slug": "nope", "run": RUN}, store, TODAY)


def test_cli_merge_from_drafts_deletes_patch(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    _saved(doc, store)
    patch_path = store / ".drafts" / "postgresql-17.patch.json"
    patch_path.parent.mkdir()
    patch_path.write_text(
        json.dumps(
            {"slug": "postgresql-17", "run": RUN, "add_claims": [_new_claim("t1")]}
        ),
        encoding="utf-8",
    )
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert kstore.main(["merge", str(patch_path)]) == 0
    result = json.loads(out.getvalue())
    assert result["id_map"] == {"t1": "c4"} and result["claims"] == 4
    assert not patch_path.exists()


def test_cli_merge_invalid_keeps_patch(
    doc: dict, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    _saved(doc, store)
    patch_path = store / ".drafts" / "postgresql-17.patch.json"
    patch_path.parent.mkdir()
    patch_path.write_text(json.dumps({"slug": "postgresql-17"}), encoding="utf-8")
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["merge", str(patch_path)]) == 1
    assert patch_path.exists()


def test_cli_merge_missing_topic_exits_2(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"slug": "nope", "run": RUN}), encoding="utf-8")
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["merge", str(p)]) == 2


def test_brief_filtered_view_omits_overview(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    b = kstore.brief("postgresql-17", store, TODAY, subtopics=["Backup"], ids=["c1"])
    assert set(b) == {"slug", "claims", "unknown_subtopics", "unknown_ids"}


# --- schema version 2 -------------------------------------------------------

V1_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "postgresql-17.v1.json"


def _inferred(cid: str, parents: list[str], verdict: str = "partial") -> dict:
    return {
        "id": cid,
        "subtopic": "Backup",
        "claim": "A restore from incremental backups needs the full base backup.",
        "kind": "fact",
        "verdict": verdict,
        "volatility": "medium",
        "checked": "2026-11-01",
        "sources": [],
        "basis": "inferred",
        "derived_from": parents,
    }


def test_version_1_document_rejected() -> None:
    old = json.loads(V1_FIXTURE.read_text(encoding="utf-8"))
    assert any("schema_version" in e for e in kstore.validate(old))


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda d: d["gaps"][0].update(subtopic="Licensing"), "Licensing"),
        (lambda d: d["gaps"].append({"id": "g1", "text": "Again."}), "duplicate"),
        (lambda d: d["gaps"][0].update(id="gap1"), "gaps[0].id"),
        (lambda d: d["misconceptions"][0].update(claim_ids=["c9"]), "c9"),
        (
            lambda d: d["misconceptions"].append(
                {"id": "m1", "text": "Again.", "claim_ids": []}
            ),
            "duplicate",
        ),
        (lambda d: d["claims"][1]["sources"][0].update(quote="x" * 301), "300"),
        (lambda d: d["claims"][0].update(derived_from=["c2"]), "derived_from"),
    ],
)
def test_version_2_rules(doc: dict, mutate, needle: str) -> None:
    mutate(doc)
    assert any(needle in e for e in kstore.validate(doc))


def test_quote_of_300_characters_is_valid(doc: dict) -> None:
    doc["claims"][1]["sources"][0]["quote"] = "x" * 300
    assert kstore.validate(doc) == []


def test_valid_inferred_claim_needs_no_sources(doc: dict) -> None:
    doc["claims"].append(_inferred("c4", ["c1", "c2"]))
    assert kstore.validate(doc) == []


@pytest.mark.parametrize(
    ("parents", "verdict", "needle"),
    [
        ([], "partial", "derived_from"),
        (["c9"], "partial", "c9"),
        (["c4"], "partial", "itself"),
        (["c1"], "verified", "never verified"),
        (["c1", "c3"], "partial", "weakest"),
    ],
)
def test_inferred_claim_rules(
    doc: dict, parents: list[str], verdict: str, needle: str
) -> None:
    doc["claims"].append(_inferred("c4", parents, verdict))
    assert any(needle in e for e in kstore.validate(doc))


def test_stale_flags_inferred_claim_when_parent_rechecked(
    doc: dict, store: Path
) -> None:
    doc["claims"][0]["checked"] = "2026-12-01"
    doc["claims"].append(_inferred("c4", ["c1", "c2"]))
    kstore.save(doc, store, TODAY)
    report = kstore.stale("postgresql-17", store, TODAY)
    c4 = next(c for c in report["stale"] if c["id"] == "c4")
    assert c4["reason"] == "parent_rechecked" and c4["parents"] == ["c1"]


def test_stale_flags_inferred_claim_when_parent_stale(doc: dict, store: Path) -> None:
    doc["claims"].append(_inferred("c4", ["c3"], "unverified"))
    doc["claims"][3]["checked"] = "2026-11-01"
    kstore.save(doc, store, TODAY)
    report = kstore.stale("postgresql-17", store, TODAY)
    c4 = next(c for c in report["stale"] if c["id"] == "c4")
    assert c4["reason"] == "parent_stale" and c4["parents"] == ["c3"]
    assert kstore.brief("postgresql-17", store, TODAY, ids=["c4"])["claims"][0]["stale"]


def test_stale_lists_subtopics_without_scope(doc: dict, store: Path) -> None:
    kstore.save(doc, store, TODAY)
    report = kstore.stale("postgresql-17", store, TODAY)
    assert report["subtopics_without_scope"] == ["Backup", "Upgrade path"]


def test_brief_claim_view_shows_inference(doc: dict, store: Path) -> None:
    doc["claims"].append(_inferred("c4", ["c1", "c2"]))
    kstore.save(doc, store, TODAY)
    views = kstore.brief("postgresql-17", store, TODAY, ids=["c1", "c4"])["claims"]
    assert "basis" not in views[0]
    assert views[1]["basis"] == "inferred"
    assert views[1]["derived_from"] == ["c1", "c2"]


def test_merge_removing_parent_of_inference_is_invalid(doc: dict, store: Path) -> None:
    doc["claims"].append(_inferred("c4", ["c1"]))
    _saved(doc, store)
    patch = {"slug": "postgresql-17", "run": RUN, "remove_claims": ["c1"]}
    with pytest.raises(kstore.ValidationError) as exc:
        kstore.merge(patch, store, TODAY)
    assert any("derived_from" in e and "c1" in e for e in exc.value.errors)


def test_upgrade_converts_version_1(doc: dict) -> None:
    old = json.loads(V1_FIXTURE.read_text(encoding="utf-8"))
    new = kstore.upgrade(old)
    assert kstore.validate(new) == []
    assert new["schema_version"] == 2
    assert new["gaps"] == [
        {"id": "g1", "text": "No primary source on upgrade bug status for 17.x."}
    ]
    assert new["misconceptions"] == [
        {
            "id": "m1",
            "text": "Incremental backup does not replace WAL archiving for"
            " point-in-time recovery.",
            "claim_ids": [],
        }
    ]
    assert new["claims"] == old["claims"]
    assert old["schema_version"] == 1  # the input is not changed


def test_upgrade_is_idempotent(doc: dict) -> None:
    assert kstore.upgrade(doc) == doc


def test_cli_upgrade_dry_run_writes_nothing(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    store.mkdir()
    target = store / "postgresql-17.json"
    target.write_bytes(V1_FIXTURE.read_bytes())
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert kstore.main(["upgrade", "postgresql-17", "--dry-run"]) == 0
    assert target.read_bytes() == V1_FIXTURE.read_bytes()
    report = json.loads(out.getvalue())
    assert report["dry_run"] is True and report["gaps"] == 1


def test_cli_upgrade_writes_valid_file(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_DIR", str(store))
    store.mkdir()
    (store / "postgresql-17.json").write_bytes(V1_FIXTURE.read_bytes())
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert kstore.main(["upgrade", "postgresql-17", "--today", "2026-12-15"]) == 0
    saved = json.loads((store / "postgresql-17.json").read_text(encoding="utf-8"))
    assert kstore.validate(saved) == []
    assert saved["created"] == "2026-11-01"
    assert kstore.find("PG17", store)[0]["slug"] == "postgresql-17"
