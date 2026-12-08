"""subagent: tools delegate / delegate_wait hand an independent sub-task to the other machine and bring the result back.
The peer queues jobs one at a time; this machine keeps working meanwhile. Results are unverified until this machine checks them."""
import hashlib, io, json, os, re, tarfile, threading, time, uuid
from . import config, log, peer as _peer
from .debate import words

GUIDE = ('[Second machine available] You have a second machine (another model) that works at the same time as you. '
         'Goal: both machines busy all the time, so the job finishes sooner. Rules:\n'
         '1. Split the work into SMALL pieces (each a few minutes: e.g. 3-5 photos to read, one function with its tests, '
         'one section of a document). Never hand over the whole task or a big chunk. Give minutes (your estimate) with every '
         'piece; over the limit is refused.\n'
         '2. Hand one piece with delegate, then at once do a piece YOURSELF (never call delegate_wait right after delegate). '
         'Only one piece runs on the second machine at a time. While it runs, keep doing pieces yourself; delegate_wait is '
         'refused while you still have work.\n'
         '3. When a tool result tells you its piece is finished, call delegate_wait (it returns at once), check the result, '
         'and hand it the next piece straight away; then continue your own work. Use delegate_status to look without waiting.\n'
         '4. Divide wisely. Same kind of work (e.g. reading many photos): split the items between both of you. '
         'Different kinds (e.g. reading photos vs writing the program): give the second machine the part that needs the least '
         'context from this conversation and is easiest to check; keep for yourself what needs the conversation, decisions, '
         'and putting everything together.\n'
         '5. Each piece must be self-contained: the second machine is ANOTHER COMPUTER. It cannot see this conversation or this '
         'machine\'s disk (folders like /home/... do not exist there) and cannot ask you anything. Only files you list in files are '
         'sent. Work that is mostly reading local files is usually faster to do yourself. Put all it '
         'needs in the task text and files, and say what result file(s) you expect and how you will check them.\n'
         '6. Results come back UNCHECKED: read or test them before you use them. You remain responsible for the final answer. '
         'If a piece fails, do it yourself.')

FILE_BLOCK = re.compile(r'^===FILE: *(.+?) *===\n(.*?)^===END===\s*$', re.S | re.M)
PEER_TAIL_PASTE = ('\n\nYou are doing one sub-task for another agent; nobody can answer questions, so make reasonable choices and say what you assumed. '
                   'At the end of your answer, output every file you created or changed, in full, each like this:\n'
                   '===FILE: relative/path.ext===\n<entire content>\n===END===')
PEER_TAIL_FILES = ('\n\nYou are doing one sub-task for another agent; nobody can answer questions, so make reasonable choices and say what you assumed. '
                   'Save every result as a file in the working directory (not under uploads/). Every file you create or change is collected '
                   'automatically, so do NOT paste file contents into your answer; end with a short list: one line per file, saying what it is '
                   'and how you checked it.')
PEER_TAIL = PEER_TAIL_FILES
MAX_FILE = 400_000
MANIFEST = '.lamellar-manifest.json'


def unpack(cwd, jid, blob, max_bytes):
    """Write the files in the peer's tar.gz under delegated/<jid>/. Only regular files, safe names, sha256 must match the manifest.
    Returns (written, problems, manifest) or raises ValueError if the archive cannot be read."""
    try: tf = tarfile.open(fileobj=io.BytesIO(blob), mode='r:gz')
    except (tarfile.TarError, OSError, EOFError) as e: raise ValueError(f'not a tar.gz: {e}')
    written, problems, man, total = [], [], None, 0
    with tf:
        for m in tf:
            if not m.isreg(): problems.append(f'{m.name}: not a regular file, ignored'); continue
            if total + m.size > max_bytes: problems.append(f'{m.name}: over the size limit, ignored'); continue
            data = tf.extractfile(m).read(); total += len(data)
            if m.name == MANIFEST:
                try: man = json.loads(data)
                except ValueError: raise ValueError('manifest is not JSON')
                continue
            if man is None: raise ValueError('manifest missing (must be the first member)')
            want = {f['path']: f for f in man.get('files') or []}.get(m.name)
            if not want: problems.append(f'{m.name}: not in the manifest, ignored'); continue
            if hashlib.sha256(data).hexdigest() != want.get('sha256') or len(data) != want.get('size'):
                problems.append(f'{m.name}: checksum mismatch, ignored'); continue
            name = clean_name(m.name); rel = os.path.join('delegated', jid, name)
            dest = safe_rel(cwd, rel)
            if not dest: problems.append(f'{m.name}: unsafe path, ignored'); continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, 'wb') as f: f.write(data)
            written.append(rel.replace(os.sep, '/'))
    if man is None: raise ValueError('manifest missing')
    got = {w.split('/', 2)[2] for w in written}
    lost = [f['path'] for f in man.get('files') or [] if clean_name(f['path']) not in got]
    problems += [f'{p}: listed but not received' for p in lost if not any(p in x for x in problems)]
    problems += [f"{s.get('path')}: left on the second machine ({s.get('why')}, {s.get('size')} bytes)" for s in man.get('skipped') or []]
    return written, problems, man

SPEC_DELEGATE = {'type': 'function', 'function': {'name': 'delegate', 'description':
    'Hand one SMALL, self-contained piece of the work to the second machine. Returns a job id at once; it runs while you do '
    'your own piece. One piece at a time; you are told when it finishes. Only files inside the working directory can be sent.',
    'parameters': {'type': 'object', 'properties': {
        'task': {'type': 'string', 'description': 'Complete, self-contained instructions, including how the result will be checked'},
        'files': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Relative paths of files the sub-task needs (optional)'},
        'minutes': {'type': 'number', 'description': 'Your estimate of how many minutes the second machine needs for this piece '
                    '(it is about as fast as you). Over the limit means split it.'}},
        'required': ['task', 'minutes']}}}
SPEC_STATUS = {'type': 'function', 'function': {'name': 'delegate_status', 'description':
    'See at once (without waiting) which pieces on the second machine are running, finished or collected.',
    'parameters': {'type': 'object', 'properties': {}, 'required': []}}}
DUET_TOOLS = ('delegate', 'delegate_wait', 'delegate_status')
SPEC_WAIT = {'type': 'function', 'function': {'name': 'delegate_wait', 'description':
    'Collect a delegated piece (returns at once if it has finished; otherwise waits). Do not call it right after delegate.  Files it produced are written under delegated/<id>/ in the working directory. '
    'The result is unverified: check it before using it.',
    'parameters': {'type': 'object', 'properties': {'id': {'type': 'string'}}, 'required': ['id']}}}


def safe_rel(cwd, rel):
    """A relative path that stays inside cwd, or None."""
    if not isinstance(rel, str) or not rel.strip() or os.path.isabs(rel) or '\x00' in rel: return None
    full = os.path.realpath(os.path.join(cwd, rel))
    root = os.path.realpath(cwd)
    return full if full.startswith(root + os.sep) else None


PATH_TOKEN = re.compile(r'(?<![\w.~/-])((?:~|/)?[\w.\-]+(?:/[\w.\-]*)+|~/?)')
LOCAL_ROOTS = ('/home/', '/mnt/', '/var/www/', '/srv/', '/data/', '/root/')
SKIP_DIRS = {'.git', 'node_modules', '.venv', 'venv', '__pycache__', '.cache'}


def count_files(path, cap=2000, secs=1.0):
    """Files under path (stops at cap or after secs); returns (n, capped)."""
    n, t0 = 0, time.time()
    for root, dirs, fs in os.walk(path):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        n += len(fs)
        if n >= cap or time.time() - t0 > secs: return n, True
    return n, False


def local_refs(cwd, task, files):
    """Paths named in the task that exist on THIS machine but are not sent: the second machine is another computer and
    cannot see them. Absolute paths count only under user areas (/home, /mnt, /var/www, ...), not system dirs like /usr.
    Returns [(token, 'dir'|'file', file_count)]."""
    sent = {os.path.realpath(os.path.join(cwd, f)) for f in files or []}
    out, seen = [], set()
    for tok in PATH_TOKEN.findall(task or ''):
        t = tok.rstrip('.,;:)')
        if not t or t in seen: continue
        seen.add(t)
        if t.startswith('~'): full = os.path.expanduser(t)
        elif t.startswith('/'):
            if not t.startswith(LOCAL_ROOTS): continue
            full = t
        else: full = os.path.join(cwd, t)
        full = os.path.realpath(full)
        if full in sent or not os.path.exists(full): continue
        if os.path.isdir(full):
            if any(s.startswith(full + os.sep) for s in sent) and not t.startswith(('/', '~')): continue
            n, capped = count_files(full)
            out.append((t, 'dir', f'{n}+' if capped else str(n)))
        else: out.append((t, 'file', '1'))
    return out


def clean_name(rel):
    parts = [re.sub(r'[^\w.\-]', '_', p)[:80] for p in rel.replace('\\', '/').split('/') if p not in ('', '.', '..')]
    return '/'.join(p for p in parts if p.strip('.')) or 'file'


class Jobs:
    def __init__(self, cfg, o, peer=None):
        self.cfg, self.o = cfg, o; self.peer = peer or _peer.Peer(o); self.jobs = {}; self.lock = threading.Lock()
        self.own, self.idle_since, self.idle_told = 0, None, False

    def start(self, cwd, task, files=None, minutes=None):
        files = files or []
        if not isinstance(files, list): return False, 'files must be a list of relative paths'
        lim = float(self.o.get('max_piece_minutes') or 0)
        if lim:
            try: est = float(minutes)
            except (TypeError, ValueError):
                return False, 'Not sent: give minutes, your estimate of how long the second machine needs for this piece.'
            if est > lim:
                return False, (f'Not sent: {est:g} minutes is too big for one piece (limit {lim:g}). Split it into pieces of a few '
                               'minutes each (e.g. one folder, 3-5 files, one function) and hand them over one at a time.')
        busy = self.running()
        if len(busy) >= int(self.o.get('max_inflight') or 1):
            return False, (f'Not sent: job {busy[0]["id"]} is still running on the second machine. Do your own piece meanwhile; '
                           'you will be told when it finishes, then collect it with delegate_wait and hand the next piece.')
        done = self.uncollected_done()
        if done:
            return False, f'Not sent: job {done[0]["id"]} has finished but is not collected. Call delegate_wait with id "{done[0]["id"]}" first.'
        mf, mc = int(self.o.get('max_files') or 8), int(self.o.get('max_task_chars') or 6000)
        if len(files) > mf: return False, f'Not sent: {len(files)} files is too big for one piece (limit {mf}). Split it into smaller pieces.'
        if len(task) > mc: return False, f'Not sent: the task text is {len(task)} characters (limit {mc}). Split it into smaller pieces.'
        bad = [f for f in files if not (safe_rel(cwd, f) and os.path.isfile(safe_rel(cwd, f)))]
        if bad: return False, f'Not sent. These are not files inside the working directory: {", ".join(map(str, bad))[:300]}. Use relative paths of existing files.'
        refs = local_refs(cwd, task, files)
        if refs:
            dirs = [f'{t} ({n} files)' for t, k, n in refs if k == 'dir']; fs = [t for t, k, n in refs if k == 'file']
            return False, ('Not sent: the second machine is a different computer and cannot see this machine\'s disk. '
                           'The task names ' + '; '.join(x for x in (('folders ' + ', '.join(dirs)) if dirs else '',
                                                                      ('files ' + ', '.join(fs)) if fs else '') if x)[:600]
                           + f'. Either do this piece yourself (reading files here is fast), or copy at most {mf} of the files '
                           'it needs into the working directory and list them in files, one small batch per piece.')
        jid = uuid.uuid4().hex[:8]; chat = 'duet-sub-' + jid
        job = {'id': jid, 'task': task, 'files': files, 'res': None, 't0': time.time(), 'thread': None, 'collected': False,
               'announced': False, 'own_at_start': self.own, 'own_at_ask': None, 'refusals': 0,
               'minutes': float(minutes) if lim else None}
        def go():
            names = []
            for f in files:
                remote, why = self.peer.upload(chat, safe_rel(cwd, f))
                if not remote: job['res'] = _peer.Result(False, '', 0, why or 'bad', f'upload of {f} failed'); return
                names.append(f'{remote} (was {f})')
            head = config.MARK + '\n' + (f'[Files for this sub-task, in the working directory: {", ".join(names)}]\n\n' if names else '')
            tail = PEER_TAIL_PASTE if self.o.get('delivery') == 'paste' else PEER_TAIL_FILES
            job['res'] = self.peer.ask(chat, head + task + tail)
            job['chat'] = chat
            job['t1'] = time.time()
        job['thread'] = threading.Thread(target=go, daemon=True); job['thread'].start()
        with self.lock: self.jobs[jid] = job
        self.idle_since = None
        return True, (f'Started job {jid} on the second machine. Now do a piece of the work yourself; do not wait for it. '
                      'You will be told in a tool result when it finishes.')

    def running(self):
        return [j for j in self.jobs.values() if j['thread'] and j['thread'].is_alive()]

    def uncollected_done(self):
        return [j for j in self.jobs.values() if not j['collected'] and j['thread'] and not j['thread'].is_alive()]

    def status(self):
        if not self.jobs: return 'No pieces handed to the second machine yet.'
        now, out = time.time(), []
        for j in self.jobs.values():
            st = 'collected' if j['collected'] else ('running' if j['thread'].is_alive() else 'finished, not collected')
            out.append(f'{j["id"]}: {st}, {round((j.get("t1") or now) - j["t0"])}s - {j["task"][:80]!r}')
        return '\n'.join(out)

    def note_own(self, name):
        """Called before every tool; counts this machine's own work (any tool that is not a duet tool)."""
        if name in DUET_TOOLS: return
        self.own += 1
        if self.jobs and not self.running() and not self.uncollected_done():
            self.idle_since = self.own if self.idle_since is None else self.idle_since

    def notice(self):
        """Text to append to the current tool result: finished pieces (once each) and, once per idle spell, an idle reminder."""
        out = []
        for j in self.uncollected_done():
            if not j['announced']:
                j['announced'] = True
                out.append(f'[Second machine] Job {j["id"]} has finished ({round(j.get("t1", time.time()) - j["t0"])}s). '
                           f'Call delegate_wait with id "{j["id"]}" now (it returns at once), check it, and hand the next piece.')
        n = int(self.o.get('idle_nudge') or 0)
        if n and self.idle_since is not None and self.own - self.idle_since >= n and not self.idle_told:
            self.idle_told = True
            out.append('[Second machine] It has been idle for a while. If independent work is left, hand it the next small piece.')
        return '\n'.join(out)

    def wait(self, cwd, jid):
        job = self.jobs.get(str(jid))
        if not job: return False, f'No such job: {jid}. Known: {", ".join(self.jobs) or "none"}'
        if job['thread'].is_alive():
            # Refuse while it runs, up to max_wait_refusals times. Asking twice in a row with no own work in between
            # means "nothing else can be done", so that one waits.
            again = job['own_at_ask'] is not None and self.own == job['own_at_ask']
            first = job['own_at_ask'] is None and self.own == job['own_at_start']
            if (first or not again) and job['refusals'] < int(self.o.get('max_wait_refusals') or 0):
                job['refusals'] += 1; job['own_at_ask'] = self.own
                ran = round(time.time() - job['t0']); est = job.get('minutes')
                head = (f'Job {jid} is still running ({ran}s so far' + (f', you estimated {est:g} min' if est else '') + '). ')
                head += ('You have done none of your own work since handing it over. ' if first else
                         f'You have done {self.own - job["own_at_start"]} step(s) of your own since. ')
                return False, (head + 'Do not wait idle: take the next piece of the work yourself now (if only the part you '
                               'handed over is left, start on the remaining items of it that the second machine has not got). '
                               'You will be told in a tool result when it finishes. '
                               '(If truly nothing else can be done until it returns, call delegate_wait again right away.)')
        job['thread'].join(float(self.o.get('timeout') or 600) + 60)
        r = job['res'] or _peer.Result(False, '', round(time.time() - job['t0'], 1), 'timeout', 'no reply in time')
        job['collected'] = True; job['announced'] = True; self.idle_since, self.idle_told = None, False; job['secs'] = round(time.time() - job['t0'], 1)
        sent = ('sent=' + ','.join(job['files'])) if job['files'] else ''
        if not r.ok:
            log.write(self.cfg, mode='subagent', task=job['task'][:2000], peer_ok=0, peer_why=r.why, peer_secs=r.secs, note=sent)
            job['failed'] = True
            return False, (f'The second machine could not do job {jid} ({r.why}: {r.detail[:200]}). Do this part yourself.')
        written, notes, how = [], [], ''
        if self.o.get('delivery') != 'paste':
            blob, why = self.peer.files(job.get('chat') or ('duet-sub-' + jid), wait=float(self.o.get('files_wait') or 240))
            if blob is None: notes.append(f'Could not collect the real files ({why}).')
            else:
                try:
                    written, problems, man = unpack(cwd, jid, blob, int(float(self.o.get('files_max_mb') or 50) * 1024 * 1024))
                    how = 'collected from its working directory, sha256 checked'; notes += problems
                    if man.get('deleted'): notes.append('It deleted: ' + ', '.join(man['deleted'][:20]))
                except ValueError as e: notes.append(f'Could not read the files it sent ({e}).')
        pasted = FILE_BLOCK.findall(r.answer)
        if not how and pasted:                                    # fallback: files pasted into the answer (older peer, or delivery=paste)
            for rel, body in pasted:
                name = clean_name(rel); dest = os.path.join(cwd, 'delegated', jid, name)
                if len(body) > MAX_FILE or not safe_rel(cwd, os.path.relpath(dest, cwd)): continue
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, 'w', encoding='utf-8') as f: f.write(body)
                written.append(os.path.relpath(dest, cwd))
            how = 'pasted into its answer (may be incomplete or differ from what it tested)'
        elif how and pasted: notes.append(f'It also pasted {len(pasted)} file(s) into the answer; ignored, the collected files are used.')
        log.write(self.cfg, mode='subagent', task=job['task'][:2000], peer_ok=1, peer_why=r.why, peer_secs=r.secs,
                  note=' | '.join(x for x in (sent, f'got ({how or "none"})=' + ','.join(written), '; '.join(notes)) if x)[:2000])
        text = FILE_BLOCK.sub('', r.answer).strip()
        return True, (f'[UNVERIFIED result of job {jid} from the second machine, {r.secs}s]\n{text[:12000]}\n\n'
                      + (f'Files written ({how}): {", ".join(written)}\n' if written else 'No files came back.\n')
                      + (('Notes: ' + ' '.join(notes)[:3000] + '\n') if notes else '')
                      + 'Before you rely on this, check it yourself (run the tests, read the files, recompute). Copy files into place only after checking.')


VERIFY_TOOLS = ('bash', 'read_file', 'grep', 'glob')


def unchecked(messages):
    """True if a delegate_wait result came back and no checking tool ran after it."""
    last_wait, checked = None, False
    for i, m in enumerate(messages or []):
        for c in m.get('tool_calls') or []:
            n = (c.get('function') or {}).get('name')
            if n == 'delegate_wait': last_wait, checked = i, False
            elif last_wait is not None and n in VERIFY_TOOLS: checked = True
    return last_wait is not None and not checked


CHECK_FIRST = ('You used a result from the second machine (delegate_wait) but did not check it afterwards. '
               'Check it now (run the tests or read the files back), fix anything wrong, then give the final answer.')


def register(api, o):
    state = {}

    def jobs(ctx):
        if 'duet_jobs' not in ctx: ctx['duet_jobs'] = Jobs(ctx['cfg'], o)
        return ctx['duet_jobs']

    def t_delegate(ctx, task='', files=None, minutes=None):
        if ctx.get('duet_peer_job'):
            return False, 'This job came from another machine; delegating again is not allowed. Do it yourself.'
        if not str(task).strip(): return False, 'task is empty'
        return jobs(ctx).start(ctx['cwd'], str(task), files, minutes)

    def t_wait(ctx, id=''):
        return jobs(ctx).wait(ctx['cwd'], id)

    def t_status(ctx):
        return True, jobs(ctx).status()

    api.add_tool(SPEC_DELEGATE, t_delegate); api.add_tool(SPEC_WAIT, t_wait); api.add_tool(SPEC_STATUS, t_status)

    def before_tool(name, args, ctx):
        if not ctx.get('duet_peer_job'): jobs(ctx).note_own(name)
        return None

    def after_tool(out, name, args, ctx):
        j = ctx.get('duet_jobs')
        n = j.notice() if j else ''
        return (out + '\n\n' + n) if n else None

    api.on('before_tool', before_tool)
    try: api.on('after_tool', after_tool)        # core 0.2.10+; older cores just lack the finish notice
    except ValueError: pass

    def before_task(task, ctx):
        ctx['duet_task'] = task; ctx['duet_peer_job'] = config.is_peer_job(task)
        return None if ctx['duet_peer_job'] else GUIDE

    def before_delivery(answer, ctx):
        if ctx.get('duet_checked_bounce'): return None
        if unchecked(ctx.get('messages')):
            ctx['duet_checked_bounce'] = True; return CHECK_FIRST
        return None

    def render_answer(answer, ctx):
        j = ctx.get('duet_jobs')
        if not j or not j.jobs: return None
        w = words(ctx.get('duet_task') or answer)
        done = [x for x in j.jobs.values() if x.get('collected') and not x.get('failed')]
        failed = [x for x in j.jobs.values() if x.get('failed')]
        foot = []
        if done: foot.append(w['delegated'].format(n=len(done)))
        if failed: foot.append(w['delegate_fallback'].format(n=len(failed)))
        f = '\n'.join(foot)
        if not f or f in answer: return answer
        ctx['footer'] = (ctx['footer'] + '\n\n' + f) if ctx.get('footer') else f
        return answer.rstrip() + '\n\n' + f

    api.on('before_task', before_task); api.on('before_delivery', before_delivery); api.on('render_answer', render_answer)
