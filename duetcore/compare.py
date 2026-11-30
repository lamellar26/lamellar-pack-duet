"""Comparing two final answers. Numbers are compared automatically; anything else is judged by the host model."""
import re, unicodedata
from decimal import Decimal, InvalidOperation

NUM = r'-?\d[\d,]*(?:\.\d+)?'


def final_value(text):
    """The final number of an answer: the last 'ANSWER:' line if there is one, else None (no guessing from prose)."""
    t = unicodedata.normalize('NFKC', text or '')
    lines = [l for l in t.splitlines() if re.match(r'\s*[*#>]*\s*(?:final\s+)?answer\s*\**\s*[:=]', l, re.I)]
    if not lines: return None
    m = re.search(NUM, lines[-1].split(':', 1)[-1] if ':' in lines[-1] else lines[-1].split('=', 1)[-1])
    if not m: return None
    try: return Decimal(m.group(0).replace(',', ''))
    except InvalidOperation: return None


CHOICE_RE = re.compile(r'^\s*\(?([A-E])\)?(?:\s*[\.\)\-:,]|\s*$)')


def final_choice(text, task=''):
    """The final multiple-choice letter (A-E) from the last 'ANSWER:' line when it is a standalone choice letter."""
    t = unicodedata.normalize('NFKC', text or '')
    lines = [l for l in t.splitlines() if re.match(r'\s*[*#>]*\s*(?:final\s+)?answer\s*\**\s*[:=]', l, re.I)]
    if not lines: return None
    tail = lines[-1].split(':', 1)[-1] if ':' in lines[-1] else lines[-1].split('=', 1)[-1]
    tail = re.sub(r'^[\s*`"\']+', '', tail)
    m = CHOICE_RE.match(tail)
    if not m: return None
    if task and not re.search(r'(?m)(?:^\s*\(?[A-D][\)\.]|\bANSWER:\s*\$?LETTER\b|\boptions?\b|\bchoices?\b)', task, re.I):
        # Still allow if tail is strictly a single letter like "ANSWER: B"
        if not re.fullmatch(r'\(?[A-E]\)?[\.\)]?[\s*`"\']*', tail):
            return None
    return m.group(1).upper()


def same_number(a, b):
    """Equal when they agree to the precision of the MORE precise one (half a unit in its last place).
    142350 vs 142350.00 is equal; 2701816 vs 2701815.58 is not (one side rounded too early: worth a revision round)."""
    if a is None or b is None: return None
    if a == b: return True
    dp = max(max(0, -a.as_tuple().exponent), max(0, -b.as_tuple().exponent))
    return abs(a - b) <= Decimal(1).scaleb(-dp) / 2


JUDGE = ('Two answers to the same task are below. Do they reach the same conclusion on the points that matter '
         '(ignore wording, length, formatting and language)? Reply with one word first, SAME or DIFFERENT, '
         'then one short line naming the main difference.\n\nTask:\n{task}\n\nAnswer A:\n{a}\n\nAnswer B:\n{b}')


def judge_text(cfg, task, a, b, chat=None):
    """Ask the host model. Returns (True/False/None, note). chat(cfg, messages) is injectable for tests."""
    if chat is None:
        from lamellar.core import model
        chat = lambda c, m: model.chat(c, m)['content']
    try:
        out = chat({**cfg, 'max_output_tokens': 200}, [{'role': 'user', 'content': JUDGE.format(task=task[:4000], a=a[:4000], b=b[:4000])}])
    except Exception as e:
        return None, f'judge failed: {type(e).__name__}'
    w = re.sub(r'[^A-Z]', ' ', (out or '').strip().upper()).split()
    if not w: return None, 'judge gave no answer'
    if w[0] == 'SAME': return True, out.strip()[:200]
    if w[0] == 'DIFFERENT': return False, out.strip()[:200]
    return None, out.strip()[:200]


def compare(cfg, task, host, peer, chat=None):
    """Returns dict(agree=True/False/None, how='number'|'text', host_value, peer_value, note)."""
    hv, pv = final_value(host), final_value(peer)
    if hv is not None and pv is not None:
        return dict(agree=same_number(hv, pv), how='number', host_value=str(hv), peer_value=str(pv), note='')
    ok, note = judge_text(cfg, task, host, peer, chat)
    return dict(agree=ok, how='text', host_value=None if hv is None else str(hv), peer_value=None if pv is None else str(pv), note=note)
