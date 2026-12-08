"""debate: the peer answers the same task on its own while this machine works; at delivery the two are compared.
Disagree -> each side sees the other's answer and revises once per round (at most max_rounds); then this machine decides."""
import json, os, re, threading, time, uuid
from . import compare, config, context as _context, log, peer as _peer

REVISE_HOST = ('A second, independent solver (a different model on another machine) reached a different final answer.\n\n'
               'Its answer:\n-----\n{other}\n-----\n\n'
               'Re-check your own work step by step against its reasoning. If you find a real mistake in yours, fix it. '
               'If you are confident yours is right, keep it. Do not switch just to agree.\n'
               'IMPORTANT: Your reply goes directly to the user as the final answer (not to the other solver). '
               'Output ONLY your complete final answer in the exact format the task asked for; do NOT include any re-check preamble, notes, or commentary about the other solver.')
REVISE_PEER = ('Another solver (a different model) reached a different final answer to the same task.\n\n'
               'Its answer:\n-----\n{other}\n-----\n\n'
               'Re-check your own work step by step against its reasoning. If you find a real mistake in yours, fix it. '
               'If you are confident yours is right, keep it and say in one line why the other answer is wrong. '
               'Do not switch just to agree. Then give your complete final answer again, in the format the task asked for.')
FILE_RE = re.compile(r'uploads/[^\s,\]\)\u3001\uff0c]+')


def lang(task):
    return 'zh' if re.search(r'[\u4e00-\u9fff]', task or '') else 'en'


def words(task):
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'words.json'), encoding='utf-8') as f:
        return json.load(f)[lang(task)]


def _emit(**kw):
    try:
        from lamellar.core.events import emit
        emit('duet', **kw)
    except Exception: pass


class Debate:
    def __init__(self, cfg, o, task, cwd, peer=None, judge_chat=None, session='', messages=None, skills=None, armor=None, kal=None):
        self.cfg, self.o, self.task, self.cwd = cfg, o, task, cwd
        self.peer = peer or _peer.Peer(o); self.judge_chat = judge_chat
        self.kal_initial = _context.sanitize_kal(kal, max_chars=4000)
        # with a host conversation: the peer gets the same background (context.Pack) in its own conversation for it
        self.ctx = _context.Pack(cfg, o, task, cwd, session, messages or [], skills, armor, kal=kal) if session else None
        self.chat = self.ctx.chat if self.ctx else 'duet-' + uuid.uuid4().hex[:12]; self.round = 0; self.max_rounds = int(o.get('max_rounds') or 2)
        self.bounce = None; self.footer = None; self.done = False; self.t0 = time.time()
        self.host_answers, self.peer_answers = [], []; self.peer_secs = 0.0; self.first_cmp = None
        self._res = None; self._thread = None

    # -- peer side, in a background thread --
    def _run(self, text):
        def go():
            ts = time.time(); _emit(event='peer_start', round=self.round, t=round(ts - self.t0, 1))
            r = self.peer.ask(self.chat, text); self.peer_secs += r.secs; self._res = r
            _emit(event='peer_end', round=self.round, ok=r.ok, why=r.why, secs=r.secs, t=round(time.time() - self.t0, 1))
        self._res = None; self._thread = threading.Thread(target=go, daemon=True); self._thread.start()

    def start(self):
        if self.ctx:
            for rel, full in self.ctx.uploads: self.peer.upload(self.chat, full)      # kept as uploads/<name> on the peer
            text = self.ctx.text(self.task)
            _emit(event='peer_context', turns=self.ctx.n_turns, left_out=self.ctx.left_out, files=len(self.ctx.uploads), chars=len(text) - len(self.task))
        else:
            text = (_context.kal_section(self.kal_initial) + '\n\n# The task\n' + self.task) if self.kal_initial else self.task
            for rel in sorted(set(FILE_RE.findall(self.task or ''))):
                full = os.path.realpath(os.path.join(self.cwd, rel))
                if full.startswith(os.path.realpath(self.cwd) + os.sep) and os.path.isfile(full):
                    self.peer.upload(self.chat, full)                  # same relative name on the peer (uploads/<name>)
        self._run(config.MARK + '\n' + text)

    def _wait(self):
        if self._thread: self._thread.join(float(self.o.get('timeout') or 600) + 30)
        return self._res or _peer.Result(False, '', round(time.time() - self.t0, 1), 'timeout', 'no reply in time')

    # -- host side, called from the hooks --
    def _finish(self, answer, key, cmp=None, r=None, **fmt):
        w = words(self.task); self.done = True
        self.footer = w[key].format(peer_model=self.o.get('peer_model_label') or self.o.get('peer_model'), rounds=self.round, **fmt)
        hv = lambda s: compare.final_value(s)
        log.write(self.cfg, mode='debate', task=self.task[:2000], peer_ok=int(bool(r and r.ok)), peer_why=(r.why if r else ''),
                  peer_secs=round(self.peer_secs, 1), host_secs=round(time.time() - self.t0, 1), rounds=self.round,
                  agreed=None if not cmp or cmp['agree'] is None else int(bool(cmp['agree'])),
                  host_first=str(hv(self.host_answers[0])) if self.host_answers else None, host_final=str(hv(answer)),
                  peer_first=str(hv(self.peer_answers[0])) if self.peer_answers else None,
                  peer_final=str(hv(self.peer_answers[-1])) if self.peer_answers else None,
                  final_from='none' if key == 'disagree' else 'host',
                  note=key + ((' | ' + cmp['note']) if cmp and cmp.get('note') else ''))
        _emit(event='verdict', result=key, rounds=self.round, host_first=str(hv(self.host_answers[0])) if self.host_answers else None,
              host_final=str(hv(answer)), peer_first=str(hv(self.peer_answers[0])) if self.peer_answers else None,
              peer_final=str(hv(self.peer_answers[-1])) if self.peer_answers else None, peer_why=(r.why if r else ''))
        return self.with_footer(answer)

    def with_footer(self, answer):
        if not self.footer or self.footer in answer: return answer
        return answer.rstrip() + '\n\n' + self.footer

    def on_answer(self, answer):
        """render_answer: returns the (possibly footed) answer to deliver now, or None and sets self.bounce for another round."""
        if self.done: return self.with_footer(answer)
        self.host_answers.append(answer)
        r = self._wait()
        if not r.ok:
            return self._finish(answer, 'fallback', None, r, why=words(self.task)['why_' + (r.why or 'bad')])
        self.peer_answers.append(r.answer)
        if self.ctx and self.round == 0: self.ctx.commit()               # the peer has this background now
        cmp = compare.compare(self.cfg, self.task, answer, r.answer, self.judge_chat)
        if self.first_cmp is None: self.first_cmp = cmp
        _emit(event='compare', round=self.round, agree=cmp['agree'], how=cmp['how'], host=cmp['host_value'], peer=cmp['peer_value'])
        if cmp['agree']:
            return self._finish(answer, 'agree' if self.round == 0 else 'agree_after', cmp, r)
        if cmp['agree'] is None:
            return self._finish(answer, 'unknown', cmp, r)
        if self.round >= self.max_rounds:
            ex = ' '.join(r.answer.split())[-int(self.o.get('disagree_chars') or 1500):]
            return self._finish(answer, 'disagree', cmp, r, host=cmp['host_value'] or '-', peer=cmp['peer_value'] or '-', peer_text=ex)
        self.round += 1
        n = int(self.o.get('excerpt_chars') or 3000)
        self.bounce = REVISE_HOST.format(other=r.answer[-n:])
        self._run(REVISE_PEER.format(other=answer[-n:]))
        return None

    def take_bounce(self):
        b, self.bounce = self.bounce, None
        return b
