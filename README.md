# lamellar-pack-duet

Two machines, one job. A lamellar plate that lets a second machine (another GPU, another model) check or share the work.

- **debate**: while this machine works on the task, the second machine answers the same task on its own. At delivery the two final answers are compared (numbers from the `ANSWER:` line automatically; anything else is judged by this machine's model). If they differ, each side sees the other's answer and revises, at most `max_rounds` (default 2) rounds. If they still differ after the last round there is no winner: the answer is marked "no consensus" and both answers are listed for a human to decide (duet_log final_from = none).
  - Same background on both sides: the peer gets the earlier turns of this conversation (user turns in full, this machine's earlier answers trimmed to `history_answer_chars` and marked as possibly wrong; tool output, internal bounces and compaction notes left out), remembered facts, methods (skills) and customer requirements that apply, and the files mentioned in the conversation (uploaded to its `uploads/`). Raw text, never a summary by this machine. Budget `history_chars` (24000), newest turns first.
  - One peer conversation per host conversation (`duet-<hash>-<gen>`); each task only carries what the peer has not been sent yet (state in `<duet dir>/debate_sync/`). A failed send is sent again; a reset host conversation starts a new peer conversation.
- **subagent**: both machines work at the same time. This machine gets `delegate(task, files)`, `delegate_status()` and `delegate_wait(id)`. The work is split into small self-contained pieces (a few minutes each); one piece runs on the second machine at a time while this machine does its own piece. When a piece finishes, the next tool result says so (core 0.2.10 `after_tool` hook); this machine collects it (returns at once), checks it and hands over the next piece. Guards: a second `delegate` while one is running or uncollected is refused; `delegate_wait` right after `delegate` with no own work in between is refused once; pieces over `max_files` (8) or `max_task_chars` (6000) are refused with "split it"; after `idle_nudge` (6) own tool calls with the second machine idle, one reminder. Files come back sha256-checked under `delegated/<id>/`, unverified, and the answer is bounced once if nothing checked them.

- **checker** (maker-checker): this machine is the maker and does the task as usual. When it has an answer, the second machine (the checker) gets the task, the same background as in debate (its own peer conversation, `<session>#checker`), the answer, and the files the job created or changed (up to `check_files` 12, uploaded to its `uploads/`; inputs, `delegated/`, caches and dot-dirs are not counted). It replies `VERDICT: PASS|FIX`, `PROBLEMS:` (each `[must-fix]` or `[minor]`) and `SUGGESTIONS:`. FIX sends the review back to the maker (verify each must-fix, fix the real ones, say why for the rest), then the checker looks again; at most `max_rounds` (2). The answer ends with the verdict, any problems still open, and the checker's suggestions (`review_chars` 1500). A checker that does not follow the format is shown as "unknown" with an excerpt. If both debate and checker are on, debate wins (they use the same answer-time hooks); entries turn on only one.

The second machine is a plain lamellar web entry (`lamellar.entry.server`) with its own model and no duet plate, so it can never call back. Every task sent to it carries `[duet:depth=1]`, and a job carrying that mark never goes to a peer. If the peer is down, slow, or replies with something malformed, the job finishes on this machine alone and the answer says so.

## Setup

`<state_dir>/duet/duet.json`:

```
{"peer_url": "http://<peer>:8104", "key_file": "peer_key", "timeout": 900, "max_rounds": 2}
```

`peer_key` (mode 600) holds the peer entry's `api_key`. Settings may also be given as `"duet": {...}` in worker.json.

The plate does nothing unless a mode is on: `LAMELLAR_DUET=debate`, `subagent`, `checker` or `debate,subagent` in the worker's environment (an entry sets it per job, e.g. core 0.2.7 `variants` or `Entry.run(job=...)`), or `"mode"` in the settings.

Each duet job writes one row to the `duet_log` table in armor.db and emits `duet` events (`peer_start`, `peer_end`, `compare`, `verdict`).

Requires core 0.2.9 (0.2.10 for the finish notice). Standard library only. Tests: `python3 -m unittest discover -s tests` (set `LAMELLAR_ROOT` to the core checkout).
