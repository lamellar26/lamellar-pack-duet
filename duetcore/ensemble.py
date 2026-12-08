"""ensemble: run host (Qwen) and peer (Gemma) in parallel, then pick the best answer verbatim using:
1. Exact agreement early-exit (numbers, multiple-choice letters, functionally equivalent code) -> zero rewrites.
2. Deterministic verification when applicable (Python doctests + differential testing for code; explicit format
   constraint checks for constrained writing).
3. Anonymized deep-thinking (think=True) pairwise judge on genuine disagreements (math, multiple-choice, code
   counterexamples, open-ended disagreements), returning the winning candidate verbatim (host or peer).
"""
import copy
import ast, hashlib, json, os, re, subprocess, sys, tempfile, threading, time, urllib.request, uuid
from concurrent.futures import ThreadPoolExecutor
from . import compare, config, context as _context, log, peer as _peer

FILE_RE = re.compile(r'uploads/[^\s,\]\)\u3001\uff0c]+')
WRITE_TOOLS = {'write_file', 'edit_file', 'patch_file', 'create_file', 'delete_file', 'move_file'}
PREAMBLE_RE = re.compile(
    r'^\s*(?:the\s+(?:workspace|working\s+directory|file|summary|json|checker)|'
    r'i\s+(?:have\s+gathered|verified|checked|\'d\s+be\s+happy)|'
    r'verified\s*[:—\-]|here\s+(?:is|\'s)\s+(?:your|the|my)\b|'
    r'my\s+answer\s+satisfies|request\s*:|sure[,!])',
    re.I,
)

GEN_INPUTS_PROMPT = (
    'Given ONLY the Python programming task below, write a short Python list literal named TEST_INPUTS '
    'containing 8 diverse, tricky edge-case argument tuples for calling the target function '
    '(e.g. empty inputs, single element, zero/one/prime/negative numbers, duplicates, boundary values).\n'
    'Output ONLY a ```python``` block defining `FUNC_NAME = "..."` and `TEST_INPUTS = [(...), ...]`. '
    'No prose, no assertions, no expected outputs.\n\nTask:\n{task}'
)

THINK_JUDGE_SCALAR = (
    'Two independent solvers produced different answers to the problem below.\n'
    'Focus ONLY on the specific step, formula, or fact where Candidate 1 and Candidate 2 diverge, '
    'and verify that the winning candidate answers the exact question and conditions stated in the Problem '
    '(not a misread variant). Ignore response length or writing style — a concise correct derivation beats '
    'a verbose flawed one. Keep your reasoning concise and do not re-derive steps they agree on.\n\n'
    'Problem:\n{task}\n\n'
    '=== Candidate 1 ===\n{c1}\n\n'
    '=== Candidate 2 ===\n{c2}\n\n'
    'In 2-5 concise sentences identify the concrete error in the wrong candidate, then end your reply '
    'with a final line in EXACTLY one of these formats:\n'
    '- VERDICT: 1   (if Candidate 1 is correct)\n'
    '- VERDICT: 2   (if Candidate 2 is correct)\n'
    '{third_opt}'
)

FAST_JUDGE_SCALAR = (
    'Two independent solvers produced different answers to the problem below.\n'
    'Verify which candidate answers the exact question asked and identify the single decisive error in the wrong one.\n'
    'Ignore response length or verbosity — a short, clean derivation is often more accurate than a long wandering one.\n'
    'HARD LIMIT: Write AT MOST 3 short sentences (under 80 words total). Do NOT re-derive the full problem.\n'
    'Immediately end with a single final line: VERDICT: 1 or VERDICT: 2\n\n'
    'Problem:\n{task}\n\n'
    '=== Candidate 1 ===\n{c1}\n\n'
    '=== Candidate 2 ===\n{c2}'
)

VERDICT_FIRST_SCALAR = (
    'Two solvers disagreed on the problem below. Decide which candidate is more likely correct.\n'
    'Start your reply IMMEDIATELY on line 1 with EXACTLY "VERDICT: 1" or "VERDICT: 2", '
    'followed by one short sentence explaining why.\n\n'
    'Problem:\n{task}\n\n'
    '=== Candidate 1 ===\n{c1}\n\n'
    '=== Candidate 2 ===\n{c2}'
)

THINK_JUDGE_CODE = (
    'Two candidate Python implementations disagree on concrete test input(s) for the specification below.\n\n'
    'Specification:\n{task}\n\n'
    '=== Candidate 1 ===\n```python\n{c1}\n```\n\n'
    '=== Candidate 2 ===\n```python\n{c2}\n```\n\n'
    'Observed differences when executed:\n{diffs}\n\n'
    'Carefully trace the specification on those inputs and decide which candidate is correct.\n'
    'End your reply with a single final line: VERDICT: 1 or VERDICT: 2.'
)

THINK_JUDGE_OPEN = (
    'Two independent assistants answered the same user request below.\n'
    'Compare them strictly on accuracy, completeness, and adherence to every instruction in the request.\n\n'
    'User Request:\n{task}\n\n'
    '=== Candidate 1 ===\n{c1}\n\n'
    '=== Candidate 2 ===\n{c2}\n\n'
    'Briefly explain which candidate is better and end your reply with a single final line: VERDICT: 1 or VERDICT: 2.'
)

FIX_CONSTRAINTS_PROMPT = (
    'Your previous answer violated these explicit formatting constraint(s) from the user request:\n'
    '{fails}\n\n'
    'Rewrite the answer so that it satisfies EVERY constraint in the original request.\n'
    'IMPORTANT: Output ONLY the final answer itself. Do NOT add any explanation, verification note, or preamble.\n\n'
    'Original request:\n{task}\n\n'
    'Your previous answer:\n{prev}'
)


def lang(task):
    return 'zh' if re.search(r'[\u4e00-\u9fff]', task or '') else 'en'


def words(task):
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'words.json'), encoding='utf-8') as f:
        return json.load(f)[lang(task)]


def _emit(**kw):
    try:
        from lamellar.core.events import emit
        emit('duet', **kw)
    except Exception:
        pass


def _default_chat(cfg, messages):
    from lamellar.core import model
    return model.chat(cfg, messages)['content']


# ---------- Python code extraction & differential testing ----------

def extract_code(text):
    """Return (code_str, is_clean_reply). is_clean_reply is True if fenced or pure valid Python."""
    t = (text or '').strip()
    if not t:
        return '', False
    blocks = re.findall(r'```(?:python|py)?\s*\n(.*?)```', t, flags=re.S | re.I)
    if blocks:
        # Prefer the block containing 'def ', else the longest block
        def_blocks = [b for b in blocks if re.search(r'^\s*def\s+\w+\s*\(', b, re.M)]
        code = (def_blocks[-1] if def_blocks else max(blocks, key=len)).strip()
        return code, True
    try:
        ast.parse(t)
        return t, True
    except SyntaxError:
        pass
    # Unfenced code mixed with prose: extract from first import/def onward, mark unclean
    m = re.search(r'(?m)^(?:from\s+\S+\s+import|import\s+\S+|def\s+\w+\s*\()', t)
    if m:
        lines = t[m.start():].splitlines()
        kept = []
        for ln in lines:
            kept.append(ln)
            try:
                ast.parse('\n'.join(kept))
            except SyntaxError:
                pass
        # Trim trailing non-code prose lines until it parses
        while kept:
            cand = '\n'.join(kept).strip()
            try:
                ast.parse(cand)
                return cand, False
            except SyntaxError:
                kept.pop()
    return '', False


def _valid_py(code):
    if not code or not re.search(r'^\s*def\s+\w+\s*\(', code, re.M):
        return False
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def is_code_task(task, host, peer):
    t = task or ''
    if not (re.search(r'^\s*def\s+\w+\s*\(', t, re.M) or re.search(r'\bpython\s+function\b|\bcomplete\s+the\s+(?:following\s+)?function\b', t, re.I)):
        return False
    hc, _ = extract_code(host)
    pc, _ = extract_code(peer)
    return _valid_py(hc) or _valid_py(pc)


def _extract_func_name(task, code):
    for src in (task, code):
        m = re.findall(r'^\s*def\s+(\w+)\s*\(', src or '', re.M)
        if m:
            return m[-1]
    return None


def _extract_prompt_header(task):
    """Extract imports from the task prompt (e.g. `from typing import List`) if present."""
    imports = []
    for ln in (task or '').splitlines():
        s = ln.strip()
        if re.match(r'^(?:from\s+\w+(?:\.\w+)*\s+import\s+.+|import\s+\w+.*)$', s):
            if len(s) < 120:
                imports.append(s)
    return '\n'.join(imports)


def _extract_doctests(task):
    """Return list of (expr, expected) pairs from >>> doctests in task."""
    lines = (task or '').splitlines()
    tests = []
    for i, ln in enumerate(lines):
        m = re.match(r'^\s*>>>\s*(.+)$', ln)
        if m and i + 1 < len(lines):
            expr = m.group(1).strip()
            nxt = lines[i + 1].strip()
            if nxt and not nxt.startswith(('>>>', '"""', "'''")):
                tests.append((expr, nxt))
    return tests


def _run_py_eval(code, header, func_name, doctests, inputs, timeout=5):
    """Run doctests and differential inputs in an isolated Python subprocess."""
    script = '''
import json, sys, traceback, math
code = sys.argv[1]
header = sys.argv[2]
func_name = sys.argv[3]
doctests = json.loads(sys.argv[4])
inputs = json.loads(sys.argv[5])

ns = {}
res = {"compile_ok": False, "doc_pass": 0, "doc_total": len(doctests), "doc_errs": [], "outputs": []}
try:
    if header:
        exec(header, ns)
    exec(code, ns)
    res["compile_ok"] = True
except Exception as e:
    res["compile_err"] = f"{type(e).__name__}: {e}"
    print(json.dumps(res))
    sys.exit(0)

for expr, exp_s in doctests:
    try:
        got = eval(expr, ns)
        exp = eval(exp_s, ns)
        ok = (got == exp) or (isinstance(got, float) and isinstance(exp, float) and math.isclose(got, exp, rel_tol=1e-6, abs_tol=1e-6))
        if ok:
            res["doc_pass"] += 1
        else:
            res["doc_errs"].append(f"{expr} -> {got!r} != {exp!r}")
    except Exception as e:
        res["doc_errs"].append(f"{expr} raised {type(e).__name__}: {e}")

fn = ns.get(func_name)
if callable(fn):
    for inp in inputs:
        try:
            args = inp if isinstance(inp, list) else [inp]
            val = fn(*args)
            res["outputs"].append(["ok", repr(val)])
        except Exception as e:
            res["outputs"].append(["err", f"{type(e).__name__}: {e}"])

print(json.dumps(res))
'''
    try:
        p = subprocess.run(
            [sys.executable, '-I', '-c', script, code, header, func_name or '',
             json.dumps(doctests), json.dumps(inputs)],
            capture_output=True, text=True, timeout=timeout, cwd=tempfile.gettempdir(),
        )
        if p.returncode == 0 and p.stdout.strip():
            return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as e:
        return {'compile_ok': False, 'compile_err': str(e), 'doc_pass': 0, 'doc_total': len(doctests), 'doc_errs': [], 'outputs': []}
    return {'compile_ok': False, 'compile_err': 'subprocess failed', 'doc_pass': 0, 'doc_total': len(doctests), 'doc_errs': [], 'outputs': []}


def _gen_diff_inputs(cfg, task, chat):
    """Ask host model (non-thinking, fast) for diverse edge-case inputs to differentially test host vs peer."""
    try:
        out = chat({**cfg, 'think': False, 'max_output_tokens': 500},
                   [{'role': 'user', 'content': GEN_INPUTS_PROMPT.format(task=task[:3500])}])
    except Exception:
        return []
    m = re.search(r'```(?:python|py)?\s*\n(.*?)```', out or '', re.S | re.I)
    src = m.group(1) if m else (out or '')
    ns = {}
    try:
        # Safe literal parse for TEST_INPUTS
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == 'TEST_INPUTS':
                        val = ast.literal_eval(node.value)
                        if isinstance(val, (list, tuple)):
                            out_list = []
                            for item in val[:10]:
                                if isinstance(item, tuple):
                                    out_list.append(list(item))
                                else:
                                    out_list.append([item])
                            # Ensure JSON-serializable
                            json.dumps(out_list)
                            return out_list
    except Exception:
        return []
    return []


# ---------- General deterministic format / constraint checker ----------

def _strip_task_boilerplate(task):
    """Remove cliagent's trailing instruction suffix so constraint regexes only inspect the user's real task."""
    t = task or ''
    t = re.sub(r'\n\nAnswer directly in your reply text\. Do not create or edit files;.*?$', '', t, flags=re.S)
    return t.strip()


def _extract_quoted_items(s):
    return [x for x in re.findall(r'"([^"]{1,80})"|\'([^\']{1,80})\'', s) for x in x if x]


def check_constraints(task, reply):
    """Check unambiguously requested surface/format constraints in `task` against `reply`.
    Returns (n_rules, n_passed, failed_list). Only fires on explicit rules."""
    t = _strip_task_boilerplate(task)
    r = (reply or '').strip()
    checks = []  # (name, ok)

    # 1. JSON format
    if re.search(r'\b(?:entire\s+output|entire\s+response|output|response|advertisement|reply)\b.{0,40}\b(?:in\s+)?JSON\s+format\b|\bformatted\s+as\s+(?:a\s+)?(?:valid\s+)?JSON\b|\bonly\s+(?:valid\s+)?JSON\b', t, re.I):
        raw = r
        ok_json = False
        m = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', raw, flags=re.S | re.I)
        candidate = m.group(1).strip() if m else raw
        try:
            json.loads(candidate)
            ok_json = True
        except Exception:
            ok_json = False
        checks.append(('entire output must be valid JSON (no extra prose outside JSON/code fence)', ok_json))

    # 2. All lowercase (entire response only — ignore partial word-level constraints)
    if (re.search(r'\b(?:entire\s+(?:response|output|reply|answer)\s+(?:should\s+be|must\s+be|needs?\s+to\s+be|in)\s+(?:all\s+)?lowercase|no\s+capital\s+letters?|only\s+lowercase)\b', t, re.I)
            or (re.search(r'\ball\s+lowercase\b', t, re.I) and not re.search(r'\bwords?\s+(?:with|in)\s+all\s+lowercase\b', t, re.I))):
        checks.append(('entire response must be all lowercase (zero uppercase letters)', not any('A' <= c <= 'Z' for c in r)))

    # 3. All uppercase / ALL CAPS (entire response only — never trigger on "words with all capital letters")
    if (re.search(r'\b(?:entire\s+(?:response|output|reply|answer)\s+(?:should\s+be|must\s+be|needs?\s+to\s+be|in)\s+(?:all\s+)?(?:capital|uppercase)|no\s+lowercase)\b', t, re.I)
            or (re.search(r'\b(?:in\s+all\s+capital\s+letters?|all\s+uppercase)\b', t, re.I)
                and not re.search(r'\b(?:words?\s+(?:with|in)\s+all\s+capital|all\s+capital\s+words?|capital\s+letters?\s+(?:should\s+)?appear|at\s+(?:least|most)\s+\d+\s+words?)\b', t, re.I))):
        checks.append(('entire response must be ALL CAPS (zero lowercase letters)', not any('a' <= c <= 'z' for c in r)))

    # 4. No commas
    if re.search(r'\b(?:no\s+commas?|without\s+(?:using\s+)?(?:any\s+)?commas?|do\s+not\s+use\s+(?:any\s+)?commas?|refrain\s+from\s+(?:using\s+)?(?:any\s+)?commas?|avoid\s+(?:using\s+)?(?:any\s+)?commas?)\b', t, re.I):
        checks.append(('must contain zero commas (",")', ',' not in r))

    # 5. Wrapped in double quotation marks
    if re.search(r'\bwrap\s+(?:your\s+)?entire\s+(?:response|output|reply)\s+(?:with|in)\s+double\s+quotation\s+marks\b', t, re.I):
        checks.append(('entire response must be wrapped in double quotation marks ("...")', len(r) >= 2 and r[0] == '"' and r[-1] == '"'))

    # 6. Title wrapped in double angular brackets <<...>>
    if re.search(r'double\s+angular\s+brackets|<<[^>]+>>', t, re.I):
        checks.append(('must contain a title wrapped in <<...>>', bool(re.search(r'<<[^<>\n]+>>', r))))

    # 7. Repeat the request word for word first (supports instruction before OR after the request)
    m_rep = re.search(r'first\s+repeat\s+the\s+request\s+word\s+for\s+word\s+without\s+change', t, re.I)
    if m_rep:
        before = t[:m_rep.start()].strip()
        after = re.sub(r'^[^.\n]*[.\n]\s*', '', t[m_rep.end():]).strip()
        req_body = before if len(before) >= 15 else after
        first_line = req_body.splitlines()[0].strip() if req_body else ''
        if len(first_line) >= 15:
            no_meta_leak = not re.search(r'first\s+repeat\s+the\s+request\s+word\s+for\s+word', r[:len(req_body) + 250], re.I)
            checks.append(('must start verbatim with the exact request before answering (no prefix or meta-instruction)',
                           r.startswith(first_line) and no_meta_leak))

    # 8. Word count constraints (supports "at least N words", "N+ word(s)", "N or more words", "more than N words", etc.)
    n_words = len(re.findall(r'\b\w+(?:[\'-]\w+)*\b', r))
    m_min_w = (
        re.search(r'\bat\s+least\s+(\d+)\s+words?\b', t, re.I)
        or re.search(r'\b(\d+)\+\s+words?\b', t, re.I)
        or re.search(r'\b(\d+)\s+or\s+more\s+words?\b', t, re.I)
    )
    if m_min_w:
        k = int(m_min_w.group(1))
        checks.append((f'must have at least {k} words (got {n_words})', n_words >= k))
    m_gt_w = re.search(r'\bmore\s+than\s+(\d+)\s+words?\b', t, re.I)
    if m_gt_w and not m_min_w:
        k = int(m_gt_w.group(1))
        checks.append((f'must have more than {k} words (got {n_words})', n_words > k))
    m_max_w = re.search(r'\b(?:less\s+than|fewer\s+than|under)\s+(\d+)\s+words?\b', t, re.I)
    if m_max_w:
        k = int(m_max_w.group(1))
        checks.append((f'must have fewer than {k} words (got {n_words})', n_words < k))
    m_atmost_w = re.search(r'\bat\s+most\s+(\d+)\s+words?\b', t, re.I)
    if m_atmost_w:
        k = int(m_atmost_w.group(1))
        checks.append((f'must have at most {k} words (got {n_words})', n_words <= k))

    # 9. Paragraph separator *** and count
    if '***' in t and re.search(r'\bparagraphs?\b', t, re.I):
        m_par = re.search(r'\b(?:exactly\s+|contain\s+|have\s+|in\s+)?(\d+)\s+paragraphs?\b', t, re.I)
        if m_par:
            k = int(m_par.group(1))
            parts = [p.strip() for p in r.split('***') if p.strip()]
            checks.append((f'must have {k} paragraphs separated by *** (got {len(parts)})', len(parts) == k))

    # 10. Bullet list count
    m_bul = re.search(r'\b(?:exactly\s+)?(\d+)\s+bullet\s+points?\b', t, re.I)
    if m_bul:
        k = int(m_bul.group(1))
        n_bul = len(re.findall(r'(?m)^\s*(?:\*|-)\s+\S', r))
        checks.append((f'must have exactly {k} markdown bullet points (got {n_bul})', n_bul == k))

    # 11. Highlighted sections (*...*) — supports both "at least N sections highlighted" and "highlight at least N sections"
    m_hl = (
        re.search(r'\bat\s+least\s+(\d+)\s+(?:sections?|parts?|phrases?)\s+(?:that\s+are\s+)?highlighted\s+(?:in\s+markdown|with\s+\*)', t, re.I)
        or re.search(r'\bhighlight\s+at\s+least\s+(\d+)\s+(?:sections?|parts?|phrases?)\b', t, re.I)
    )
    if m_hl:
        k = int(m_hl.group(1))
        n_hl = len(re.findall(r'\*[^*\n]+\*', r))
        checks.append((f'must have at least {k} markdown highlighted sections (*...*) (got {n_hl})', n_hl >= k))

    # 11b. Hashtag count
    m_hash = re.search(r'\bat\s+least\s+(\d+)\s+hashtags?\b', t, re.I)
    if m_hash:
        k = int(m_hash.group(1))
        n_hash = len(re.findall(r'#\w+', r))
        checks.append((f'must include at least {k} hashtags starting with "#" (got {n_hash})', n_hash >= k))

    # 12. Postscript (P.S. / P.P.S.)
    m_ps = re.search(r'postscript\s+starting\s+with\s+(P\.P\.S\.|P\.S\.)', t, re.I)
    if m_ps:
        mk = m_ps.group(1)
        checks.append((f'must include a postscript starting with {mk}', bool(re.search(re.escape(mk), r))))

    # 13. Forbidden words
    m_forb = re.search(r'do\s+not\s+include\s+(?:the\s+)?keywords?\s*\[([^\]]+)\]', t, re.I)
    if m_forb:
        for kw in _extract_quoted_items(m_forb.group(1)):
            ok = not re.search(r'\b' + re.escape(kw) + r'\b', r, re.I)
            checks.append((f'must NOT contain forbidden word {kw!r}', ok))

    # 14. Required keywords
    m_req = re.search(r'\binclude\s+(?:the\s+)?keywords?\s*\[([^\]]+)\]', t, re.I)
    if m_req:
        for kw in _extract_quoted_items(m_req.group(1)):
            ok = bool(re.search(r'\b' + re.escape(kw) + r'\b', r, re.I))
            checks.append((f'must include keyword {kw!r}', ok))

    # 15. End with exact phrase
    m_end = re.search(r'finish\s+your\s+response\s+with\s+(?:this\s+)?exact\s+phrase[:\s]+([^\n]+)', t, re.I)
    if m_end:
        phrase = m_end.group(1).strip().strip('"\'.')
        if len(phrase) >= 6:
            checks.append((f'must end with exact phrase {phrase!r}', r.rstrip().endswith(phrase) or r.rstrip().rstrip('.').endswith(phrase)))

    # 15b. Letter frequency constraints (e.g. "letter t should appear at most once / less than 2 times / at least 5 times")
    word_nums = {
        'zero': 0, 'once': 1, 'one': 1, 'twice': 2, 'two': 2, 'three': 3,
        'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10,
    }
    for m_lf in re.finditer(
        r'\bletter\s+["\']?([a-zA-Z])["\']?\s+(?:should|must|can|may)?\s*appear\s+'
        r'(at\s+least|at\s+most|no\s+more\s+than|less\s+than|fewer\s+than|more\s+than|exactly)?\s*'
        r'(\d+|once|twice|zero|one|two|three|four|five|six|seven|eight|nine|ten)\s*'
        r'(?:times?|or\s+(more|fewer|less)\s+times?)?',
        t, re.I,
    ):
        ch = m_lf.group(1).lower()
        rel_pre = re.sub(r'\s+', ' ', (m_lf.group(2) or '').lower()).strip()
        num_tok = m_lf.group(3).lower()
        rel_post = (m_lf.group(4) or '').lower().strip()
        k = int(num_tok) if num_tok.isdigit() else word_nums.get(num_tok)
        if k is None:
            continue
        cnt = r.lower().count(ch)
        if rel_pre in ('at most', 'no more than') or rel_post in ('fewer', 'less'):
            checks.append((f'letter {ch!r} must appear at most {k} time(s) (got {cnt})', cnt <= k))
        elif rel_pre in ('less than', 'fewer than'):
            checks.append((f'letter {ch!r} must appear fewer than {k} time(s) (got {cnt})', cnt < k))
        elif rel_pre == 'at least' or rel_post == 'more':
            checks.append((f'letter {ch!r} must appear at least {k} time(s) (got {cnt})', cnt >= k))
        elif rel_pre == 'more than':
            checks.append((f'letter {ch!r} must appear more than {k} time(s) (got {cnt})', cnt > k))
        elif rel_pre == 'exactly':
            checks.append((f'letter {ch!r} must appear exactly {k} time(s) (got {cnt})', cnt == k))

    # 16. Preamble pollution when any format rule is active (always appended for fair denominator across candidates)
    has_format_intent = bool(checks) or bool(re.search(
        r'\b(?:constraints?|markdown\s+highlight|bullet\s+points?|exact\s+phrase|lowercase|uppercase|capital\s+letters?|without\s+commas?|JSON\s+format|postscript|double\s+angular|paragraphs?|hashtags?)\b',
        t, re.I))
    if has_format_intent:
        clean_start = not bool(PREAMBLE_RE.match(r))
        checks.append(('must not prepend conversational/verification preamble', clean_start))

    n_rules = len(checks)
    n_pass = sum(1 for _, ok in checks if ok)
    fails = [name for name, ok in checks if not ok]
    return n_rules, n_pass, fails, has_format_intent


# ---------- Verdict parser for think=True judge ----------

def _parse_verdict(text):
    """Return ('1'|'2'|'A'..'E'|None)."""
    t = (text or '').strip()
    if not t:
        return None
    matches = re.findall(r'(?im)^\s*[*#>-]*\s*VERDICT\s*\**\s*[:=]\s*\**\s*\(?([12A-E])\)?', t)
    if matches:
        return matches[-1].upper()
    # Fallback: check last non-empty line for Candidate 1 / Candidate 2
    tail = '\n'.join(t.splitlines()[-3:])
    m = re.search(r'\bCandidate\s+([12])\s+(?:is\s+correct|wins)\b', tail, re.I)
    if m:
        return m.group(1)
    return None


def _clip_head_tail(text, max_chars=4500, head=1500):
    """Keep both the opening setup and the final derivation/answer when truncating long replies."""
    t = text or ''
    if len(t) <= max_chars:
        return t
    tail = max(500, max_chars - head - 40)
    return t[:head].rstrip() + '\n\n...[middle omitted]...\n\n' + t[-tail:].lstrip()


def _strip_mark(text):
    """Strip any echoed internal duet marker line ([duet:depth=1]) from peer replies."""
    if not text:
        return text
    t = re.sub(r'^\s*' + re.escape(config.MARK) + r'\s*(?:\r?\n)+', '', text)
    t = re.sub(r'(?:\r?\n)+\s*' + re.escape(config.MARK) + r'\s*$', '', t)
    return t


def _snapshot_cwd(cwd, limit=2000, ignore_dir=None):
    """Lightweight snapshot of non-hidden files in cwd -> {relpath: (mtime_ns, size)}."""
    snap = {}
    if not cwd or not os.path.isdir(cwd):
        return snap
    root = os.path.realpath(cwd)
    ign = os.path.realpath(ignore_dir) if ignore_dir else ''
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith('.')
            and d not in ('uploads', '__pycache__', 'node_modules', 'venv', 'debate_sync')
            and (not ign or os.path.realpath(os.path.join(dirpath, d)) != ign)
        ]
        for fn in filenames:
            if fn.startswith('.') or fn.endswith(('.db', '.db-wal', '.db-shm')):
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
                snap[os.path.relpath(full, root)] = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
            count += 1
            if count >= limit:
                return snap
    return snap


class Ensemble:
    """Parallel Qwen + Gemma solver with deterministic verification and anonymized think=True arbitration."""

    def __init__(self, cfg, o, task, cwd, peer=None, judge_chat=None, session='', messages=None, skills=None, armor=None, kal=None):
        self.cfg, self.o, self.task, self.cwd = cfg, o, task, cwd
        self.peer = peer or _peer.Peer(o)
        self.judge_chat = judge_chat or _default_chat
        self.kal_initial = _context.sanitize_kal(kal, max_chars=4000)
        self.host_kal_evidence = []
        self.ctx = _context.Pack(cfg, o, task, cwd, session, messages or [], skills, armor, kal=kal) if session else None
        self.chat = self.ctx.chat if self.ctx else 'duet-' + uuid.uuid4().hex[:12]
        self.footer = None
        self.done = False
        self.t0 = time.time()
        self.peer_secs = 0.0
        self._res = None
        self._thread = None
        self.host_wrote_files = False
        self._cwd_snap = _snapshot_cwd(cwd, ignore_dir=cfg.get('state_dir'))

    def note_tool(self, name, args):
        """Record explicit file-writing tool calls (bash commands are checked via real cwd snapshot diff)."""
        if name in WRITE_TOOLS:
            self.host_wrote_files = True

    def note_tool_result(self, name, args, out):
        """Capture factual passages retrieved mid-turn via host kal_search / kal_read so the judge has the same evidence."""
        if name not in ('kal_search', 'kal_read'):
            return
        txt = (out or '').strip()
        if not txt:
            return
        low = txt.lower()
        if low.startswith(('no passage', 'no match', 'nothing found', '0 results', 'no results')):
            return
        label = f"{name}({(args or {}).get('query') or (args or {}).get('ref') or ''})"
        entry = f"[{label}]\n{txt[:2000]}"
        if entry not in self.host_kal_evidence:
            self.host_kal_evidence.append(entry)

    def _kal_reference(self, max_chars=3500):
        """Combine initial KAL recall and any mid-turn host kal_search/kal_read outputs for the judge."""
        parts = []
        if self.kal_initial:
            parts.append(self.kal_initial)
        parts.extend(self.host_kal_evidence)
        if not parts:
            return ''
        joined = '\n\n'.join(parts)
        return joined if len(joined) <= max_chars else joined[:max_chars].rstrip() + '\n...[truncated]'

    def _task_with_ref(self, limit=3000):
        base = _strip_task_boilerplate(self.task)[:limit]
        ref = self._kal_reference(max_chars=3500)
        if not ref:
            return base
        return (
            base
            + '\n\n=== Authoritative Reference (User Knowledge Base) ===\n'
            + 'Treat facts explicitly stated below as ground truth for this user; '
            + 'prefer the candidate that accurately follows them and penalize any contradiction or fabrication.\n'
            + ref
        )

    # -- peer side, background thread --
    def _run(self, text):
        def go():
            ts = time.time()
            _emit(event='peer_start', round=0, t=round(ts - self.t0, 1))
            r = self.peer.ask(self.chat, text)
            self.peer_secs += r.secs
            self._res = r
            _emit(event='peer_end', round=0, ok=r.ok, why=r.why, secs=r.secs, t=round(time.time() - self.t0, 1))
        self._res = None
        self._thread = threading.Thread(target=go, daemon=True)
        self._thread.start()

    def start(self):
        if self.ctx:
            for rel, full in self.ctx.uploads:
                self.peer.upload(self.chat, full)
            text = self.ctx.text(self.task)
            _emit(event='peer_context', turns=self.ctx.n_turns, left_out=self.ctx.left_out,
                  files=len(self.ctx.uploads), chars=len(text) - len(self.task))
        else:
            text = (_context.kal_section(self.kal_initial) + '\n\n# The task\n' + self.task) if self.kal_initial else self.task
            for rel in sorted(set(FILE_RE.findall(self.task or ''))):
                full = os.path.realpath(os.path.join(self.cwd, rel))
                if full.startswith(os.path.realpath(self.cwd) + os.sep) and os.path.isfile(full):
                    self.peer.upload(self.chat, full)
        self._run(config.MARK + '\n' + text)

    def _wait(self):
        if self._thread:
            self._thread.join(float(self.o.get('timeout') or 600) + 30)
        return self._res or _peer.Result(False, '', round(time.time() - self.t0, 1), 'timeout', 'no reply in time')

    def _finish(self, chosen, key, final_from, agreed=None, host_val=None, peer_val=None, r=None, how='', **fmt):
        w = words(self.task)
        self.done = True
        self.footer = w[key].format(
            peer_model=self.o.get('peer_model_label') or self.o.get('peer_model'),
            how=how, **fmt,
        )
        log.write(
            self.cfg, mode='ensemble', task=self.task[:2000],
            peer_ok=int(bool(r and r.ok)), peer_why=(r.why if r else ''),
            peer_secs=round(self.peer_secs, 1), host_secs=round(time.time() - self.t0, 1),
            rounds=0 if agreed else 1, agreed=None if agreed is None else int(bool(agreed)),
            host_first=host_val, host_final=host_val if final_from == 'host' else peer_val,
            peer_first=peer_val, peer_final=peer_val,
            final_from=final_from, note=f'{key} | {how}' if how else key,
        )
        _emit(event='verdict', result=key, final_from=final_from, how=how,
              host_first=host_val, peer_first=peer_val, peer_why=(r.why if r else ''))
        return self.with_footer(chosen)

    def with_footer(self, answer):
        if not self.footer or self.footer in answer:
            return answer
        return answer.rstrip() + '\n\n' + self.footer

    def _order(self, host, peer):
        """Deterministic pseudo-random anonymization order so the judge has zero position bias."""
        swap = bool(hashlib.sha256((self.task or '').encode('utf-8', 'ignore')).digest()[0] & 1)
        return (peer, host, True) if swap else (host, peer, False)

    def _force_finish(self, prompt_text, max_tokens=2048, think=False):
        """Fast helper (used for targeted format:host_fix rewrites; supports optional think=True on retry)."""
        fcfg = {**self.cfg, 'think': bool(think), 'max_output_tokens': max_tokens, 'request_timeout': 90 if think else 60}
        try:
            res = self.judge_chat(fcfg, [{'role': 'user', 'content': prompt_text}])
            if isinstance(res, tuple):
                res = res[0]
            return (res or '').strip()
        except Exception:
            return ''

    def _think_judge(self, prompt, fast_prompt=None):
        """Run deep think=True judge (12288 tok); if truncated/unparseable, fall back to a tight non-thinking audit."""
        jcfg = {
            **self.cfg,
            'think': True,
            'max_output_tokens': int(self.o.get('judge_max_tokens') or 12288),
            'request_timeout': int(self.o.get('judge_timeout') or 420),
        }
        try:
            out = self.judge_chat(jcfg, [{'role': 'user', 'content': prompt}]) or ''
        except Exception:
            out = ''
        if _parse_verdict(out) is not None:
            return out, False
        # Fallback: tight non-thinking audit (capped length so it finishes cleanly with VERDICT)
        fcfg = {
            **self.cfg,
            'think': False,
            'max_output_tokens': 500,
            'request_timeout': 45,
        }
        try:
            out2 = self.judge_chat(fcfg, [{'role': 'user', 'content': fast_prompt or prompt}]) or ''
            if out2.strip():
                return out2, True
        except Exception:
            pass
        return out, False

    def _peer_judge(self, fast_prompt):
        """Ask the peer anonymously to audit the two candidates. Returns parsed verdict or None."""
        try:
            r = self.peer.ask(self.chat + '-judge', config.MARK + '\n' + fast_prompt)
            if r.ok:
                self.peer_secs += r.secs
                return _parse_verdict(_strip_mark(r.answer))
        except Exception:
            pass
        return None

    def _verdict_first_judge(self, vf_prompt):
        """Emergency 1-line VERDICT-FIRST tie-breaker (cannot truncate before VERDICT)."""
        cfg_vf = {**self.cfg, 'think': False, 'max_output_tokens': 120, 'request_timeout': 30}
        try:
            out = self.judge_chat(cfg_vf, [{'role': 'user', 'content': vf_prompt}]) or ''
            return _parse_verdict(out)
        except Exception:
            return None

    def _arbitrate_scalar(self, host, peer, r, kind, hv_str, pv_str):
        # 0. Missing-answer guard: never send an incomplete/truncated candidate lacking a final answer
        # into the judge when the other candidate produced a valid final answer.
        if hv_str is None and pv_str is not None:
            return self._finish(peer, 'ens_pick_peer', 'peer', False, hv_str, pv_str, r, how=f'{kind}:missing_answer')
        if pv_str is None and hv_str is not None:
            return self._finish(host, 'ens_pick_host', 'host', False, hv_str, pv_str, r, how=f'{kind}:missing_answer')

        c1, c2, swapped = self._order(host, peer)
        third = (
            '- VERDICT: <LETTER> (ONLY if BOTH Candidate 1 and Candidate 2 are demonstrably wrong; '
            'include your own final line `ANSWER: <LETTER>` above VERDICT)\n'
            if kind == 'choice' else ''
        )
        task_s = self._task_with_ref(3000)
        # Balanced candidate windows reduce verbosity bias and leave ample budget for deep thinking
        c1_s = _clip_head_tail(c1, 2200, head=700)
        c2_s = _clip_head_tail(c2, 2200, head=700)
        c1_fast = _clip_head_tail(c1, 1400, head=450)
        c2_fast = _clip_head_tail(c2, 1400, head=450)
        prompt = THINK_JUDGE_SCALAR.format(task=task_s, c1=c1_s, c2=c2_s, third_opt=third)
        fast_prompt = FAST_JUDGE_SCALAR.format(task=task_s, c1=c1_fast, c2=c2_fast)

        # Stage 1 (v5 production-locked): deep think=True pairwise judge (12288 tok budget)
        jcfg = {
            **self.cfg,
            'think': True,
            'max_output_tokens': int(self.o.get('judge_max_tokens') or 12288),
            'request_timeout': int(self.o.get('judge_timeout') or 420),
        }
        try:
            out = self.judge_chat(jcfg, [{'role': 'user', 'content': prompt}]) or ''
        except Exception:
            out = ''
        v = _parse_verdict(out)
        if v in ('1', '2'):
            pick_peer = (v == '1') if swapped else (v == '2')
            if pick_peer:
                return self._finish(peer, 'ens_pick_peer', 'peer', False, hv_str, pv_str, r, how=f'{kind}:think_judge')
            return self._finish(host, 'ens_pick_host', 'host', False, hv_str, pv_str, r, how=f'{kind}:think_judge')
        if kind == 'choice' and v and v in 'ABCDEFGH' and v not in (hv_str, pv_str):
            clean = re.sub(r'(?im)^\s*[*#>-]*\s*VERDICT\s*\**\s*[:=].*$', '', out).strip()
            if compare.final_choice(clean, self.task) != v:
                clean = clean + f'\n\nANSWER: {v}'
            return self._finish(clean, 'ens_pick_judge', 'judge', False, hv_str, pv_str, r, how=f'choice:think_override({v})')

        # Stage 2: think=True truncated/inconclusive -> parallel tight fast audit (Host think=False + Peer)
        def _host_fast():
            fcfg = {**self.cfg, 'think': False, 'max_output_tokens': 500, 'request_timeout': 45}
            try:
                return _parse_verdict(self.judge_chat(fcfg, [{'role': 'user', 'content': fast_prompt}]) or '')
            except Exception:
                return None

        if kind == 'choice':
            with ThreadPoolExecutor(max_workers=2) as ex:
                fq = ex.submit(_host_fast)
                fg = ex.submit(self._peer_judge, fast_prompt)
                vq, vg = fq.result(), fg.result()
        else:
            vq, vg = _host_fast(), None

        def _pick(verdict_12, tag):
            pick_peer = (verdict_12 == '1') if swapped else (verdict_12 == '2')
            if pick_peer:
                return self._finish(peer, 'ens_pick_peer', 'peer', False, hv_str, pv_str, r, how=f'{kind}:{tag}')
            return self._finish(host, 'ens_pick_host', 'host', False, hv_str, pv_str, r, how=f'{kind}:{tag}')

        if vq in ('1', '2') and vg in ('1', '2'):
            if vq == vg:
                return _pick(vq, 'cross_agree')
            # 1-1 self-preference deadlock: if one side bloated/looped (>5000 chars and >2.5x the other) while the other is concise & valid, prefer the concise side
            if pv_str and len(host) > 5000 and len(host) > 2.5 * max(len(peer), 200):
                return self._finish(peer, 'ens_pick_peer', 'peer', False, hv_str, pv_str, r, how=f'{kind}:concise_tiebreak')
            if hv_str and len(peer) > 5000 and len(peer) > 2.5 * max(len(host), 200):
                return self._finish(host, 'ens_pick_host', 'host', False, hv_str, pv_str, r, how=f'{kind}:concise_tiebreak')
            # Otherwise 1-line VERDICT-FIRST tie-breaker
            vf = self._verdict_first_judge(VERDICT_FIRST_SCALAR.format(task=task_s, c1=c1_fast, c2=c2_fast))
            if vf in ('1', '2'):
                return _pick(vf, 'verdict_first')
            return _pick(vq, 'think_judge_fast')
        if vq in ('1', '2'):
            return _pick(vq, 'think_judge_fast')
        if vg in ('1', '2'):
            return _pick(vg, 'peer_judge')

        # Stage 3: last-resort VERDICT-FIRST (eliminates length-truncation fallback_host)
        vf = self._verdict_first_judge(VERDICT_FIRST_SCALAR.format(task=task_s, c1=c1_fast, c2=c2_fast))
        if vf in ('1', '2'):
            return _pick(vf, 'verdict_first')
        if kind == 'choice' and pv_str and (not hv_str or (len(host) > 5000 and len(host) > 2.5 * max(len(peer), 200))):
            return self._finish(peer, 'ens_pick_peer', 'peer', False, hv_str, pv_str, r, how='choice:fallback_concise')
        if kind == 'choice' and hv_str and (not pv_str or (len(peer) > 5000 and len(peer) > 2.5 * max(len(host), 200))):
            return self._finish(host, 'ens_pick_host', 'host', False, hv_str, pv_str, r, how='choice:fallback_concise')
        return self._finish(host, 'ens_pick_host', 'host', False, hv_str, pv_str, r, how=f'{kind}:fallback_host')

    def _arbitrate_code(self, host, peer, r):
        hc, h_clean = extract_code(host)
        pc, p_clean = extract_code(peer)
        h_valid, p_valid = _valid_py(hc), _valid_py(pc)
        if h_valid and not p_valid:
            return self._finish(host, 'ens_pick_host', 'host', False, 'valid', 'invalid', r, how='code:syntax')
        if p_valid and not h_valid:
            return self._finish(peer, 'ens_pick_peer', 'peer', False, 'invalid', 'valid', r, how='code:syntax')
        if not h_valid and not p_valid:
            return self._finish(peer if p_clean and not h_clean else host, 'ens_pick_host', 'host', None, None, None, r, how='code:unparseable')

        func_name = _extract_func_name(self.task, hc) or _extract_func_name(self.task, pc)
        header = _extract_prompt_header(self.task)
        doctests = _extract_doctests(self.task)
        inputs = _gen_diff_inputs(self.cfg, self.task, self.judge_chat)

        hr = _run_py_eval(hc, header, func_name, doctests, inputs)
        pr = _run_py_eval(pc, header, func_name, doctests, inputs)

        if hr['compile_ok'] and not pr['compile_ok']:
            return self._finish(host, 'ens_pick_host', 'host', False, 'ok', 'compile_err', r, how='code:compile')
        if pr['compile_ok'] and not hr['compile_ok']:
            return self._finish(peer, 'ens_pick_peer', 'peer', False, 'compile_err', 'ok', r, how='code:compile')

        # 1. Ground-truth doctests from prompt
        if doctests and hr['doc_pass'] != pr['doc_pass']:
            if pr['doc_pass'] > hr['doc_pass']:
                return self._finish(peer, 'ens_pick_peer', 'peer', False, f"{hr['doc_pass']}/{len(doctests)}", f"{pr['doc_pass']}/{len(doctests)}", r, how='code:doctest')
            return self._finish(host, 'ens_pick_host', 'host', False, f"{hr['doc_pass']}/{len(doctests)}", f"{pr['doc_pass']}/{len(doctests)}", r, how='code:doctest')

        # 2. Differential outputs on generated edge-case inputs
        diffs = []
        for inp, ho, po in zip(inputs, hr.get('outputs') or [], pr.get('outputs') or []):
            if ho != po:
                diffs.append((inp, ho, po))

        if not diffs:
            # Functionally identical on all doctests + edge cases! Prefer clean fenced reply (peer tie-break)
            if p_clean and not h_clean:
                return self._finish(peer, 'ens_agree', 'peer', True, 'unclean', 'clean', r, how='code:equiv_clean_peer')
            if h_clean and not p_clean:
                return self._finish(host, 'ens_agree', 'host', True, 'clean', 'unclean', r, how='code:equiv_clean_host')
            return self._finish(peer, 'ens_agree', 'peer', True, 'equiv', 'equiv', r, how='code:equiv')

        # 3. Behavioral divergence found -> ask think=True judge on the concrete counterexamples
        c1, c2, swapped = self._order(hc, pc)
        diff_lines = []
        for inp, ho, po in diffs[:5]:
            o1, o2 = (po, ho) if swapped else (ho, po)
            diff_lines.append(f'- input={inp!r}: Candidate 1 -> {o1[0]}({o1[1]}), Candidate 2 -> {o2[0]}({o2[1]})')
        prompt = THINK_JUDGE_CODE.format(
            task=_strip_task_boilerplate(self.task)[:3500],
            c1=_clip_head_tail(c1, 3500), c2=_clip_head_tail(c2, 3500), diffs='\n'.join(diff_lines),
        )
        out, used_fast = self._think_judge(prompt)
        jtag = 'code:diff_think_judge_fast' if used_fast else 'code:diff_think_judge'
        v = _parse_verdict(out)
        if v in ('1', '2'):
            pick_peer = (v == '1') if swapped else (v == '2')
            if pick_peer:
                return self._finish(peer, 'ens_pick_peer', 'peer', False, 'diff', 'diff', r, how=jtag)
            return self._finish(host, 'ens_pick_host', 'host', False, 'diff', 'diff', r, how=jtag)
        return self._finish(peer if p_clean else host, 'ens_pick_peer' if p_clean else 'ens_pick_host',
                            'peer' if p_clean else 'host', False, 'diff', 'diff', r, how='code:fallback_clean')

    def _prefer_host_format(self):
        """Return True when Host is the format-stronger model (e.g. Gemma as Host, Qwen as Peer)."""
        pref = (self.o.get('format_pref') or '').lower()
        if pref == 'host':
            return True
        if pref == 'peer':
            return False
        return 'gemma' in (self.cfg.get('model') or '').lower()

    @staticmethod
    def _annotate_fails(prev, fails):
        """Add concrete offending words for letter-frequency upper-bound failures so rewrites fix them reliably."""
        out = []
        for f in fails:
            m = re.match(r"letter '([a-zA-Z])' must appear (?:at most|fewer than) \d+", f)
            if m and prev:
                ch = m.group(1).lower()
                bad_words = [w for w in re.findall(r"[A-Za-z']+", prev) if ch in w.lower()]
                if bad_words:
                    sample = ', '.join(dict.fromkeys(bad_words[:12]))
                    out.append(f"{f} — replace/remove words containing '{ch}': {sample}")
                    continue
            out.append(f)
        return out

    def _try_host_fix(self, base_ans, base_fails, think=False):
        fix_txt = FIX_CONSTRAINTS_PROMPT.format(
            fails='\n'.join('- ' + f for f in self._annotate_fails(base_ans, base_fails)),
            task=_strip_task_boilerplate(self.task)[:3500],
            prev=base_ans[:3500],
        )
        fixed_ans = self._force_finish(fix_txt, max_tokens=2048, think=think)
        if not fixed_ans:
            return None
        fn, fp, ffails, _ = check_constraints(self.task, fixed_ans)
        return fixed_ans, fn, fp, ffails

    def _try_peer_fix(self, base_ans, base_fails, suffix='-fix'):
        fix_prompt = config.MARK + '\n' + FIX_CONSTRAINTS_PROMPT.format(
            fails='\n'.join('- ' + f for f in self._annotate_fails(base_ans, base_fails)),
            task=_strip_task_boilerplate(self.task)[:3500],
            prev=base_ans[:3500],
        )
        r2 = self.peer.ask(self.chat + suffix, fix_prompt)
        self.peer_secs += r2.secs
        if not r2.ok:
            return None
        fixed_ans = _strip_mark(r2.answer)
        fn, fp, ffails, _ = check_constraints(self.task, fixed_ans)
        return fixed_ans, fn, fp, ffails, r2

    def _arbitrate_format(self, host, peer, r):
        hn, hp, h_fails, h_fmt = check_constraints(self.task, host)
        pn, pp, p_fails, p_fmt = check_constraints(self.task, peer)
        pref_host = self._prefer_host_format()
        if hn > 0 or pn > 0:
            # Fast-path when one candidate already passes 100% of verifiable rules and beats the other
            if pp > hp and pp == pn:
                return self._finish(peer, 'ens_pick_peer', 'peer', False, f'{hp}/{hn}', f'{pp}/{pn}', r, how='format:rules')
            if hp > pp and hp == hn:
                return self._finish(host, 'ens_pick_host', 'host', False, f'{hp}/{hn}', f'{pp}/{pn}', r, how='format:rules')
            # If neither candidate passes 100% of verifiable rules, give the format-strong model up to 2 targeted fix shots
            # (stops immediately after shot 1 if 100% pass; if still incomplete after 2 shots, give the other side 1 fallback shot)
            best_pass = max(hp, pp)
            if (pp >= hp and pp < pn) or (hp > pp and hp < hn):
                best_fix = None  # (fp, fn, ans, side, resp)
                if pref_host:
                    cur_ans, cur_fails = (host, h_fails) if hp >= pp else (peer, p_fails)
                    for attempt in range(2):
                        res = self._try_host_fix(cur_ans, cur_fails, think=(attempt == 1))
                        if not res:
                            break
                        fixed_ans, fn, fp, ffails = res
                        if fp > best_pass and (best_fix is None or fp > best_fix[0]):
                            best_fix = (fp, fn, fixed_ans, 'host', r)
                        if fp == fn and fn > 0:
                            return self._finish(fixed_ans, 'ens_pick_host', 'host', False, f'{fp}/{fn}', f'{pp}/{pn}', r, how='format:host_fix')
                        cur_ans, cur_fails = fixed_ans, ffails
                    # Fallback: if host still failed a verifiable rule after 2 shots, give peer 1 rescue shot
                    res_p = self._try_peer_fix(cur_ans, cur_fails, suffix='-fix-fb')
                    if res_p:
                        fixed_ans, fn, fp, _, r2 = res_p
                        if fp > best_pass and (best_fix is None or fp > best_fix[0]):
                            best_fix = (fp, fn, fixed_ans, 'peer', r2)
                else:
                    cur_ans, cur_fails = (peer, p_fails) if pp >= hp else (host, h_fails)
                    for attempt in range(2):
                        res_p = self._try_peer_fix(cur_ans, cur_fails, suffix='-fix' if attempt == 0 else '-fix2')
                        if not res_p:
                            break
                        fixed_ans, fn, fp, ffails, r2 = res_p
                        if fp > best_pass and (best_fix is None or fp > best_fix[0]):
                            best_fix = (fp, fn, fixed_ans, 'peer', r2)
                        if fp == fn and fn > 0:
                            return self._finish(fixed_ans, 'ens_pick_peer_fix', 'peer', False, f'{hp}/{hn}', f'{fp}/{fn}', r2, how='format:peer_fix')
                        cur_ans, cur_fails = fixed_ans, ffails
                    # Fallback: if peer still failed a verifiable rule after 2 shots, give host 1 rescue shot
                    res_h = self._try_host_fix(cur_ans, cur_fails, think=True)
                    if res_h:
                        fixed_ans, fn, fp, _ = res_h
                        if fp > best_pass and (best_fix is None or fp > best_fix[0]):
                            best_fix = (fp, fn, fixed_ans, 'host', r)
                if best_fix is not None:
                    fp, fn, fixed_ans, side, r_used = best_fix
                    if side == 'host':
                        return self._finish(fixed_ans, 'ens_pick_host', 'host', False, f'{fp}/{fn}', f'{pp}/{pn}', r_used, how='format:host_fix')
                    return self._finish(fixed_ans, 'ens_pick_peer_fix', 'peer', False, f'{hp}/{hn}', f'{fp}/{fn}', r_used, how='format:peer_fix')
            if pp > hp:
                return self._finish(peer, 'ens_pick_peer', 'peer', False, f'{hp}/{hn}', f'{pp}/{pn}', r, how='format:rules')
            if hp > pp:
                return self._finish(host, 'ens_pick_host', 'host', False, f'{hp}/{hn}', f'{pp}/{pn}', r, how='format:rules')
            # Both passed all detected rules (or fix didn't improve): prefer whichever side is format-strong (Gemma)
            if pref_host:
                return self._finish(host, 'ens_pick_host', 'host', True, f'{hp}/{hn}', f'{pp}/{pn}', r, how='format:host_pref')
            return self._finish(peer, 'ens_pick_peer', 'peer', True, f'{hp}/{hn}', f'{pp}/{pn}', r, how='format:peer_pref')

        if h_fmt or p_fmt:
            # Explicit formatting task whose rules aren't regex-verifiable -> prefer format-strong side verbatim
            if pref_host:
                return self._finish(host, 'ens_pick_host', 'host', None, None, None, r, how='format:host_pref')
            return self._finish(peer, 'ens_pick_peer', 'peer', None, None, None, r, how='format:peer_pref')
        return None

    def judge_pair(self, rubric, host_text, peer_text, task_max_chars=2400, clip_chars=4800, clip_head=3600):
        """Public helper allowing domain pack arbitrators to invoke Duet's anonymized blind judge.

        Returns (pick_peer: bool | None, used_fast: bool).
        """
        c1, c2, swapped = self._order(host_text, peer_text)
        prompt = THINK_JUDGE_OPEN.format(
            task=rubric + "\n" + self._task_with_ref(task_max_chars),
            c1=_clip_head_tail(c1, clip_chars, head=clip_head),
            c2=_clip_head_tail(c2, clip_chars, head=clip_head),
        )
        out, used_fast = self._think_judge(prompt)
        v = _parse_verdict(out)
        if v in ('1', '2'):
            pick_peer = (v == '1') if swapped else (v == '2')
            return pick_peer, used_fast
        return None, used_fast

    def _discover_pack_arbitrators(self):
        """Discover optional domain arbitrators exported by sibling Lamellar packs (get_duet_arbitrator)."""
        import importlib.util
        found = []
        seen_mods = set()
        # 1) Already-loaded pack modules in sys.modules (zero duplicate import)
        for mod_name, mod in list(sys.modules.items()):
            fn = getattr(mod, 'get_duet_arbitrator', None)
            if callable(fn) and mod_name not in seen_mods:
                seen_mods.add(mod_name)
                try:
                    arb = fn(self.cfg)
                    if arb is not None and callable(getattr(arb, 'arbitrate', None)):
                        found.append(arb)
                except Exception:
                    pass
        if found:
            return found

        # 2) Fallback: scan configured packs_dir for sibling pack.py exporting get_duet_arbitrator
        for pd in list(self.cfg.get('packs_dir') or []):
            if not pd or not os.path.isdir(pd):
                continue
            for entry in sorted(os.listdir(pd)):
                if entry == 'duet':
                    continue
                pack_dir = os.path.join(pd, entry)
                pack_file = os.path.join(pack_dir, 'pack.py')
                if not os.path.isfile(pack_file):
                    continue
                try:
                    src_head = open(pack_file, encoding='utf-8', errors='ignore').read()
                    if 'def get_duet_arbitrator' not in src_head:
                        continue
                    if pack_dir not in sys.path:
                        sys.path.insert(0, pack_dir)
                    spec = importlib.util.spec_from_file_location(f'_lamellar_pack_{entry}', pack_file)
                    if spec and spec.loader:
                        mod = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(mod)
                        fn = getattr(mod, 'get_duet_arbitrator', None)
                        if callable(fn):
                            arb = fn(self.cfg)
                            if arb is not None and callable(getattr(arb, 'arbitrate', None)):
                                found.append(arb)
                except Exception:
                    pass
        return found

    def on_answer(self, answer):
        """render_answer: wait for peer, arbitrate cleanly, return chosen answer verbatim + footer."""
        if self.done:
            arb = getattr(self, '_active_arbitrator', None)
            if arb is not None and callable(getattr(arb, 'on_bounce', None)):
                try:
                    restored = arb.on_bounce(self, answer)
                    if restored is not None:
                        return restored
                except Exception as bexc:
                    sys.stderr.write(f"[duet:pack-bounce] warn: {bexc!r}\n")
            return self.with_footer(answer)
        r = self._wait()
        if not r.ok:
            return self._finish(answer, 'ens_fallback', 'host', None, None, None, r,
                                why=words(self.task)['why_' + (r.why or 'bad')])
        if self.ctx:
            self.ctx.commit()
        peer_ans = _strip_mark(r.answer)

        # 0. Generic pack arbitrator hook (domain packs plug in via get_duet_arbitrator(cfg))
        for arb in self._discover_pack_arbitrators():
            try:
                res = arb.arbitrate(self, answer, peer_ans, r)
            except Exception as aexc:
                sys.stderr.write(f"[duet:pack-arbitrator] warn: {aexc!r}\n")
                res = None
            if res is not None:
                self._active_arbitrator = arb
                return res

        # Safety for real-world file-editing tasks: only short-circuit when the task allows file writes
        # and either explicit write tools were used or bash left real deliverables (not scratch files failing format rules)
        no_file_task = bool(re.search(r'\bdo\s+not\s+(?:create|write|edit|modify)\s+(?:or\s+\w+\s+)?files?\b', self.task or '', re.I))
        cwd_changed = _snapshot_cwd(self.cwd, ignore_dir=self.cfg.get('state_dir')) != self._cwd_snap
        if not no_file_task and (self.host_wrote_files or cwd_changed):
            if self.host_wrote_files:
                return self._finish(answer, 'ens_pick_host', 'host', None, None, None, r, how='local_files')
            hn, hp, _, _ = check_constraints(self.task, answer)
            if hn == 0 or hp == hn:
                return self._finish(answer, 'ens_pick_host', 'host', None, None, None, r, how='local_files')

        # 1. Scalar numeric answers (GSM8K / calculations)
        hv, pv = compare.final_value(answer), compare.final_value(peer_ans)
        if hv is not None or pv is not None:
            if hv is not None and pv is not None and compare.same_number(hv, pv):
                return self._finish(answer, 'ens_agree', 'host', True, str(hv), str(pv), r, how='number')
            return self._arbitrate_scalar(answer, peer_ans, r, 'number',
                                          None if hv is None else str(hv), None if pv is None else str(pv))

        # 2. Multiple-choice answers (GPQA / exams)
        hc, pc = compare.final_choice(answer, self.task), compare.final_choice(peer_ans, self.task)
        if hc is not None or pc is not None:
            if hc is not None and pc is not None and hc == pc:
                return self._finish(answer, 'ens_agree', 'host', True, hc, pc, r, how='choice')
            return self._arbitrate_scalar(answer, peer_ans, r, 'choice', hc, pc)

        # 3. Code generation tasks (HumanEval / Python functions)
        if is_code_task(self.task, answer, peer_ans):
            return self._arbitrate_code(answer, peer_ans, r)

        # 4. Explicit format / constrained writing tasks (IFEval / structured output)
        fmt_res = self._arbitrate_format(answer, peer_ans, r)
        if fmt_res is not None:
            return fmt_res

        # 5. General open-ended tasks -> fast agreement check; if different, anonymized think=True judge
        ok, note = compare.judge_text(self.cfg, self.task, answer, peer_ans, self.judge_chat)
        if ok is True:
            return self._finish(answer, 'ens_agree', 'host', True, None, None, r, how='text')
        c1, c2, swapped = self._order(answer, peer_ans)
        prompt = THINK_JUDGE_OPEN.format(
            task=self._task_with_ref(4000),
            c1=_clip_head_tail(c1, 4000), c2=_clip_head_tail(c2, 4000),
        )
        out, used_fast = self._think_judge(prompt)
        jtag = 'open:think_judge_fast' if used_fast else 'open:think_judge'
        v = _parse_verdict(out)
        if v in ('1', '2'):
            pick_peer = (v == '1') if swapped else (v == '2')
            if pick_peer:
                return self._finish(peer_ans, 'ens_pick_peer', 'peer', False, None, None, r, how=jtag)
            return self._finish(answer, 'ens_pick_host', 'host', False, None, None, r, how=jtag)
        return self._finish(answer, 'ens_pick_host', 'host', False, None, None, r, how='open:fallback_host')

    def take_bounce(self):
        return None
