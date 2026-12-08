"""checker (maker-checker): this machine is the maker and does the task as usual; when it has an answer, the peer (the
checker, another model on another machine) reviews the answer and the files the job created or changed, and reports
problems and suggestions. Must-fix problems are sent back to the maker to fix (at most max_rounds), then checked again.
The user gets the maker's answer with the checker's verdict, open problems and suggestions at the end.

The checker gets the same background as a debate peer (context.Pack: earlier turns, memory, skills, requirements,
files mentioned) in its own peer conversation, separate from the debate one."""
import os, re, threading, time
from . import config, context as _context, log, peer as _peer
from .debate import words, _emit

SKIP_DIRS = {'uploads', 'delegated', '.git', '.venv', 'venv', 'node_modules', '__pycache__', '.cache', '.pytest_cache', '.mypy_cache'}

REVIEW = ('# Your job: checker\n'
          'Another AI (the maker) did the task above. You are the checker: review its work, do not redo the whole task.\n'
          '- Open the files listed, run or test them when you can, check every requirement of the task. Recompute the key '
          'numbers yourself FROM THE SOURCE FILES (the inputs the maker read), not from the maker\'s output. Put the file '
          'name near the start of each command you run, so it shows in your work log.\n'
          '- Any number in the result that is not computed from the source data (an estimate, an assumption, an average used as '
          'a balance, a plug figure that makes totals agree) is a must-fix problem, unless the task asked for an estimate. '
          'Saying "estimated" does not make it acceptable.\n'
          '- Check names and facts against the sources too (company, bank, account names, dates); anything not in the sources '
          'and not given by the user is a must-fix problem.\n'
          '- A must-fix problem is a real error: wrong result, broken code, a requirement not met, something missing. '
          'Only call it must-fix when you are confident; style and taste are suggestions, not problems.\n'
          '- Suggestions are concrete changes that would make the work better (clearer, faster, safer, simpler, more useful '
          'to the user), each one saying what to change. No praise, no restating what is already good; "none" if you have none.\n'
          '- Every problem and every suggestion ends with  evidence: "exact words"  copied from the maker\'s answer, a file or '
          'your command output, so it can be checked. Do not claim the maker said or did something you cannot quote.\n\n'
          'Reply in this format. First a TRACE section: one line per key figure in the result (totals, balances, every '
          'balance-sheet or summary line), saying where it comes from in the sources (sheet / rows / formula, or the task text itself), or NO SOURCE '
          'when it is an invented/unverified number not computed from the source data or task (if there are no figures to trace, write "none").\n'
          'Keep the words TRACE / VERDICT / PROBLEMS / SUGGESTIONS / NO SOURCE / must-fix / minor as they are, but write '
          'everything else in the same language as the task (a task in Chinese: Traditional Chinese):\n'
          'TRACE:\n- <figure> = <where it comes from> (or NO SOURCE)\n'
          'VERDICT: PASS (no must-fix problem) or VERDICT: FIX (at least one)\n'
          'PROBLEMS:\n1. [must-fix] where - what is wrong - how to fix - evidence: "..."\n2. [minor] ... - evidence: "..."\n(or "none")\n'
          'SUGGESTIONS:\n1. ... - evidence: "..."\n(or "none")')
FORMAT_AGAIN = ('Your reply did not follow the format. The files are in your working directory under uploads/ '
                '(list them if unsure). Review again and reply exactly as: VERDICT: PASS or VERDICT: FIX, then PROBLEMS:, then SUGGESTIONS:.')
RECHECK = ('# The maker revised its work\n'
           'Its new answer:\n-----\n{answer}\n-----\n{files}\n'
           'Check again: are your must-fix problems really fixed, and did the change break anything else? '
           'If the maker says one of your problems is NOT REAL, judge its reason fairly: if the maker is right, drop that problem. '
           'Same format (with evidence):\n'
           'VERDICT: PASS or VERDICT: FIX, then PROBLEMS:, then SUGGESTIONS:.')
BOUNCE = ('A checker (a different model on another machine) reviewed your work and reports problems:\n-----\n{review}\n-----\n\n'
          'For each must-fix problem: verify it yourself against the source data. If it is real, fix it (the files too). If it '
          'is not real (wrong claim, wrong quote, not what you did), write one line at the very end exactly as  NOT REAL <number>: <why>. '
          'Minor problems and suggestions: apply them only if cheap and clearly better. Do not change things just to please the checker.\n'
          'IMPORTANT: Your reply goes directly to the user as the final answer (not to the checker). Output ONLY your complete final '
          'answer in the exact format the task asked for; do NOT include any preamble, verification notes, or commentary to the checker '
          '(any NOT REAL line at the end will be moved to the checker footer automatically).')
DEEPER = ('# Your check is not finished\n'
          'Your work log shows you did not open: {missing}. A verdict without reading the inputs is not a check. Open each of '
          'them now (read the code, load the data), recompute the key numbers from the sources, then reply again in the same '
          'format: VERDICT, PROBLEMS, SUGGESTIONS (with evidence).')
TOOL_LINE = ('\U0001f4c4', '\U0001f6e0', '\U0001f9ee', '\U0001f50e')          # reading / running / checking figures / searching
CODE_EXT = ('.py', '.js', '.ts', '.sh', '.php', '.sql', '.r', '.rb', '.go', '.java', '.c', '.cpp')
SYSTEM_DIRS = ('/usr/', '/lib', '/bin/', '/sbin/', '/etc/', '/proc/', '/sys/', '/dev/', '/opt/', '/snap/', '/var/lib/', '/run/')
PATH_RE = re.compile(r'''(?:(?<=[\s'"=(,])|^)((?:~|/|\./|\.\./)?[\w.\-/\u3400-\u9fff]+\.[A-Za-z0-9]{1,6})(?=[\s'"),;:]|$)''')
EVIDENCE_RE = re.compile(r'evidence\s*[:\uff1a]\s*["\u201c\u300c\u300e`]+(.+?)["\u201d\u300d\u300f`]+', re.I | re.S)
ITEM_RE = re.compile(r'^\s*(?:[-*]\s*)?\**\s*(\d+)[.)\u3001]\s*', re.M)
NOT_REAL_RE = re.compile(r'^\s*[-*>]*\s*\**\s*NOT\s+REAL\s*#?(\d+)\s*\**\s*[:\uff1a]\s*(.+?)\s*$', re.I | re.M)
VERDICT_RE = re.compile(r'^\s*[*#>]*\s*verdict\s*\**\s*[:=\uff1a]\s*\**\s*(pass|fix)\b', re.I | re.M)
SECTION_RE = re.compile(r'^\s*[*#>]*\s*(trace|problems|suggestions)\s*\**\s*[:\uff1a]\s*\**', re.I | re.M)
NONE_RE = re.compile(r'^\s*[(\uff08]?\s*(none|n/?a|nil|\u7121|\u5187|\u6ca1\u6709|\u6c92\u6709)\s*[)\uff09.\u3002]?\s*$', re.I)


def parse(review, has_sources=True):
    """VERDICT / PROBLEMS / SUGGESTIONS of a review. verdict: 'pass', 'fix' or None (format not followed)."""
    t = review or ''; m = VERDICT_RE.findall(t)
    verdict = m[-1].lower() if m else None
    secs, marks = {'trace': '', 'problems': '', 'suggestions': ''}, list(SECTION_RE.finditer(t))
    for i, s in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(t)
        body = t[s.end():end].strip()
        body = VERDICT_RE.sub('', body).strip()
        secs[s.group(1).lower()] = '' if NONE_RE.match(body) else body
    must = len(re.findall(r'must[\s-]?fix', secs['problems'], re.I))
    if verdict is None and marks: verdict = 'fix' if must else 'pass'
    # a figure the checker itself traced to no source is a must-fix problem when working with source files
    nosrc = [l.strip(' -*\t') for l in secs['trace'].splitlines() if '=' in l and re.search(r'no\s+source', l, re.I)] if has_sources else []
    if nosrc and verdict is not None:
        add = '\n'.join(f'{len(items(secs["problems"])) + i + 1}. [must-fix] figure not computed from the source data: {x} - evidence: "{x.split("=")[0].strip()}"'
                         for i, x in enumerate(nosrc))
        secs['problems'] = (secs['problems'] + '\n' if secs['problems'] else '') + add
        must += len(nosrc); verdict = 'fix'
    return {'verdict': verdict, 'problems': secs['problems'], 'suggestions': secs['suggestions'], 'must_fix': must,
            'trace': secs['trace'], 'no_source': nosrc}


def snapshot(cwd, limit=5000):
    """{relative path: (mtime_ns, size)} for the working directory, without inputs, caches and other machines' files."""
    out, root = {}, os.path.realpath(cwd)
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not x.startswith('.'))
        for f in sorted(files):
            p = os.path.join(d, f)
            if os.path.islink(p): continue
            try: st = os.stat(p)
            except OSError: continue
            out[os.path.relpath(p, root)] = (st.st_mtime_ns, st.st_size)
            if len(out) >= limit: return out
    return out


def changed(before, after):
    return sorted(k for k, v in after.items() if before.get(k) != v)


def paths_in(text, cwd):
    """Real files named in a tool argument or a command (absolute, ~ or relative to cwd), without system files."""
    out = []
    for tok in PATH_RE.findall(text or ''):
        full = os.path.realpath(os.path.expanduser(tok) if tok.startswith(('~', '/')) else os.path.join(cwd, tok))
        if full.startswith(SYSTEM_DIRS) or '/site-packages/' in full or '/.cache/' in full: continue
        if os.path.isfile(full) and full not in out: out.append(full)
    return out


def norm(t):
    t = re.sub(r'(?<=\d),(?=\d)', '', (t or '').lower())             # 900,416 == 900416
    t = re.sub(r'(?<!\d)\.|\.(?!\d)', ' ', t)                          # keep decimal points only
    return re.sub(r'[^\w.]+', ' ', t).replace('_', ' ').strip()


def file_text(path, max_mb=2):
    """Searchable text of a file (utf-8 text, or the cell values of an .xlsx); '' when it cannot be read."""
    try:
        if os.path.getsize(path) > max_mb * 1024 * 1024: return ''
        if path.lower().endswith(('.xlsx', '.xlsm')):
            import openpyxl
            wb = openpyxl.load_workbook(path, read_only=True, data_only=False); parts = []
            for ws in wb.worksheets:
                parts.append(ws.title)
                for row in ws.iter_rows(values_only=True): parts.extend(str(v) for v in row if v is not None)
            return '\n'.join(parts)
        with open(path, 'rb') as f: b = f.read()
        if b'\0' in b[:4096]: return ''
        return b.decode('utf-8', 'replace')
    except Exception:
        return ''


def items(section):
    """Numbered items of a PROBLEMS / SUGGESTIONS section: [(number, text)]."""
    marks = list(ITEM_RE.finditer(section or ''))
    if not marks: return [(1, section.strip())] if (section or '').strip() else []
    return [(int(m.group(1)), section[m.start():(marks[i + 1].start() if i + 1 < len(marks) else len(section))].strip())
            for i, m in enumerate(marks)]


def label(section, hay, w):
    """Each item marked when its evidence is missing or cannot be found in what the maker produced / the checker saw."""
    out = []
    for _, it in items(section):
        q = EVIDENCE_RE.findall(it)
        if not q: it += ' ' + w['chk_no_evidence']
        elif not any(len(norm(x)) >= 2 and norm(x) in hay for x in q): it += ' ' + w['chk_bad_quote']
        out.append(it)
    return '\n'.join(out)


def not_real(answer):
    return {int(n): why for n, why in NOT_REAL_RE.findall(answer or '')}


class Checker:
    def __init__(self, cfg, o, task, cwd, peer=None, session='', messages=None, skills=None, armor=None, kal=None):
        self.cfg, self.o, self.task, self.cwd = cfg, o, task, cwd
        self.peer = peer or _peer.Peer(o)
        # own peer conversation (session + '#checker'), so debate and checker never share one
        self.ctx = _context.Pack(cfg, o, task, cwd, session + '#checker', messages or [], skills, armor, role='checker', kal=kal) if session else None
        self.chat = self.ctx.chat if self.ctx else 'duet-chk-' + os.urandom(6).hex()
        self.max_rounds = int(o.get('max_rounds') or 2); self.round = 0
        self.max_files = int(o.get('check_files') or 12); self.max_mb = float(o.get('context_file_mb') or 10)
        self.base = snapshot(cwd); self.sent = {}               # rel -> (mtime, size) already uploaded to the checker
        self.bounce = None; self.footer = None; self.done = False; self.t0 = time.time()
        self.reviews, self.peer_secs, self.first = [], 0.0, None
        self.max_sources = int(o.get('check_sources') or 6)
        self.read = [p for p in paths_in(task, cwd) if os.path.realpath(p) != os.path.realpath(cwd)]   # files the task names
        self.sources = []; self.log_lines = []; self.shallow = []; self.rebuttals = {}; self.changed_full = []

    # -- what the maker looked at (before_tool hook) --
    def note_tool(self, name, args):
        a = args or {}
        if name in ('read_file', 'doc_compare'): texts = [str(a.get(k) or '') for k in ('path', 'report', 'source')]
        elif name == 'bash': texts = [str(a.get('command') or '')]
        elif name == 'grep': texts = [str(a.get('path') or '')]
        else: return
        for t in texts:
            for f in ([os.path.realpath(t if os.path.isabs(t) else os.path.join(self.cwd, t))] if name != 'bash' and t else paths_in(t, self.cwd)):
                if os.path.isfile(f) and f not in self.read: self.read.append(f)

    # -- files the maker made --
    def _send(self, full, key, names, notes, rel):
        """Upload one file once per version. Returns the checker's path or None."""
        try: st = os.stat(full); sig = (st.st_mtime_ns, st.st_size)
        except OSError: notes.append(f'{rel} unreadable'); return None
        if st.st_size > self.max_mb * 1024 * 1024: notes.append(f'{rel} too big, not sent'); return None
        base = os.path.basename(full)
        if base in names and names[base] != key: notes.append(f'{rel} not sent (same name as {names[base]})'); return None
        names[base] = key
        if self.sent.get(key) != sig:
            got, why = self.peer.upload(self.chat, full)
            if not got: notes.append(f'{rel} could not be sent ({why})'); return None
            self.sent[key] = sig
        return 'uploads/' + base

    def _files(self):
        """Upload the files created or changed since the job started and the source files the maker read (new versions only).
        Returns (changed lines, source lines, notes)."""
        now = snapshot(self.cwd); rel = changed(self.base, now); lines, src, notes, names = [], [], [], {}
        self.changed_full = [os.path.realpath(os.path.join(self.cwd, r)) for r in rel]
        if len(rel) > self.max_files: notes.append(f'{len(rel) - self.max_files} more changed file(s) not sent'); rel = rel[:self.max_files]
        for r in rel:
            got = self._send(os.path.join(self.cwd, r), r, names, notes, r)
            if got: lines.append(f'- `{got}`' + (f" (the maker's `{r}`)" if r != os.path.basename(r) else ''))
        root = os.path.realpath(self.cwd) + os.sep; self.sources = []
        for full in self.read:
            if full in self.changed_full: continue
            if len(self.sources) >= self.max_sources: notes.append(f'{len(self.read) - len(self.sources)} more source file(s) not sent'); break
            shown = full[len(root):] if full.startswith(root) else full
            got = self._send(full, full, names, notes, shown)
            if got: self.sources.append(full); src.append(f"- `{got}` (the maker read `{shown}`)")
        return lines, src, notes

    def _files_block(self):
        lines, src, notes = self._files()
        b = []
        if src: b.append('# Source files (the inputs the maker read)\nAlready in your working directory; recompute from these:\n' + '\n'.join(src))
        if lines: b.append('# Files the maker created or changed\nThey are already in your working directory at these paths; read them there:\n' + '\n'.join(lines))
        if not b: b.append('# Files\nThe maker created or changed no files and read no source files.')
        if notes: b[-1] += '\n(' + '; '.join(notes) + ')'
        return '\n\n'.join(b)

    def _missing(self):
        """Files the checker should have opened but its work log never names: every source, and changed code files."""
        log = '\n'.join(l for l in self.log_lines if l.lstrip().startswith(TOOL_LINE))
        must = list(self.sources) + [f for f in self.changed_full[:self.max_files] if f.lower().endswith(CODE_EXT) and os.path.isfile(f)]
        # log lines of commands are cut at about 90 characters, so the name without its extension is enough
        miss = [os.path.basename(f) for f in must if os.path.splitext(os.path.basename(f))[0] not in log]
        if must and not log: return [os.path.basename(f) for f in must]
        return miss

    def _hay(self, answer):
        parts = [answer] + self.log_lines + [file_text(f) for f in self.sources + self.changed_full[:self.max_files]]
        return norm('\n'.join(parts))

    def _ask(self, text):
        _emit(event='peer_start', mode='checker', round=self.round, t=round(time.time() - self.t0, 1))
        r = self.peer.ask(self.chat, config.MARK + '\n' + text, stream=True); self.peer_secs += r.secs
        self.log_lines += list(getattr(r, 'log', None) or [])      # files opened in any earlier ask still count
        _emit(event='peer_end', mode='checker', round=self.round, ok=r.ok, why=r.why, secs=r.secs, t=round(time.time() - self.t0, 1))
        return r

    def _first_text(self, answer):
        if self.ctx:
            for rel, full in self.ctx.uploads: self.peer.upload(self.chat, full)
            head = self.ctx.text(self.task)
        else:
            head = '# The task\n' + self.task
        return head + "\n\n# The maker's answer\n-----\n" + answer + '\n-----\n\n' + self._files_block() + '\n\n' + REVIEW

    # -- host side, called from the hooks --
    def on_answer(self, answer):
        """render_answer: the answer to deliver now (with the checker's footer), or None and self.bounce for a fix round."""
        if self.done: return self.with_footer(answer)
        if self.round > 0:
            self.rebuttals.update(not_real(answer))
            cleaned = NOT_REAL_RE.sub('', answer).strip()
            if cleaned: answer = cleaned
        n = int(self.o.get('excerpt_chars') or 3000) * 4
        if self.round == 0: r = self._ask(self._first_text(answer[-n:]))
        else: r = self._ask(RECHECK.format(answer=answer[-n:], files=self._files_block()))
        if not r.ok: return self._finish(answer, 'chk_fallback', None, r, why=words(self.task)['why_' + (r.why or 'bad')])
        if self.ctx and self.round == 0: self.ctx.commit()
        has_src = bool(self.sources or self.changed_full or any('uploads/' in l for l in self.log_lines))
        v = parse(r.answer, has_sources=has_src)
        if v['verdict'] is None:                                       # one reminder of the format (and where the files are)
            r2 = self._ask(FORMAT_AGAIN)
            if r2.ok and parse(r2.answer, has_sources=has_src)['verdict'] is not None: r, v = r2, parse(r2.answer, has_sources=has_src)
        miss = self._missing() if v['verdict'] is not None else []
        if miss and v['verdict'] == 'pass':                            # a pass without opening the inputs: ask once to really check
            r2 = self._ask(DEEPER.format(missing=', '.join(miss)))
            has_src = bool(self.sources or self.changed_full or any('uploads/' in l for l in self.log_lines))
            if r2.ok and parse(r2.answer, has_sources=has_src)['verdict'] is not None: r, v = r2, parse(r2.answer, has_sources=has_src); miss = self._missing()
        self.shallow = miss
        self.reviews.append(v)
        if self.first is None: self.first = v
        _emit(event='compare', mode='checker', round=self.round, verdict=v['verdict'], must_fix=v['must_fix'])
        if v['verdict'] is None: return self._finish(answer, 'chk_unknown', v, r, review=self._cut(r.answer))
        if v['verdict'] == 'pass': return self._finish(answer, 'chk_pass' if self.round == 0 else 'chk_pass_after', v, r)
        if self.round >= self.max_rounds: return self._finish(answer, 'chk_open', v, r)
        self.round += 1
        review = r.answer[-n:]
        if v.get('no_source'): review += '\n\nAdded by the system from the TRACE (figures with no source):\n' + '\n'.join('- ' + x for x in v['no_source'])
        self.bounce = BOUNCE.format(review=review)
        return None

    def _cut(self, s, n=None):
        n = n or int(self.o.get('review_chars') or 1500); s = (s or '').strip()
        return s if len(s) <= n else s[:n].rstrip() + ' […]'

    def _finish(self, answer, key, v, r, **fmt):
        w = words(self.task); self.done = True
        parts = [w[key].format(peer_model=self.o.get('peer_model_label') or self.o.get('peer_model'), rounds=self.round,
                               n=(self.first or {}).get('must_fix') or 0, **fmt)]
        if self.shallow and key in ('chk_pass', 'chk_pass_after', 'chk_open'): parts.append(w['chk_shallow'].format(files=', '.join(self.shallow)))
        hay = self._hay(answer) if v else ''
        if v and key == 'chk_open' and v['problems']: parts.append(w['chk_problems'] + '\n' + self._cut(label(v['problems'], hay, w)))
        if self.rebuttals:
            parts.append(w['chk_rebutted'] + '\n' + '\n'.join(f'{k}. {self.rebuttals[k]}' for k in sorted(self.rebuttals)))
        if v and v.get('suggestions'): parts.append(w['chk_suggestions'] + '\n' + self._cut(label(v['suggestions'], hay, w)))
        self.footer = '\n\n'.join(parts)
        log.write(self.cfg, mode='checker', task=self.task[:2000], peer_ok=int(bool(r and r.ok)), peer_why=(r.why if r else ''),
                  peer_secs=round(self.peer_secs, 1), host_secs=round(time.time() - self.t0, 1), rounds=self.round,
                  agreed=None if not v or v['verdict'] is None else int(v['verdict'] == 'pass'),
                  host_first=None, host_final=None,
                  peer_first=(self.first or {}).get('verdict'), peer_final=(v or {}).get('verdict'),
                  final_from='host', note=key + (f" | must_fix first={(self.first or {}).get('must_fix')} last={v['must_fix']}" if v else '')
                  + f" | sources={len(self.sources)}" + (f" | shallow={','.join(self.shallow)}" if self.shallow else '')
                  + (f" | not_real={sorted(self.rebuttals)}" if self.rebuttals else ''))
        _emit(event='verdict', mode='checker', result=key, rounds=self.round, peer_why=(r.why if r else ''))
        return self.with_footer(answer)

    def with_footer(self, answer):
        if not self.footer or self.footer in answer: return answer
        return answer.rstrip() + '\n\n' + self.footer

    def take_bounce(self):
        b, self.bounce = self.bounce, None
        return b
