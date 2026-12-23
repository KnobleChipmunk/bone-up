# bone-up

Two agent skills that separate researching a topic from discussing it.

- `bone-up` researches a topic online, audits every claim, and writes the result to a shared JSON knowledge store.
- `brief` loads that topic into a fresh session so you can talk through it using the stored claims, verdicts, and gaps.

```
 session 1: bone-up <topic>                   session 2: brief <slug>
 +--------------------------+                 +---------------------------+
 | check the store first    |                 | load the overview         |
 | research with subagents  |  <slug>.json    | load claims as needed     |
 | audit every claim        | --------------> | answer with claim ids     |
 | save (new) or merge      | ~/.agents/      | look up one missing fact  |
 +--------------------------+  knowledge/     | save findings with merge  |
                                              +---------------------------+
```

## Why two skills

Research sessions quickly fill your context with search results and page text, and talking through the topic in that same session makes you pay for all of it on every turn. Splitting the work avoids that waste. The research session saves only audited claims, so the discussion can start in a fresh session with a compact overview (a few thousand tokens) and pull in specific claims only when a question needs them.

The store carries over between sessions and across any agent harness that reads from `~/.agents/knowledge/`. Run `bone-up` on the same topic again later and it checks what you already have, researching only what is missing or out of date.

## Requirements

- An agent harness that supports agent skills (`SKILL.md`), with web search and full-page web fetch available (native fetch, a fetch MCP server, a browser tool, or shell HTTP fetch).
- Python 3.10 or later (the helper uses only the standard library).

## Install

Both skills look for their helper at `~/.agents/skills/bone-up/kstore.py`, so install them under `~/.agents/skills/`:

```sh
git clone https://github.com/KnobleChipmunk/bone-up.git
cp -r bone-up/skills/bone-up bone-up/skills/brief ~/.agents/skills/
```

If you want to pull updates with `git pull`, symlink the directories instead of copying them:

```sh
ln -s "$PWD/bone-up/skills/bone-up" ~/.agents/skills/bone-up
ln -s "$PWD/bone-up/skills/brief" ~/.agents/skills/brief
```

If your agent discovers personal skills from another directory, symlink `bone-up` and `brief` there too while keeping `~/.agents/skills/bone-up` in place so the helper path resolves.

## Use

Ask your agent to research a topic (or invoke `/bone-up` in harnesses that expose skills as slash commands):

```
bone up on postgresql 17 upgrade path
```

It only asks a few questions if your answers would change the research, then runs through to the end and prints a five-line handoff. Open a fresh session and load the saved topic with `brief` (or `/brief <slug>`):

```
brief me on postgresql-17
```

`brief` starts with the topic's status and five hard questions. From there, ask whatever you want. When you're done, tell it to save what came up, and any new facts it looked up or gaps it spotted go back into the store.

To expand a topic later, name it and give it a goal:

```
bone up on postgresql-17: extend with logical replication between major versions
```

## The knowledge store

Topics live in `~/.agents/knowledge/` by default, or in whatever folder `$KNOWLEDGE_DIR` points to (see `.env.example`). Inside you'll find one JSON file per topic, an `index.json`, and a `.drafts/` folder for files waiting to be saved. The files follow version 2 of the schema in `skills/bone-up/schema.json`.

Each topic file holds:

| Field | What it is |
|---|---|
| `summary` | The core model of the topic in a few sentences. |
| `subtopics` | Name, status (`covered`, `partial`, `gap`) and a one-line scope. |
| `claims` | Audited claims, each with a kind, verdict, volatility, check date and sources. |
| `hard_questions` | Five questions the user is likely to ask, with the claims that answer them. |
| `disputes` | Points where credible sources disagree. |
| `misconceptions` | Common wrong beliefs, with the claims that show they are wrong. |
| `gaps` | What is still unknown, with the searches that already failed. |
| `runs` | Each research or discussion session: date, goal, scope and mode. |

### Audit rules the helper enforces

- A source only counts if the page was actually opened (`read: true`). Search snippets don't count as support.
- A `verified` claim about the world needs three distinct read sources, while an attributed `verified` claim ("AWS documents that ...") only needs its one original source read. A `partial` claim needs at least one read source.
- Inferred claims (`basis: "inferred"`) list their supporting claims in `derived_from`. They can never be `verified`, and their verdict can't be stronger than their weakest parent.
- Every claim has a volatility window (`fast` is 30 days, `medium` is 180 days, `slow` is 730 days) and goes stale once that time passes. Inferred claims also become stale whenever a parent is re-checked or goes stale.
- References must resolve, so a claim still used by a hard question, dispute, misconception, or inference can't be removed.

### Helper commands

Run the helper with `python3 -I ~/.agents/skills/bone-up/kstore.py <command>`; every command prints JSON.

| Command | What it does |
|---|---|
| `find <query>` | Topics that match, scored. A subtopic match means overlap, not the same topic. |
| `stale <slug>` | Stale claims, weak claims, open subtopics, subtopics with no scope, gaps and runs. |
| `brief <slug>` | The overview, with no claim text. Add `--subtopic <name>` or `--ids <id...>` for claims. |
| `sources <slug> <id...>` | Full claims with URLs, quotes and notes. |
| `merge <patch>` | Apply a patch: new claims with temporary ids, updates, removals, gaps. |
| `save <file>` | Validate and save a whole topic file. |
| `upgrade <slug>` | Convert a version 1 file to version 2. `--dry-run` writes nothing. |
| `reindex`, `path` | Rebuild `index.json`; print the store folder. |

If validation fails, `save` and `merge` leave the store untouched and keep the draft or patch around so you can fix it.

## Development

```sh
cd skills/bone-up
python3 -m pytest -q tests
ruff check . && ruff format --check .
```

If `jsonschema` is installed, the test suite uses it to check `schema.json` against the JSON Schema standard; otherwise that check is skipped.

## License

MIT. See `LICENSE`.
