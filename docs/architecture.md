# Architecture

## 1. Local connection protocol

Python owns an App Server subprocess for the lifetime of `CodexConnection`. A reader thread routes JSON-RPC responses to waiting callers and notifications to the active turn. Turns are serialized. Each turn uses a fresh ephemeral thread; application memory survives independently.

```mermaid
sequenceDiagram
    participant P as Python / Jupyter
    participant C as Codex App Server
    participant M as Application tools
    P->>C: initialize (experimentalApi)
    C-->>P: result
    P->>C: initialized
    P->>C: account/read
    C-->>P: managed ChatGPT account
    P->>C: thread/start (dynamicTools)
    C-->>P: threadId
    P->>C: turn/start (prompt)
    loop Tool execution
        C->>P: item/tool/call
        P->>M: tool_handler(name, arguments)
        M-->>P: persisted result
        P-->>C: contentItems + success
    end
    C-->>P: item/completed
    C-->>P: turn/completed
    P->>C: thread/unsubscribe
```

Cancellation interrupts this connection's active turn. EOF and protocol errors wake pending requests. Cleanup terminates only the owned subprocess. If a thread or turn start response is lost or malformed and the created ID cannot be recovered, the connection is retired rather than reused with unknown server state. Use a new connection to resume from persisted SQLite memory. An explicit thread-start rejection does not retire a healthy connection. The transport returns the final agent message; classification results are read from SQLite rather than reconstructed from that message.

## 2. External-memory classification state machine

Let `r` be the taxonomy revision, `U` the unassigned item count, `S` the stale assignment count, and `R` the items not audited at revision `r`. `valid_refs` means all assignments refer to active category definitions at their current versions.

```mermaid
flowchart LR
    B["building<br/>Retrieve originals and definitions<br/>Edit taxonomy and assign<br/>Repeat while U + S > 0"]
    V["final_review<br/>Re-evaluate every original<br/>Stamp audit_revision = r<br/>Repeat while R > 0"]
    F["finalized<br/>Freeze semantic writes<br/>Export assignments and history"]
    B -->|"begin: U = S = 0<br/>valid_refs"| V
    V -->|"finalize: U = S = R = 0<br/>valid_refs"| F
    V -->|"taxonomy edit: r = r + 1"| B
```

Explicit `reopen` returns a finalized memory to building. The classifier prompt requests evidence-based category creation, revision, merge, and split. Category edits are atomic and require an expected revision. They retain prior definitions and mark affected assignments stale. Any taxonomy revision invalidates the old final audit globally through revision comparison, without updating every item row during the edit.

The controller handles empty-queue state transitions and stops after three turns without persisted progress. Only records actually retrieved during the current turn can be assigned through `TaxonomyAgent`. Database checks enforce complete coverage and version consistency; model judgment still determines whether the categories are useful.

## Public tool contract

| Tool | Operation |
| --- | --- |
| `memory_status` | Counts, taxonomy revision, phase, completion state |
| `next_items` | Paginated work, review, or complete item queue |
| `search_memory` | Literal or FTS5 search of originals or active category definitions |
| `read_categories` | Current definitions, evidence IDs, optional version history |
| `edit_categories` | Atomic create, revise, merge, or split with revision checks |
| `assign_items` | Assignment/review at an exact active category version |
| `review_control` | Begin review, finalize, or reopen |


### Search mode and retry behavior

Use `literal` for text copied from a record, including punctuation, or `fts` for an intentional SQLite FTS5 expression. To find the exact substring `well-being` in original items, call `search_memory` with:

```json
{"target":"items","mode":"literal","query":"well-being"}
```

Literal mode is case-sensitive. For an FTS5 phrase query, you can instead pass `{"target":"items","mode":"fts","query":"\"well-being\""}`. The quoted FTS5 query searches for a token phrase, not the exact punctuation. The `categories` target searches active category names and definitions.

When the agent reports `Invalid FTS search query`, keep the same `target` and original query text, set `mode` to `literal`, and restart at offset zero. This error means the query failed, not that there were zero matches. If FTS operators are intentional, fix the FTS5 expression instead. Other database errors are not treated as syntax retries.

Pages contain at most 200 records and normally fit a 60,000-character serialized budget. A single oversized record is returned whole and flagged; callers must prepare sensible record boundaries. Batch size guides model context and does not enforce a total input or category limit.

One agent owns one writer job. SQLite serializes transactions; revision checks reject conflicting taxonomy edits. This is not a distributed worker scheduler. Resume identity includes exact sorted unique text and prompt. Arbitrarily changing an existing dataset is intentionally rejected; start a new memory instead.
