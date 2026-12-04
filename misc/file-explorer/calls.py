"""Voice calls for the conversations page.

A call is one Slack DM thread, one GPT-Live session and one Claude session. The voice bridge
in this repo (`voice-bridge/bridge.py`) writes `calls/<thread_ts>.jsonl` in its own folder with
every event of the call: transcript lines, delegations, appends, the Claude turns, tool calls
and turn results.

server.py calls configure() once, then list_calls() for the index and render_call() for detail.
With no calls folder the lists are empty and server.py hides the Calls tab.
"""
import html
import json
import time
from datetime import datetime
from pathlib import Path

_cfg = {'calls_dir': None, 'sessions_file': None, 'agent_name': 'the agent'}


def configure(calls_dir=None, sessions_file=None, agent_name=None):
    """calls_dir: the bridge's calls/ folder. sessions_file: the Slack bot's .sessions.json
    (thread_ts -> session id), used when a record carries no session id of its own.
    agent_name: what to call the Claude side of the call."""
    _cfg['calls_dir'] = Path(calls_dir) if calls_dir else None
    _cfg['sessions_file'] = Path(sessions_file) if sessions_file else None
    if agent_name:
        _cfg['agent_name'] = agent_name


def available():
    d = _cfg['calls_dir']
    return bool(d and d.is_dir())


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

def _session_for(thread_ts):
    try:
        return json.loads(_cfg['sessions_file'].read_text()).get(thread_ts)
    except Exception:
        return None


def _read_record(path):
    events = []
    with open(path) as fh:
        for line in fh:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


def _summary(thread_ts, events):
    start = events[0]
    end = next((e for e in events if e['kind'] == 'end'), None)
    live = any(e['kind'] == 'live_session' for e in events) and end is None and time.time() - events[-1]['t'] < 3600
    asks = [e.get('last_caller', '') for e in events if e['kind'] == 'delegation']
    mins = end['minutes'] if end else (events[-1]['t'] - start['t']) / 60
    return {'id': f'call/{thread_ts}', 'thread_ts': thread_ts, 'kind': 'call', 'source': 'Call',
            'mtime': start['t'], 'caller': start.get('caller', ''), 'minutes': mins, 'live': live,
            'delegations': len(asks),
            'preview': (asks[0] if asks else 'nothing delegated'),
            'session_id': next((e.get('session_id') for e in events if e['kind'] == 'claude_session'), None) or _session_for(thread_ts),
            'model': next((e.get('model') for e in events if e.get('model')), ''),
            'channel': start.get('channel', '')}


def _all_events():
    calls = {}
    if available():
        for f in _cfg['calls_dir'].glob('*.jsonl'):
            try:
                ev = _read_record(f)
            except OSError:
                continue
            if ev and ev[0].get('kind') == 'start':
                calls[f.stem] = ev
    return calls


def list_calls():
    return sorted((_summary(ts, ev) for ts, ev in _all_events().items()), key=lambda s: s['mtime'], reverse=True)


def load_call(thread_ts):
    calls = _all_events()
    ev = calls.get(thread_ts)
    if not ev:
        return None
    return _summary(thread_ts, ev), ev


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

CSS = """<style>
  .call-detail { max-width: 860px; margin: 0 auto; }
  .call-head { border-bottom: 1px solid var(--border-subtle); padding-bottom: 18px; margin-bottom: 18px; }
  .call-head h1 { font-family: var(--font-prose); font-size: 24px; font-weight: 700; margin: 0 0 8px; }
  .call-meta { display: flex; flex-wrap: wrap; gap: 6px 16px; font-family: var(--font-mono); font-size: 12px; color: var(--text-secondary); }
  .call-meta a { color: var(--accent); text-decoration: none; }
  .call-toggle { display: block; margin-top: 14px; font-family: var(--font-mono); font-size: 12px; color: var(--text-tertiary); cursor: pointer; user-select: none; }
  .call-toggle input { vertical-align: -1px; margin-right: 6px; }
  .call-ev { display: grid; grid-template-columns: 48px 72px 1fr; gap: 12px; padding: 9px 0; border-bottom: 1px solid rgba(212,165,116,.08); align-items: start; }
  .call-ev .t { font-family: var(--font-mono); font-size: 11.5px; color: var(--text-tertiary); padding-top: 3px; }
  .call-ev .who { font-family: var(--font-mono); font-size: 11px; padding-top: 3px; white-space: nowrap; }
  .call-ev[data-lane=caller] .who { color: var(--accent); }
  .call-ev[data-lane=voice] .who { color: var(--text-secondary); }
  .call-ev[data-lane=agent] .who { color: #b7a6ee; }
  .call-ev .body { min-width: 0; font-family: var(--font-prose); font-size: 14.5px; line-height: 1.55; color: var(--text-primary); overflow-wrap: anywhere; }
  .call-ev[data-lane=caller] .body { font-weight: 600; }
  .call-ev .tag { font-family: var(--font-mono); font-size: 10.5px; color: var(--text-tertiary); margin-left: 8px; }
  .call-ev .tag.spoken { color: var(--status-green); }
  .call-ev .body pre { font-family: var(--font-mono); font-size: 12px; white-space: pre-wrap; margin: 4px 0 0; color: var(--text-secondary); background: var(--bg-elevated); padding: 8px 10px; border-radius: 6px; }
  .call-ev .body details summary { cursor: pointer; color: var(--text-tertiary); font-size: 12.5px; font-family: var(--font-mono); }
  .call-ev.work .body { color: var(--text-secondary); font-size: 13.5px; }
  .call-ev.work .body b { font-family: var(--font-mono); font-weight: 500; color: var(--text-primary); }
  .call-ev.sys { grid-template-columns: 48px 1fr; }
  .call-ev.sys .body { color: var(--text-tertiary); font-size: 12.5px; font-family: var(--font-mono); }
  .call-ev.answer .body { border-left: 3px solid var(--status-green); padding-left: 10px; }
  .call-ev.ask .body { border-left: 3px solid var(--accent); padding-left: 10px; font-weight: 400; color: var(--text-secondary); font-size: 13.5px; }
  .call-detail.hide-work .call-ev.work { display: none; }
  .call-note { font-size: 13px; color: var(--text-tertiary); border-left: 2px solid var(--border); padding-left: 10px; margin: 12px 0 0; }
  @media (max-width: 700px) { .call-ev { grid-template-columns: 44px 1fr; } .call-ev .who { grid-column: 2; } .call-ev .body { grid-column: 1 / -1; } }
</style>"""


def _mmss(sec):
    sec = max(0, int(sec))
    return f'{sec // 60}:{sec % 60:02d}'


def _e(s):
    return html.escape(str(s or ''))


def _row(t, lane, who, body, cls=''):
    return (f'<div class="call-ev {cls}" data-lane="{lane}"><span class="t">{t}</span>'
            + (f'<span class="who">{_e(who)}</span>' if who is not None else '') + f'<div class="body">{body}</div></div>')


def _simplify(events):
    """Three parties: the caller, the voice, and the agent. Everything else is plumbing and gets folded or dropped."""
    # The final answer exists twice: as the agent's last text block and in the turn result. Show it once,
    # on the text block carrying the turn's timing and cost.
    events = [dict(e) for e in events]
    for i, e in enumerate(events):
        if e['kind'] != 'turn_done' or not e.get('final'):
            continue
        key = e['final'].strip()[:100].rstrip()
        for j in range(i - 1, -1, -1):
            c = events[j]
            if c['kind'] == 'claude_text' and c.get('text', '').strip().startswith(key):
                c['spoken'] = True; c['seconds'] = e.get('seconds'); c['cost'] = e.get('cost')
                e['kind'] = 'dropped'
                break
    seen_session = False
    out = []
    for ev in events:
        k = ev['kind']
        if k == 'dropped':
            continue
        if k in ('slack_post', 'live_session', 'live_closed', 'claude_exit', 'steer', 'fast_facts', 'claude_spawn'):
            continue
        if k == 'claude_session':
            if seen_session:
                continue
            seen_session = True
        if k == 'append' and ev.get('channel') != 'instructions' and not str(ev.get('content', '')).startswith('Background'):
            continue   # thinking/commentary appends duplicate the agent's own text and tool calls
        out.append(ev)
    return out


def _event_html(ev, t0, caller):
    k = ev['kind']; t = _mmss(ev['t'] - t0)
    approx = ' <span class="tag">time approximate</span>' if ev.get('approx') else ''
    trunc = ''
    agent = _e(_cfg['agent_name'])
    if k == 'transcript':
        if ev.get('role') == 'caller':
            return _row(t, 'caller', caller, _e(ev.get('text')) + approx)
        return _row(t, 'voice', 'voice', _e(ev.get('text')) + approx)
    if k == 'delegation':
        body = f'asked {agent}: {_e(ev.get("last_caller"))}'
        if ev.get('slice'):
            body += f'<details><summary>what {agent} was sent</summary><pre>{_e(ev["slice"])}</pre></details>'
        return _row(t, 'voice', 'voice', body, 'ask')
    if k == 'append':
        return _row(t, 'voice', 'voice', f'<span class="tag">told the voice</span> {_e(ev.get("content"))}{trunc}', 'work')
    if k == 'claude_turn':
        return _row(t, 'agent', agent, f'<details><summary>the turn {agent} received{" (steering a running turn)" if ev.get("steering") else ""}</summary><pre>{_e(ev.get("text"))}</pre></details>', 'work')
    if k == 'claude_text':
        if ev.get('spoken'):
            cost = f' · ${ev["cost"]:.2f}' if ev.get('cost') else ''
            timing = f' · {ev["seconds"]}s{cost}' if ev.get('seconds') else ''
            return _row(t, 'agent', agent, _e(ev.get('text')) + f' <span class="tag spoken">→ spoken{timing}</span>', 'answer')
        return _row(t, 'agent', agent, _e(ev.get('text')) + ' <span class="tag">status only</span>', 'work')
    if k == 'tool_use':
        return _row(t, 'agent', agent, f'<b>{_e(ev.get("name"))}</b><details><summary>input</summary><pre>{_e(ev.get("input"))}</pre></details>', 'work')
    if k == 'turn_done':
        cost = f' · ${ev["cost"]:.2f}' if ev.get('cost') else ''
        return _row(t, 'agent', agent, _e(ev.get('final')) + f' <span class="tag spoken">→ spoken · {ev.get("seconds", "?")}s{cost}</span>{trunc}', 'answer')
    if k == 'claude_session':
        return _row(t, None, None, f"{agent}'s session: <a href=\"/conversations/{_e(ev.get('session_id'))}\">{_e(ev.get('session_id'))[:8]}</a>", 'sys')
    if k == 'start':
        return _row(t, None, None, f'call from {_e(ev.get("caller"))}', 'sys')
    if k == 'end':
        return _row(t, None, None, f'call ended · {ev.get("minutes")} min', 'sys')
    if k == 'parked':
        return _row(t, None, None, 'page dropped, line held', 'sys')
    if k == 'reattached':
        return _row(t, None, None, 'page back', 'sys')
    if k == 'claude_crash':
        return _row(t, None, None, f"{agent}'s reader crashed: {_e(ev.get('error'))}", 'sys')
    return ''


def _audio_html(thread_ts):
    """Stereo recording of the call (caller left, agent right), when the bridge wrote one."""
    for ext in ('mp3', 'wav'):
        f = _cfg['calls_dir'] / f'{thread_ts}.{ext}'
        if f.exists():
            return (f'<div class="call-audio"><audio controls preload="metadata" style="width:100%;margin-top:10px" '
                    f'src="/raw{_e(str(f))}"></audio></div>')
    return ''


def render_call(thread_ts):
    loaded = load_call(thread_ts)
    if not loaded:
        return None
    meta, events = loaded
    t0 = events[0]['t']
    dt = datetime.fromtimestamp(t0)
    links = []
    if meta.get('channel'):
        links.append(f'<a href="https://slack.com/archives/{_e(meta["channel"])}/p{thread_ts.replace(".", "")}" target="_blank">Slack thread ↗</a>')
    if meta.get('session_id'):
        links.append(f'<a href="/conversations/{_e(meta["session_id"])}">{agent}\'s full session →</a>')
    agent = _e(_cfg['agent_name'])
    asks = meta['delegations']
    rows = ''.join(_event_html(ev, t0, meta['caller']) for ev in _simplify(events))
    return CSS + f"""<div class="call-detail" id="callDetail">
      <div class="conv-detail-topbar"><a href="/conversations" class="conv-detail-back">&larr; All conversations</a></div>
      <div class="call-head">
        <h1>Call with {_e(meta["caller"])}, {dt.strftime("%A %-d %B, %-H:%M")}</h1>
        <div class="call-meta">
          <span>{meta["minutes"]:.1f} min</span><span>{asks} ask{"s" if asks != 1 else ""} sent to {agent}</span>
          {f'<span>{_e(meta["model"])}</span>' if meta.get("model") else ''}
          {'<span class="conv-live-indicator"><span class="conv-live-dot"></span>live</span>' if meta.get('live') else ''}
          {''.join(links)}
        </div>
        <label class="call-toggle"><input type="checkbox" id="showWork" checked> show {agent}'s working: tool calls, status lines, the turn text</label>
        {_audio_html(thread_ts)}
      </div>
      {rows}
    </div>
    <script>
    (function() {{
      var root = document.getElementById('callDetail'), box = document.getElementById('showWork');
      box.checked = localStorage.getItem('callWork') !== 'off';
      function apply() {{ root.classList.toggle('hide-work', !box.checked); localStorage.setItem('callWork', box.checked ? 'on' : 'off'); }}
      box.addEventListener('change', apply); apply();
    }})();
    </script>"""
