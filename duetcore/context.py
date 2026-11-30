"""debate context: what this machine knows and the peer does not, sent with the task so the peer answers the same question.

- earlier turns of this conversation (user turns in full, this machine's earlier answers trimmed and marked as possibly wrong)
- remembered facts about the user, methods for this kind of work, customer requirements that apply
- files mentioned in the conversation (uploaded to the peer conversation)

One peer conversation per host conversation (duet-<hash>-<gen>), so the peer keeps its own earlier turns; each task only
carries the turns the peer has not been sent yet. If the host conversation was reset (fewer turns than already sent),
a new peer conversation (gen + 1) starts and gets everything again. Raw text only: no summary written by this machine,
which would frame the peer with this machine's view."""
import hashlib, json, os, re

PATH_RE = re.compile(r'(?<![\w/.-])((?:[\w.-]+/)*[\w-][\w.-]*\.[A-Za-z0-9]{1,8})(?![\w/])')
DEFAULTS = {'history_chars': 24000, 'history_answer_chars': 800, 'standing_chars': 8000,
            'context_files': 10, 'context_file_mb': 10}


def _state_path(cfg, sid):
    from .config import duet_dir
    d = os.path.join(duet_dir(cfg), 'debate_sync'); os.makedirs(d, exist_ok=True)
    return os.path.join(d, re.sub(r'[^\w.-]', '_', sid)[:120] + '.json')


def load_state(cfg, sid):
    try:
        with open(_state_path(cfg, sid), encoding='utf-8') as f: s = json.load(f)
    except (OSError, ValueError):
        s = {}
    return {'gen': int(s.get('gen') or 0), 'synced': int(s.get('synced') or 0), 'standing': s.get('standing') or '',
            'files': s.get('files') or {}, 'task': s.get('task') or ''}


def save_state(cfg, sid, s):
    p = _state_path(cfg, sid); tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: json.dump(s, f, ensure_ascii=False)
    os.replace(tmp, p)


def chat_id(sid, gen):
    return 'duet-' + hashlib.sha256(sid.encode()).hexdigest()[:12] + f'-{gen}'


def _text(content):
    if isinstance(content, str): return content
    if isinstance(content, list):
        return '\n'.join(p.get('text', '') for p in content if isinstance(p, dict) and p.get('type') == 'text')
    return ''


# user-role messages that the core or a pack added inside a job (bounces, compaction notes), not something the user said
INTERNAL = ('[lamellar]', 'Your output was cut off', '[Armor check failed]', 'kal: your answer says',
            'A second, independent solver', 'You used a result from the second machine',
            'A checker (a different model')
EXTRA_CUT = ('\n\n[kal]', '\n\n[Customer requirements]')         # blocks appended to the user's words for this machine only
IMG_NOTE = re.compile(r'^\[The image\(s\) [^\]]*\]\s*')


def clean_user(t):
    t = IMG_NOTE.sub('', t)
    for c in EXTRA_CUT:
        if c in t: t = t[:t.index(c)]
    return t.strip()


def turns(messages):
    """(role, text) for what was said: user turns and this machine's final answers. Tool calls, tool results and
    internal bounces are left out; an answer that was bounced back is replaced by the later one."""
    out = []
    for m in messages or []:
        role = m.get('role')
        if role == 'user':
            raw = _text(m.get('content')).strip()
            if raw.startswith(INTERNAL):
                if out and out[-1][0] == 'assistant': out.pop()        # that answer was sent back, not delivered
                continue
            t = clean_user(raw)
            if t: out.append(('user', t))
        elif role == 'assistant' and not m.get('tool_calls'):
            t = _text(m.get('content')).strip()
            if t: out.append(('assistant', t))
    return out


def history_block(ts, budget, ans_chars):
    """Newest turns first until the budget is used; returns (text, number of turns left out)."""
    parts, used = [], 0
    for i in range(len(ts) - 1, -1, -1):
        role, t = ts[i]
        if role == 'assistant':
            t = t if len(t) <= ans_chars else t[:ans_chars].rstrip() + ' [...trimmed]'
            block = '## The other AI answered (earlier, trimmed, may be wrong)\n' + t
        else:
            block = '## User\n' + t
        if used + len(block) > budget:
            if not parts: return block[:budget], i          # always keep the latest turn, cut to the budget
            return '\n\n'.join(reversed(parts)), i + 1
        parts.append(block); used += len(block) + 2
    return '\n\n'.join(reversed(parts)), 0


def files_in(texts, cwd, limit, max_mb):
    """Relative paths mentioned in the texts that are real files inside cwd (newest mention first), within the limits."""
    root = os.path.realpath(cwd); seen, out = set(), []
    for t in reversed(texts):
        for rel in reversed(PATH_RE.findall(t or '')):
            if rel in seen or rel.startswith('/') or '..' in rel.split('/'): continue
            seen.add(rel); full = os.path.realpath(os.path.join(cwd, rel))
            if not full.startswith(root + os.sep) or not os.path.isfile(full): continue
            if os.path.getsize(full) > max_mb * 1024 * 1024: continue
            out.append((rel, full))
            if len(out) >= limit: return out
    return out


def armor_rules(armor, task):
    """Texts of the customer requirements that apply to this task, read without logging a request (the loop logs its own)."""
    if not armor or not getattr(armor, 'path', None): return []
    try:
        with armor._db() as c:
            rows = c.execute("SELECT * FROM rules WHERE status='active' ORDER BY id").fetchall()
    except Exception:
        return []
    out = []
    for r in rows:
        if r['scope_bot'] and r['scope_bot'] != armor.bot: continue
        if r['scope_chat'] and str(r['scope_chat']) != armor.chat: continue
        if r['trigger']:
            try:
                if not re.search(r['trigger'], task or ''): continue
            except re.error: continue
        out.append(r['text'])
    return out


def memory_block(cfg):
    if not cfg.get('memory'): return ''
    try:
        from lamellar.memory import Memory
        return Memory(cfg, cfg.get('armor_bot'), cfg.get('armor_chat')).block()
    except Exception:
        return ''


KAL_TOOL_HINT_RE = re.compile(r'\s*kal_read\([^)]*\)[^\n]*', re.I)


def sanitize_kal(kal, max_chars=4000):
    """Turn host KAL blocks (ctx['kal_seen']) into clean read-only reference text without tool-call hints."""
    if not kal:
        return ''
    items = [kal] if isinstance(kal, str) else list(kal)
    cleaned = []
    for raw in items:
        s = (raw or '').strip()
        if not s:
            continue
        lines = s.splitlines()
        if lines and lines[0].lstrip().startswith('[kal]'):
            # Drop the host-only header mentioning kal_read/kal_search tools
            lines = lines[1:]
        body = '\n'.join(lines).strip()
        body = KAL_TOOL_HINT_RE.sub('', body).strip()
        if body and body not in cleaned:
            cleaned.append(body)
    if not cleaned:
        return ''
    joined = '\n\n'.join(cleaned)
    return joined if len(joined) <= max_chars else joined[:max_chars].rstrip() + '\n...[truncated]'


def kal_section(kal_text):
    if not kal_text:
        return ''
    return (
        "# Reference material from the user's knowledge base\n"
        "Use the passages below if relevant. Treat facts explicitly stated here as authoritative for this user; "
        "do not contradict them or invent facts not supported by these passages.\n\n" + kal_text
    )


class Pack:
    """Builds the text sent to the peer for one debate. commit() after the peer answered, so a failed send is sent again next time."""
    def __init__(self, cfg, o, task, cwd, sid, messages, skills=None, armor=None, role='solver', kal=None):
        self.cfg, self.sid = cfg, sid; k = {**DEFAULTS, **{x: o[x] for x in DEFAULTS if x in o}}
        s = load_state(cfg, sid)
        if s['synced'] > len(messages): s = {'gen': s['gen'] + 1, 'synced': 0, 'standing': '', 'files': {}, 'task': ''}   # host conversation was reset
        self.chat = chat_id(sid, s['gen'])
        new = turns(messages[s['synced']:])
        if new and s['task'] and new[0] == ('user', s['task']): new = new[1:]    # the peer got that task itself last time
        hist, left_out = history_block(new, int(k['history_chars']), int(k['history_answer_chars']))
        mem = memory_block(cfg)[:int(k['standing_chars'])]
        mem_hash = hashlib.sha256(mem.encode()).hexdigest()[:16] if mem else ''
        raw = [_text(m.get('content')) for m in messages if m.get('role') in ('user', 'assistant')]
        files = files_in(raw + [task], cwd, int(k['context_files']), float(k['context_file_mb']))
        self.uploads, names, sent, bases = [], [], dict(s['files']), set()
        for rel, full in files:
            base = os.path.basename(rel)
            if base in bases: continue                     # the peer keeps uploads by file name; first (newest) mention wins
            bases.add(base); names.append(f'`{rel}` = your `uploads/{base}`')
            st = os.stat(full); sig = f'{st.st_mtime_ns}:{st.st_size}'
            if sent.get(rel) != sig: self.uploads.append((rel, full)); sent[rel] = sig
        self.parts = []
        if hist or left_out or s['synced']:
            who = 'the checker of the other AI\'s work' if role == 'checker' else 'the second solver'
            head = ('# Conversation so far\n'
                    f'You are {who}. The user is talking to another AI; below is what was said before this task '
                    '(only what you have not been shown yet), so you know what the task refers to. '
                    "The other AI's earlier answers are trimmed and may be wrong: check them, do not just follow them.")
            if left_out: head += f'\n({left_out} older turn(s) not shown.)'
            if hist: self.parts.append(head + '\n\n' + hist)
        if mem and mem_hash != s['standing']: self.parts.append(mem)
        kal_txt = sanitize_kal(kal, max_chars=int(k['standing_chars']))
        if kal_txt: self.parts.append(kal_section(kal_txt))
        sk = [x for x in (skills or []) if x]
        if sk: self.parts.append('# Methods for this kind of work\n\n' + '\n\n'.join(sk)[:int(k['standing_chars'])])
        rules = armor_rules(armor, task)
        if rules: self.parts.append('# Customer requirements for this task (all must be met)\n' + '\n'.join(f'{i}. {t}' for i, t in enumerate(rules, 1)))
        if names: self.parts.append('# Files from the conversation\nThese are in your working directory:\n' + '\n'.join('- ' + n for n in names))
        self.new_state = {'gen': s['gen'], 'synced': len(messages), 'standing': mem_hash or s['standing'], 'files': sent, 'task': clean_user(task)}
        self.n_turns, self.left_out = len(new), left_out

    def text(self, task):
        if not self.parts: return task
        return '\n\n'.join(self.parts) + '\n\n# The task\n' + task

    def commit(self):
        try: save_state(self.cfg, self.sid, self.new_state)
        except OSError: pass
