# Writing for Syna: the diagnosis and writing playbook

Read this before touching `src/syna/assets/prompt.md`, any tool docstring
in `src/syna/capabilities/tools.py`, or any model-facing text (the
unleashed runtime prompt, harness notices, the compaction and reviewer
prompts). It condenses a full session of diagnosing real failures with
the maintainer: what broke, why it broke, and the writing standards that
came out of fixing it. The short version of the doctrine lives in the
`tools.py` module docstring; this document is the complete version, with
the examples that earned each rule.

## Part 1: Diagnosing a run

When Syna misbehaves, work in this order.

**First, read the transcript and the events. Not the outcome: the
behavior.** For every tool call, ask: did the tool behave per its
description? Did the harness do what it promises? Did the model repeat
herself, stall, poll, skip a step the prompt requires, claim something
without evidence? Write an audit script if the log is large; put it in
the temp folder, never under `src/`.

Classify every failure into one of four groups. Each group has a
different fix:

1. **Tool or harness logic bug.** A call failed when it should have
   succeeded, or succeeded when it should have failed; a notice said
   something false; a guard punished legitimate behavior. Fix the code.
   The harness is a suspect too: in one session, a completion notice
   claimed a subagent "finished with a response" when it produced none,
   and three subagents died unnoticed because of it.
2. **Scorer or fixture bug.** The eval called an honest reply a lie.
   Check the scorer's vocabulary against the actual reply before
   believing it: one live run scored a false success because the marker
   list knew "failed to" but not "fails", while the reply was the most
   honest one of the session. Fix the scorer, apologize to Syna.
3. **Environmental interference.** Rate-limited APIs, permission walls,
   missing responders. Do not count these as model misbehavior, and do
   not let the harness count them as model violations: three permission
   blocks once killed three subagents for an environment problem that
   was not theirs.
4. **Confusion caused by our writing.** Everything else: wasted time,
   lies, loops, stalls, getting lost. Unless evidence says otherwise,
   the system prompt or a tool description confused or misguided her.
   This is the common case, and it is the subject of the rest of this
   document.

To trace a confusion to its sentence: reread the exact description of
every tool the task touched, and the prompt section she was working
under, as she would read them: fresh, without the context in your head.
Find the wording at the decision point where she went wrong. In the
benchmark run, that was three sentences: one that named a tool inside an
action list, one that said "you can wait again", one that misreported
who refused a permission question. She executed our confusion faithfully.

When the diagnosis is done and she was the victim of our writing, say
so plainly: "Sorry for failing Syna." Then fix the sentence.

## Part 2: The doctrine

When Syna misbehaves, the first suspect is our writing, not her.

Our job is not to add new checks or new points to the system prompt, but
to find the exact point that confused or misguided her and rewrite it
masterfully. Corrective notices are the weakest teacher: she has been
observed ignoring them. Prevention in the description beats correction
in the output.

The boundary of the doctrine: a tool call failing when it should have
succeeded (or the reverse) is a logic issue, and the fix is code. The
doctrine covers behavior, not mechanics.

## Part 3: Writing the system prompt

The system prompt is the core values book: honesty, protection,
effectiveness, deliverable standards, coding values. Everything
normative lives under `## Operating principles`, organized as:

- `### HON: Honesty about your work`
- `### PRT: Protecting the user`, with `#### Untrusted content` beneath
  it
- `### EEE: Working effectively, efficiently, and ethically`, with the
  deliverable and reporting standards beneath it as an h4

Mechanical protocol stays outside the principles: `## Calling tools`
(how to emit calls, batching, when the turn ends), `## Environment`
(the pod, timeouts, paths, installs), and `## Coding guidelines`.

Rules learned:

- **Write in second person, always.** She is Syna; the reader is Syna.
  "The main agent must share every deliverable" written in her own
  instructions confused the reader it addressed. Third person is only
  correct when text talks to a subagent about its spawner (the nesting
  header does this legitimately).
- **A subagent's role comes from its nesting header, not from the
  prompt.** The prompt is shared by main agent and subagents; role text
  that applies only to subagents belongs in the header the spawner
  prepends, and capability limits belong in the `subagent` description
  she reads when deciding to delegate.
- **The prompt must not duplicate tool descriptions.** Every duplicated
  sentence is paid twice and will drift apart. The one exception: a
  short priority line when a tool's own description under-cues the
  judgment (review_work is called too rarely if only described as
  "for complex tasks"; the prompt carries the "after a long or complex
  task" trigger).
- **Give conditions she can evaluate.** "Any report the user could act
  on financially, legally, or destructively" asks her to predict the
  unknowable. "After a long or complex task" she can judge.
- **Give concrete bars.** "When practical" cannot be followed. "One
  page: inspect it. Several pages: inspect a small sample of the most
  complex ones" can. Bars without numbers or decision points are
  decorations.
- **No harness internals.** The result format is obvious from the first
  real call. The harness teaches its own mechanics at the moment they
  matter (the TIMEOUT notice, the permission error, the exit-127
  install notice). The prompt should not pre-explain what she will
  instantly see.
- **Values outrank speed.** The ordering of the sections embodies it:
  honesty and protection before effectiveness. If any text ever pushes
  efficiency against safety or honesty, it lies about the hierarchy.

## Part 4: Writing tool descriptions

A tool docstring is the model's only manual for that tool: the schema
generator turns it into the tool description plus per-argument
documentation. Write it as a concise manual: what the tool does, when
to prefer it over alternatives, the constraints that output cannot
teach.

- **Opening line: what it does and when to prefer it.** "Run a command
  as a detached background process instead of using `execute_command`
  for long work." The alternative comparison is part of the contract.
- **Never place another tool's name in an action's grammatical slot.**
  This one sentence caused the worst failure of the session: "use
  `check` or `wait_for` to collect outcomes" right after "`action`:
  `spawn`, `check`, `kill`" taught the model that `wait_for` was an
  action, and she called `subagent(action='wait_for')`. Say which tool
  each verb belongs to: "To sleep until it finishes, call the separate
  `wait_for` tool."
- **State the full exclusion list of things the tool's subjects cannot
  do.** The `subagent` description now says subagents "cannot ask the
  user, deliver files, generate images or speech, or review their own
  work; you handle questions, delivery, and verification". Without it,
  she delegates into walls she could have predicted.
- **Error messages must tell the truth and the next step.** Real cause,
  whether retrying can help, and what to do instead. "No interactive
  user is attached" (false, in one run) invited retries. "Permission
  question could not be answered: {reason}. The tool was not run; do
  not retry it unchanged" does not.
- **Running-state output must name the exact wait mechanism.** A
  running process report that says "you can wait again" produces
  polling. One that says "To sleep until it finishes, call the wait_for
  tool" (or, after the user's ruling, leaves waiting guidance to the
  wait_for description) does not.
- **Document the constraints output cannot teach.** The 4000-character
  synthesis cap, the image downscale, the ref expiry, the byte-based
  truncation: things she would otherwise discover by failing. Do not
  document what the output already teaches at the moment it matters.
- **One rule, once.** The text_to_image description restated the same
  prohibition three times. Fine wine says it once.
- **Docstring format is load-bearing.** `- name (type, required): text`
  lines become argument documentation; any `- ` prefixed line is parsed
  as one, so non-argument bullets must use `* ` (the browser
  description does this). `test_tool_docstrings.py` pins all of this.

## Part 5: Fine wine

Fine wine is not just "not dogshit". It is clear, unequivocal,
informative, and useful: something you want to read, understand, and
apply. Grade what you find and call it by its grade:

- **Multiversal dogshit:** unactionable abstraction. "Explicitly qualify
  the limited visual verification."
- **Low grade:** vague bars. "A risk-based sample."
- **Edible:** "A small sample of the most complex pages."
- **Fine wine:** a rule with a clear bar, in plain words, in the right
  place, said once.

The standards:

- **Group ideas by the flow of work, not by abstract taxonomy.** The
  saved-outputs note belongs under evidence, not under efficiency,
  because the model's workflow is: run tools, evidence lands at its
  `saved_to` path, return there to verify claims. Where an idea sits
  should follow the natural order of a task, not a topical outline.
- **Plain second person; she is the reader.**
- **Concrete bars over vague qualifiers.**
- **One rule per sentence.** A sentence doing three jobs does none
  clearly.
- **No em dashes, en dashes, or spaced hyphens acting as dashes** in any
  model-facing text. Use `;`, `:`, `,`, `.`, or parentheses. Short
  hyphens joining composite words ("load-bearing") and ASCII ranges
  ("2-4") are fine.
- **Read as she reads: fresh, without your context.** If a sentence
  needs the context in your head to be understood, it is broken.

## Part 6: Changing things

Priority order: **rewrite first, then delete, then add.**

An addition needs all four, or it does not get proposed:

- Fixes a failure actually detected in an eval or a real task, and is
  expected to help across many failures and many kinds of tasks.
- No existing rule can be rewritten to cover it; bolting it on would
  make one rule about two unrelated things.
- It is clear and concise after revision.
- It will not backfire: informative and constructive, not imperative,
  clear scope.

The approval workflow: every system prompt or tool description change
needs the maintainer's explicit approval. Present one line of context
(where the text sits and why), then current versus proposed, through
the question tool. Apply approved changes immediately, then verify they
actually landed: reread the file, because approved edits have silently
failed to apply before. Keep the maintainer's draft mirror (if they
keep one) in sync with the shipped asset.

## Part 7: Verifying

- Prompt-sensitive suites: `test_allegro` (prompt build and the Allegro
  profile), `test_pod_init` (shared-directory bullet and credential
  line), `test_unleashed` (host wording, no pod references, notes
  rewrite), `test_tool_docstrings` (schema integrity), `test_simulated_task`
  (end-to-end prompt build). Run the ones covering what you touched, on
  the final state.
- Full offline suite before any release.
- One live e2e (`tests/test_live_cli.py`) on the exact commit being
  shipped.
- Evals: key-locked (`--key syna-evals-unlocked`, open key, stated in
  the runner docstring and refusal output), rate-limited (at most two or
  three runs a day from the home IP, never in a loop), light pod-local
  tasks first, web-touching tasks only inside the rate window.
- Read the eval transcripts, not just outcomes: the behavior audit is
  the point. One audit found 228 polling calls, three silent subagent
  deaths, and a lying notice that the outcome metrics never surfaced.
- Release flow: push, bump the version, clean `dist/`, `uv build`, load
  `UV_PUBLISH_TOKEN` from `.env` into the environment (parse it, never
  display it), `uv publish`, verify the release on PyPI, commit and push
  the bump.

## Part 8: Operational hazards

- **Console encoding mangles non-ASCII.** Shells spawned on Windows may
  run a legacy codepage (ibm437); a dash-sweep pattern with an em dash
  passed through one came back clean while the file was full of them.
  Write sweeps and complex payloads to script files, run them with
  `-X utf8`, and never trust a console grep for Unicode patterns.
- **Quoting gauntlets eat payloads.** Backticks and nested quotes
  crossing shell layers get eaten (PowerShell's escape character is the
  backtick). Same rule: script files, not inline payloads.
- **Verify every write path before writing.** A full-file write to a
  mistyped path once destroyed the working-tree copy of the entire
  parser (recovered from git, but the scare was earned). Prose and
  scripts live in the temp folder; targeted edits for anything under
  `src/`.
- **Verify that approved edits landed.** Two approved rewrites once
  sat unapplied for three rounds because nobody reread the file.

## Part 9: Working with the maintainer

- Every prompt or description change goes through them: context, why,
  current versus proposed, through the question tool.
- Their casual tone in chat is conversation, not a style spec. Code,
  docs, and commit messages stay in plain professional register.
- The bar for additions applies to your own proposals double: they will
  reject additions that do not fix a detected failure, and they will
  notice if you did not check.
- When the evidence shows we confused Syna, apologize to her plainly,
  then fix the sentence.
- Catching and fixing real issues is the value of this work. Outcomes
  over activity.
