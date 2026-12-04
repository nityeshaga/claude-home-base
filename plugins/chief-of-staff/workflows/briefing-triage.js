export const meta = {
  name: 'briefing-triage',
  description: 'Daily brief triage with a hard verification gate between the notepad and the delivered brief',
  whenToUse: 'Scheduled daily briefing runs for one user. Args: {user, skillRoot, dataDir, date, notepad?}. Invoked via the briefing skill, not directly.',
  phases: [
    { title: 'Parse', detail: 'extract tracked items from the notepad' },
    { title: 'Verify', detail: 'one checker per item — runs its recorded done-check' },
    { title: 'Gather', detail: 'email, Slack, conversation logs (parallel with Verify)' },
    { title: 'Compose', detail: 'rewrite notepad from survivors, format, deliver, log' },
  ],
}

// user, skillRoot, dataDir and date are required; notepad is optional (the
// absolute path of the user's notepad, default ~/brief-<user>.md). The launching session (via the briefing skill)
// resolves skillRoot/dataDir from ${CLAUDE_PLUGIN_ROOT}/${CLAUDE_PLUGIN_DATA}
// and date from the shell (no Date.now in scripts).
// args can arrive as a JSON string from the scheduled harness (observed 2026-06-10); coerce defensively
const parsedArgs = typeof args === 'string' ? JSON.parse(args) : (args || {})
const { user, skillRoot, dataDir, date, notepad } = parsedArgs
if (!user || !skillRoot || !dataDir || !date) {
  throw new Error('args must include {user, skillRoot, dataDir, date}')
}

const NOTEPAD = notepad || `~/brief-${user}.md`
const HANDBOOK = `${skillRoot}/handbook`
const PREFS = `${dataDir}/brief-preferences-${user}.md`
const INBOX_PREFS = `${dataDir}/inbox-preferences-${user}.md`
const ACTIVITY_LOG = `${dataDir}/inbox-log-${user}.md`

// Content-selection rules live in the brief preferences. Without this, only the
// composer reads ${PREFS} — banned items arrive at compose already on the plate,
// fully formatted (observed with a "don't brief threads I'm in" rule).
// Agents read the whole file, never a named section — sections vary per user.
// Surfacing quality: one brief drew 4 challenged items in one message, 2 conceded
// wrong (irrelevant PR flags, an "outage" that was a suspended account).
// What gets flagged, and under what label, is scored as hard as whether it's true.
const NO_BRIEF_RULE = `Before returning findings, read ${PREFS} and drop any finding its rules ban. Flag an item only if it is ${user}'s to act on — they created it, own its domain, or asked about it; drop findings that merely mention them. Label every finding by what you directly observed, never your inference about the cause (an account suspended over a failed payment is not an "outage" — if you didn't verify the cause, name only the observation).`

// ---------------------------------------------------------------- Parse

phase('Parse')

// The notepad can grow past what one agent can serialize in a single response.
// (One hit 618 lines / ~35 dense carrying items and the
// single parse agent dropped "connection lost mid-response" twice while emitting
// every item verbatim.) Fan the parse across fixed line-range windows so each
// agent emits only ~10 items; merge + renumber in JS. Each window claims only
// items whose bullet STARTS in [lo, hi], so every item is emitted exactly once
// (no dedup); it reads a small overflow past hi to capture continuation lines.
const PARSE_SCHEMA = {
  type: 'object',
  required: ['items'],
  properties: {
    items: {
      type: 'array',
      items: {
        type: 'object',
        required: ['section', 'text', 'verify', 'added'],
        properties: {
          section: { type: 'string' },
          text: { type: 'string', description: 'verbatim item text including sub-lines, minus the verify:/added: lines' },
          verify: { type: 'string', description: 'content of the item\'s verify: line, or "" if absent' },
          added: { type: 'string', description: 'content of the item\'s added: line, or "" if absent' },
        },
      },
    },
  },
}

// tiny, drop-proof: just the file's line count, to drive dynamic chunking
const lineCountRes = await agent(
  `Run this exact shell command and return only the integer it prints: wc -l < ${NOTEPAD}`,
  { label: 'parse-linecount', phase: 'Parse', schema: { type: 'object', required: ['lines'], properties: { lines: { type: 'integer' } } } }
)
const totalLines = lineCountRes?.lines || 0
if (!totalLines) throw new Error('could not read notepad line count for chunked parse')

const WINDOW = 100, OVERLAP = 25
const windows = []
for (let lo = 1; lo <= totalLines; lo += WINDOW) {
  windows.push({ lo, hi: Math.min(lo + WINDOW - 1, totalLines) })
}

const parsed = await parallel(windows.map((w) => () =>
  agent(
    `Read ${NOTEPAD} lines ${w.lo} through ${w.hi + OVERLAP} (use Read with offset=${w.lo} and a limit that covers through line ${w.hi + OVERLAP}). Extract every tracked item that carries between briefs — everything under Action Items, Pending Replies, Loose Ends, and any dated "## [..]" carry-forward section — WHOSE BULLET STARTS on a line from ${w.lo} to ${w.hi} inclusive. An item whose bullet starts before line ${w.lo} or after line ${w.hi} is NOT yours — skip it (another window owns it); the overflow lines past ${w.hi} are only so you can capture the full text of an item that starts inside your range. Also skip entirely: the To Brief section (one-shot content) and the Notes section (Flag-once, permanent do-not-re-add decisions, "Context for this run's window" blocks, roadmap/standing context — none of these are tracked items). For each item return: section name, verbatim text (including sub-bullets, minus the verify:/added: lines), its "verify:" line content if present (else ""), and its "added:" date if present (else ""). Return an empty items array if your range holds no tracked items.`,
    { label: `parse:${w.lo}-${w.hi}`, phase: 'Parse', schema: PARSE_SCHEMA }
  )
))

// merge in file order, renumber from 1
const items = parsed.filter(Boolean).flatMap((p) => p.items || []).map((it, i) => ({ ...it, id: i + 1 }))
if (!items.length) throw new Error('chunked parse returned zero items — aborting rather than delivering an empty brief')
log(`${items.length} tracked items to verify (from ${windows.length} windows)`)

// ------------------------------------------- Verify + Gather (concurrent)

const VERDICT_SCHEMA = {
  type: 'object',
  required: ['status', 'evidence'],
  properties: {
    status: { enum: ['open', 'resolved', 'unverifiable'] },
    evidence: { type: 'string', description: 'one line: what was checked, what was found' },
    derivedVerify: { type: 'string', description: 'ONLY for items with no recorded done-check: the reusable one-line verify: predicate you derived' },
  },
}

const verifyPrompt = (it) => `You are a verification checker for ${user}'s daily brief. Decide whether this tracked item is still open.

Item (from ${NOTEPAD}, section "${it.section}"):
${it.text}

${it.verify
    ? `Recorded done-check — run exactly this, nothing else:\n${it.verify}`
    : `No recorded done-check (legacy item). Read ${PREFS}, then derive the check from the item's authoritative source (Gmail thread state via gws, GitHub PR state via gh, Slack history, URL status) and run it. Return the check you derived as a reusable one-line predicate in the derivedVerify field.`}

Verdict rules:
- "resolved" requires positive evidence the user handled it per their conventions (e.g. for email: the thread is no longer in INBOX — that counts as handled even with no reply sent).
- Email items: Gmail thread IDs are PER-MAILBOX. Before calling a thread unanswered/pending, check every account that could have replied (all credential files in ~/.config/gws/) — a reply often exists only in another teammate's copy of the thread.
- "open" when the source confirms it still needs them.
- "unverifiable" when you cannot reach the source (auth failure, API down). Never guess in either direction.`

const FINDINGS_SCHEMA = {
  type: 'object',
  required: ['findings', 'actionsTaken'],
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        required: ['section', 'text', 'verify'],
        properties: {
          section: { type: 'string', description: 'notepad section this belongs in' },
          text: { type: 'string' },
          verify: { type: 'string', description: 'one-line done-check per handbook/notepad.md; "" only for one-shot To Brief items' },
        },
      },
    },
    actionsTaken: { type: 'string', description: 'short summary of actions performed, for the activity log' },
  },
}

const GATHERERS = [
  {
    key: 'email',
    prompt: `Read ${HANDBOOK}/email.md in full, then run its triage process for ${user} (inbox preferences: ${INBOX_PREFS}). Perform the actions it prescribes (archive, label, draft). Return findings destined for the notepad/brief — every carried item MUST include a one-line "verify" done-check per the conventions in ${HANDBOOK}/notepad.md (read it first). One-shot To Brief items (newsletter summaries, FYIs) use verify: "". ${NO_BRIEF_RULE}`,
  },
  {
    key: 'slack',
    prompt: `Read ${HANDBOOK}/slack.md in full, then run its triage process for ${user}: mentions, DMs, active threads, promises made. Return findings per the conventions in ${HANDBOOK}/notepad.md — carried items MUST include a one-line "verify" done-check. ${NO_BRIEF_RULE}`,
  },
  {
    key: 'logs',
    prompt: `Review recent Claude Code conversation logs in ~/.claude/projects/ (the folder for your home directory) (last 24h of sessions) for work done, decisions made, and loose ends concerning ${user}. Return findings per the conventions in ${HANDBOOK}/notepad.md — carried items MUST include a one-line "verify" done-check. Ignore routine/automated sessions with nothing notable. ${NO_BRIEF_RULE}`,
  },
]

// ---- Verify fan-out control (2026-09-10) -----------------------------------
// One verifier per parsed item was right at ~70 items. It is not right now.
// Measured from the per-agent durations in the last two delivered run records:
//
//   run A  151 verifiers → 98 in actionable sections, 53 elsewhere
//          (elsewhere = 7,512 of 26,420 agent-seconds, 28% of the run)
//   run B  123 verifiers → 31 in actionable sections, 92 elsewhere
//          (elsewhere = 8,128 of 13,755 agent-seconds, 59% of the run)
//
// "Elsewhere" is bot status blocks — the fleet writes one new dated section per
// job per day — plus a section literally headed "Internal — do NOT surface" and
// the assistant's own loose ends. Those items still need a verdict and still stay in the
// notepad; they just do not each deserve an agent's startup cost. So: batch them
// by section. User-actionable sections keep one verifier per item, unchanged.
//
// This changes what the run COSTS, never what the brief SAYS — every item still
// gets a status and an evidence line, and the fail-safe below is per item, so a
// dead batch marks its group unverifiable and can never drop one from the pad.
// Scope (which items are tracked at all) remains the user's call.
const ACTIONABLE_SECTION = /^(action items|pending replies)/i
const isActionable = (it) => ACTIONABLE_SECTION.test(String(it.section || '').trim())
const solo = items.filter(isActionable)
const rest = items.filter((it) => !isActionable(it))

// Group by section first so one agent's items share a subject, then cap the
// group — a verifier holding too many items drifts back toward the output-size
// failure the chunked parse above was built to dodge.
const VERIFY_BATCH = 6
const bySection = new Map()
for (const it of rest) {
  const k = String(it.section || '').trim()
  if (!bySection.has(k)) bySection.set(k, [])
  bySection.get(k).push(it)
}
const batches = []
for (const [section, group] of bySection) {
  for (let i = 0; i < group.length; i += VERIFY_BATCH) batches.push({ section, items: group.slice(i, i + VERIFY_BATCH) })
}
log(`verify fan-out: ${items.length} items -> ${solo.length} solo + ${batches.length} batch = ${solo.length + batches.length} agents (was ${items.length})`)

const BATCH_VERDICT_SCHEMA = {
  type: 'object',
  required: ['verdicts'],
  properties: {
    verdicts: {
      type: 'array',
      items: {
        type: 'object',
        required: ['id', 'status', 'evidence'],
        properties: {
          id: { type: 'integer', description: 'the id of the item this verdict is for' },
          status: { enum: ['open', 'resolved', 'unverifiable'] },
          evidence: { type: 'string', description: 'one line: what was checked, what was found' },
        },
      },
    },
  },
}

const batchVerifyPrompt = (b) => `You are a verification checker for ${user}'s daily brief. Decide, for EACH item below, whether it is still open. Run each item's done-check separately and return exactly ${b.items.length} verdicts, one per id. Never merge two items, never skip one, never invent one.

All items below are from ${NOTEPAD}, section "${b.section}".

${b.items.map((it) => `--- id ${it.id} ---\n${it.text}\n${it.verify ? `Recorded done-check for id ${it.id} — run exactly this, nothing else:\n${it.verify}` : `No recorded done-check for id ${it.id}: derive it from the item's authoritative source (gh for GitHub state, gws for Gmail, Slack history, URL status) and run it.`}`).join('\n\n')}

Verdict rules, applied per item:
- "resolved" requires positive evidence the item was handled per ${user}'s conventions (for email: the thread is no longer in INBOX counts as handled even with no reply sent).
- "open" when the source confirms it still needs them.
- "unverifiable" when you cannot reach the source (auth failure, API down). Never guess in either direction.`

const [soloVerdicts, batchVerdicts, gathered] = await parallel([
  () => parallel(solo.map((it) => () =>
    agent(verifyPrompt(it), { label: `verify:${it.id}`, phase: 'Verify', schema: VERDICT_SCHEMA })
      // A dead verifier must not silently drop an item — fail safe to unverifiable.
      .then((v) => ({ item: it, verdict: v || { status: 'unverifiable', evidence: 'verifier agent failed' } }))
  )),
  () => parallel(batches.map((b) => () =>
    agent(batchVerifyPrompt(b), { label: `verify:batch:${b.items[0].id}`, phase: 'Verify', schema: BATCH_VERDICT_SCHEMA })
      // Same fail-safe, applied per item rather than per agent: a batch that dies
      // or answers short marks only the items it missed, and marks them
      // unverifiable — never resolved — so a crash can never drop one from the pad.
      .then((res) => {
        const byId = new Map((res?.verdicts || []).filter((v) => v && Number.isInteger(v.id)).map((v) => [v.id, v]))
        return b.items.map((it) => ({
          item: it,
          verdict: byId.get(it.id) || { status: 'unverifiable', evidence: 'batch verifier returned no verdict for this item' },
        }))
      })
  )),
  () => parallel(GATHERERS.map((g) => () =>
    agent(g.prompt, { label: `gather:${g.key}`, phase: 'Gather', schema: FINDINGS_SCHEMA })
  )),
])

const verdicts = [...soloVerdicts.filter(Boolean), ...batchVerdicts.filter(Boolean).flat()]

const open = verdicts.filter((v) => v.verdict.status === 'open')
const resolved = verdicts.filter((v) => v.verdict.status === 'resolved')
const unverifiable = verdicts.filter((v) => v.verdict.status === 'unverifiable')
const findings = gathered.filter(Boolean)
log(`verified: ${open.length} open, ${resolved.length} resolved, ${unverifiable.length} unverifiable; ${findings.length}/3 gatherers returned`)

// ---------------------------------------------------------------- Compose
// Barrier is intentional: the brief must reflect ALL verdicts and findings.
// The composer never sees resolved items as open — that's the gate.

phase('Compose')

const COMPOSE_SCHEMA = {
  type: 'object',
  required: ['delivered', 'summary'],
  properties: {
    delivered: { type: 'boolean' },
    summary: { type: 'string', description: 'one line: what was delivered where, counts' },
  },
}

const composed = await agent(
  `You are composing and delivering ${user}'s daily brief for ${date}. Read these first: ${HANDBOOK}/notepad.md, ${HANDBOOK}/brief-delivery.md, ${PREFS}.

INPUT (already verified — do not re-litigate verdicts):

Open items (carry forward verbatim, evidence may inform wording):
${JSON.stringify(open, null, 2)}

Unverifiable items (carry forward, labeled "(unverified — source unreachable ${date})"; if the item text already carries 2+ such labels from prior dates, surface it once asking the user to confirm-or-drop):
${JSON.stringify(unverifiable, null, 2)}

Resolved items (do NOT surface as open; list one-liners under Notes → "Resolved this run" with their evidence, and record them in the activity log):
${JSON.stringify(resolved, null, 2)}

New findings from triage:
${JSON.stringify(findings.map((f) => f.findings).flat(), null, 2)}

TASKS, in order:
1. Rewrite ${NOTEPAD} per ${HANDBOOK}/notepad.md: open + unverifiable items carried with their verify:/added: lines intact (when a verdict has derivedVerify set, write it as that item's verify: line — this migrates legacy items); new findings added with their verify: line and "added: ${date}"; resolved items removed, one-liners under Notes.
2. Format the brief and select its contents per ${PREFS} — read it in full and follow it (a rule-banned item stays on the notepad if still open, but is excluded from the delivered brief; record each exclusion in the activity log). Archive to ~/briefs/${user}/${date}.md and deliver via the user's channel (Slack bot CLI — see CLAUDE.md).
3. Only after step 2's delivery is confirmed: rewrite ${NOTEPAD} once more, applying the "After delivery" rule in ${HANDBOOK}/notepad.md — empty the To Brief section (delivered one-shots are spent; leave the header with "(none)") and prune resolved Notes one-liners older than this run. Touch nothing else. If delivery failed, skip this step so nothing is lost.
4. Append this run to ${ACTIVITY_LOG}: resolutions with evidence, gatherer action summaries (${JSON.stringify(findings.map((f) => f.actionsTaken))}), and the delivery record.`,
  { label: 'compose-deliver', phase: 'Compose', schema: COMPOSE_SCHEMA }
)

return {
  date,
  user,
  open: open.length,
  resolved: resolved.length,
  unverifiable: unverifiable.length,
  delivered: composed?.delivered ?? false,
  summary: composed?.summary ?? 'composer failed — brief NOT delivered',
}
