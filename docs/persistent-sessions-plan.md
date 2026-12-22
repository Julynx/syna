# Persistent Sessions and Workspaces Plan

**Status:** Final accepted design; implemented on `main`.

**Scope:** Persistent chats and workspaces for the web application, per-client chat isolation, switching between chats, one active tab per client, uploads, rewind checkpoints, and reconnect handling.

**Outcome:** A client can keep many chats. Each chat keeps its conversation, files, uploads, and checkpoints across reloads, disconnects, pod replacements, and server restarts. Only one chat is active for a client at a time. The active pod is disposable; the client's data is not.

---

## 1. Motivation

The current web server keeps one `SessionRecord` per browser `client_id`. That record owns one worker, one in-memory conversation, one container, and an in-memory event log capped at 500 events. A browser reload loses the live conversation. Closing the browser causes the idle janitor to tear the session down. Pressing New Chat stops work and destroys the container and conversation.

The result is a single ephemeral chat per browser session. We need real chats: a list the user can leave and return to, each with its own workspace, while retaining the safety benefit of separating chats.

The feature also has to work over unreliable networks. A dropped WebSocket must not cancel a turn, delete a session, empty a chat, or require the user to reconstruct state. The server, not the browser, must be the source of truth.

---

## 2. Goals

- Keep an ordered, persistent conversation for every chat.
- Keep a persistent `/workspace` for every chat.
- Keep uploads and rewind checkpoints for every chat.
- Let a client have many chats and switch between them without copying workspace data.
- Allow only one active chat and one pod per client.
- Preserve ordinary turns across network loss.
- Make reconnects resume from an authoritative server log without duplicate or missing messages.
- Make every lifecycle transition safe to retry.
- Allow only one active tab per client, with explicit takeover.
- Never persist installed system packages, running processes, or background work across a pod reset.
- Make the transition between chats invisible in normal use, including when a tool is running.

## 3. Non-goals

- Sharing chats between devices or browsers. A client is one browser on one device.
- Running multiple tabs as interactive clients at the same time.
- Running multiple chats concurrently for one client.
- Retaining installed system packages or running processes after a pod is replaced.
- Automatic retry of a turn interrupted by a server crash or by switching away.
- Automatic deletion of chats after inactivity.
- Sharing a workspace store through one container containing every chat.
- Copying workspaces into and out of a storage container on every switch.
- Offline editing that continues to send messages while the server is unreachable. An unacknowledged client message is retried, but the server remains authoritative about whether it was accepted.
- Cross-client recovery when a browser's local storage is cleared.

---

## 4. Terms

- **Server:** The Syna web server process and its data home.
- **Client:** One browser profile on one device, identified by a stable client ID. A client owns a private chat list.
- **Client ID:** The existing browser-generated identifier kept in local storage. It is an ownership partition key, not an authentication credential.
- **Chat:** A durable user-facing session. It has an ID, a title, a conversation, a workspace, uploads, and checkpoints. A chat exists without a running pod. The user-facing UI calls a chat a **session**.
- **Active chat:** The one chat selected for a client. The UI shows this chat. It remains the selected chat while its pod is being prepared.
- **Pod:** One disposable Docker container attached to exactly one chat's workspace. It provides the mutable system environment.
- **Chat runtime:** The server worker that runs a chat's turn loop against its current pod.
- **Tab lease:** Server-side permission for one browser tab of a client to operate the client's UI and submit commands.
- **Client event stream:** Committed events sent over a WebSocket to the active tab. It is a live delivery path only, never the authoritative copy of history.
- **Chat history:** The server-persisted, ordered record of everything needed to render a chat.
- **Model transcript:** The ordered model messages, tool calls, tool results, and internal harness events needed to continue a conversation. It is persisted separately from display history.
- **Frozen message:** A follow-up message kept in a chat but prevented from running after its chat was left.
- **Reset notice:** A model-visible, non-UI harness message explaining that a new pod was created and system state was cleared.

---

## 5. Final Decisions at a Glance

| Area | Decision |
| --- | --- |
| Chat sharing | Chats belong to one client and are private to that client. No cross-device access. |
| Chat lifetime | Kept until explicitly deleted. Disconnects, reloads, idle time, and server restarts never delete a chat. |
| Chat identity | Every chat has a stable, server-generated ID independent of the client ID and independent of any container. |
| Session naming | The user-facing name is automatic, then editable. A new session starts as "New session" and takes a derived name from its first user message unless manually renamed. |
| Session placement | The current session name is centered in the top bar on desktop and mobile. Desktop opens a session modal from the name. Mobile lists sessions below a divider in the hamburger menu. |
| Storage | One Docker-managed volume per chat's `/workspace`. No single storage container and no switch-time copy. |
| Active execution | At most one active chat and one pod per client. |
| Switching | Select the destination chat, stop the previous chat at the next safe boundary, replace the pod with a fresh one attached to the destination's volume. |
| Destination display | The destination chat's history replaces the previous chat on screen immediately. A long "Preparing execution environment, please wait..." indicator covers preparation. |
| Running tool during switch | Let the currently running tool call finish. Start no new tool call and make no new model request. |
| Late agent output | Discard it. Nothing produced by the old chat after switching starts may appear as a response in the destination chat. |
| Background work | Background processes and background subagents of the old chat are terminated when switching away. |
| User warnings | Switching away from running work produces no confirmation or warning. Only real failures are shown. |
| Queued follow-ups | Freeze them in their original chat. Preserve content and order. They never run automatically; each can be requeued explicitly. |
| Reset notice | Append a model-visible harness message after every real pod reset. It is not a user-facing warning. |
| Active tab | Exactly one interactive tab per client. A new tab is locked until the user chooses Open here. |
| Takeover | Open here transfers the tab lease. The previous tab becomes locked. It does not affect the chat, pod, queue, or active turn. |
| Network loss | No cancellation, no deletion, and no pod replacement. The turn continues on the server. |
| Reconnect | Resume from the server's committed history using sequence cursors and full-snapshot fallback. |
| Retried commands | Idempotent by client-generated IDs. A retry never creates a second message or switch. |
| Server restart | Conversations and files survive. Pods are recreated fresh. Any turn that was running is marked interrupted, not retried. |
| Graceful shutdown | Stop accepting work and wait for active turns to finish before exiting. A second shutdown signal forces exit. |
| Uploads | Persist with their chat and survive pod replacement. |
| Rewind | Checkpoints persist with their chat and continue to work after a pod has been replaced. |
| Deletion | Explicit only. Removes the chat's history, workspace volume, uploads, checkpoints, and temporary files. |
| First pod | A new chat gets no reset notice. A reset notice is only for a pod replacing an earlier environment. |
| Storage ownership | Workspace data is untrusted. It is stored in a per-chat volume and is never executed by host code. |

---

## 6. Invariants

These rules must hold after every operation and after every recovery:

1. A chat belongs to exactly one client. No API can reveal or change another client's chat.
2. At most one chat is active for a client.
3. At most one pod exists for a client.
4. A pod is attached to exactly one chat's workspace.
5. A workspace volume is attached to at most one pod at a time.
6. A chat's workspace volume is never mounted as part of a shared all-chat store.
7. Switching to the same active chat is a no-op.
8. Once a switch starts, the old chat is fenced. It can neither start a new model request nor start a new tool call.
9. The destination chat owns the UI from the moment the switch is accepted, independently of when its pod becomes ready.
10. History is read from server storage, never reconstructed by merging client-side transcripts.
11. Connection loss never stops a turn, changes the active chat, deletes data, or requests a pod replacement.
12. No idle timer deletes chats or files. Only an explicit delete does.
13. A tab without the current tab lease cannot submit commands or receive chat history.
14. An accepted client command has one effect, even if retried after a connection failure.
15. Server state and visible events that describe the same change are committed together in one database transaction.
16. Every durable display event has a sequence number within its chat.
17. A frozen message cannot run until an explicit requeue action.
18. A pod replacement always creates a fresh container from the base image; only the workspace volume, uploads, checkpoints, and database state survive.

---

## 7. Current Architecture and Required Changes

The existing implementation is not a base for incremental persistence without these structural changes:

- `webui/js/chat.js` stores one `syna-client-id` in local storage and connects to `/ws/{client_id}`. That identifier currently doubles as the conversation identifier. It must remain the client identifier, but conversations must move to separate chat IDs.
- `src/syna/server.py` has a process-wide `_sessions` dictionary keyed by `client_id`, with one `SessionRecord` per client. It owns one worker, one container, and one `AgentSession`.
- The event log lives only in memory and is capped at 500 items. It cannot support reconnect after a server restart and is not a durable history.
- `new_chat` stops the turn, destroys the container, drops the session, and clears the browser.
- The idle janitor tears down disconnected sessions after a timeout. It must no longer be allowed to delete chats, workspaces, or checkpoints. A cache of idle runtimes may be discarded only if the active pod and persisted state can be rebuilt without changing semantics.
- Container creation and destruction are attached to the lifetime of a `SessionRecord`. They must move to a per-client pod manager keyed by the active chat.
- `AgentSession` lives entirely in memory and uses the client ID as its model routing session ID. The model transcript must be persisted and the stable model routing identity must be the chat ID.
- The current rewind store is tied to a pod's lifetime. Checkpoint identities and snapshots must become per-chat durable objects usable with a replacement pod.
- Uploads default outside `/workspace`, at `/home/user/uploads`. They need explicit per-chat persistence.

The implementation should introduce a durable session store and a single coordinator that owns chat lifecycle and client ownership. The old `SessionRecord` should not be kept as the source of truth.

---

## 8. Architecture

### 8.1 Components

- **Browser UI:** discovers its client ID, acquires a tab lease, lists chats, renders the active chat, loads history, and holds a small outbox for unacknowledged commands.
- **Client coordinator:** serializes state changes for each client. Owns the active-chat selection, the switch operation, and the tab lease.
- **Chat store:** SQLite database in the Syna data home. Holds clients, chats, model transcripts, display events, turn state, queued messages, checkpoints metadata, and command results.
- **Chat data store:** host-managed files per chat outside the workspace volume: uploads, checkpoint data, and other server-side artifacts.
- **Pod manager:** creates, starts, stops, and removes pods; owns the mapping from a client to its current pod; attaches exactly one chat workspace volume; kills managed background work when retiring a pod.
- **Chat runtime:** one worker per running turn. Owns the call loop, model transcript, and tool execution for the active pod. It checks the chat's lifecycle state before every model request and every tool call.
- **Sync layer:** WebSocket subscriptions for the active tab, ordered event delivery, snapshot fallback, and idempotent commands.

There is no separate storage container. A named Docker volume per chat is sufficient, isolated, and independent of any container's lifetime.

### 8.2 Data flow

1. A browser connection establishes a tab lease.
2. The server returns the client's active chat, chat list, and snapshot of that chat.
3. User commands are accepted only from the leased tab and recorded durably.
4. A chat runtime performs model and tool work against one pod.
5. Durable changes are committed to the store. Display events are written in the same transaction and then streamed to the active tab.
6. The client advances its cursor only after applying an event. Missing sequence numbers trigger a full resync instead of a merge.
7. A switch marks the old chat as draining, waits for its safe boundary, removes its pod, and starts a pod for the destination's volume.

### 8.3 Process model

The web server runs as one process against one data home. Per-client coordination is in-process, with database transactions providing crash consistency. Running multiple server processes against the same data home or Docker engine is unsupported for this feature because tab leases, per-client serialization, and pod ownership require one coordinator. This matches the existing single-server deployment.

---

## 9. Client Identity and Tab Ownership

### 9.1 Client identity

- A client is one browser on one device. The existing browser-local client ID identifies it.
- The client ID is stable across restarts and reloads of that browser. It is not a chat ID.
- Chats, active-chat selection, history, and queues are partitioned by client ID. A second browser or device is a different client with a different chat list. It cannot open, list, or take over another client's chats.
- The client ID is not an authentication secret. Existing server authentication and local-origin checks still apply to every API and WebSocket, and the server must validate that every chat belongs to the requesting client.
- Clearing browser storage creates a new client. That does not delete any old data. The old chats remain stored but are unreachable from the new identity. There is no automatic cleanup for this case.
- A client may have one active chat and one active tab. Neither rule limits how many chats it has stored.

### 9.2 One active tab

A client may have several browser tabs open. Only one is interactive.

- The server owns a **tab lease** for each client. Only the holder may open the event stream, receive chat history, or submit commands.
- A new tab that cannot obtain the lease shows a lock page:
  - "Syna is already open on another tab."
  - An **Open here** button.
- The lock page has no chat list, no chat content, no composer, and no event subscription.
- A tab obtains a lease automatically only when the client has no active tab lease. This covers a first tab and the normal release of a closed tab after its grace period.
- A tab never silently steals an existing lease.
- Reloading the holder tab keeps its tab identity and reconnects to the same lease while it is valid. It must not show the lock page merely because the socket reconnected.
- Heartbeats refresh the lease. A disconnected or suspended lease has a short grace period, then expires. After expiry a new tab can open normally. An old tab that later reconnects is locked.
- Only one request can change the lease at a time. Two tabs pressing Open here concurrently are ordered; one becomes active and the other receives a fresh lock state.

### 9.3 Takeover

**Open here** is an explicit transfer of the tab lease.

1. The new tab requests takeover using a fresh connection identity.
2. The server invalidates the previous lease token before granting the new one.
3. The old tab receives a revocation notice, closes its stream, stops accepting input, and replaces its UI with the lock page.
4. The new tab becomes active, reads the current active chat, and loads its history and current runtime state from the server.
5. Commands already in flight from the old tab are rejected once their lease token is invalid. They cannot change the chat or send a message.

Takeover is only a UI ownership change. It must not:

- stop a turn;
- switch chats;
- create, stop, or replace a pod;
- freeze or requeue messages;
- modify chat history;
- change the active chat.

The new tab does not inherit transient DOM state such as an open menu. Its composer draft is tab-local and is not transferred. The chat transcript, queued messages, active turn, and pod state come from the server.

### 9.4 Locked tabs and network failures

- All command endpoints and WebSocket commands carry the tab's lease token. Invalid tokens are rejected with a distinct lease-lost result.
- A lease loss is not a chat or session failure. The tab only loses interactive access.
- The lock page is also shown to the surviving tab after takeback or after a lease expires and another tab activates.
- If a tab's network fails, the server keeps its chat and pod exactly as they are. If the grace period expires, the tab becomes stale; no session data is deleted.

---

## 10. Durable Data Model

### 10.1 Storage engine

- Use SQLite in the Syna data home, with WAL mode, foreign keys enabled, a busy timeout, and one server-side writer for lifecycle state.
- Every operation that changes chat state and creates a visible consequence commits both in one transaction. A crash cannot leave a message in history without its sequence, or a sequence without the message.
- The database file must never be a per-session JSON dump. JSON can appear inside typed columns, not as the storage mechanism for ordering or ownership.
- All writes for one client are serialized so that switch, turn, queue, and tab operations cannot interleave inconsistently.
- Database schema changes require a versioned migration. The plan does not assume existing conversation data exists.

### 10.2 Entity model

The exact table layout can be normalized, but these records and fields are required:

| Entity | Required information |
| --- | --- |
| Client | Client ID, selected active chat ID, timestamps. The selected chat is the destination as soon as a switch is accepted. |
| Chat | Chat ID, owning client ID, title, state, timestamps, workspace volume name, environment epoch, and a counter for the next chat event sequence. |
| Transcript entry | Chat ID, stable ordinal, role, structured content, tool call ID when relevant, and turn ID. This is the canonical model conversation, including tool calls, tool results, and internal harness events. |
| Display event | Chat ID, contiguous sequence number, type, payload, timestamp, and optional turn/message ID. This reconstructs the visible timeline. |
| Turn | Turn ID, chat ID, state, start and end times, stop reason, and the model/chat identifiers used for this turn. |
| Queued message | Message ID generated before sending, chat ID, status, content, optional model mode, and queue order. |
| Checkpoint | Checkpoint ID, chat ID, anchor in the transcript, storage reference, and creation time. |
| Upload | Upload ID, chat ID, original name, storage reference, size, and content metadata. |

Required chat states include at least `inactive`, `preparing`, `ready`, `draining`, and `failed`. Required turn states include at least `running`, `stopping`, `stopped`, `complete`, and `interrupted`. Queue items include `queued`, `running`, `frozen`, `cancelled`, and `done`.

The transient tab lease and current pod handle are runtime state. The selected chat, chat state, turn state, queue state, and checkpoint references are durable.

### 10.3 Display history and model transcript

They are separate but committed together for the same operation.

**Display history** contains what the user saw: user messages, assistant text, tool cards and results, errors, attachments, and status changes that need to survive. Each entry has a sequence within its chat. The server sends snapshots of the active chat, not a page assembled from browser memory.

**Model transcript** contains exactly what the next model request needs: system/user messages, assistant tool calls, tool results, harness notices, and any compacted or rewritten form. It must be possible to resume after a server restart without asking the model to reconstruct tool state from display text.

Rules:

- Never derive the model transcript by scraping rendered HTML or the display event log.
- A user message, its corresponding display event, and its queue state change commit in one transaction.
- A tool result is committed to the model transcript when the tool finishes, even if the user has already switched away. Its display event may remain in the old chat's history without being streamed to the new active chat.
- A model response produced after a switch has been fenced is discarded completely: it is not appended to the transcript and is not shown in display history.
- Compaction and rewind replace or add to transcript state through explicit store operations. They never edit history only in memory.
- The stable model routing session ID is the chat ID, not the client ID. This keeps provider routing and caches scoped to one conversation.

### 10.4 Session recovery

At startup, load only persisted state. Do not trust serialized worker objects or live references. Each active chat's chat runtime is recreated from:

- its model transcript;
- its current turn and queue state;
- its environment epoch;
- its checkpoint metadata;
- a new pod attached to its workspace volume.

A turn found in `running` or `stopping` during startup was interrupted by a crash and is marked `interrupted`. Its existing messages and tool calls stay visible. It is never automatically retried, because the tool may already have had external side effects.

---

## 11. Workspace and File Storage

### 11.1 Workspace volume

Each chat has one Docker-managed named volume for `/workspace`.

- Create it when the chat is created, before the first pod uses it.
- Mount it only into the pod currently active for that chat's client.
- Keep it attached to that pod only. Never mount it into another chat's pod.
- Never attach one workspace volume to two pods at once.
- Do not use a shared storage container containing all workspaces. A failure or bad extraction in one shared container would expose every chat.
- Do not copy the workspace when switching. The old pod is removed and the new pod mounts the same volume.
- Use generated volume names derived from chat IDs and labels for application, client, and chat ownership. Chat IDs are server-generated, never user text.
- A chat always has its volume while it exists. Removing the active pod must not remove the volume.

The root filesystem, installed packages, running services, shell configuration outside `/workspace`, and temporary files are not part of the volume. Replacing the pod always loses them. That is intentional.

### 11.2 First creation and shared files

- On first pod creation for a new chat, seed `/workspace` with the user's shared directory using the existing sharing behavior where applicable.
- Seed only when the volume is created. Do not re-copy shared files on every pod start, because that would overwrite or restore changes the user made.
- Existing support for a shared directory must be audited so it does not turn into an implicit reset of workspace files.

### 11.3 Uploads

Uploads belong to a chat and survive pod replacement.

- Store each chat's uploads in a host-managed, per-chat directory, separate from the Docker workspace volume.
- Mount that directory into the pod at the existing upload location so tools can read uploaded files without copying them into `/workspace`.
- Do not store uploads in the pod's writable layer or in a process-wide temporary directory.
- Upload metadata and the stored bytes are committed together. A failed upload leaves no partial file visible to the chat.
- Upload routes authorize the client and chat, not just an arbitrary file path. Existing file-serving rules remain in force.

### 11.4 Rewind checkpoints

Rewind must continue to work after switching chats and after a pod replacement.

- Store checkpoint snapshots outside the pod, keyed by chat ID and anchored to a transcript position.
- A checkpoint must remain valid when the pod that created it no longer exists.
- Restoring a checkpoint creates or restores the chat's workspace in a new pod, then replaces the model transcript and visible history according to the rewind rules. It never copies data into another chat.
- A failed restore must leave the current workspace intact and report an error.
- Checkpoint retention and disk usage are part of the chat's explicit deletion. They are not deleted on switch or disconnect.
- Enabling checkpoints remains an opt-in configuration choice. This feature does not make checkpoints mandatory.

### 11.5 Chat files and tool artifacts

- Files written inside `/workspace` persist because the volume persists.
- Server-managed blobs outside `/workspace`, including uploaded originals and checkpoint data, use the chat's host-managed store.
- Historical files produced by background work, such as process output or subagent files, may remain in the workspace as ordinary files. That does not make the processes or subagents persistent. Processes die when the pod is removed.

### 11.6 Missing or corrupt workspace

If a chat exists but its workspace volume cannot be found, do not silently create an empty replacement and present it as the same workspace. Surface a workspace-data error for that chat. Recovery must be explicit and must preserve history and metadata. The same rule applies to a missing checkpoint: report the failed restore without altering the current workspace.

### 11.7 Deletion

Deleting a chat is an explicit action.

- Stop and remove its pod if it is active.
- Wait for the active turn to reach a safe state or terminate it, then delete the chat record, transcript, display events, queue, uploads, checkpoints, and workspace volume.
- Remove the volume only after no pod can still mount it.
- If cleanup partly fails, retain a durable tombstone or cleanup job so the visible chat stays deleted and remaining storage is removed later.
- Deleting the active chat selects another chat, or creates a fresh empty one if none remain. The exact selection policy is a UI concern; it must never show a deleted chat.

---

## 12. Pod Lifecycle

### 12.1 One pod per client

A client has at most one pod. A pod is bound to one chat while it exists. There is no pool of idle pods for other chats.

At server startup there are no live managed pods. The server removes leftover Syna-managed containers from a previous process before accepting new work. Their workspace volumes are untouched. Pods are created lazily when the client connects to its active chat or needs to execute work.

### 12.2 Creating a pod

Creating a pod for chat B:

1. Ensure no pod for this client exists and no other pod is using B's volume.
2. Create the container from the selected pod image with the chat's workspace volume mounted at `/workspace`.
3. Mount only that chat's upload directory at its upload path.
4. Run normal pod initialization against the fresh container.
5. Reconstruct the chat runtime from persisted state.
6. Mark B ready only after the runtime can accept messages.

The pod starts with the fresh base system state, not with packages installed in a previous pod. Initialization must be safe to retry after failure, and a failed initialization must not mark the chat ready.

To keep switching fast, the server builds and caches a content-addressed `syna-pod` image with the base packages its init scripts would otherwise install (`git` and `dnscrypt-proxy`). The image is shared read-only; every container still has a fresh writable layer and only its own volumes. Pod initialization writes runtime configuration and starts services but skips package installation when the binaries are present. If the image cannot be built, pods fall back to the base image and the install-on-start path. The server starts the image build in the background at startup so it does not delay serving.

### 12.3 States

The active chat progresses through states such as `inactive`, `preparing`, `ready`, `draining`, and `failed`. `preparing` covers both waiting for the previous pod to finish and creating the new pod. The destination UI displays "Preparing execution environment, please wait..." throughout preparation.

While preparing, B's saved history is readable. The composer is disabled until B is ready. Any draft stays local and is not submitted. Sending a command that requires a running chat is rejected with a retryable preparation error.

### 12.4 Idle and disconnected clients

- Losing all connections does not stop a turn or remove a pod.
- Idle time does not remove a pod, chat, or volume.
- The pod remains until a switch, explicit deletion, server shutdown, or unrecoverable pod failure.
- Reconnecting to the same active chat uses the existing pod.
- There is no timer that turns a connected session into a different session behind the user's back.

### 12.5 Pod failure

If a pod disappears unexpectedly, the active turn cannot continue. Mark the turn interrupted, clear the pod handle, and mark the chat as needing a replacement pod. On the next send or open, create a fresh pod from the base image with the same volume and append a reset notice. Do not retry the interrupted tool call.

---

## 13. Switching Chats

### 13.1 User schedule

Opening chat B is an ordinary navigation action. Let A be the currently active chat.

1. The tab sends an idempotent switch command targeting B.
2. The server confirms B belongs to the client. If B is already active and no switch is pending, this is a no-op.
3. The server records B as the selected active chat and fences A before waiting for anything else.
4. The tab switches immediately to B's history. B's history replaces A's on screen. B shows "Preparing execution environment, please wait...".
5. The server stops A at its next safe boundary if it has a turn, kills its background work, and removes A's pod.
6. The server creates a fresh pod for B using B's existing workspace volume and setup data.
7. B becomes ready and the setup indicator clears.
8. A and B receive any applicable reset notices in their model transcripts. Neither creates a model response.

There is no confirmation dialog and no warning that A was working. A switch while everything is idle follows the same path without a wait for a turn.

### 13.2 Latest destination wins

The client can select C while A is draining for B, or while B is still preparing.

- Keep one pending destination per client.
- A newer valid selection replaces the pending target. Do not create B's pod if C is now the target and B has not started.
- If B has already started, finish stopping it and remove its pod before starting C.
- Never run two pods for one client and never create a pod for a stale target.
- The UI always shows the latest selected chat. Changes to the target must not make A's events appear in C.

### 13.3 The switch is a fence

The moment the switch is accepted, A is marked as draining or inactive for the client. This fence is more than a cancellation flag.

- A's runtime may not begin a new model request.
- A's runtime may not begin a new tool call.
- A's background work is terminated.
- General events from A are not streamed to the destination tab.
- A model completion returned after the fence is discarded.
- A tool already in progress may finish. Its result belongs to A's stored history, but Syna gets no turn in which to react to it.
- Returning to A later starts with a new pod and the reset notice. It does not resume the fenced turn automatically.

The fence is checked atomically under the client's lifecycle lock. Checking before an await is not sufficient if another path can pass the check while the request is in flight. Once a model request or tool call has been started, it is treated as in progress; nothing new may start after the fence is set.

### 13.4 Destination history and visual state

- The destination chat's persisted history is loaded from the server. It replaces the previous transcript; the browser must not merge two chats' message lists.
- The chat list shows B as selected immediately.
- Only the setup indicator on B represents the transition. There is no "Stopped A" notice and no warning toast.
- Real errors are still shown. If B's pod cannot be prepared, B remains selected with its history, shows an error, and offers retry. The server does not silently fall back to A.

### 13.5 Background processes and subagents

Switching sessions kills the old chat's background processes and background subagents.

- They are not allowed to continue in the background while another chat is active.
- Their late completion notifications are discarded.
- A foreground tool call that is already executing is allowed to reach its boundary as part of the rule below. It is not a background task merely because the agent is not waiting interactively.
- The lifecycle code must use a per-pod cleanup path for managed background work. Removing the container alone is not enough if a host-side worker, browser session, or subagent scheduler could still deliver events or consume resources.

### 13.6 New chat and deletion

- New Chat creates a new chat record and selects it through the same switch path. If A is working, A stops and drains before the new pod is created.
- Closing the last tab does not create a chat. Opening with no chats creates one only when the UI needs a current conversation.
- Deleting the active chat is not a switch chosen for convenience; it removes that chat and then selects a surviving chat. It must not let an in-flight save from the deleted chat recreate its records.

---

## 14. Stopping Work for a Switch

### 14.1 The safe boundary

A switch uses a dedicated internal stop reason, not the existing user-stop path.

The stop rule is:

- If a tool call is already executing, do not interrupt it. Let it finish and persist its result in the chat that owns it.
- Once that tool returns, stop. Do not start another model request and do not start another tool call.
- If the runtime is between calls, stop immediately.
- If the model is already generating a response, the request is already in flight. It may finish or be aborted where the model client supports cancellation. No tool call from that response may start after the fence. A response that arrives after the fence is discarded entirely.
- Do not ask Syna to produce a wrap-up response. That would be another model request and would add avoidable work and output to a chat the user has left.
- A tool waiting for a user answer is released with the cancelled or unanswered outcome so the switch is not held by a prompt the user can no longer see.

### 14.2 No responses during a switch

Syna must not send a message into a session after its switch has been initiated.

- The switch stop is not a user interruption and must not append the existing "The user interrupted the task. Wrap up and report..." notice.
- Do not emit the existing `Interrupted.` status for a switch.
- Do not start a model request merely to tell Syna that the switch happened.
- Persist a non-user-visible model/harness record that the turn was stopped by a chat switch so returning to the chat does not make the model believe it can continue that turn on its own. It must not be rendered as a chat warning.
- Events carry the chat ID and the turn or epoch that produced them. Delivery checks the fence. A stale event from A is dropped even if it races with the UI switch to B.

### 14.3 Tool result ownership

A tool call that began before the switch is part of A's history.

- Its result is committed to A's model transcript and display history so the record is accurate.
- It is not delivered as a live event to B.
- It never triggers a model continuation after the switch.
- A background completion or subagent response that is not an already-running foreground tool call is discarded entirely.

### 14.4 User Stop versus switch

The existing Stop button remains a user action on the active chat. It may cancel an in-flight tool cooperatively and records a user interruption. Switching is a different operation:

- it fences the whole chat runtime;
- it stops background work;
- it replaces the pod;
- it never asks the old agent to respond;
- it does not show a warning.

These two operations must not share a cancel reason or UI status path.

### 14.5 Hung tools and model calls

The switch waits for the safe boundary. A tool that ignores its timeout or never returns would keep the "Preparing execution environment" state visible indefinitely. Every tool must have an enforced upper bound, including browser, subagent, question, and container-command tools.

If a forced-stop policy is added later, it must be explicit and must not be described as "next tool boundary." The default design is to honor the boundary and rely on the tool timeout as the backstop.

---

## 15. Queued Messages and Requeue

A chat can contain follow-up messages that were accepted before they started executing. When the client switches away from that chat, these messages are frozen rather than sent, deleted, or automatically resumed.

- A message is queued only after the server accepts its client-generated ID. Its content and order are durable.
- On switch, every queued but not started message in the old chat changes to the frozen state. A message that is already running is part of the active turn and follows the stop rule above.
- Frozen messages remain visible in their own chat. The UI shows them as suspended and offers **Requeue**. They do not count as pending work that can start.
- Requeue is explicit. It may requeue one frozen message or all frozen messages in a chat. Requeue puts them back in their original order. It cannot start while another chat is active; the user must be in the chat.
- Messages queued in the destination chat after switching are ordinary queue entries for B and are not frozen merely because a switch is still preparing its pod.
- While a switch is pending, a late message send for the old chat is rejected and is not silently added to the destination.
- A queued message remains attached to its chat ID. It can never move to another chat.

Requeue interacts with the normal worker queue. If a worker is already processing A after the user returns, requeued messages wait in order. "Send now" remains an explicit user control with its existing ordering rules.

---

## 16. The Reset Notice

### 16.1 When it appears

A reset notice is added when an existing chat receives a pod after its previous environment has been discarded, including:

- switching away and later returning;
- a server restart;
- a pod recovery after an unexpected pod disappearance.

A brand-new chat receiving its first pod does not get a reset notice, because it has no earlier environment. A reconnection to an existing pod does not create a reset notice.

The notice describes lost system state only. It must not say that the workspace was cleared. The workspace, uploads, and checkpoints are retained under this design.

### 16.2 Form

The notice is a harness event in the chat's model transcript. It is not a user-facing warning and does not appear as a chat bubble by default.

Its meaning is fixed:

> The container environment for this chat was reset since the previous turn. Files in /workspace and chat uploads are preserved. Installed system packages, running processes, background jobs, environment changes outside the workspace, and temporarily installed tools are gone. Reinstall or restart anything needed outside /workspace before relying on it. Do not assume a previously installed package or running process still exists.

The exact user-facing text can be shorter, but the model-facing message must contain every fact above.

### 16.3 Durability and repetition

- Persist it at the reset point in the chat's model transcript, appended in order. Do not edit or insert it into earlier transcript entries.
- Record the chat's environment epoch so one pod creation produces one notice.
- A reconnect replays the same notice only as part of the transcript; it must not append another.
- Keep the current environment fact available to the model independently of old transcript compaction. If compaction removes the original event, the reconstructed prompt still carries that the current pod has been reset and what survives.
- The notice never triggers a model request on its own. Syna reads it when the user next talks in that chat.
- The notice must not cause Syna to answer at switch time. It is context for the next legitimate turn.

---

## 17. Reconnection and Synchronisation

### 17.1 Server authority

The server is the only authority for:

- the client's chat list;
- the selected active chat;
- the active turn and its state;
- chat transcript and display history;
- queued and frozen messages;
- pending questions;
- which tab holds the lease;
- whether a pod is ready.

The browser may cache the last rendered state for display, but it must never use its cache to override, merge, or repair authoritative history. On uncertainty it discards its projection and requests a full snapshot.

### 17.2 Connection lifecycle

- A WebSocket is a subscription to the active tab's events. Losing it does not cancel a turn, stop a pod, freeze messages, or delete anything.
- Reconnection first validates the tab lease. A stale tab receives the lock state and no chat data.
- The server returns the current active-chat snapshot and the latest committed sequence. The client can then receive events after its last applied sequence.
- A new connection never starts a second worker or a second pod for the same client.
- The session runtime continues regardless of whether any tab is connected.
- A background turn that completes while no tab is connected commits its result and events. The next connection receives them.
- A pending user question survives disconnection and is presented again after reconnect. The switch rule that releases questions applies only when the user switches chats, not when the socket merely drops.

### 17.3 Event sequence

- Each chat has one monotonically increasing committed event sequence.
- The sequence covers display history, not token-by-token transient deltas. A streaming preview may be ephemeral; it never becomes the authoritative record until the final entry commits.
- The client tracks the last applied sequence for the active chat. Duplicate sequence numbers are ignored. A gap triggers a full snapshot request, never a partial merge.
- The server writes an event and its state change atomically. It sends the written event, not a separately generated message that could disagree with storage.
- A reconnect can request replay after a cursor. If replay is not possible because the client's view is invalid, the server sends a snapshot with a sequence boundary. After that boundary, live events continue without overlap.
- A snapshot includes the current turn status and pending question, not just completed messages, so reconnecting during a long tool call does not display an idle chat.
- A chat change is not merged into the old projection. Switching to B replaces the chat-specific state with B's snapshot.
- Events for one chat are never applied to another. Event routing carries an explicit chat ID.

### 17.4 Client outbox and idempotency

- Every client-originated message has an ID generated before the first send attempt. The outbox keeps it until the server acknowledges the ID.
- The server deduplicates message IDs. A retry returns the existing result instead of creating a second message.
- A command that can be retried after an ambiguous network failure, including switch, delete, requeue, and new chat, has a client-generated command ID and an idempotent server implementation.
- Commands are ordered per client. A delayed retry of an older switch must not override a newer destination. The server accepts only commands in the client's declared order, and repeated command IDs return their original outcome.
- If a client sends a message while it has no connection, the UI may keep it pending locally. It is not part of server history until accepted. On reconnect the outbox is flushed after the client has synchronised.
- A pending outbound message belongs to its original chat. It cannot be delivered into the destination chat after a switch. If its chat is no longer active, the send is rejected back to the outbox and the user sees it as unsent, not as sent history.
- An acknowledged message remains in the outbox until the client has applied the committed history entry or can safely reconcile by ID. The server is the source of truth for replacement.
- A successful HTTP response lost in transit is still safe: the retry is deduplicated.

### 17.5 Reconnection during transitions

- If the connection drops while a switch is preparing, the switch continues on the server. On reconnect the client sees the latest selected chat and its preparation state.
- If the connection drops after the server fenced A, nothing may unfence A. The client must not make the switch depend on receiving a response after the fence.
- If the server restarts during a switch, the selected target chat is read from the database. A fresh pod is created for that target. The old pod is gone. No copy or partial switch state exists.
- If a client clicks another chat before its lost switch acknowledgement arrives, ordering and command IDs determine one final target. The UI must end on the server's final selection, not an older optimistic choice.
- Reconnection never deletes a queued, frozen, or interrupted message. They remain recoverable by explicit action.

### 17.6 Reconnect does not mean a new session

Each WebSocket connection is only a transport. Reconnecting must not:

- create a new chat;
- re-create the runtime while an existing pod for it is healthy;
- append a new system/reset notice;
- duplicate tool events;
- replay an old turn automatically;
- reset the last-seen cursor without obtaining a snapshot;
- delete a tab's queued messages.

---

## 18. Commands and Protocol

The precise route names can follow existing conventions, but the contract is fixed.

### 18.1 Command rules

Every command carries:

- client ID;
- active tab lease token;
- a unique command ID;
- a client sequence number or equivalent ordering token.

The server:

1. validates authentication and origin;
2. validates that the tab holds the current lease;
3. checks ordering and idempotency;
4. validates ownership and target chat state;
5. commits the state change and its event together;
6. acknowledges the result with the resulting versions and IDs.

A command without a valid lease is rejected without side effects. A stale command from an older tab cannot message, switch, delete, or requeue.

### 18.2 Operations

The API must expose these operations:

- list chats and their display metadata;
- get a chat snapshot and optionally events after a cursor;
- create, rename, and delete a chat;
- select the active chat;
- send, queue, cancel, freeze, and requeue messages according to the queue rules;
- answer a pending question;
- request a rewind;
- upload a file;
- acquire, take over, renew, and observe a tab lease;
- report current setup, turn, and reconnect state.

The WebSocket carries committed events for the active chat and client-level lifecycle notifications. It is not the transport for authoritative history.

### 18.3 Status behavior

- The only normal visible status during a switch is the setup indicator on the destination chat.
- Reconnection shows a quiet connection state, not a new chat or an error banner for a transient drop.
- A failure to prepare a pod, a failed history load, a lost workspace, or a failed checkpoint restore is shown as an error with retry where safe.
- Stop, switch, and connection-loss state must not be conflated in labels or colors. They have different consequences.

---

## 19. User Interface

The user-facing word for a chat is **session**. The data model and server may keep calling the record a chat.

### 19.1 Session naming

- A session is created with the temporary name "New session".
- After the first user message is accepted, the server automatically derives a short title from that message. The derivation is deterministic and local: normalize whitespace, use the first line, cap the title at 64 characters, and truncate on a word boundary where possible. It does not make an extra model call.
- A manual rename replaces the automatic title. An automatic title must never overwrite a name the user changed, whether the rename happened before or after the first message.
- Whitespace-only renames are rejected. A title has no effect on chat identity, file paths, or URLs.
- The name is updated in the top bar, the mobile session list, and the desktop session modal immediately. Title updates are persisted and survive reconnects and restarts.
- Every session can be renamed or deleted from both the mobile session list and the desktop modal.

### 19.2 Top bar

- The brand stays on the left. The current session name is centered in the top bar. Existing header actions stay on the right.
- The centered title is present on both desktop and mobile. It uses a single line with an ellipsis for overflow. The full title is available to assistive technology and on hover.
- The title reflects the active session immediately after a switch and after a rename or first-message auto-name.
- **Desktop:** the centered title is a button and has a downward-facing arrow to the right of the name. Clicking either opens the session modal. The arrow is a strong enough affordance that the title reads as a selector, not a heading.
- **Mobile:** the centered title is display only. It does not get the arrow, because mobile sessions are opened from the hamburger menu.

### 19.3 Mobile hamburger menu

- The hamburger menu remains the session switcher on mobile.
- Existing menu items stay at the top, including usage and configuration controls, followed by processes and subagents when relevant, settings, sound, voice, and New chat. Their existing ordering and visibility rules remain unless the top bar layout forces an adjustment.
- A divider appears below the existing items.
- Below the divider is the client's session list. The divider must be visible and must not be confused with a focus ring or a separator inside a session row.
- Each row shows the session name. The current session is clearly marked. The list scrolls inside the menu when it is taller than the available viewport.
- Tapping a session switches to it and closes the menu. The destination session's history replaces the current history immediately and shows the setup indicator if its pod is not ready.
- Each row exposes Rename and Delete without hover. Rename uses an inline field or a small dialog. Delete asks for confirmation. Rename does not switch sessions; Delete does not reuse a stale switch action.
- The mobile menu uses the existing opaque menu surface. Do not let the chat show through behind session rows. Hidden actions, including Processes and subagents, stay hidden until relevant.
- The session list is scrollable independently from the page. The menu must not push the composer or hide the current session.

### 19.4 Desktop session modal

- Clicking the centered desktop session title, or its dropdown arrow, opens a modal showing every session for the client.
- The modal is a centered overlay with a backdrop, a visible title such as "Sessions", and a close control. Escape, the close control, and a click on the backdrop close it.
- It lists sessions in a single vertically scrollable area. Each row shows the session name, indicates which session is current, and exposes Rename and Delete without hover.
- Clicking a non-current session selects it and closes the modal. The destination history replaces the current chat immediately. If its pod is not ready, the setup indicator appears in the chat area; the modal does not remain in the way.
- Rename changes only the name. Delete removes the session only after explicit confirmation. Deleting the current session selects a surviving session or creates a fresh one as described elsewhere.
- The modal must not depend on the setup flow. It can be opened while a session is preparing, failing, reconnecting, or running; session switching still obeys the same server rules.
- The selector is the centered title plus arrow, not a second sidebar. Do not add a permanent desktop chat sidebar for this feature.

### 19.5 Switch presentation

- Clicking B replaces A's transcript with B's persisted transcript immediately.
- While B's pod is not ready, B shows "Preparing execution environment, please wait..." as a persistent status. If A had a running tool, the indicator remains for the wait at A's safe boundary.
- No modal asks whether to stop A. No toast says A was interrupted. No intermediate state flashes A's messages inside B.
- If B setup fails, B stays selected, displays its saved history, and shows the error and a retry action. It does not silently select A.
- B's composer is disabled while its pod is preparing. A local draft is preserved by the tab.

### 19.6 Frozen messages

- Frozen queued messages remain visually attached to their chat.
- Use a distinct frozen/suspended state, not the normal queued spinner and not an error state.
- Show **Requeue** or an equivalent explicit action. The message's content remains visible and is not re-sent automatically.
- Requeue is available only while its chat is active and its pod is ready.

### 19.7 Tab lock page

- A separate minimal page or overlay before the chat UI loads shows:
  - "Syna is already open on another tab."
  - **Open here**.
- It does not flash the chat behind the lock.
- After takeover the page loads the current chat state from the server, including any setup or reconnect status.
- The previous tab switches to the lock page and cannot keep interacting with stale DOM.

### 19.8 Network status and errors

- Brief disconnection is shown quietly in the header, preserving the visible chat until a resync completes.
- Gaps or snapshot failures must never produce a silently incomplete transcript. Show reconnecting or an explicit sync error.
- Messages that have not been accepted are marked pending or unsent and are not presented as committed history.
- Server errors are allowed to interrupt the "no warning" rule. Silence is only for successful switches.

### 19.9 Mobile layout

- The centered session title, menu button, session list, setup state, and lock page must work at phone widths without overlapping the brand or the menu button.
- The setup indicator must remain visible when the composer is disabled.
- Frozen messages and Requeue must be reachable without hover.
- No desktop modal is used on mobile; the hamburger list is the single session switcher.

---

## 20. Failure Handling

| Situation | Required behavior |
| --- | --- |
| WebSocket drops during a model request | The request and turn continue on the server. The client resyncs on reconnect. |
| WebSocket drops during a tool call | The tool and turn continue. The client resyncs and sees the running tool. |
| Tab closes while the client is working | Chat and pod remain. Lease expires after the grace period. A later tab opens normally. |
| New tab opens while lease is held | Lock page with Open here. No chat data or event stream is exposed. |
| Old tab retries a command after takeover | Rejected by lease validation. |
| Model request is in flight when switching | No further model request starts. The response is discarded after the fence; no tool from it executes. |
| Tool is running when switching | Let the tool return. Persist its result in A, start no model request, remove the pod, prepare B. |
| Tool asks a question when switching | Release the pending question so the tool can end. Do not wait for an answer from a hidden chat. |
| Tool ignores its timeout | The switch stays in the setup state. This is a tool bug and must be covered by mandatory timeouts. |
| Server crash during a turn | History up to the last commit survives. The turn is marked interrupted on restart and is not auto-retried. |
| Server crash during a switch | The selected target survives. Startup creates a fresh pod for the target if needed. No copy can be half-done. |
| Server restart while chats are idle | Chats, history, volumes, uploads, and checkpoints survive. Pods are recreated on demand with reset notices. |
| Browser storage cleared | New client identity. Old chats are not shared or automatically deleted. |
| Workspace volume missing | Report a workspace error. Do not silently replace stored data. |
| Checkpoint restore fails | Keep current workspace and history intact. Report failure. |
| Duplicate message retry | Deduplicated by message ID. |
| Duplicate switch retry | Deduplicated by command ID; older target cannot override a newer one. |
| Snapshot gap | Reject the partial projection and request a full snapshot. |
| Disk full | Fail the affected write or setup clearly without committing a partial record. Do not delete other chats to make room. |

---

## 21. Server Shutdown and Startup

### 21.1 Graceful shutdown

To avoid interrupting active work during ordinary restarts:

- stop accepting new switches, messages, and connections;
- allow existing active turns to finish;
- wait for their commits and event writes;
- stop and remove pods only after the work has drained;
- exit.

A second shutdown signal forces shutdown. A forced exit or crash is handled by the recovery rules. Network disconnects and tab closure never trigger this shutdown path.

Graceful shutdown does not preserve installed packages or running processes across the restart. Chat data survives; the next pod is still a reset.

### 21.2 Startup reconciliation

1. Open and migrate SQLite.
2. Remove stale Syna-managed containers from the previous process. Never remove workspace volumes.
3. Mark turns that were running or stopping as interrupted.
4. Remove stale in-memory tab leases.
5. Load clients and chats from durable state.
6. Do not pre-create pods for every chat. Create them lazily for the active chat when a client connects or when execution requires one.
7. On the next pod creation for any chat that already has an environment, append the reset notice through the normal environment epoch path.
8. Resume no model request automatically.

### 21.3 What survives what

| Event | Conversation | Workspace volume | Uploads and checkpoints | Installed packages and processes | Queued messages |
| --- | --- | --- | --- | --- | --- |
| WebSocket drop | Survives | Survives | Survives | Survive | Survive |
| Tab takeover | Survives | Survives | Survive | Survive | Survive |
| Switching away | Survives | Survives | Survive | Lost with the pod | Frozen until requeued |
| Server restart | Survives | Survives | Survive | Lost with the pod | Survive, with running turns interrupted |
| Crash | Survives up to the last commit | Survives | Survive up to the last commit | Lost | Survive up to the last commit |
| Delete chat | Removed | Removed | Removed | Already lost | Removed |

---

## 22. Security and Isolation

- Chats are isolated by client ownership on every read and write. Paths, volume names, container labels, and API identifiers use server-generated chat IDs, never user-supplied names.
- Workspace contents are untrusted. The host must not execute or source them. They live in per-chat Docker volumes and are only mounted into that chat's pod.
- One all-chat storage container is prohibited because it creates a single high-value target and a cross-chat extraction boundary. There is no switch-time archive parser that a malicious workspace can exploit.
- Uploads and checkpoint blobs are untrusted data too. The host may store and serve their bytes, but must validate paths, limits, and media handling.
- Tab takeover requires the same authenticated client context as other operations. It is not a way for another client to take over a chat.
- A stale tab token must be unusable for commands, even if the old socket is still open briefly.
- Do not rely on client-provided chat IDs, file paths, or active-chat values. Look up ownership from the store.
- The server's existing authentication, origin checks, and remote-access controls remain in force. This feature does not weaken them.
- Logs should identify chat and turn IDs but must not dump full private transcripts or workspace contents by default.

---

## 23. Implementation Shape

The implementation is large enough to keep separated:

- **Session store module:** SQLite connection management, migrations, transactions, chats, transcripts, display events, turns, queues, checkpoints metadata, client sequences.
- **Chat coordinator:** serializes each client's operations, owns active-chat selection, implements switches and destination coalescing.
- **Pod manager:** one pod per client, named volumes, mounts, pod initialization, background cleanup, health and removal.
- **Sync and lease layer:** tab lease state, WebSocket subscriptions, replay, snapshots, command validation, idempotency results.
- **Chat runtime:** reconstructed per chat, persisted transcript updates, switch-aware stop logic, model request checks, tool boundary checks, pending questions.
- **Files and checkpoints:** per-chat uploads, safe file serving, durable rewind snapshots and restore into replacement pods.
- **Web UI:** chat list, active chat, locked tab, setup state, frozen queue, sync recovery, mobile layout.

The worker model must change from "one long-lived SessionRecord with an AgentSession and container for each browser client" to "durable chat records plus temporary per-client runtimes and pods." Do not bolt persistent chat selection onto the old `_sessions` dictionary and expect restart correctness.

The existing model-side event stream may still be used as the runtime source of events, but its output must pass through a switch fence and a persistence layer before it becomes visible history. A raw event callback must never write directly to the browser or the durable log after a fence.

---

## 24. Implementation Order

1. Add SQLite schema, migrations, and repository tests.
2. Separate client identity from chat identity. Create, list, rename, and delete chats with no change to the current single-pod execution yet.
3. Persist the model transcript and display history. Add chat snapshots and event sequences.
4. Add the reconnect protocol, client outbox, deduplication, and reconnect UI.
5. Introduce per-chat workspace volumes and the per-client pod manager. Remove switch-time copying and process-wide container assumptions.
6. Implement switch fencing, safe-boundary draining, destination coalescing, and no-response handling.
7. Add frozen messages and explicit requeue.
8. Persist uploads and integrate upload mounting and file serving.
9. Move rewind checkpoints to durable per-chat objects and verify restore with replacement pods.
10. Add per-client tab leases, lock page, heartbeat, and Open here takeover.
11. Add reset notices and environment epochs for all pod replacement causes.
12. Add graceful shutdown, startup reconciliation, interrupted-turn handling, and deletion cleanup.
13. Remove the old idle-session deletion path from web chats. Keep only safe cache cleanup that cannot lose data.
14. Add automatic first-message naming, manual rename and delete, the centered top-bar title, the desktop session modal and dropdown arrow, and the mobile session section below the menu divider.
15. Complete UI states for setup, reconnect, frozen messages, errors, and mobile.
16. Scrub the obsolete no-chat-history claim from the README and website.
17. Run the full acceptance suite and stress the recovery paths before removal of the old implementation.

---

## 25. Acceptance Tests

### Persistence and isolation

- A client can create several chats and sees only its own chat list.
- Another client cannot open, list, rename, switch, or delete the first client's chats.
- Messages, tool calls, tool results, and final answers survive a server restart.
- Workspace files survive pod replacement and server restart.
- Uploaded files and rewind checkpoints survive pod replacement.
- Deleting a chat removes its workspace, uploads, checkpoints, and history but no other chat's data.
- A chat with no active connection survives beyond any previous idle timeout.

### Switching

- Switching from an idle chat replaces the history immediately and starts a fresh pod.
- Switching while a tool is blocked does not stop that tool. After release, no completion request is made, no new tool call starts, and background completion events never reach the destination.
- Switching while a model request is in flight produces no tool call, no new model request, and no assistant message in either live view.
- A pending question does not stall a switch.
- Background processes and background subagents do not survive a switch and cannot deliver output to the destination.
- Clicking B, then C while A is draining, results only in C being prepared. No stale B pod remains.
- A failed destination setup shows an error on B and does not show A.
- A reset notice appears once on the first pod after a reset, never on reconnect, and never for a brand-new chat.

### Queue

- Queued messages in A become frozen on switch, retain their order and content, and never run while B is active.
- Requeue only works in A and only when A is ready.
- Returning to A does not auto-resume frozen messages.
- A retry of a queued-message command does not duplicate it.

### Reconnect and tab ownership

- Dropping the WebSocket during a model call, tool call, switch, upload, rewind, or queue operation does not cancel or duplicate work.
- Reconnecting mid-turn shows the current tool and final state without duplicate events.
- A message accepted before a network failure and retried is stored exactly once.
- A message that was never accepted is not shown as committed.
- A client with a gap in sequence numbers requests a full snapshot and does not render a partial transcript.
- A new tab sees the lock page and receives no chat history or event stream.
- Open here transfers control; the previous tab becomes locked; neither a turn, pod, queue, nor active chat changes.
- A rejected stale-tab command has no effect.
- Simultaneous takeovers leave one active tab.

### Recovery

- Killing the server during a turn marks it interrupted on restart and does not retry the tool.
- Killing the server during a switch still selects the recorded destination on restart and creates a fresh pod.
- Stale containers from a previous process are removed without deleting volumes.
- Missing workspace volumes and failed checkpoint restores report errors without destroying current state.
- A graceful shutdown waits for an active turn to finish. A second signal forces exit and recovery marks the turn interrupted.

### UI

- On a phone viewport, the session list, setup indicator, frozen-message action, lock page, and chat history replacement all work without hover.
- The current session name is centered in the top bar on desktop and mobile and truncates without overlapping the brand or actions.
- A new session is named "New session", then receives an automatic title after its first accepted user message. A manual rename is never overwritten by that automatic naming.
- Clicking the desktop title or its dropdown arrow opens the modal. The modal lists every session, marks the current one, switches on row selection, and supports rename and delete. The arrow remains visible beside the title.
- On mobile, the hamburger menu shows the existing items above a divider and the session list below it. The current session is marked. Rename and delete are reachable without hover.
- Deleting the current session selects another session or creates a fresh one. A reject or retry cannot resurrect a deleted session.
- Only the destination history is visible after a switch. No old chat events flash into it.
- Hidden mobile actions remain hidden until relevant.

---

## 26. Documentation Cleanup

The README and website currently claim that conversations disappear and that saving a message is an optional choice rather than a default. That is no longer true once sessions are persistent.

- In `docs/README.md`, remove the FAQ item headed "When I closed Syna, my conversation disappeared. Why isn't there a chat history?" and its paragraph claiming that "the decision to save a message is yours to make, and hoarding should not be the default."
- In `website/index.html`, remove the matching FAQ item and claim.
- Do not remove still-true statements that users can copy or download a message. Only remove the obsolete claim about conversation persistence or history being opt-in.
- Search the README, website, and product documentation for related wording that says conversations vanish on close, history is not kept, or saving is opt-in. Scrub those claims as part of the feature, not as a follow-up.
- Acceptance: no shipped README or website copy claims that chats are ephemeral or that keeping chat history is opt-in.

---

## 27. Open Decisions

None. The remaining work is implementation and testing, not product definition.
