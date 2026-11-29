# ERP Import Agent

An AI agent that takes a messy bill-of-materials (BOM) spreadsheet (Excel, or CSV as ERPs export it) and gets it safely into an ERP — and gets better at it with every import a human approves.

In manufacturing, product trees are often prepared in Excel and then keyed or pasted into the ERP by hand. Column names differ from file to file, material codes have typos or come from an old system, quantities are typed in the wrong unit, and duplicate or circular lines slip through. This project automates that path end to end while keeping a human in control of what gets written.

## What it does

```mermaid
flowchart TD
    __start__([start]) --> load
    load[load spreadsheet] --> map_columns[map columns<br/>rules, memory, LLM]
    map_columns -->|required column missing| fail
    map_columns -->|ok| validate[validate<br/>deterministic rules]
    validate -->|issues, rounds left| fix[fix<br/>memory, rules, LLM agent]
    fix --> validate
    validate -->|clean or out of rounds| summarize[summarize<br/>ERP impact, warnings]
    summarize --> review{{human review}}
    review -->|approved| commit[commit<br/>write, learn, audit]
    review -->|declined or not authorised| reject
    review -->|corrections| human_fix[apply corrections]
    human_fix --> validate
    commit --> __end__([end])
    fail --> __end__
    reject --> __end__
```

The diagram is checked against the real graph in the tests, so it cannot drift from the code.

1. **Map columns.** Known headers (English and Turkish: *Ana Ürün, Bileşen, Miktar, Birim…*) are matched by rules, then by header mappings learned from earlier approved imports. Only what is still missing goes to the LLM, which returns a typed mapping; mappings to headers that don't exist are discarded.
2. **Validate.** Deterministic checks against the ERP: missing fields, unknown material codes, non-positive quantities, unknown units, unit mismatch with the material's base unit, duplicate lines, self-reference and **cycles across the existing ERP structure**.
3. **Fix, cheapest first.**
   - **Memory:** corrections a reviewer approved before (e.g. a legacy code `ESK-0101 → MT-1001`) are replayed, as long as the target is still valid in the ERP today.
   - **Rules:** certain fixes (`MT1003 → MT-1003` when there is one clear match, `850 g → 0.85 KG`).
   - **LLM tool agent:** for the rest it can `search_materials` and `get_material` and must return fixes through a typed `submit_fixes` tool. It may only touch rows that have an open issue; anything else is refused and shown to the reviewer.
   Every fix, whatever its source, is re-validated, so an invented code can never reach the ERP.
   A fix can still point at a code that exists but is the wrong part (the compressor instead of the remote control). Validation cannot see that, so for every automatically changed code the file's own description is compared with the ERP name of the new code; if they share no word, the reviewer gets a `CHECK` warning.
4. **Human review.** The graph pauses with LangGraph `interrupt()` and shows what is ready, what was fixed (old → new, by which source and why), what is blocked, **what will change in the ERP** (new / updated with old→new values / unchanged), **which other products are affected** (where-used), whether the same file was already committed, and LLM token usage. The reviewer can approve, reject, leave rows out, or **correct values** — corrections go back through validation and the import is reviewed again.
5. **Commit.** Before writing, the current state of every line it will touch is saved. Ready lines are written in one transaction. Approved LLM and human corrections and LLM-found header mappings are stored as memory. An ERP import CSV, a JSON report and audit-log entries are written.
6. **Rollback.** A committed import can be undone: new lines are removed, updated lines get their old values back, and the corrections it taught the memory are forgotten. It is all or nothing and refuses (changing nothing) if any of those lines were modified after the import, so newer data is never overwritten.

## Design decisions

- **The LLM proposes, rules decide.** Validation is never delegated to the model. This keeps results reproducible and makes hallucinated values harmless.
- **Rules and memory first, LLM for the long tail.** Cheaper, faster and testable; the model is only called when nothing else works. Without an API key the agent still works with rules and memory.
- **Learn only from approved outcomes.** Memory is written at commit time, only for rows that actually landed in the ERP. Rule fixes are not memorised (rules re-derive them, and `G → KG` is only correct together with a quantity conversion).
- **Model routing.** Column mapping is a short classification task and goes to a fast model (`ERP_AGENT_FAST_MODEL`, default `claude-haiku-5-5`); the multi-step repair agent uses the stronger one (`ERP_AGENT_MODEL`, default `claude-sonnet-5-5`). Token usage per task is recorded in the review and report.
- **Human-in-the-loop with durable checkpoints.** State is checkpointed in SQLite, so an import can wait for approval and survive a restart.
- **Authorisation and audit.** With `ERP_APPROVERS` set, only listed reviewers may approve or correct; other attempts are refused (the API returns 403 and the import stays open) and logged. Every start, review, correction, rejection and commit is in an append-only audit log.
- **Every write is reversible.** Approval is a human judgement and mistakes are noticed later; rollback needs the same authorisation as approval and is audited.
- **Bounded autonomy.** The fix loop has a round limit and the tool loop a step limit; tool errors are returned to the model instead of crashing the import.

## Run it

```bash
pip install -r requirements.txt
python scripts/make_sample.py                     # creates data/sample_bom.xlsx
python -m erp_agent.cli data/sample_bom.xlsx      # interactive review
python -m erp_agent.cli --rollback <import_id>    # undo a committed import
export ANTHROPIC_API_KEY=...                      # optional: enables the LLM steps
```

Sample run (rules only), where the reviewer corrects row 9 and then approves:

```
Ready: 9/12 rows
  fixed  row   4 component_code: MT1003 -> MT-1003  [rules] (closest ERP code to 'MT1003' (Bakır boru 3/8"))
  fixed  row   5 quantity: 850.0 -> 0.85  [rules] (converted 850.0 G to KG)
  fixed  row   5 unit: G -> KG  [rules] (material base unit)
  BLOCK  row   8 quantity: quantity 0.0 must be > 0
  BLOCK  row   9 component_code: 'XX-9999' not found in ERP
  BLOCK  row  10 component_code: same parent/component as row 3

ERP impact: 9 new, 0 updated, 0 unchanged

[y]es / [n]o / x <rows> / c <row> <field> <value>: c 9 component_code MT-1009

Ready: 10/12 rows
  ...
  fixed  row   9 component_code: XX-9999 -> MT-1009  [human] (corrected by reviewer)

[y]es / [n]o / x <rows> / c <row> <field> <value>: y
{ "status": "committed", "rows_written": 10, "learned_corrections": 1, ... }
```

The next file that contains `XX-9999` is fixed from memory with no human or LLM involved.

### REST API

```bash
uvicorn erp_agent.api:app --reload          # or: docker build -t erp-import-agent . && docker run -p 8000:8000 erp-import-agent
curl -F file=@data/sample_bom.xlsx localhost:8000/imports           # -> import_id + review summary
curl localhost:8000/imports/<id>                                    # status / pending review
curl -X POST localhost:8000/imports/<id>/decision -H 'content-type: application/json' \
     -d '{"by": "ayse", "corrections": [{"row": 9, "field": "component_code", "new_value": "MT-1009"}]}'
curl -X POST localhost:8000/imports/<id>/decision -H 'content-type: application/json' \
     -d '{"approved": true, "by": "ayse", "exclude_rows": [7]}'
curl localhost:8000/imports/<id>/audit                              # audit trail
curl -X POST localhost:8000/imports/<id>/rollback -H 'content-type: application/json' -d '{"by": "ayse"}'
curl localhost:8000/memory/corrections                              # what the agent has learned
curl localhost:8000/bom/KL-2000/explode                             # multi-level BOM with cumulative qty
curl localhost:8000/where-used/MT-1003                              # impact analysis
```

### MCP server

`python -m erp_agent.mcp_server` exposes `search_materials`, `get_bom`, `explode_bom`, `where_used` and `check_bom_file` as MCP tools, so an assistant such as Claude Desktop or an IDE agent can query the ERP structure and check a file before importing.

### Configuration

| Variable | Meaning |
| --- | --- |
| `ANTHROPIC_API_KEY` | enables the LLM steps (optional) |
| `ERP_AGENT_MODEL` / `ERP_AGENT_FAST_MODEL` | repair-agent model / column-mapping model |
| `ERP_DB` | SQLite file standing in for the ERP |
| `ERP_AGENT_STATE` | learned memory, audit log and review checkpoints |
| `ERP_APPROVERS` | comma-separated reviewers allowed to approve or correct |
| `ERP_OUTPUT` | where CSV exports and JSON reports go |

## Evaluation

`scripts/evaluate.py` generates labelled BOM files (varying header sets, unit spellings, typos, gram/kg mix-ups, legacy codes, zero quantities, unknown codes, duplicates). Every row knows its ground truth: the exact line that should land in the ERP, or *must be blocked*. An oracle reviewer corrects what a knowledgeable person would, then approves. Two episodes run on different files with the same kinds of mistakes, sharing one memory:

```
                       episode 1   episode 2
rows                         105         110
should_write                  82          88
auto_correct                  79          88
auto_correct_rate          0.963         1.0
human_corrections              3           0
missed                         0           0
unsafe_writes                  0           0
fixes_rules                    9          10
fixes_memory                   0           2
```

`unsafe_writes` counts rows that reached the ERP with a wrong value or although they had to be blocked; CI runs the evaluation with `--assert-safe` and fails if it is ever above 0. `--llm` adds the LLM repair agent (this calls the API).

## Tests

```bash
pytest -q
```

The README diagram is checked against the real graph, CSV parsing (cp1254, semicolons, decimal comma) is tested end to end, and the agent loop is tested with a scripted fake model: tool calls, feeding tool results back, rejecting a hallucinated material code, refusing an LLM change to a row without issues, flagging a valid-but-wrong LLM code by its description, LLM column mapping with a bogus header and token accounting. Further tests cover the review pause/reject path, human corrections being re-validated and then learned and reused, rule fixes not being memorised, unauthorised reviewers, excluding rows, change preview and duplicate-file detection, where-used and BOM explosion, a pending review surviving a restart, rollback (restore, refuse on newer changes, forget learned corrections, authorisation), and the API flow with 403 and audit trail. CI runs lint (ruff), the tests, the evaluation and the Docker build on every push.

## Project layout

```
erp_agent/
  graph.py        LangGraph state machine (nodes, routing, interrupt, human fix loop, commit, learning)
  mapping.py      rule-based + LLM column mapping
  validation.py   deterministic checks incl. cycle detection
  fixer.py        memory fixes, rule fixes, tool-calling repair agent
  store.py        learned memory, audit log, durable checkpoints, commit snapshots
  rollback.py     undo a committed import
  llm.py          model routing and token accounting
  erp.py          SQLite stand-in for the ERP (incl. explosion, where-used, change preview)
  api.py          FastAPI service
  mcp_server.py   MCP tools
  cli.py
scripts/
  make_sample.py  demo spreadsheet
  evaluate.py     labelled evaluation with an oracle reviewer
tests/            pytest suite with a fake LLM
```

The ERP here is a SQLite stand-in; `MockERP` is the only class that would change to point at a real ERP API.
