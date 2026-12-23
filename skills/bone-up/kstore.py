"""Knowledge store helper for the bone-up skill.

Commands (all print JSON to stdout):
  find <query...>         topics in the store that match the query
  stale <slug>            claims past their re-check date, weak claims, open subtopics
  brief <slug>            overview for discussion: summary, subtopics with counts,
                          hard questions, disputes, gaps; no claim text
    --subtopic NAME       only that subtopic's claims (repeatable)
    --ids ID...           only these claims (combines with --subtopic)
    --all                 the overview plus every claim
  merge <patch>           apply a patch (new claims with temporary ids t1, t2...,
                          field updates, removals) to a stored topic and save it;
                          a patch in <store>/.drafts/ is deleted after a good merge
  sources <slug> <id...>  full claims with sources and notes
  save <file|->           validate a topic document and write it to the store;
                          a file in <store>/.drafts/ is deleted after a good save
  upgrade <slug>          convert a schema version 1 topic file to version 2
    --dry-run             report what would change; write nothing
  reindex                 rebuild index.json from the topic files
  path                    print the store folder

Store folder: $KNOWLEDGE_DIR, else ~/.agents/knowledge.
Exit codes: 0 ok, 1 invalid input, 2 topic (or every claim id) not found.
Standard library only, so it runs under `python3 -I`.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

logger = logging.getLogger("kstore")

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.json"
INDEX_NAME = "index.json"
RECHECK_DAYS = {"fast": 30, "medium": 180, "slow": 730}
VERIFIED_MIN_SOURCES = 3
SUBTOPIC_CAP = 0.8
DRAFTS_DIR = ".drafts"


class ValidationError(Exception):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


class NotFoundError(Exception):
    pass


def store_dir() -> Path:
    return Path(
        os.environ.get("KNOWLEDGE_DIR") or Path.home() / ".agents" / "knowledge"
    )


# --- validation -----------------------------------------------------------

_TYPES: dict[str, Any] = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, _TYPES[expected])


def _check(value: Any, schema: dict, path: str, errors: list[str]) -> None:
    """Check the JSON Schema subset that schema.json uses."""
    expected = schema.get("type")
    if expected and not _type_ok(value, expected):
        errors.append(f"{path}: expected {expected}")
        return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path}: must not be empty")
        if len(value) > schema.get("maxLength", len(value)):
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        # Python's $ also matches before a final newline; none of our patterns allow one.
        if "pattern" in schema and (
            not re.search(schema["pattern"], value) or value.endswith("\n")
        ):
            errors.append(f"{path}: {value!r} does not match {schema['pattern']}")
    elif isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}.{key}: missing required field")
        for key, item in value.items():
            if key in props:
                _check(item, props[key], f"{path}.{key}", errors)
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}.{key}: unknown field")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path}: needs at least {schema['minItems']} item(s)")
        if "items" in schema:
            for i, item in enumerate(value):
                _check(item, schema["items"], f"{path}[{i}]", errors)


def _check_rules(doc: dict, errors: list[str]) -> None:
    """Cross-field rules the schema cannot express."""
    subtopics = {s["name"] for s in doc["subtopics"]}
    seen: set[str] = set()
    for i, claim in enumerate(doc["claims"]):
        where = f"$.claims[{i}]"
        if claim["id"] in seen:
            errors.append(f"{where}.id: duplicate claim id {claim['id']!r}")
        seen.add(claim["id"])
        if claim["subtopic"] not in subtopics:
            errors.append(
                f"{where}.subtopic: {claim['subtopic']!r} is not in subtopics"
            )
        if claim.get("basis") == "inferred":
            continue  # checked against its parents below
        if "derived_from" in claim:
            errors.append(f"{where}.derived_from: only inferred claims have one")
        if claim["kind"] == "repo":
            if "repo" not in claim:
                errors.append(f"{where}: kind 'repo' needs a repo block")
            continue
        # Only pages actually opened count; a search snippet supports nothing.
        read = {s["url"].lower().rstrip("/") for s in claim["sources"] if s["read"]}
        if claim["verdict"] == "verified":
            if claim["kind"] == "attributed" and not read:
                errors.append(
                    f"{where}: verified attributed claims need their source read"
                )
            elif claim["kind"] != "attributed" and len(read) < VERIFIED_MIN_SOURCES:
                errors.append(
                    f"{where}: verified web claims need three or more distinct"
                    " sources that were read"
                )
        if claim["verdict"] == "partial" and not read:
            errors.append(f"{where}: partial claims need at least one source read")
    _check_inferences(doc, errors)
    for i, question in enumerate(doc.get("hard_questions", [])):
        for cid in question["claim_ids"]:
            if cid not in seen:
                errors.append(
                    f"$.hard_questions[{i}].claim_ids: unknown claim id {cid!r}"
                )
    for i, dispute in enumerate(doc["disputes"]):
        for cid in dispute.get("claim_ids", []):
            if cid not in seen:
                errors.append(f"$.disputes[{i}].claim_ids: unknown claim id {cid!r}")
    _check_ids(doc["gaps"], "gaps", errors)
    for i, gap in enumerate(doc["gaps"]):
        if "subtopic" in gap and gap["subtopic"] not in subtopics:
            errors.append(
                f"$.gaps[{i}].subtopic: {gap['subtopic']!r} is not in subtopics"
            )
    _check_ids(doc["misconceptions"], "misconceptions", errors)
    for i, item in enumerate(doc["misconceptions"]):
        for cid in item["claim_ids"]:
            if cid not in seen:
                errors.append(
                    f"$.misconceptions[{i}].claim_ids: unknown claim id {cid!r}"
                )


VERDICT_RANK = {"unverified": 0, "partial": 1, "verified": 2}


def _check_inferences(doc: dict, errors: list[str]) -> None:
    """An inference rests on its parent claims, not on sources of its own."""
    verdicts = {c["id"]: c["verdict"] for c in doc["claims"]}
    for i, claim in enumerate(doc["claims"]):
        if claim.get("basis") != "inferred":
            continue
        where = f"$.claims[{i}]"
        parents = claim.get("derived_from", [])
        if not parents:
            errors.append(f"{where}.derived_from: an inferred claim needs its parents")
        known = []
        for pid in parents:
            if pid == claim["id"]:
                errors.append(f"{where}.derived_from: a claim cannot rest on itself")
            elif pid not in verdicts:
                errors.append(f"{where}.derived_from: unknown claim id {pid!r}")
            else:
                known.append(pid)
        if claim["verdict"] == "verified":
            errors.append(f"{where}: an inferred claim is never verified; use partial")
        elif known:
            weakest = min(known, key=lambda pid: VERDICT_RANK[verdicts[pid]])
            if VERDICT_RANK[claim["verdict"]] > VERDICT_RANK[verdicts[weakest]]:
                errors.append(
                    f"{where}: verdict {claim['verdict']!r} is stronger than its"
                    f" weakest parent ({weakest} is {verdicts[weakest]!r})"
                )


def _check_ids(items: list[dict], field: str, errors: list[str]) -> None:
    seen: set[str] = set()
    for i, item in enumerate(items):
        if item["id"] in seen:
            errors.append(f"$.{field}[{i}].id: duplicate id {item['id']!r}")
        seen.add(item["id"])


def validate(doc: Any, schema: dict | None = None) -> list[str]:
    schema = schema or json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors: list[str] = []
    _check(doc, schema, "$", errors)
    if not errors:
        _check_rules(doc, errors)
    return errors


# --- store ----------------------------------------------------------------


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, suffix=".tmp", delete=False, encoding="utf-8"
    ) as tmp:
        tmp.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp.name, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _build_index(store: Path) -> dict:
    topics = []
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    for path in sorted(store.glob("*.json")) if store.is_dir() else []:
        if path.name == INDEX_NAME:
            continue
        try:
            doc = _read_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("skipping %s: %s", path.name, exc)
            continue
        if validate(doc, schema) or doc["slug"] != path.stem:
            logger.warning("skipping %s: not a valid topic file", path.name)
            continue
        topics.append(
            {
                "slug": doc["slug"],
                "topic": doc["topic"],
                "aliases": doc["aliases"],
                "updated": doc["updated"],
                "subtopics": [s["name"] for s in doc["subtopics"]],
                "claims": len(doc["claims"]),
                "file": path.name,
            }
        )
    return {"schema_version": 1, "topics": topics}


def rebuild_index(store: Path) -> dict:
    index = _build_index(store)
    _write_atomic(store / INDEX_NAME, index)
    return index


def _load_index(store: Path) -> dict:
    path = store / INDEX_NAME
    if path.is_file():
        try:
            return _read_json(path)
        except json.JSONDecodeError:
            logger.warning("index.json is broken; scanning topic files")
    return _build_index(store)


def save(doc: dict, store: Path, today: date) -> Path:
    if not isinstance(doc, dict):
        raise ValidationError(["$: expected object"])
    doc = copy.deepcopy(doc)
    doc.setdefault("schema_version", 2)
    slug = doc.get("slug")
    target: Path | None = None
    created = doc.get("created") or today.isoformat()
    if isinstance(slug, str) and re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", slug):
        target = store / f"{slug}.json"
        if target.is_file():
            try:
                created = _read_json(target).get("created", created)
            except json.JSONDecodeError:
                logger.warning(
                    "existing %s is broken; it will be replaced", target.name
                )
    doc["created"] = created
    doc["updated"] = today.isoformat()
    errors = validate(doc)
    if errors:
        raise ValidationError(errors)
    if target is None:
        raise ValidationError([f"$.slug: {slug!r} is not a valid slug"])
    _write_atomic(target, doc)
    rebuild_index(store)
    return target


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _similarity(q: set[str], c: set[str]) -> float:
    if not c:
        return 0.0
    return 1.0 if c == q else len(q & c) / len(q | c)


def find(query: str, store: Path, limit: int = 5) -> list[dict]:
    q = _tokens(query)
    if not q:
        return []
    hits = []
    for entry in _load_index(store).get("topics", []):
        best, match, matched = 0.0, "topic", entry["topic"]
        for cand in [
            entry["slug"].replace("-", " "),
            entry["topic"],
            *entry["aliases"],
        ]:
            score = _similarity(q, _tokens(cand))
            if score > best:
                best, matched = score, cand
        # A subtopic match means overlap, not the same topic: cap it below 1.0.
        for cand in entry.get("subtopics", []):
            score = round(_similarity(q, _tokens(cand)) * SUBTOPIC_CAP, 2)
            if score > best:
                best, match, matched = score, "subtopic", cand
        if best > 0:
            hits.append(
                {
                    **entry,
                    "file": str(store / entry["file"]),
                    "score": round(best, 2),
                    "match": match,
                    "matched": matched,
                }
            )
    hits.sort(key=lambda h: h["score"], reverse=True)
    return hits[:limit]


def _repo_head(path: str) -> str | None:
    if not Path(path).is_dir():
        return None
    result = subprocess.run(
        ["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _load_topic(slug: str, store: Path) -> tuple[Path, dict]:
    path = store / f"{slug}.json"
    if not path.is_file():
        raise NotFoundError(f"no topic file {path}")
    return path, _read_json(path)


def _stale_reason(claim: dict, today: date) -> dict | None:
    """Why a claim needs a re-check, or None if it is current."""
    if claim["kind"] == "repo":
        repo = claim["repo"]
        head = _repo_head(repo["path"])
        if head is None:
            return {"reason": "repo_missing", "repo_path": repo["path"]}
        if not head.startswith(repo["commit"]):
            return {
                "reason": "repo_changed",
                "repo_path": repo["path"],
                "repo_commit": repo["commit"],
                "repo_head": head,
                "files": repo.get("files", []),
            }
        return None
    age = (today - date.fromisoformat(claim["checked"])).days
    window = RECHECK_DAYS[claim["volatility"]]
    if age > window:
        return {"reason": "age", "age_days": age, "window_days": window}
    return None


def _stale_map(doc: dict, today: date) -> dict[str, dict]:
    """Stale reasons by claim id. An inference goes stale with its parents."""
    by_id = {c["id"]: c for c in doc["claims"]}
    result = {}
    for claim in doc["claims"]:
        reason = _stale_reason(claim, today)
        if reason:
            result[claim["id"]] = reason
    changed = True
    while changed:  # repeat so a chain of inferences settles
        changed = False
        for claim in doc["claims"]:
            if claim["id"] in result or claim.get("basis") != "inferred":
                continue
            parents = [p for p in claim.get("derived_from", []) if p in by_id]
            stale_parents = [p for p in parents if p in result]
            newer = [p for p in parents if by_id[p]["checked"] > claim["checked"]]
            if stale_parents:
                result[claim["id"]] = {
                    "reason": "parent_stale",
                    "parents": stale_parents,
                }
                changed = True
            elif newer:
                result[claim["id"]] = {"reason": "parent_rechecked", "parents": newer}
                changed = True
    return result


def stale(slug: str, store: Path, today: date) -> dict:
    path, doc = _load_topic(slug, store)
    reasons = _stale_map(doc, today)
    stale_claims = []
    for claim in doc["claims"]:
        reason = reasons.get(claim["id"])
        if reason:
            base = {
                k: claim[k]
                for k in ("id", "subtopic", "claim", "volatility", "checked")
            }
            stale_claims.append({**base, **reason})
    return {
        "slug": doc["slug"],
        "topic": doc["topic"],
        "file": str(path),
        "updated": doc["updated"],
        "today": today.isoformat(),
        "total_claims": len(doc["claims"]),
        "stale": stale_claims,
        "weak": [c["id"] for c in doc["claims"] if c["verdict"] != "verified"],
        "open_subtopics": [s for s in doc["subtopics"] if s["status"] != "covered"],
        "subtopics_without_scope": [
            s["name"] for s in doc["subtopics"] if "scope" not in s
        ],
        "gaps": doc["gaps"],
        "runs": doc["runs"],
    }


def _claim_view(c: dict, is_stale: bool) -> dict:
    keys = ("id", "subtopic", "claim", "kind", "verdict", "volatility", "checked")
    view = {k: c[k] for k in keys}
    if c.get("basis") == "inferred":
        view.update(basis="inferred", derived_from=c["derived_from"])
    return {
        **view,
        "read_sources": sum(s["read"] for s in c["sources"]),
        "publishers": list(
            dict.fromkeys(s["publisher"] for s in c["sources"] if s["read"])
        ),
        "stale": is_stale,
    }


def brief(
    slug: str,
    store: Path,
    today: date,
    *,
    subtopics: list[str] | None = None,
    ids: list[str] | None = None,
    all_claims: bool = False,
) -> dict:
    """Compact view for a discussion session: no URLs, notes or repo blocks.

    With no filter it is an overview without claim text. With subtopics or ids
    it returns only those claims. With all_claims it is the overview plus every
    claim.
    """
    path, doc = _load_topic(slug, store)
    reasons = _stale_map(doc, today)
    views = [_claim_view(c, c["id"] in reasons) for c in doc["claims"]]
    counts = {"claims": len(views)}
    for verdict in ("verified", "partial", "unverified"):
        counts[verdict] = sum(v["verdict"] == verdict for v in views)
    counts["stale"] = sum(v["stale"] for v in views)
    subtopic_rows = [
        {
            "name": st["name"],
            "status": st["status"],
            **({"scope": st["scope"]} if "scope" in st else {}),
            "claims": sum(v["subtopic"] == st["name"] for v in views),
            "stale": sum(v["subtopic"] == st["name"] and v["stale"] for v in views),
        }
        for st in doc["subtopics"]
    ]
    result = {
        "slug": doc["slug"],
        "topic": doc["topic"],
        "file": str(path),
        "updated": doc["updated"],
        "today": today.isoformat(),
        "runs": doc["runs"],
        "counts": counts,
        "summary": doc["summary"],
        "subtopics": subtopic_rows,
        "hard_questions": doc.get("hard_questions", []),
    }
    if all_claims or subtopics is not None or ids is not None:
        want_sub = set(subtopics or [])
        want_ids = set(ids or [])
        result["claims"] = [
            v
            for v in views
            if all_claims or v["subtopic"] in want_sub or v["id"] in want_ids
        ]
        names = {st["name"] for st in doc["subtopics"]}
        known_ids = {v["id"] for v in views}
        result["unknown_subtopics"] = [x for x in subtopics or [] if x not in names]
        result["unknown_ids"] = [x for x in ids or [] if x not in known_ids]
        if not all_claims:
            # A follow-up request: the caller already has the overview.
            keep = ("slug", "claims", "unknown_subtopics", "unknown_ids")
            return {k: result[k] for k in keep}
    result.update(
        disputes=doc["disputes"],
        misconceptions=doc["misconceptions"],
        gaps=doc["gaps"],
    )
    return result


PATCH_KEYS = {
    "slug",
    "run",
    "add_claims",
    "update_claims",
    "remove_claims",
    "subtopics",
    "add_aliases",
    "add_gaps",
    "update_gaps",
    "close_gaps",
    "add_misconceptions",
    "close_misconceptions",
    "summary",
    "hard_questions",
    "disputes",
}
LIST_PATCH_KEYS = PATCH_KEYS - {"slug", "run", "summary"}
TEMP_ID = re.compile(r"t[0-9]+")


def merge(patch: Any, store: Path, today: date) -> tuple[Path, dict[str, str]]:
    """Apply a patch to a stored topic and save it. Returns the path and the
    map from temporary claim ids (t1, t2...) to the final ids."""
    if not isinstance(patch, dict):
        raise ValidationError(["$: expected object"])
    errors = [f"$.{k}: unknown patch field" for k in patch if k not in PATCH_KEYS]
    errors += [
        f"$.{k}: expected array"
        for k in LIST_PATCH_KEYS
        if k in patch and not isinstance(patch[k], list)
    ]
    if not isinstance(patch.get("slug"), str):
        errors.append("$.slug: missing or not a string")
    if errors:
        raise ValidationError(errors)
    _, stored = _load_topic(patch["slug"], store)
    doc = copy.deepcopy(stored)
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    if "run" not in patch:
        errors.append("$.run: missing required field")
    else:
        _check(patch["run"], schema["properties"]["runs"]["items"], "$.run", errors)

    by_id = {c["id"]: c for c in doc["claims"]}
    numbers = [int(i[1:]) for i in by_id if i[1:].isdigit()]
    next_n = max(numbers, default=0) + 1
    id_map: dict[str, str] = {}
    for i, claim in enumerate(patch.get("add_claims", [])):
        tid = claim.get("id") if isinstance(claim, dict) else None
        if not isinstance(tid, str) or not TEMP_ID.fullmatch(tid):
            errors.append(
                f"$.add_claims[{i}].id: {tid!r} must be a temporary id like t1"
            )
        elif tid in id_map:
            errors.append(f"$.add_claims[{i}].id: duplicate temporary id {tid!r}")
        else:
            id_map[tid] = f"c{next_n}"
            next_n += 1
    for i, upd in enumerate(patch.get("update_claims", [])):
        if not isinstance(upd, dict) or "id" not in upd:
            errors.append(f"$.update_claims[{i}]: missing id")
        elif upd["id"] not in by_id:
            errors.append(f"$.update_claims[{i}].id: unknown claim id {upd['id']!r}")
    for i, cid in enumerate(patch.get("remove_claims", [])):
        if cid not in by_id:
            errors.append(f"$.remove_claims[{i}]: unknown claim id {cid!r}")
    _check_list_patch(patch, doc, errors)
    if errors:
        raise ValidationError(errors)

    def rewrite(text: str) -> str:
        return re.sub(
            r"\bt[0-9]+\b", lambda m: id_map.get(m.group(0), m.group(0)), text
        )

    def map_ids(items: list[dict]) -> list[dict]:
        return [
            {**item, "claim_ids": [id_map.get(x, x) for x in item.get("claim_ids", [])]}
            if "claim_ids" in item
            else item
            for item in items
        ]

    def map_parents(claim: dict) -> None:
        if isinstance(claim.get("derived_from"), list):
            claim["derived_from"] = [id_map.get(x, x) for x in claim["derived_from"]]

    for upd in patch.get("update_claims", []):
        claim = by_id[upd["id"]]
        claim.update({k: v for k, v in upd.items() if k != "id"})
        if isinstance(claim.get("notes"), str):
            claim["notes"] = rewrite(claim["notes"])
        map_parents(claim)
    removed = set(patch.get("remove_claims", []))
    doc["claims"] = [c for c in doc["claims"] if c["id"] not in removed]
    first_new = len(doc["claims"])
    for claim in patch.get("add_claims", []):
        new = copy.deepcopy(claim)
        new["id"] = id_map[claim["id"]]
        if isinstance(new.get("notes"), str):
            new["notes"] = rewrite(new["notes"])
        map_parents(new)
        doc["claims"].append(new)
    for st in patch.get("subtopics", []):
        match = next((x for x in doc["subtopics"] if x["name"] == st.get("name")), None)
        if match is None:
            doc["subtopics"].append(st)
        else:
            match.update(st)
    for alias in patch.get("add_aliases", []):
        if alias not in doc["aliases"]:
            doc["aliases"].append(alias)
    if "summary" in patch:
        doc["summary"] = patch["summary"]
    for upd in patch.get("update_gaps", []):
        next(g for g in doc["gaps"] if g["id"] == upd["id"]).update(upd)
    for field, prefix in (("gaps", "g"), ("misconceptions", "m")):
        # Number from the stored ids, before any close, like claim ids.
        next_n = max((int(x["id"][1:]) for x in doc[field]), default=0) + 1
        closed = set(patch.get(f"close_{field}", []))
        doc[field] = [x for x in doc[field] if x["id"] not in closed]
        texts = {x["text"] for x in doc[field]}
        for item in patch.get(f"add_{field}", []):
            if item.get("text") in texts:
                continue
            new = {"id": f"{prefix}{next_n}", **copy.deepcopy(item)}
            if isinstance(new.get("claim_ids"), list):
                new["claim_ids"] = [id_map.get(x, x) for x in new["claim_ids"]]
            doc[field].append(new)
            texts.add(item.get("text"))
            next_n += 1
    for key in ("hard_questions", "disputes"):
        if key in patch:
            doc[key] = map_ids(patch[key])
    doc["runs"].append(patch["run"])
    temp_ids = [c["id"] for c in patch.get("add_claims", [])]

    def name_new_claim(error: str) -> str:
        # Point at the patch entry the agent wrote, not the merged position.
        m = re.match(r"\$\.claims\[(\d+)\]", error)
        if m and int(m.group(1)) >= first_new:
            k = int(m.group(1)) - first_new
            return f"$.add_claims[{k}] ({temp_ids[k]})" + error[m.end() :]
        return error

    try:
        return save(doc, store, today), id_map
    except ValidationError as exc:
        raise ValidationError([name_new_claim(e) for e in exc.errors]) from None


def _check_list_patch(patch: dict, doc: dict, errors: list[str]) -> None:
    """Patch checks for gaps and misconceptions, which merge numbers itself."""
    known = {
        "gaps": {g["id"] for g in doc["gaps"]},
        "misconceptions": {m["id"] for m in doc["misconceptions"]},
    }
    for field, ids in known.items():
        for i, item in enumerate(patch.get(f"add_{field}", [])):
            if not isinstance(item, dict):
                errors.append(f"$.add_{field}[{i}]: expected an object with text")
            elif "id" in item:
                errors.append(
                    f"$.add_{field}[{i}].id: ids are assigned by merge; leave it out"
                )
            elif field == "misconceptions" and not item.get("claim_ids"):
                errors.append(
                    f"$.add_{field}[{i}].claim_ids: name at least one claim"
                    " that shows the belief is wrong"
                )
        for i, xid in enumerate(patch.get(f"close_{field}", [])):
            if xid not in ids:
                errors.append(f"$.close_{field}[{i}]: unknown id {xid!r}")
    for i, upd in enumerate(patch.get("update_gaps", [])):
        gid = upd.get("id") if isinstance(upd, dict) else None
        if gid not in known["gaps"]:
            errors.append(f"$.update_gaps[{i}].id: unknown gap id {gid!r}")


def upgrade(doc: dict) -> dict:
    """Convert a version 1 topic document to version 2. Version 2 passes through."""
    if doc.get("schema_version") == 2:
        return doc
    new = copy.deepcopy(doc)
    new["schema_version"] = 2
    new["gaps"] = [
        {"id": f"g{i}", "text": text} for i, text in enumerate(doc["gaps"], 1)
    ]
    # Old misconceptions never named their evidence; only new ones must.
    new["misconceptions"] = [
        {"id": f"m{i}", "text": text, "claim_ids": []}
        for i, text in enumerate(doc["misconceptions"], 1)
    ]
    return new


def sources(slug: str, claim_ids: list[str], store: Path) -> dict:
    _, doc = _load_topic(slug, store)
    by_id = {c["id"]: c for c in doc["claims"]}
    return {
        "slug": doc["slug"],
        "claims": [by_id[i] for i in claim_ids if i in by_id],
        "unknown": [i for i in claim_ids if i not in by_id],
    }


# --- CLI ------------------------------------------------------------------


def _emit(data: Any, compact: bool = False) -> None:
    if compact:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(data, indent=2, ensure_ascii=False)
    sys.stdout.write(text + "\n")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="kstore: %(message)s")
    parser = argparse.ArgumentParser(
        prog="kstore",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_find = sub.add_parser("find")
    p_find.add_argument("query", nargs="+")
    p_stale = sub.add_parser("stale")
    p_stale.add_argument("slug")
    p_stale.add_argument("--today", type=date.fromisoformat, default=date.today())
    p_save = sub.add_parser("save")
    p_save.add_argument("source", help="topic JSON file, or - for stdin")
    p_save.add_argument("--today", type=date.fromisoformat, default=date.today())
    p_brief = sub.add_parser("brief")
    p_brief.add_argument("slug")
    p_brief.add_argument("--today", type=date.fromisoformat, default=date.today())
    p_brief.add_argument("--subtopic", action="append", dest="subtopics")
    p_brief.add_argument("--ids", nargs="+")
    p_brief.add_argument("--all", action="store_true", dest="all_claims")
    p_merge = sub.add_parser("merge")
    p_merge.add_argument("source", help="patch JSON file")
    p_merge.add_argument("--today", type=date.fromisoformat, default=date.today())
    p_sources = sub.add_parser("sources")
    p_sources.add_argument("slug")
    p_sources.add_argument("claim_ids", nargs="+")
    p_upgrade = sub.add_parser("upgrade")
    p_upgrade.add_argument("slug")
    p_upgrade.add_argument("--dry-run", action="store_true")
    p_upgrade.add_argument("--today", type=date.fromisoformat, default=date.today())
    sub.add_parser("reindex")
    sub.add_parser("path")
    args = parser.parse_args(argv)
    store = store_dir()

    match args.cmd:
        case "find":
            _emit(find(" ".join(args.query), store))
        case "stale":
            try:
                _emit(stale(args.slug, store, args.today))
            except NotFoundError as exc:
                _emit({"error": str(exc)})
                return 2
        case "save":
            try:
                raw = (
                    sys.stdin.read()
                    if args.source == "-"
                    else Path(args.source).read_text(encoding="utf-8")
                )
                doc = json.loads(raw)
            except (OSError, json.JSONDecodeError) as exc:
                _emit({"errors": [f"cannot read topic JSON: {exc}"]})
                return 1
            try:
                path = save(doc, store, args.today)
            except ValidationError as exc:
                _emit({"errors": exc.errors})
                return 1
            if args.source != "-":
                src = Path(args.source).resolve()
                if src.parent == (store / DRAFTS_DIR).resolve():
                    src.unlink()
            _emit(
                {"saved": str(path), "slug": doc["slug"], "claims": len(doc["claims"])}
            )
        case "brief":
            try:
                result = brief(
                    args.slug,
                    store,
                    args.today,
                    subtopics=args.subtopics,
                    ids=args.ids,
                    all_claims=args.all_claims,
                )
            except NotFoundError as exc:
                _emit({"error": str(exc)})
                return 2
            _emit(result, compact=True)
            if "claims" in result and not result["claims"]:
                return 2
        case "merge":
            try:
                patch = json.loads(Path(args.source).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                _emit({"errors": [f"cannot read patch JSON: {exc}"]})
                return 1
            try:
                path, id_map = merge(patch, store, args.today)
            except NotFoundError as exc:
                _emit({"error": str(exc)})
                return 2
            except ValidationError as exc:
                _emit({"errors": exc.errors})
                return 1
            src = Path(args.source).resolve()
            if src.parent == (store / DRAFTS_DIR).resolve():
                src.unlink()
            saved = _read_json(path)
            _emit(
                {
                    "saved": str(path),
                    "slug": saved["slug"],
                    "claims": len(saved["claims"]),
                    "id_map": id_map,
                }
            )
        case "sources":
            try:
                result = sources(args.slug, args.claim_ids, store)
            except NotFoundError as exc:
                _emit({"error": str(exc)})
                return 2
            _emit(result)
            if not result["claims"]:
                return 2
        case "upgrade":
            try:
                _, old = _load_topic(args.slug, store)
            except NotFoundError as exc:
                _emit({"error": str(exc)})
                return 2
            new = upgrade(old)
            report = {
                "slug": args.slug,
                "dry_run": args.dry_run,
                "from_version": old.get("schema_version"),
                "gaps": len(new["gaps"]),
                "misconceptions": len(new["misconceptions"]),
                "claims": len(new["claims"]),
                "errors": validate(new),
            }
            if report["errors"]:
                _emit(report)
                return 1
            if not args.dry_run:
                report["saved"] = str(save(new, store, args.today))
            _emit(report)
        case "reindex":
            _emit(rebuild_index(store))
        case "path":
            _emit({"store": str(store)})
    return 0


if __name__ == "__main__":
    sys.exit(main())
