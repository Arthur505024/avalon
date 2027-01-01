"""Build step and build prompt. Names of the runner are written R.<name>, so that tests can patch them there."""
import contextlib
import json
import re

import quest_runner as R
import test_rules

DISPATCH_TIMEOUT_RE = re.compile(r'^\s*\(超過 \d+ 秒沒有完成\)\s*$', re.M)   # the reply of dispatch at its time limit: a line of its own, exit code 1

RESULT_RE = re.compile(r'^dispatch-result: (\{.*\})\s*$', re.M)   # the last line that dispatch itself prints after the answer (work mode)


def work_copy(text):
    """The work copy of this job: (id, path) or None. Only the last dispatch-result line counts; the answer of the model comes before it.
    Without that line (builds started before it existed) the old worktree line is read; dispatch now breaks up such text in an answer."""
    if found := RESULT_RE.findall(text):
        try:
            got = json.loads(found[-1])
            wt, path = got.get('worktree'), got.get('path')
        except (ValueError, AttributeError):
            return None
        return (wt, path or None) if isinstance(wt, str) and re.fullmatch(r'wt-[0-9a-f]{8}', wt) else None
    old = list(R.WT_RE.finditer(text))
    return (old[-1].group(1), (old[-1].group(2) or '').strip() or None) if old else None


CARRY = ('rescuer_why', 'review_blockers')   # kept until the next build ends: written by a resume (rescue.resume)

# Prompts in work_language; the result block names interface_language. 13 parts, from the opening to the size limit
_PACK = {
    'en': ('You are implementing QUEST {id} in its own work copy (scheduler dispatch, not a request the owner typed in person).', 'Task:', 'Explanation:', 'Contract:', '(none)', 'Only change files inside allowed_paths, and stay within max_diff_lines. Do not deploy or edit backlog/tasks.json.', 'If the fix must change a file outside allowed_paths, do not guess or edit it: ask for every file you need now, one line each as NEEDS_SCOPE: <path> — <why>, then stop.', 'End with a result block in plain {lang} (no file or function names): RESULT_BEGIN on its own line; done: what you did (2-3 lines, one each); check: where the owner can see it (one line); RESULT_END on its own line.', '## Rescuer instructions (instructions from the rescuer; follow them, they outrank your judgment):', '## Blockers the last review left (still to fix):', 'This is repair round {n}. The last round failed because:', 'Handle this first (the card was sent back after merge and re-applying it conflicts):', 'Size limit: {f} has {n} lines left before its limit; put new code in a new module, not in this file.'),
    'zh-TW': ('你在一份獨立的工作副本裡實作 QUEST {id}(排程器派工,不是主人親自交辦)。', '任務:', '說明:', '合約:', '(無)', '只改 allowed_paths 內的檔案,增刪合計不超過 max_diff_lines。不要上線、不要改 backlog/tasks.json。', '若修好必須改 allowed_paths 以外的檔:不要猜、不要改它,需要的檔一次全列,每行一個 NEEDS_SCOPE: <路徑> — <為什麼>,然後停下。', '回覆最後附上結果區塊(白話{lang},不寫檔名或函式名):RESULT_BEGIN 一行;done: 做了什麼(2-3 行,每行一件);check: 主人可以去哪裡看到什麼(一行);RESULT_END 一行。', '## 救援者的指示(instructions from the rescuer;人工續跑時寫的診斷,照做,優先於你自己的判斷):', '## 最近一次審查留下的 blocker(續跑前的審查退件;仍要修):', '這是第 {n} 輪重修。上一輪沒過的原因:', '先處理這件(卡片合併後被退回,改動放回分支時和主線衝突):', '檔案大小上限:{f} 離上限只剩 {n} 行;新程式碼放進新的模組,不要加在這個檔。'),
    'zh-CN': ('你在一份独立的工作副本里实现 QUEST {id}（调度器派工，不是主人亲自交办）。', '任务:', '说明:', '合约:', '(无)', '只改 allowed_paths 内的文件，增删合计不超过 max_diff_lines。不要上线，不要改 backlog/tasks.json。', '若修好必须改 allowed_paths 以外的文件：不要猜，不要改它，需要的文件一次全列，每行一个 NEEDS_SCOPE: <路径> — <为什么>，然后停下。', '回复最后附上结果区块（白话{lang}，不写文件名或函数名）: RESULT_BEGIN 一行; done: 做了什么（2-3 行，每行一件）; check: 主人可以去哪里看到什么（一行）; RESULT_END 一行。', '## 救援者的指示(instructions from the rescuer; 人工续跑时写的诊断，照做，优先于你自己的判断):', '## 最近一次审查留下的 blocker（续跑前的审查退件；仍要修）:', '这是第 {n} 轮重修。上一轮没过的原因:', '先处理这件（卡片合并后被退回，改动放回分支时和主线冲突）:', '文件大小上限：{f} 离上限只剩 {n} 行；新代码放进新的模块，不要加在这个文件。'),
    'ja': ('独立した作業コピーで QUEST {id} を実装する（スケジューラの派工であり、オーナー本人が直接頼んだ仕事ではない）。', '仕事:', '説明:', '契約:', '(なし)', '変えてよいのは allowed_paths の中だけで、増減は max_diff_lines 以内。リリースしない。backlog/tasks.json は変えない。', '直すのに allowed_paths の外が要るなら、推測も変更もせず、必要なファイルを一度に全部、一行ずつ NEEDS_SCOPE: <path> — <why> と書いて止まる。', '返信の最後に、人が読む結果を{lang}で付ける（ファイル名や関数名は書かない）: RESULT_BEGIN の一行; done: 何をしたか（2〜3行、一行に一つ）; check: オーナーがどこで見られるか（一行）; RESULT_END の一行。', '## 救助者の指示 (instructions from the rescuer; 人の再開時の診断。これに従い、自分の判断より優先):', '## 直前のレビューが残した blocker（まだ直す）:', 'これは {n} 回目のやり直し。前回落ちた理由:', '先にこれを処理する（カードはマージのあと戻され、載せ直すと衝突する）:', 'ファイルサイズ上限: {f} は上限まで残り {n} 行。新しいコードはこのファイルではなく新しいモジュールに入れる。'),
}

# Next to the scope line: tests that may be edited, file names only. Not in _PACK (a language pack has exactly 13 parts).
_MAY_EDIT = {
    'en': 'tests you may edit (not delete or skip): {names}',
    'zh-TW': '可以改、不能刪、不能略過的測試:{names}',
    'zh-CN': '可以改、不能删、不能略过的测试:{names}',
    'ja': '編集してよいテスト(削除もスキップも不可): {names}',
}


def _may_edit(task, st, work):
    import os
    from steps.scope import editable_tests
    names = list(dict.fromkeys(os.path.basename(p) for p in editable_tests(task, st)))
    return [_MAY_EDIT[work].format(names=', '.join(names))] if names else []


def _pack(task):
    import language
    work = language._norm(language.work_language(task))
    return _PACK[work], language._face(work, language.interface_language()), work


def _size_lines(task, st, line):
    """One line for each file in scope that is within 150 lines of its size limit (size before the build). Nothing without a size budget."""
    try:
        import os, size_budget
        root = R._wt_path(st) if st.get('wt') and os.path.isdir(R._wt_path(st)) else R._repo(st)
        return [line.format(f=f, n=n) for f, n in size_budget.near(root, R._proj(st), R._scope_paths(st, task))]
    except Exception:
        return []


def build_prompt(task, st):
    c, (p, lang, work) = task.get('contract') or {}, _pack(task)
    verify = c.get('verify')
    if verify == 'Run tests/run.sh and verify the requested behavior.':  # default saved by older versions for any project
        verify = "Run the project's test command and verify the requested behavior."
    lines = [p[0].format(id=task['id']),
             *([R.language.prompts(work)['api_data']] if task.get('source') == 'api' else []),
             f'{p[1]}{R._q(task, task.get("title"))}', R._q(task, task.get('note')),
             *([f'{p[2]}{R._q(task, task.get("brief"))}'] if task.get('source') == 'api' else []),
             *R.owner_words(task), '', p[3],
             f'- done_when:{R._q(task, c.get("done_when"))}', f'- allowed_paths:{json.dumps(R._scope_paths(st, task), ensure_ascii=False)}',
             *_may_edit(task, st, work),
             f'- max_diff_lines:{st["max_diff"]}', f'- verify:{verify}', f'- not_doing:{c.get("not_doing") or p[4]}',
             '', p[5], *_size_lines(task, st, p[12]), R.guarded_words_rule(work), test_rules.rules(work), p[6], p[7].format(lang=lang)]
    st.pop('goal_instructions', None)
    with contextlib.suppress(Exception):
        import goals
        lines += goals.prompt_lines(task, st, (st.get('built_by') or [None])[0])
    if st.get('rescuer_why'):
        lines += ['', p[8], st['rescuer_why']]
    fail = st.get('fail') or ''
    if left := [ln for ln in str(st.get('review_blockers') or '').splitlines() if ln.strip() and ln.strip() not in fail]:
        lines += ['', p[9], *left]
    if fail:
        lines += ['', p[10].format(n=st['round']), fail]
    if redo := R.redo_pending(st):              # a conflict to resolve: not kept in 'fail', which a resume clears
        lines += ['', p[11], redo]
    body = '\n'.join(lines) + '\n'
    return R.safe_title(task['id'], f'QUEST {task["id"]} {task.get("title") or ""}', body) + '\n' + body

def _scope_without_worktree(st, task, cfg, quota_ok, now, carry):
    """Exit code 0, no work copy: read NEEDS_SCOPE first. Scope widened: build again in this round, hints and blockers kept. No request: None."""
    real = R._launch_build
    def launch(st, task, cfg, now=None, crew=None):
        R._launch_build = real               # a park does not come here, so the hints stay cleared; only a new build puts them back into the prompt
        st.update(carry)
        return real(st, task, cfg, now, crew)
    R._launch_build = launch
    try:
        return R._needs_scope(st, task, cfg, quota_ok, R._tail(st['log'], R.ALL_LINES), now)
    finally:
        R._launch_build = real

def build_timed_out(rc, text):
    """The build hit the time limit of dispatch: exit code 124, or the timeout line anywhere in the tail (a long diffstat may follow it).
    A build that the scheduler killed ('timeout') counts as a failed round."""
    return rc == 124 or (rc not in (0, 'timeout') and bool(DISPATCH_TIMEOUT_RE.search(str(text or ''))))

def gone_crew(st, rc, by, now):
    """A failed call (by = [vendor, model]) whose model the vendor no longer offers; dispatch has marked it. -> [vendor, next model or None],
    noted in the history, and the caller runs the step again. Else None, also after 4 times in one round: then it is a failure like others."""
    if rc in (0, 124, 'timeout', 'silent') or not by:
        return None
    import model_matrix
    by = [by[0], (list(by) + [None])[1] or model_matrix.model_roster.tool_default(by[0])]      # no model named: the default of the tool
    got = model_matrix.stand_in(*by)
    if not got or sum(h.get('event') == 'model-gone' and h.get('round') == st.get('round') for h in st['history']) >= 4:
        return None
    R._note(st, 'model-gone', f'{by[0]} no longer offers {by[1]} (role {got[0]}, now {got[1] or "no model"}); {st["step"]} runs again', now)
    return [by[0], got[1]]

def _step_build(st, task, cfg, quota_ok, now):
    if w := R._resume_or_wait_quota(st, quota_ok, now, task, cfg):
        return w
    if not st.get('pid'):
        if err := R._redo_reverted(st, now):     # undone after a merge: put the change back on the branch first
            return R.park(st, f'redo after revert: {err}', now)
        R.test_select.prepare(R.cpu_limit(cfg))     # the sandboxed builder can lock test slots only if the files exist
        return R._launch_build(st, task, cfg, now) or R._act(st, 'advance', 'build relaunched')
    if (rc := R.poll(st, R._build_limit(st, cfg) + R.GRACE_S, now)) is None:
        return None
    tail, carry = R._tail(st['log'], 400), {k: st.pop(k) for k in CARRY if k in st}   # clear first; only a new run in the same round puts them back
    if got := work_copy(tail):
        st['wt'], st['wt_path'] = got
    if build_timed_out(rc, tail):
        lim = R._build_limit(st, cfg)
        why = f'{R.BUILD_TIMEOUT_TEXT} ({lim} s, exit {rc})' + ('' if st.get('wt') else ' (no worktree in output)')
        if not st.get('build_timeouts'):        # first timeout: same round, keep the work, 1.5 times the time limit
            st['build_timeouts'], st['timeout_boost'] = 1, True
            st.update(carry)                    # the round runs again: its notes are still needed
            R._note(st, 'build-timeout', f'{why}; retrying once with {R._build_limit(st, cfg)} s', now, cause='build_timeout')
            return R._launch_build(st, task, cfg, now) or R._act(st, 'retry', f'{why}; same round, limit raised to {R._build_limit(st, cfg)} s', cause='build_timeout')
        st['build_timeouts'] += 1
        return R._retry(st, task, cfg, why + '\n' + R._tail(st['log']), now, quota_ok, cause='build_timeout')
    if new := gone_crew(st, rc, st.get('built_by'), now):
        st.update(carry)                        # no work done: the same round, with its notes
        if not new[1] and (a := R._repick_build(st, task, cfg, new[0], quota_ok, now, 'has no model left', None)):
            return a
        if new[1]:
            st.update(crew=new, pid=None, **({'crew_effort': st['effort']} if st.get('effort') else {}), **({'refresh_fix_crew': new} if st.get('refresh_fix_crew') else {}))
            return R._launch_build(st, task, cfg, now) or R._act(st, 'advance', f'model gone; build runs again with {" ".join(new)}')
    if rc != 0 or not st.get('wt'):
        vendor = (st.get('built_by') or R._impl(st, task, cfg))[0]
        if R.is_quota_exhausted(tail, vendor, now):
            st.update(carry)                    # no quota, no work done: the next build still needs the notes
            if st.get('wt') and (R._quota_until(vendor, tail, now) or now) - now > R.BUILD_QUOTA_WAIT_S and \
                    (a := R._repick_build(st, task, cfg, vendor, quota_ok, now)):
                return a
            return R._enter_waiting_quota(st, vendor, tail, now)
        if rc == 0 and (a := _scope_without_worktree(st, task, cfg, quota_ok, now, carry)):
            return a                                   # without a work copy read NEEDS_SCOPE too; no request: try again as usual
        return R._retry(st, task, cfg, f'build {"timed out" if rc == "timeout" else f"exited {rc}"}'
                      + ('' if st.get('wt') else ' (no worktree in output)') + '\n' + R._tail(st['log']), now, quota_ok)
    if a := R._needs_scope(st, task, cfg, quota_ok, R._tail(st['log'], R.ALL_LINES), now):
        return a
    if R._branch_unchanged(st):                   # no commit and no NEEDS_SCOPE: a fix round, no tests or review
        return R._retry(st, task, cfg, 'build made no new commit and wrote no NEEDS_SCOPE', now, quota_ok)
    try:                                        # the plain-language result is optional
        st['result'] = R._brief().parse_result(tail)
    except Exception:
        st['result'] = None
    why, again = R.redo_resolved(st, now)       # this build should have resolved the conflict
    if again:                                   # main is merged, but the card's own change conflicts: same round again
        R.save(st)
        return R._launch_build(st, task, cfg, now) or R._act(st, 'advance', why)
    if why:
        return R._retry(st, task, cfg, why, now, quota_ok)
    st.update(step=R.next_step(st, 'ok'), pid=None)
    R._note(st, 'built', st['wt'], now)
    R.save(st)
    return R._act(st, 'advance', f'build done in {st["wt"]}')
