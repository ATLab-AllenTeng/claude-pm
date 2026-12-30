"""收件匣單元測試：python3 -m unittest discover tests"""
import gzip
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'inbox'))
import inbox  # noqa: E402

REAL_ENSURE_SERVER = inbox.ensure_server  # Base 會把它換成替身，這裡先留一份真的


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / 'proj'
        self.project.mkdir()
        self.env = mock.patch.dict(os.environ, {'CLAUDE_INBOX_HOME': str(Path(self.tmp.name) / 'home'),
                                                'CLAUDE_CODE_SESSION_ID': 'sess-1'})
        self.env.start()
        self.cwd = os.getcwd()
        os.chdir(self.project)
        self.no_server = mock.patch.object(inbox, 'ensure_server', return_value=True)
        self.no_server.start()

    def tearDown(self):
        self.no_server.stop()
        os.chdir(self.cwd)
        self.env.stop()
        # Windows：剛被停掉的背景服務要過一下才放開 server.log，資料夾這時還刪不掉
        for left in range(119, -1, -1):
            try:
                self.tmp.cleanup()
                break
            except OSError:
                if not left:
                    raise
                time.sleep(0.025)

    def assertMode(self, path, mode):
        # Windows 沒有 POSIX 權限位元（st_mode 一律是 0o666／0o777），保護靠使用者資料夾的存取控制
        if os.name != 'nt':
            self.assertEqual(oct(Path(path).stat().st_mode & 0o777), mode)

    @staticmethod
    def kill_quietly(pid):
        try:
            os.kill(int(pid), 15)
        except (OSError, ValueError):  # 已經不在了：POSIX 是 ProcessLookupError，Windows 是一般的 OSError
            pass

    def ask(self, *argv):
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['ask'] + list(argv))
        return out.getvalue().split('已放進收件匣：')[1].split()[0]

    def answer(self, qid, choice='A', text=''):
        questions = {q['id']: q for q in inbox.load_questions()}
        events = inbox.validate_answers({'answers': [{'question_id': qid, 'choice': choice, 'text': text}]}, questions)
        with inbox.EventLog() as log:
            log.append(events)
        return events[0]


class AskAndAnswer(Base):
    def test_ask_writes_question_with_session_and_project(self):
        qid = self.ask('--title', '要哪個？', '--option', 'A=甲', '--option', 'B=乙', '--recommend', 'B')
        q = inbox.load_questions()[0]
        self.assertEqual(q['id'], qid)
        self.assertEqual(q['session'], 'sess-1')
        self.assertEqual(q['project'], os.path.realpath(str(self.project)))
        self.assertEqual([o['recommended'] for o in q['options']], [False, True])

    def test_bad_option_and_bad_recommend_rejected(self):
        with self.assertRaises(SystemExit):
            self.ask('--title', 't', '--option', 'A')
        with self.assertRaises(SystemExit):
            self.ask('--title', 't', '--option', 'A=甲', '--recommend', 'Z')

    def test_validate_rejects_unknown_choice_empty_answer_and_long_text(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        qs = {q['id']: q for q in inbox.load_questions()}
        for bad in ({'question_id': qid, 'choice': 'Z'}, {'question_id': qid},
                    {'question_id': qid, 'text': 'x' * 4001}, {'question_id': 'nope', 'choice': 'A'}):
            with self.assertRaises(ValueError):
                inbox.validate_answers({'answers': [bad]}, qs)

    def test_info_question_only_accepts_ack(self):
        qid = self.ask('--info', '--title', '知會')
        qs = {q['id']: q for q in inbox.load_questions()}
        self.assertEqual(inbox.validate_answers({'answers': [{'question_id': qid}]}, qs)[0]['choice'], 'ack')
        with self.assertRaises(ValueError):
            inbox.validate_answers({'answers': [{'question_id': qid, 'choice': 'A'}]}, qs)


class Delivery(Base):
    def test_answer_goes_to_asking_session_once(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        self.answer(qid, 'A', '補充')
        self.assertEqual(inbox.take('sess-2', str(self.project)), [])  # 別的 session 拿不到
        pairs = inbox.take('sess-1', str(self.project))
        self.assertEqual(len(pairs), 1)
        self.assertIn('使用者選：A 甲', inbox.format_answers(pairs))
        self.assertIn('補充：補充', inbox.format_answers(pairs))
        self.assertEqual(inbox.take('sess-1', str(self.project)), [])  # 只送一次

    def test_asking_session_gets_answer_even_from_another_directory(self):
        sub_dir = self.project / 'a' / 'b'
        sub_dir.mkdir(parents=True)
        os.chdir(sub_dir)  # 非 git 資料夾：出題與 hook 的 cwd 不同，專案根就不同
        qid = self.ask('--title', 't', '--option', 'A=甲')
        self.answer(qid)
        self.assertEqual(len(inbox.take('sess-1', str(self.project))), 1)

    def test_other_project_cannot_take_over_even_old_answers_or_empty_sessions(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        event = self.answer(qid)
        other = Path(self.tmp.name) / 'other'
        other.mkdir()
        later = datetime.fromisoformat(event['at']).timestamp() + inbox.TAKEOVER_HOURS * 3600 + 1
        with mock.patch.object(inbox.time, 'time', return_value=later):
            self.assertEqual(inbox.take('sess-2', str(other)), [])  # 出題的對話再久沒動靜也只限同專案
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': ''}):
            anon = self.ask('--title', '匿名', '--option', 'A=甲')
        self.answer(anon)
        self.assertEqual(inbox.take('', str(other)), [])  # 空 session 對空 session 不算同一個

    def test_other_project_never_gets_it(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        self.answer(qid)
        other = Path(self.tmp.name) / 'other'
        other.mkdir()
        self.assertEqual(inbox.take('sess-2', str(other)), [])  # 別的專案、別的 session

    def test_answer_goes_to_same_project_when_asker_has_been_silent_for_a_day(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        event = self.answer(qid)
        self.assertEqual(inbox.take('sess-2', str(self.project)), [])
        later = datetime.fromisoformat(event['at']).timestamp() + inbox.TAKEOVER_HOURS * 3600 + 1
        with mock.patch.object(inbox.time, 'time', return_value=later):
            self.assertEqual(len(inbox.take('sess-2', str(self.project))), 1)

    def test_asker_that_is_still_around_keeps_its_answer(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        event = self.answer(qid)
        later = datetime.fromisoformat(event['at']).timestamp() + inbox.TAKEOVER_HOURS * 3600 + 1
        with mock.patch.object(inbox.time, 'time', return_value=later - 60):
            inbox.touch_session('sess-1')  # 出題的對話一分鐘前還在（例如正在 inbox wait）
        with mock.patch.object(inbox.time, 'time', return_value=later):
            self.assertEqual(inbox.take('sess-2', str(self.project)), [])  # 別的對話接不走
            self.assertEqual(len(inbox.take('sess-1', str(self.project))), 1)

    def hook(self, event, session='sess-1', cwd=None):
        stdin = io.StringIO(json.dumps({'hook_event_name': event, 'session_id': session,
                                        'cwd': cwd or str(self.project)}))
        with mock.patch.object(sys, 'stdin', stdin), redirect_stdout(io.StringIO()) as out:
            inbox.main(['hook'])
        return out.getvalue()

    def test_idle_asker_is_not_taken_over_before_the_fallback_time(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        event = self.answer(qid)
        hours_later = datetime.fromisoformat(event['at']).timestamp() + 5 * 3600  # 遠超過舊版的 30 分鐘
        with mock.patch.object(inbox.time, 'time', return_value=hours_later):
            self.assertEqual(inbox.take('sess-2', str(self.project)), [])
            self.assertEqual(len(inbox.take('sess-1', str(self.project))), 1)  # 回到原對話還拿得到

    def test_session_end_hands_answer_to_same_project_at_once_and_takes_nothing_itself(self):
        qid = self.ask('--title', '問題標題', '--option', 'A=甲')
        self.answer(qid)
        self.assertEqual(self.hook('SessionEnd'), '')  # 正在關掉的對話不拿回答
        self.assertFalse(inbox.build_state()['questions'][0]['answers'][0]['delivered'])
        self.assertTrue(inbox.session_ended('sess-1'))
        other = Path(self.tmp.name) / 'other'
        other.mkdir()
        self.assertEqual(self.hook('UserPromptSubmit', 'sess-3', str(other)), '')  # 別的專案還是拿不到
        self.assertIn('問題標題', self.hook('UserPromptSubmit', 'sess-2'))  # 同專案馬上接手，不用等

    def test_resumed_session_gets_its_answer_back(self):
        qid = self.ask('--title', '問題標題', '--option', 'A=甲')
        self.hook('SessionEnd')
        self.answer(qid)
        self.assertIn('問題標題', self.hook('SessionStart'))  # 同一個對話被 resume：自己先拿到
        self.assertFalse(inbox.session_ended('sess-1'))
        self.assertEqual(self.hook('UserPromptSubmit', 'sess-2'), '')

    def test_leftover_wait_stops_and_does_not_undo_session_end(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        self.answer(qid)
        self.hook('SessionEnd')
        inbox.touch_session('sess-1')  # 殘留的背景行程碰一下，不能把「已結束」改回來
        self.assertTrue(inbox.session_ended('sess-1'))
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as stop:
            inbox.main(['wait', '--timeout', '5'])
        self.assertEqual(stop.exception.code, 3)
        self.assertIn('已經結束', out.getvalue())
        self.assertFalse(inbox.build_state()['questions'][0]['answers'][0]['delivered'])

    def test_takeover_hours_zero_means_only_session_end_counts(self):
        (inbox.home() / 'config.json').write_text(json.dumps({'takeover_hours': 0}))
        qid = self.ask('--title', 't', '--option', 'A=甲')
        event = self.answer(qid)
        much_later = datetime.fromisoformat(event['at']).timestamp() + 30 * 86400
        with mock.patch.object(inbox.time, 'time', return_value=much_later):
            self.assertEqual(inbox.take('sess-2', str(self.project)), [])
            self.hook('SessionEnd')
            self.assertEqual(len(inbox.take('sess-2', str(self.project))), 1)
        (inbox.home() / 'config.json').write_text(json.dumps({'takeover_hours': 'oops'}))
        self.assertEqual(inbox.takeover_seconds(), inbox.TAKEOVER_HOURS * 3600)  # 看不懂就用預設

    def test_question_without_seen_record_counts_silence_from_when_it_was_asked(self):
        qid = self.ask('--title', '舊版出的題', '--option', 'A=甲')
        inbox.session_file('sess-1').unlink()  # 舊版沒有動靜記錄
        event = self.answer(qid)
        asked = datetime.fromisoformat(event['at']).timestamp()
        with mock.patch.object(inbox.time, 'time', return_value=asked + 3600):
            self.assertEqual(inbox.take('sess-2', str(self.project)), [])
        with mock.patch.object(inbox.time, 'time', return_value=asked + inbox.TAKEOVER_HOURS * 3600 + 5):
            self.assertEqual(len(inbox.take('sess-2', str(self.project))), 1)

    def test_session_seen_file_is_private_and_missing_one_counts_as_gone(self):
        self.assertEqual(inbox.last_seen('never-seen'), 0.0)
        inbox.touch_session('')  # 沒有 session 代號時什麼都不記
        inbox.touch_session('sess-9')
        folder = Path(os.environ['CLAUDE_INBOX_HOME']) / 'sessions'
        self.assertEqual(len(list(folder.iterdir())), 1)
        self.assertMode(folder, '0o700')
        self.assertGreater(inbox.last_seen('sess-9'), 0)

    def test_hook_reads_stdin_and_prints_answers(self):
        qid = self.ask('--title', '問題標題', '--option', 'A=甲')
        self.answer(qid)
        stdin = io.StringIO(json.dumps({'session_id': 'sess-1', 'cwd': str(self.project)}))
        with mock.patch.object(sys, 'stdin', stdin), redirect_stdout(io.StringIO()) as out:
            inbox.main(['hook'])
        self.assertIn('問題標題', out.getvalue())
        with mock.patch.object(sys, 'stdin', io.StringIO('{}')), redirect_stdout(io.StringIO()) as out:
            inbox.main(['hook'])
        self.assertEqual(out.getvalue(), '')  # 沒有新回覆時什麼都不印

    def test_answer_is_not_marked_delivered_when_output_fails(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        self.answer(qid)

        def broken(pairs):
            raise BrokenPipeError('讀的那一端不見了')

        with self.assertRaises(BrokenPipeError):
            inbox.take('sess-1', str(self.project), emit=broken)
        self.assertFalse(inbox.build_state()['questions'][0]['answers'][0]['delivered'])
        seen = []
        self.assertEqual(len(inbox.take('sess-1', str(self.project), emit=seen.extend)), 1)  # 下次還拿得到
        self.assertEqual(len(seen), 1)
        self.assertTrue(inbox.build_state()['questions'][0]['answers'][0]['delivered'])

    def test_take_command_prints_answers_then_reports_none(self):
        qid = self.ask('--title', '問題標題', '--option', 'A=甲')
        self.answer(qid)
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['take'])
        self.assertIn('問題標題', out.getvalue())
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['take'])
        self.assertIn('沒有新的回覆', out.getvalue())

    def test_wait_asks_git_for_the_project_only_once(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        self.answer(qid)
        with mock.patch.object(inbox, 'project_of', wraps=inbox.project_of) as spy, \
                redirect_stdout(io.StringIO()) as out:
            inbox.main(['wait', '--timeout', '5'])
        self.assertEqual(spy.call_count, 1)
        self.assertIn('使用者選：A 甲', out.getvalue())

    def test_close_hides_question_from_list(self):
        qid = self.ask('--title', '要收的題')
        with redirect_stdout(io.StringIO()):
            inbox.main(['close', qid])
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['list'])
        self.assertNotIn('要收的題', out.getvalue())
        self.assertTrue(inbox.build_state()['questions'][0]['closed'])


class EntryPoints(Base):
    ROOT = Path(inbox.__file__).resolve().parent.parent

    def run_entry(self, command, stdin=b''):
        import subprocess
        return subprocess.run(command, input=stdin, capture_output=True, cwd=str(self.project), timeout=120)

    def test_hooks_all_go_through_the_sh_entry_point(self):
        hooks = json.loads((self.ROOT / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
        self.assertEqual(sorted(hooks), ['SessionEnd', 'SessionStart', 'Stop', 'UserPromptSubmit'])
        for event, groups in hooks.items():
            command = groups[0]['hooks'][0]['command']
            verb = 'watch' if event == 'Stop' else 'hook'
            self.assertEqual(command, 'sh "${CLAUDE_PLUGIN_ROOT}/bin/inbox" ' + verb, event)
        stop = hooks['Stop'][0]['hooks'][0]
        self.assertTrue(stop['asyncRewake'])  # 不在背景跑的話，對話會卡在 Stop 直到逾時
        self.assertGreater(stop['timeout'], 600)
        self.assertNotIn(b'\r', (self.ROOT / 'bin' / 'inbox').read_bytes())  # sh 腳本不能有 CRLF

    def test_sh_entry_point_runs_commands_and_hook(self):
        import shutil
        sh = shutil.which('sh')
        if not sh:
            self.skipTest('這台機器沒有 sh（Windows 上沒裝 Git for Windows）')
        qid = self.ask('--title', '問題標題', '--option', 'A=甲')
        self.answer(qid)
        entry = str(self.ROOT / 'bin' / 'inbox')
        listed = self.run_entry([sh, entry, 'list'])
        self.assertEqual(listed.returncode, 0, listed.stderr.decode('utf-8', 'replace'))
        self.assertIn('問題標題', listed.stdout.decode('utf-8'))
        payload = json.dumps({'hook_event_name': 'UserPromptSubmit', 'session_id': 'sess-1',
                              'cwd': str(self.project)}).encode('utf-8')
        hooked = self.run_entry([sh, entry, 'hook'], stdin=payload)
        self.assertEqual(hooked.returncode, 0, hooked.stderr.decode('utf-8', 'replace'))
        self.assertIn('使用者選：A 甲', hooked.stdout.decode('utf-8'))

    @unittest.skipUnless(os.name == 'nt', '只有 Windows 有 cmd')
    def test_cmd_entry_point_runs_on_windows(self):
        self.ask('--title', '問題標題')
        listed = self.run_entry(['cmd', '/c', str(self.ROOT / 'bin' / 'inbox.cmd'), 'list'])
        self.assertEqual(listed.returncode, 0, listed.stderr.decode('utf-8', 'replace'))
        self.assertIn('問題標題', listed.stdout.decode('utf-8'))


class SubagentsAndCost(Base):
    def hook(self, **data):
        stdin = io.StringIO(json.dumps(dict({'session_id': 'sess-1', 'cwd': str(self.project)}, **data)))
        with mock.patch.object(sys, 'stdin', stdin), redirect_stdout(io.StringIO()) as out:
            inbox.main(['hook'])
        return out.getvalue()

    def test_subagent_and_compaction_never_take_the_reply(self):
        qid = self.ask('--title', '要哪個？', '--option', 'A=甲')
        self.answer(qid, text='原話')
        for event in ({'hook_event_name': 'SessionStart', 'source': 'compact', 'agent_id': 'a1'},
                      {'hook_event_name': 'UserPromptSubmit', 'agent_id': 'a1'},
                      {'hook_event_name': 'SessionStart', 'source': 'compact'}):
            self.assertEqual(self.hook(**event), '', event)
        self.hook(hook_event_name='SessionEnd', agent_id='a1')
        self.assertFalse(inbox.session_ended('sess-1'))  # 子代理結束不等於對話結束
        self.assertIn('原話', self.hook(hook_event_name='UserPromptSubmit'))

    def test_recent_keeps_the_text_after_the_item_is_deleted(self):
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['reply', '--title', '他問的事'])
        rid = out.getvalue().split('已放進收件匣：')[1].split()[0]
        self.answer(rid, choice='', text='我的追問')
        self.hook(hook_event_name='UserPromptSubmit')
        self.assertEqual(inbox.load_questions(), [])
        for argv, found in ((['recent', '--all'], True), (['take'], False)):
            with redirect_stdout(io.StringIO()) as out:
                inbox.main(argv)
            self.assertEqual('我的追問' in out.getvalue(), found, argv)

    def test_idle_watch_opens_no_question_files_and_skips_settled_ones(self):
        done = [self.ask('--title', '舊題 %d' % i) for i in range(5)]
        with redirect_stdout(io.StringIO()):
            inbox.main(['close'] + done)
        self.ask('--title', '還在等')
        inbox.QUESTION_CACHE.clear()
        opened, rounds, real = [], [], json.load

        def sleep(_):
            rounds.append(len(opened))
            if len(rounds) == 20:
                inbox.mark_ended('sess-1')
        payload = json.dumps({'hook_event_name': 'Stop', 'session_id': 'sess-1', 'cwd': str(self.project)})
        with mock.patch('sys.stdin', io.StringIO(payload)), mock.patch.object(inbox.time, 'sleep', sleep), \
                mock.patch.object(inbox.json, 'load', lambda fh: opened.append(1) or real(fh)), \
                mock.patch.object(inbox, 'build_state', wraps=inbox.build_state) as built:
            inbox.main(['watch'])
        self.assertEqual((rounds[0], rounds[-1]), (1, 1))  # 只開還在等的那一題，之後都不開
        self.assertEqual(built.call_count, 2)

    def test_cache_sees_edits_of_the_same_length(self):
        qid = self.ask('--title', 't', '--body', '甲甲')
        inbox.load_questions()
        for body in ('乙乙', '丙丙'):
            with redirect_stdout(io.StringIO()):
                inbox.main(['edit', qid, '--body', body])
            self.assertEqual(inbox.load_questions()[0]['body'], body)


class Watch(Base):
    """Stop hook（asyncRewake）用的 inbox watch：有自己的新回覆就 exit 2 叫醒，否則安靜結束。"""

    def watch(self, session='sess-1', max_seconds=0, sleep=None):
        payload = json.dumps({'hook_event_name': 'Stop', 'session_id': session, 'cwd': str(self.project)})
        err = io.StringIO()
        patches = [mock.patch('sys.stdin', io.StringIO(payload)), mock.patch('sys.stderr', err),
                   mock.patch.object(inbox, 'WATCH_POLL_SECONDS', 0.01)]
        if sleep:
            patches.append(mock.patch.object(inbox.time, 'sleep', sleep))
        for patch in patches:
            patch.start()
        code = 0
        try:
            inbox.main(['watch', '--max-seconds', str(max_seconds)])
        except SystemExit as exc:
            code = exc.code
        finally:
            for patch in reversed(patches):
                patch.stop()
        return code, err.getvalue()

    def test_exits_right_away_when_nothing_is_waiting(self):
        code, err = self.watch(max_seconds=30)
        self.assertEqual((code, err), (0, ''))
        self.assertFalse(inbox.watch_file('sess-1').exists())

    def test_wakes_with_exit_2_and_leaves_the_answer_undelivered(self):
        qid = self.ask('--title', '要哪個？', '--option', 'A=甲')
        self.answer(qid)
        code, err = self.watch(max_seconds=30)
        self.assertEqual(code, 2)
        self.assertIn(qid, err)
        self.assertIn('inbox take', err)
        q = inbox.build_state()['questions'][0]
        self.assertFalse(q['answers'][0]['delivered'])  # 交出去仍是 hook／take 的事

    def test_wakes_when_the_answer_arrives_while_watching(self):
        qid = self.ask('--title', '要哪個？', '--option', 'A=甲')
        calls = []

        def sleep(_):
            calls.append(1)
            if len(calls) == 2:
                self.answer(qid)
        code, err = self.watch(max_seconds=30, sleep=sleep)
        self.assertEqual(code, 2)
        self.assertIn(qid, err)

    def test_times_out_quietly(self):
        self.ask('--title', '要哪個？')
        code, err = self.watch(max_seconds=0.05)
        self.assertEqual((code, err), (0, ''))

    def test_newer_watcher_takes_over(self):
        self.ask('--title', '要哪個？')

        def sleep(_):
            inbox.watch_file('sess-1').write_text('newer', encoding='utf-8')
        code, err = self.watch(max_seconds=30, sleep=sleep)
        self.assertEqual((code, err), (0, ''))

    def test_stops_when_the_session_ends(self):
        self.ask('--title', '要哪個？')

        def sleep(_):
            inbox.mark_ended('sess-1')
        code, err = self.watch(max_seconds=30, sleep=sleep)
        self.assertEqual((code, err), (0, ''))

    def test_stops_when_the_question_is_closed(self):
        qid = self.ask('--title', '要哪個？')

        def sleep(_):
            with redirect_stdout(io.StringIO()):
                inbox.main(['close', qid])
        code, err = self.watch(max_seconds=30, sleep=sleep)
        self.assertEqual((code, err), (0, ''))

    def test_does_not_wake_for_another_sessions_answer(self):
        qid = self.ask('--title', '別人的題目', '--option', 'A=甲')
        self.answer(qid)
        inbox.mark_ended('sess-1')  # 出題的走了，答案可以交接給 sess-2，但不該因此叫醒 sess-2
        code, err = self.watch(session='sess-2', max_seconds=30)
        self.assertEqual((code, err), (0, ''))

    def test_wakes_only_once_for_the_same_answer(self):
        qid = self.ask('--title', '要哪個？', '--option', 'A=甲')
        self.answer(qid)
        self.assertEqual(self.watch(max_seconds=30)[0], 2)
        # agent 被叫醒卻沒去拿：下一次停下時不該馬上又叫醒（否則會一直循環）
        self.assertEqual(self.watch(max_seconds=0.05), (0, ''))
        qid2 = self.ask('--title', '第二題', '--option', 'A=甲')
        self.answer(qid2)
        code, err = self.watch(max_seconds=30)
        self.assertEqual(code, 2)
        self.assertIn(qid2, err)
        self.assertNotIn(qid, err)

    def test_already_delivered_answer_does_not_wake(self):
        qid = self.ask('--title', '要哪個？', '--option', 'A=甲')
        self.answer(qid)
        with redirect_stdout(io.StringIO()):
            inbox.main(['take'])
        code, err = self.watch(max_seconds=30)
        self.assertEqual((code, err), (0, ''))


class Ordering(Base):
    def test_items_come_back_in_the_order_they_were_posted_even_within_one_second(self):
        titles = ['第 %d 則' % i for i in range(1, 7)]
        frozen = datetime(2026, 12, 1, 21, 0, 0).astimezone()  # 全部擠在同一秒
        with mock.patch.object(inbox, 'datetime') as fake:
            fake.now.return_value = frozen
            fake.fromisoformat = datetime.fromisoformat
            for i, title in enumerate(titles):
                with redirect_stdout(io.StringIO()):
                    inbox.main(['report' if i % 2 else 'ask', '--title', title])
                time.sleep(0.01)
        self.assertEqual([q['title'] for q in inbox.load_questions()], titles)
        self.assertEqual([q['title'] for q in inbox.build_state()['questions']], titles)


class Files(Base):
    def test_replace_retries_only_on_windows_and_cleans_up_when_it_gives_up(self):
        target = inbox.home() / 'config.json'
        calls = []

        def busy_twice(src, dst):
            calls.append(src)
            if len(calls) < 3:
                raise PermissionError('別的行程正開著')
            return os.rename(src, dst)

        with mock.patch.object(inbox, 'IS_WINDOWS', True), mock.patch.object(inbox.os, 'replace', busy_twice):
            inbox.write_json(target, {'port': 1})
        self.assertEqual(len(calls), 3)  # 前兩次被擋，第三次換上去
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'port': 1})

        always_busy = mock.Mock(side_effect=PermissionError('一直被佔著'))
        with mock.patch.object(inbox, 'IS_WINDOWS', False), mock.patch.object(inbox.os, 'replace', always_busy):
            with self.assertRaises(PermissionError):
                inbox.write_json(target, {'port': 2})
        self.assertEqual(always_busy.call_count, 1)  # 其他平台不重試
        self.assertEqual([p.name for p in target.parent.glob('config.json.*')], [])  # 沒留下暫存檔
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'port': 1})  # 原檔沒被動到

    def test_project_paths_compare_the_way_the_platform_does(self):
        self.assertTrue(inbox.same_project('/a/b', '/a/b'))
        self.assertFalse(inbox.same_project('/a/b', '/a/c'))
        self.assertFalse(inbox.same_project('', ''))  # 沒有專案資訊不算同一個
        self.assertFalse(inbox.same_project(None, '/a/b'))
        differs_by_case = inbox.same_project('C:\\Work\\Proj', 'c:\\work\\proj')
        self.assertEqual(differs_by_case, os.name == 'nt')  # 只有 Windows 把大小寫不同當成同一個


class Encoding(Base):
    def run_cli(self, *argv, stdin=b'', codepage='cp950'):
        """用真的子行程跑指令，並把 stdio 的預設編碼設成 Windows 繁中的碼頁，看輸出是不是仍然是 UTF-8。"""
        import subprocess
        env = dict(os.environ, PYTHONIOENCODING=codepage, PYTHONUTF8='0')
        return subprocess.run([sys.executable, str(Path(inbox.__file__).resolve()), *argv],
                              input=stdin, capture_output=True, env=env, cwd=str(self.project), timeout=60)

    def test_hook_output_is_utf8_even_when_console_codepage_is_not(self):
        qid = self.ask('--title', '要不要上線？🚀', '--option', 'A=上線')  # 表情符號不在 CP950 裡
        self.answer(qid, 'A', '補充說明')
        payload = json.dumps({'hook_event_name': 'UserPromptSubmit', 'session_id': 'sess-1',
                              'cwd': str(self.project)}).encode('utf-8')
        done = self.run_cli('hook', stdin=payload)
        self.assertEqual(done.returncode, 0, done.stderr.decode('utf-8', 'replace'))
        text = done.stdout.decode('utf-8')  # 不是 UTF-8 的話這裡就會丟例外
        self.assertIn('要不要上線？🚀', text)
        self.assertIn('補充：補充說明', text)

    def test_hook_accepts_stdin_that_starts_with_a_bom(self):
        qid = self.ask('--title', '問題標題', '--option', 'A=甲')
        self.answer(qid)
        payload = json.dumps({'session_id': 'sess-1', 'cwd': str(self.project)}).encode('utf-8')
        done = self.run_cli('hook', stdin=b'\xef\xbb\xbf' + payload)
        self.assertIn('問題標題', done.stdout.decode('utf-8'))

    def test_list_prints_non_ascii_titles_as_utf8(self):
        self.ask('--title', '標題 ✓')
        done = self.run_cli('list')
        self.assertEqual(done.returncode, 0, done.stderr.decode('utf-8', 'replace'))
        self.assertIn('標題 ✓', done.stdout.decode('utf-8'))


class Locking(Base):
    def test_lock_keeps_two_processes_from_interleaving(self):
        import subprocess
        lock = inbox.home() / 'probe.lock'
        log = inbox.home() / 'probe.log'
        code = (
            "import sys, time; sys.path.insert(0, sys.argv[1]); import inbox\n"
            "for _ in range(20):\n"
            "    with inbox.FileLock(sys.argv[2]):\n"
            "        with open(sys.argv[3], 'a') as fh: fh.write('begin ' + sys.argv[4] + '\\n')\n"
            "        time.sleep(0.002)\n"
            "        with open(sys.argv[3], 'a') as fh: fh.write('end ' + sys.argv[4] + '\\n')\n"
        )
        src = str(Path(inbox.__file__).resolve().parent)
        workers = [subprocess.Popen([sys.executable, '-c', code, src, str(lock), str(log), name])
                   for name in ('a', 'b', 'c')]
        for w in workers:
            self.assertEqual(w.wait(timeout=60), 0)
        lines = log.read_text().split()
        pairs = list(zip(lines[0::2], lines[1::2]))
        self.assertEqual(len(pairs), 120)  # 3 個行程 x 20 次 x（begin + end 各兩個字）
        for i in range(0, len(lines), 4):  # 每個 begin 後面緊跟同一個行程的 end：沒有人插進來
            self.assertEqual((lines[i], lines[i + 2]), ('begin', 'end'))
            self.assertEqual(lines[i + 1], lines[i + 3])

    def test_event_log_releases_lock_when_opening_fails(self):
        with mock.patch.object(inbox.os, 'open', side_effect=OSError('開不了')):
            with self.assertRaises(OSError):
                inbox.EventLog().__enter__()
        with inbox.EventLog() as log:  # 鎖有放掉，下一個人拿得到
            self.assertEqual(log.read(), [])

    def test_events_file_uses_lf_line_endings_everywhere(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        self.answer(qid)
        self.assertNotIn(b'\r', inbox.events_path().read_bytes())


class Prune(Base):
    def close_at(self, qid, days_ago):
        when = (datetime.now().astimezone() - timedelta(days=days_ago)).isoformat(timespec='seconds')
        with inbox.EventLog() as log:
            log.append([{'event_id': 'c-' + qid, 'kind': 'closed', 'question_id': qid, 'at': when}])

    def test_prune_removes_only_questions_closed_long_ago(self):
        old = self.ask('--title', '很久以前收起的', '--option', 'A=甲')
        recent = self.ask('--title', '最近收起的', '--option', 'A=甲')
        waiting = self.ask('--title', '還沒回答的', '--option', 'A=甲')
        answered = self.ask('--title', '回答了還沒收起的', '--option', 'A=甲')
        for qid in (old, recent, answered):
            self.answer(qid)
        self.assertEqual(len(inbox.take('sess-1', str(self.project))), 3)
        self.close_at(old, 40)
        self.close_at(recent, 3)
        stale = inbox.session_file('long-gone')
        stale.touch()
        os.utime(stale, (time.time() - 40 * 86400,) * 2)
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['prune', '--days', '30'])
        self.assertIn('已清掉 1 題', out.getvalue())
        self.assertEqual({q['id'] for q in inbox.load_questions()}, {recent, waiting, answered})
        events = inbox.read_events()
        self.assertFalse([e for e in events if e.get('question_id') == old])
        self.assertEqual(len([e for e in events if e['kind'] == 'delivered']), 2)  # 被刪那題的送達紀錄也清掉
        state = {q['id']: q for q in inbox.build_state()['questions']}
        self.assertTrue(state[recent]['closed'])
        self.assertTrue(state[answered]['answers'][0]['delivered'])
        self.assertFalse(stale.exists())
        self.assertGreater(inbox.last_seen('sess-1'), 0)  # 還有動靜的對話記錄留著
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['prune'])
        self.assertIn('已清掉 0 題', out.getvalue())

    def run_server_until_idle_exit(self, **settings):
        import threading as th
        config = dict({'host': '127.0.0.1', 'port': free_port(), 'token': 't', 'idle_hours': 0.0001}, **settings)
        with mock.patch.object(inbox, 'IDLE_CHECK_SECONDS', 0.1), redirect_stdout(io.StringIO()) as out:
            worker = th.Thread(target=inbox.serve, args=(config,), daemon=True)
            worker.start()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive())
        return out.getvalue()

    def test_server_prunes_old_closed_questions_when_it_starts(self):
        old = self.ask('--title', '很久以前收起的')
        recent = self.ask('--title', '最近收起的')
        self.close_at(old, 40)
        self.close_at(recent, 3)
        log = self.run_server_until_idle_exit(keep_days=30)
        self.assertIn('自動清掉 1 題', log)
        self.assertEqual({q['id'] for q in inbox.load_questions()}, {recent})

    def test_keep_days_zero_or_unreadable_turns_auto_prune_off(self):
        old = self.ask('--title', '很久以前收起的')
        self.close_at(old, 40)
        for off in (0, 'oops', None, -5):
            self.assertEqual(inbox.keep_days_of({'keep_days': off}), 0)
            self.assertNotIn('自動清掉', self.run_server_until_idle_exit(keep_days=off))
            self.assertEqual(len(inbox.load_questions()), 1)  # 沒被刪
        self.assertEqual(inbox.keep_days_of({}), 30)
        self.assertEqual(inbox.keep_days_of({'keep_days': 7}), 7)

    def test_manual_prune_uses_configured_days_unless_told_otherwise(self):
        qid = self.ask('--title', '十天前收起的')
        self.close_at(qid, 10)
        (inbox.home() / 'config.json').write_text(json.dumps({'keep_days': 0}))  # 不自動清時，手動用預設 30 天
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['prune'])
        self.assertIn('已清掉 0 題（收起超過 30 天的）', out.getvalue())
        (inbox.home() / 'config.json').write_text(json.dumps({'keep_days': 7}))
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['prune'])
        self.assertIn('已清掉 1 題（收起超過 7 天的）', out.getvalue())

    def test_events_can_still_be_appended_after_prune_rewrites_the_file(self):
        old = self.ask('--title', '舊題')
        self.close_at(old, 40)
        self.assertEqual(inbox.prune(30), 1)
        qid = self.ask('--title', '新題', '--option', 'A=甲')
        self.answer(qid)
        self.assertEqual(len(inbox.take('sess-1', str(self.project))), 1)
        self.assertMode(inbox.events_path(), '0o600')


class Server(Base):
    def start(self, host='127.0.0.1', token='', **settings):
        port = free_port()
        inbox.Handler.config = dict({'host': host, 'port': port, 'token': token}, **settings)
        httpd = inbox.InboxServer((host, port), inbox.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return port

    def req(self, port, path, data=None, headers=None):
        h = {'Content-Type': 'application/json'}
        h.update(headers or {})
        r = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path),
                                   data=json.dumps(data).encode() if data is not None else None, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_answer_round_trip(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        port = self.start()
        self.assertEqual(self.req(port, '/')[0], 200)
        code, body = self.req(port, '/api/answer', {'answers': [{'question_id': qid, 'choice': 'A'}]})
        self.assertEqual((code, json.loads(body)), (200, {'stored': 1}))
        state = json.loads(self.req(port, '/api/state')[1])
        self.assertEqual(state['questions'][0]['answers'][0]['choice'], 'A')

    def raw(self, port, path, headers=None):
        """拿原始回應（不解壓縮），回 (狀態, 標頭, 內容 bytes)。"""
        r = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_polling_state_leaves_closed_questions_out(self):
        open_id = self.ask('--title', '還沒答', '--option', 'A=甲')
        closed_ids = [self.ask('--title', '收起 %d' % i, '--option', 'A=甲') for i in range(3)]
        with redirect_stdout(io.StringIO()):
            inbox.main(['close'] + closed_ids)
        port = self.start()
        state = json.loads(self.req(port, '/api/state')[1])
        self.assertEqual([q['id'] for q in state['questions']], [open_id])
        self.assertEqual(state['closed_count'], 3)
        closed = json.loads(self.req(port, '/api/closed')[1])
        self.assertEqual([q['id'] for q in closed['questions']], closed_ids[::-1])  # 最近的在前
        self.assertEqual(closed['closed_count'], 3)
        limited = json.loads(self.req(port, '/api/closed?limit=2')[1])
        self.assertEqual(([q['id'] for q in limited['questions']], limited['closed_count']),
                         (closed_ids[:0:-1], 3))
        for bad in ('?limit=x', '?limit=-5'):
            self.assertEqual(self.req(port, '/api/closed' + bad)[0], 200, bad)
        self.assertEqual(self.req(port, '/api/closed', headers={'Host': 'evil.example'})[0], 403)

    def test_unchanged_state_answers_304(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        port = self.start()
        code, headers, body = self.raw(port, '/api/state')
        etag = headers['ETag']
        self.assertTrue(etag.startswith('W/"'))
        code, headers, body = self.raw(port, '/api/state', {'If-None-Match': etag})
        self.assertEqual((code, body, headers['ETag']), (304, b'', etag))
        # 代理（例如 Cloudflare）可能把強弱改掉、或列好幾個：都要認得
        for header in (etag[2:], 'W/"other", ' + etag, '*'):
            self.assertEqual(self.raw(port, '/api/state', {'If-None-Match': header})[0], 304, header)
        self.assertEqual(self.raw(port, '/api/state', {'If-None-Match': 'W/"other"'})[0], 200)
        self.req(port, '/api/answer', {'answers': [{'question_id': qid, 'choice': 'A'}]})
        code, headers, body = self.raw(port, '/api/state', {'If-None-Match': etag})
        self.assertEqual(code, 200)  # 內容變了就給新的
        self.assertNotEqual(headers['ETag'], etag)

    def test_large_responses_are_gzipped_when_asked(self):
        for i in range(30):
            self.ask('--title', '題目 %d' % i, '--body', '說明文字' * 40, '--option', 'A=甲')
        port = self.start()
        code, headers, plain = self.raw(port, '/api/state')
        self.assertIsNone(headers['Content-Encoding'])  # 沒說收 gzip 就給原文
        code, headers, packed = self.raw(port, '/api/state', {'Accept-Encoding': 'gzip, br'})
        self.assertEqual((code, headers['Content-Encoding'], headers['Vary']), (200, 'gzip', 'Accept-Encoding'))
        self.assertEqual(gzip.decompress(packed), plain)
        self.assertLess(len(packed), len(plain) / 4)
        self.assertEqual(int(headers['Content-Length']), len(packed))
        code, headers, page = self.raw(port, '/', {'Accept-Encoding': 'gzip'})
        self.assertIn('<h1>收件匣</h1>', gzip.decompress(page).decode())

    def test_bad_host_origin_and_invalid_answer_rejected(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        port = self.start()
        self.assertEqual(self.req(port, '/api/state', headers={'Host': 'evil.example:80'})[0], 403)
        self.assertEqual(self.req(port, '/api/answer', {'answers': [{'question_id': qid, 'choice': 'A'}]},
                                  headers={'Origin': 'http://evil.example'})[0], 403)
        self.assertEqual(self.req(port, '/api/answer', {'answers': [{'question_id': qid, 'choice': 'Z'}]})[0], 400)
        self.assertEqual(inbox.read_events(), [])

    def test_second_answer_and_answer_to_closed_question_rejected(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        port = self.start()
        once = {'answers': [{'question_id': qid, 'choice': 'A'}]}
        twice = {'answers': [{'question_id': qid, 'choice': 'A'}, {'question_id': qid, 'choice': 'A'}]}
        self.assertEqual(self.req(port, '/api/answer', twice)[0], 400)  # 同一包裡重複
        self.assertEqual(inbox.read_events(), [])
        self.assertEqual(self.req(port, '/api/answer', once)[0], 200)
        code, body = self.req(port, '/api/answer', once)  # 連點兩下
        self.assertEqual(code, 400)
        self.assertIn('已經回答過', body)
        self.assertEqual(len([e for e in inbox.read_events() if e['kind'] == 'answer']), 1)
        closed = self.ask('--title', '收起的題', '--option', 'A=甲')
        with redirect_stdout(io.StringIO()):
            inbox.main(['close', closed])
        code, body = self.req(port, '/api/answer', {'answers': [{'question_id': closed, 'choice': 'A'}]})
        self.assertEqual(code, 400)
        self.assertIn('已經收起來', body)

    def test_malformed_requests_get_an_error_response_instead_of_a_dropped_connection(self):
        import http.client
        qid = self.ask('--title', 't', '--option', 'A=甲')
        port = self.start(token='secret-token')
        good = {'X-Inbox-Token': 'secret-token'}
        self.assertEqual(self.req(port, '/api/state', headers={'X-Inbox-Token': 'tök\u00e9n'})[0], 401)
        for bad_id in (['x'], {'a': 1}, 5, None):
            code, _ = self.req(port, '/api/answer', {'answers': [{'question_id': bad_id, 'choice': 'A'}]}, headers=good)
            self.assertEqual(code, 400)
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest('POST', '/api/answer')
        conn.putheader('X-Inbox-Token', 'secret-token')
        conn.putheader('Content-Type', 'application/json')
        conn.putheader('Content-Length', 'abc')
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 400)
        self.assertEqual(inbox.read_events(), [])
        self.assertEqual(self.req(port, '/api/answer', {'answers': [{'question_id': qid, 'choice': 'A'}]},
                                  headers=good)[0], 200)  # 服務還活著

    def test_page_is_served_with_csp_that_only_allows_its_own_script(self):
        port = self.start()
        seen = []
        for _ in range(2):
            with urllib.request.urlopen('http://127.0.0.1:%d/' % port, timeout=5) as resp:
                csp = resp.headers['Content-Security-Policy']
                html = resp.read().decode()
                self.assertEqual(resp.headers['X-Frame-Options'], 'DENY')
                self.assertEqual(resp.headers['Referrer-Policy'], 'no-referrer')
            nonce = csp.split("script-src 'nonce-")[1].split("'")[0]
            self.assertIn('<script nonce="%s">' % nonce, html)
            self.assertNotIn('<script>', html)  # 頁面上沒有不帶 nonce 的 script
            self.assertNotIn('unsafe-inline', csp.split('script-src')[1].split(';')[0])
            self.assertIn("default-src 'none'", csp)
            self.assertIn("connect-src 'self'", csp)
            seen.append(nonce)
        self.assertNotEqual(seen[0], seen[1])  # 每次回應換一個

    def test_page_shows_the_running_version(self):
        version = json.loads(inbox.PLUGIN_JSON.read_text(encoding='utf-8'))['version']
        self.assertEqual(inbox.plugin_version(), version)
        port = self.start()
        with urllib.request.urlopen('http://127.0.0.1:%d/' % port, timeout=5) as resp:
            page = resp.read().decode()
        self.assertIn('<h1>收件匣</h1>', page)
        self.assertIn('>v%s</span>' % version, page)
        self.assertNotIn('<!--version-->', page)

    def test_version_missing_is_left_blank(self):
        with mock.patch.object(inbox, 'PLUGIN_JSON', inbox.home() / 'nope.json'):
            self.assertEqual(inbox.plugin_version(), '')
        bad = inbox.home() / 'plugin.json'
        bad.write_text('{"version": "<b>1</b>"}', encoding='utf-8')
        with mock.patch.object(inbox, 'PLUGIN_JSON', bad):
            port = self.start()
            with urllib.request.urlopen('http://127.0.0.1:%d/' % port, timeout=5) as resp:
                page = resp.read().decode()
        self.assertIn('v&lt;b&gt;1&lt;/b&gt;', page)  # 一定跳脫

    def test_error_reply_still_arrives_when_request_has_a_body(self):
        port = self.start(token='secret-token')
        body = {'answers': [{'question_id': 'x', 'choice': 'A', 'text': 'y' * 2000}]}
        self.assertEqual(self.req(port, '/api/nope', body)[0], 404)  # 路徑不對
        self.assertEqual(self.req(port, '/api/answer', body)[0], 401)  # 沒帶 token
        self.assertEqual(self.req(port, '/api/answer', body, headers={'Origin': 'http://evil.example'})[0], 403)

    def test_server_starts_without_reverse_dns_lookup(self):
        import socket
        with mock.patch.object(socket, 'getfqdn', side_effect=AssertionError('不該反查主機名稱')):
            port = self.start()
        self.assertEqual(self.req(port, '/')[0], 200)

    def test_second_server_cannot_bind_a_port_that_is_in_use(self):
        port = self.start()
        with self.assertRaises(OSError):
            inbox.InboxServer(('127.0.0.1', port), inbox.Handler)

    def test_public_url_is_reduced_to_origin_and_host(self):
        good = {
            'https://pc.tail1234.ts.net': ('https://pc.tail1234.ts.net', 'pc.tail1234.ts.net'),
            ' https://PC.Tail1234.ts.net/ ': ('https://pc.tail1234.ts.net', 'pc.tail1234.ts.net'),
            'https://pc.tail1234.ts.net:443': ('https://pc.tail1234.ts.net', 'pc.tail1234.ts.net'),  # 預設埠不帶
            'https://pc.tail1234.ts.net:8443': ('https://pc.tail1234.ts.net:8443', 'pc.tail1234.ts.net:8443'),
            'http://100.101.102.103:8080/': ('http://100.101.102.103:8080', '100.101.102.103:8080'),
        }
        for raw, expected in good.items():
            self.assertEqual(inbox.public_origin({'public_url': raw}), expected, raw)
        for bad in (None, '', 5, 'pc.tail1234.ts.net', 'ftp://pc.ts.net', 'https://', 'https://pc.ts.net/inbox',
                    'https://pc.ts.net/?x=1', 'https://me:pw@pc.ts.net', 'https://pc.ts.net:notaport',
                    'https://[::1]:7799'):
            self.assertIsNone(inbox.public_origin({'public_url': bad}), bad)
        self.assertIsNone(inbox.public_origin({}))

    def test_public_url_is_accepted_as_host_and_origin_but_nothing_else_is(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        port = self.start(token='tok', public_url='https://pc.tail1234.ts.net')
        tok = {'X-Inbox-Token': 'tok'}
        via_proxy = dict(tok, Host='pc.tail1234.ts.net', Origin='https://pc.tail1234.ts.net')
        self.assertEqual(self.req(port, '/', headers={'Host': 'pc.tail1234.ts.net'})[0], 200)
        self.assertEqual(self.req(port, '/api/state', headers=via_proxy)[0], 200)
        # 代理把 Host 改成本機位址、Origin 仍是對外網址，也要通
        self.assertEqual(self.req(port, '/api/state', headers=dict(tok, Origin='https://pc.tail1234.ts.net'))[0], 200)
        self.assertEqual(self.req(port, '/api/state', headers=dict(tok, Host='PC.Tail1234.TS.net'))[0], 200)
        answer = {'answers': [{'question_id': qid, 'choice': 'A'}]}
        self.assertEqual(self.req(port, '/api/answer', answer, headers=via_proxy)[0], 200)
        self.assertEqual(self.req(port, '/api/state', headers=tok)[0], 200)  # 本機照常能用
        for headers in (dict(tok, Host='evil.ts.net'),                                  # 別的主機名稱
                        dict(tok, Host='pc.tail1234.ts.net:8443'),                      # 埠不對
                        dict(via_proxy, Origin='http://pc.tail1234.ts.net'),            # 協定不對
                        dict(via_proxy, Origin='https://evil.example')):
            self.assertEqual(self.req(port, '/api/state', headers=headers)[0], 403, headers)
        self.assertEqual(self.req(port, '/api/state', headers={'Host': 'pc.tail1234.ts.net'})[0], 401)  # 仍然要 token

    def test_public_url_can_list_several_addresses(self):
        config = {'public_url': ['https://inbox.example.com', 'https://pc.tail1234.ts.net/',
                                 'nonsense', 'https://INBOX.example.com', 7]}
        self.assertEqual(inbox.public_origins(config),
                         [('https://inbox.example.com', 'inbox.example.com'),
                          ('https://pc.tail1234.ts.net', 'pc.tail1234.ts.net')])  # 照順序、去重複、略過看不懂的
        self.assertEqual(inbox.public_origin(config), ('https://inbox.example.com', 'inbox.example.com'))
        self.assertEqual(inbox.public_origins({'public_url': []}), [])
        self.assertIsNone(inbox.public_origin({'public_url': ['nonsense']}))
        warning = inbox.exposure_warning(dict(config, host='127.0.0.1'))
        self.assertEqual(len(warning.splitlines()), 2)  # 兩個看不懂的各提醒一次
        self.assertIn('"nonsense"', warning)

    def test_every_listed_public_url_is_accepted(self):
        port = self.start(token='tok', public_url=['https://inbox.example.com', 'https://pc.tail1234.ts.net'])
        tok = {'X-Inbox-Token': 'tok'}
        for host in ('inbox.example.com', 'pc.tail1234.ts.net'):
            headers = dict(tok, Host=host, Origin='https://' + host)
            self.assertEqual(self.req(port, '/api/state', headers=headers)[0], 200, host)
        # 一個網址的主機名配另一個網址的 Origin 也行：兩個都是自己人
        mixed = dict(tok, Host='localhost:%d' % port, Origin='https://inbox.example.com')
        self.assertEqual(self.req(port, '/api/state', headers=mixed)[0], 200)
        for headers in (dict(tok, Host='evil.example.com'), dict(tok, Origin='https://evil.example.com')):
            self.assertEqual(self.req(port, '/api/state', headers=headers)[0], 403, headers)

    def test_urls_printed_for_several_public_urls(self):
        path = inbox.home() / 'config.json'
        path.write_text(json.dumps({'port': 7811, 'token': 'tok',
                                    'public_url': ['https://inbox.example.com', 'https://pc.tail1234.ts.net']}))
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['url'])
        self.assertEqual(out.getvalue().splitlines(), ['外部：https://inbox.example.com/?t=tok',
                                                       '外部：https://pc.tail1234.ts.net/?t=tok',
                                                       '本機：http://localhost:7811/?t=tok'])
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['ask', '--title', 't'])
        self.assertIn('網址：https://inbox.example.com/?t=tok', out.getvalue())  # 出題時給排第一個

    def test_public_host_is_refused_when_not_configured(self):
        port = self.start(token='tok')
        self.assertEqual(self.req(port, '/api/state', headers={'X-Inbox-Token': 'tok', 'Host': 'pc.tail1234.ts.net'})[0], 403)
        self.assertEqual(self.req(port, '/api/state',
                                  headers={'X-Inbox-Token': 'tok', 'Origin': 'https://pc.tail1234.ts.net'})[0], 403)

    def test_urls_printed_with_and_without_public_url(self):
        from contextlib import redirect_stderr
        path = inbox.home() / 'config.json'
        path.write_text(json.dumps({'port': 7811, 'token': 'tok', 'public_url': 'https://pc.tail1234.ts.net/'}))
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            inbox.main(['url'])
        self.assertEqual(out.getvalue().splitlines(), ['外部：https://pc.tail1234.ts.net/?t=tok',
                                                       '本機：http://localhost:7811/?t=tok'])
        self.assertEqual(err.getvalue(), '')  # https 的對外網址、本機的服務：沒有要提醒的
        qid_out = io.StringIO()
        with redirect_stdout(qid_out):
            inbox.main(['ask', '--title', 't'])
        self.assertIn('網址：https://pc.tail1234.ts.net/?t=tok', qid_out.getvalue())  # 出題時給的是對外網址
        path.write_text(json.dumps({'port': 7811, 'token': 'tok'}))
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['url'])
        self.assertEqual(out.getvalue().splitlines(), ['http://localhost:7811/?t=tok'])

    def test_warnings_for_plain_http_or_unreadable_public_url(self):
        quiet = [{'host': '127.0.0.1', 'public_url': 'https://pc.tail1234.ts.net'},
                 {'host': '127.0.0.1', 'public_url': 'http://100.101.102.103:8080'},  # Tailscale 位址，連線有加密
                 {'host': '127.0.0.1'}]
        for config in quiet:
            self.assertEqual(inbox.exposure_warning(config), '', config)
        plain = inbox.exposure_warning({'host': '127.0.0.1', 'public_url': 'http://pc.example.com'})
        self.assertIn('沒加密', plain)
        self.assertIn('http://pc.example.com', plain)
        unreadable = inbox.exposure_warning({'host': '127.0.0.1', 'public_url': 'pc.tail1234.ts.net/inbox'})
        self.assertIn('public_url 看不懂', unreadable)
        both = inbox.exposure_warning({'host': '192.168.1.20', 'public_url': 'nonsense'})
        self.assertEqual(len(both.splitlines()), 2)

    def test_config_with_bom_is_read(self):
        path = inbox.home() / 'config.json'
        path.write_bytes(b'\xef\xbb\xbf' + json.dumps({'port': 7811, 'token': 'tok'}).encode('utf-8'))
        config = inbox.load_config()
        self.assertEqual((config['port'], config['token']), (7811, 'tok'))

    def test_broken_config_gives_a_readable_error(self):
        path = inbox.home() / 'config.json'
        path.write_text('{"port": 7811,}', encoding='utf-8')
        with self.assertRaises(SystemExit) as caught:
            inbox.load_config()
        self.assertIn('不是有效的 JSON', str(caught.exception.code))

    def test_body_file_with_bom_is_read(self):
        body = inbox.home() / 'body.md'
        body.write_bytes('\ufeff內容'.encode('utf-8'))
        qid = self.ask('--title', 't', '--body-file', str(body))
        self.assertEqual({q['id']: q for q in inbox.load_questions()}[qid]['body'], '內容')

    def test_token_required_when_configured(self):
        port = self.start(token='secret-token')
        self.assertEqual(self.req(port, '/api/state')[0], 401)
        self.assertEqual(self.req(port, '/api/state', headers={'X-Inbox-Token': 'secret-token'})[0], 200)

    def test_other_program_returning_200_is_not_taken_for_inbox(self):
        from http.server import BaseHTTPRequestHandler

        class Fake(BaseHTTPRequestHandler):
            body = b'<html>spa fallback</html>'

            def do_GET(self):
                body = Fake.body
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        port = free_port()
        httpd = ThreadingHTTPServer(('127.0.0.1', port), Fake)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        self.assertFalse(inbox.server_alive({'host': '127.0.0.1', 'port': port, 'token': ''}))
        for body in (b'{}', b'["questions"]', b'"questions"'):
            Fake.body = body
            self.assertFalse(inbox.server_alive({'host': '127.0.0.1', 'port': port, 'token': ''}))
        Fake.body = b'<html>spa fallback</html>'
        real = self.start()
        self.assertTrue(inbox.server_alive({'host': '127.0.0.1', 'port': real, 'token': ''}))

    def test_background_server_log_never_contains_token(self):
        import signal
        port = free_port()
        inbox.home()
        (Path(os.environ['CLAUDE_INBOX_HOME']) / 'config.json').write_text(json.dumps({'port': port}))
        config = inbox.load_config()
        pid_file = Path(os.environ['CLAUDE_INBOX_HOME']) / 'server.pid'

        try:
            with mock.patch.object(inbox, 'ensure_server', REAL_ENSURE_SERVER):
                self.assertTrue(inbox.ensure_server(config))
            log = (Path(os.environ['CLAUDE_INBOX_HOME']) / 'server.log').read_text(encoding='utf-8')
            self.assertIn('收件匣服務已啟動', log)
            self.assertNotIn(config['token'], log)
        finally:  # 必須在測試本體清：tearDown 會先刪掉暫存資料夾與 PID 檔
            if pid_file.exists():
                self.kill_quietly(pid_file.read_text())

    def test_background_server_does_not_sit_in_the_project_folder(self):
        with mock.patch.object(inbox.subprocess, 'Popen') as popen, \
                mock.patch.object(inbox, 'server_alive', side_effect=[False, True]), \
                mock.patch.object(inbox, 'ensure_server', REAL_ENSURE_SERVER):
            self.assertTrue(inbox.ensure_server({'host': '127.0.0.1', 'port': 1, 'token': 't'}))
        where = popen.call_args.kwargs['cwd']
        self.assertEqual(os.path.realpath(where), os.path.realpath(str(inbox.home())))
        self.assertNotEqual(os.path.realpath(where), os.path.realpath(os.getcwd()))  # 不是出題當下的專案

    def test_stop_leaves_unrelated_process_alone_when_pid_file_is_stale(self):
        import subprocess
        # 工作目錄放在暫存資料夾外面：Windows 上行程會佔住自己的工作目錄，收尾時會刪不掉
        bystander = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                     cwd=tempfile.gettempdir())
        try:
            pid_file = inbox.home() / 'server.pid'
            pid_file.write_text(str(bystander.pid))  # 舊 PID 檔，號碼已經是別的程式的
            with redirect_stdout(io.StringIO()) as out:
                inbox.main(['stop'])
            self.assertIn('本來就沒在跑', out.getvalue())
            time.sleep(0.2)
            self.assertIsNone(bystander.poll())  # 沒被誤殺
            self.assertFalse(pid_file.exists())
        finally:
            bystander.kill()
            bystander.wait(timeout=10)

    def test_command_line_check_handles_quotes_spaces_and_missing_process(self):
        cases = {
            '/usr/bin/python3 /home/me/plugins/inbox/inbox.py serve': True,
            '"C:\\Program Files\\Python312\\python.exe" "C:\\Users\\me\\my plugins\\inbox\\inbox.py" serve': True,
            '/usr/bin/python3 /home/me/plugins/inbox/inbox.py wait --timeout 1800': False,  # 不是服務
            'sleep 30': False,
            '': False,  # 查不到
        }
        for line, expected in cases.items():
            with mock.patch.object(inbox, 'command_line_of', return_value=line):
                self.assertEqual(inbox.is_inbox_server(1234), expected, line)
        self.assertEqual(inbox.command_line_of(2 ** 22 + 12345), '')  # 不存在的 PID
        self.assertIsInstance(inbox.command_line_of(os.getpid()), str)  # 查自己不會丟例外

    def test_stop_ends_real_server_and_server_removes_its_pid_file(self):
        port = free_port()
        inbox.home()
        (Path(os.environ['CLAUDE_INBOX_HOME']) / 'config.json').write_text(json.dumps({'port': port}))
        config = inbox.load_config()
        pid_file = Path(os.environ['CLAUDE_INBOX_HOME']) / 'server.pid'
        with mock.patch.object(inbox, 'ensure_server', REAL_ENSURE_SERVER):
            self.assertTrue(inbox.ensure_server(config))
        pid = int(pid_file.read_text())
        try:
            self.assertTrue(inbox.is_inbox_server(pid))
            with redirect_stdout(io.StringIO()) as out:
                inbox.main(['stop'])
            self.assertIn('已停止', out.getvalue())
            for _ in range(25):
                if not inbox.server_alive(config):
                    break
                time.sleep(0.2)
            self.assertFalse(inbox.server_alive(config))
        finally:
            self.kill_quietly(pid)

    def test_idle_rule_needs_no_waiting_question_and_a_long_quiet_period(self):
        hour = 3600
        self.assertTrue(inbox.idle_too_long(0, 13 * hour, 12 * hour, waiting=0))
        self.assertFalse(inbox.idle_too_long(0, 11 * hour, 12 * hour, waiting=0))  # 還不夠久
        self.assertFalse(inbox.idle_too_long(0, 99 * hour, 12 * hour, waiting=1))  # 還有題目等你回
        self.assertFalse(inbox.idle_too_long(0, 99 * hour, 0, waiting=0))  # idle_hours 設 0：不自動結束
        self.assertEqual(inbox.read_config(Path('/nonexistent'))['idle_hours'], 12)

    def test_server_exits_by_itself_when_idle_and_nothing_is_waiting(self):
        import threading as th
        qid = self.ask('--title', '已經回答的題', '--option', 'A=甲')
        self.answer(qid)  # 回答過的不算「等你回」
        config = {'host': '127.0.0.1', 'port': free_port(), 'token': 't', 'idle_hours': 0.00005}  # 0.18 秒
        pid_file = Path(os.environ['CLAUDE_INBOX_HOME']) / 'server.pid'
        with mock.patch.object(inbox, 'IDLE_CHECK_SECONDS', 0.1), redirect_stdout(io.StringIO()) as out:
            worker = th.Thread(target=inbox.serve, args=(config,), daemon=True)
            worker.start()
            worker.join(timeout=10)
        self.assertFalse(worker.is_alive())
        self.assertIn('自動結束', out.getvalue())
        self.assertFalse(pid_file.exists())
        self.assertFalse(inbox.server_alive(config))

    def test_loopback_default_also_gets_private_token_and_folder(self):
        old = os.umask(0o022)  # 在寬鬆的 umask 下測，權限被放寬時才會變紅
        self.addCleanup(os.umask, old)
        config = inbox.load_config()
        path = Path(os.environ['CLAUDE_INBOX_HOME']) / 'config.json'
        self.assertTrue(config['token'])
        self.assertMode(path, '0o600')
        self.assertMode(path.parent, '0o700')
        self.assertEqual(inbox.load_config()['token'], config['token'])  # 第二次不重產
        qid = self.ask('--title', 't')
        self.answer(qid, choice='', text='x')
        self.assertMode(inbox.events_path(), '0o600')
        self.assertMode((path.parent / 'questions'), '0o700')

    def test_plain_http_warning_only_outside_loopback_and_tailscale(self):
        from contextlib import redirect_stderr
        for quiet in ('127.0.0.1', 'localhost', '100.64.0.1', '100.101.102.103'):
            self.assertEqual(inbox.exposure_warning({'host': quiet}), '')
        for loud in ('192.168.1.20', '10.0.0.5', '0.0.0.0', 'my-laptop.local'):
            self.assertIn('沒加密', inbox.exposure_warning({'host': loud}))
        path = Path(os.environ['CLAUDE_INBOX_HOME']) / 'config.json'
        inbox.home()
        path.write_text(json.dumps({'host': '192.168.1.20'}))
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            inbox.main(['url'])
        self.assertIn('http://192.168.1.20:', out.getvalue())
        self.assertNotIn('注意', out.getvalue())  # 提醒走 stderr，不混進網址那一行
        self.assertIn('192.168.1.20', err.getvalue())
        path.write_text(json.dumps({'host': '127.0.0.1'}))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            inbox.main(['url'])
        self.assertEqual(err.getvalue(), '')

    def test_non_loopback_host_gets_token_generated(self):
        path = Path(os.environ['CLAUDE_INBOX_HOME']) / 'config.json'
        inbox.home()
        path.write_text(json.dumps({'host': '100.64.0.1'}))
        config = inbox.load_config()
        self.assertTrue(config['token'])
        self.assertMode(path, '0o600')
        self.assertIn('?t=' + config['token'], inbox.page_url(config))


class Editing(Base):
    start = Server.start
    req = Server.req

    def edit(self, *argv):
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['edit'] + list(argv))
        return out.getvalue()

    def get(self, qid):
        return {q['id']: q for q in inbox.load_questions()}[qid]

    def test_edit_changes_only_given_fields_and_keeps_place(self):
        first = self.ask('--title', '舊標題', '--body', '舊內文', '--option', 'A=甲', '--option', 'B=乙',
                         '--recommend', 'A', '--deadline', '今天')
        second = self.ask('--title', '第二題')
        before = self.get(first)
        self.assertIn('已更新：' + first, self.edit(first, '--body', '新內文'))
        q = self.get(first)
        self.assertEqual((q['title'], q['body'], q['options'], q['deadline']),
                         ('舊標題', '新內文', before['options'], '今天'))
        self.assertEqual((q['created'], q['session'], q['rev']), (before['created'], before['session'], 1))
        self.assertNotIn('options_rev', q)
        self.assertEqual([x['id'] for x in inbox.load_questions()], [first, second])  # 位置不變
        self.assertIn('沒有更新', self.edit(first, '--body', '新內文'))
        self.assertEqual(self.get(first)['rev'], 1)
        self.edit(first, '--recommend', 'B', '--deadline', '')
        q = self.get(first)
        self.assertEqual(([o['recommended'] for o in q['options']], q['deadline']), ([False, True], ''))
        self.assertNotIn('options_rev', q)  # 只換推薦，選項的意思沒變
        self.edit(first, '--option', 'A=別的意思')
        self.assertEqual((self.get(first)['options_rev'], len(self.get(first)['options'])), (3, 1))
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['show', first])
        self.assertIn('新內文', out.getvalue())
        self.assertIn('選項：A=別的意思', out.getvalue())

    def test_edit_refuses_answered_closed_missing_and_wrong_fields(self):
        answered = self.ask('--title', 't', '--option', 'A=甲')
        self.answer(answered)
        closed = self.ask('--title', 't')
        with redirect_stdout(io.StringIO()):
            inbox.main(['close', closed])
        info = self.ask('--info', '--title', 't')
        plain = self.ask('--title', 't', '--option', 'A=甲')
        for argv, why in (([answered, '--title', 'x'], '已經回答'), ([closed, '--title', 'x'], '已經收起'),
                          (['q-nope', '--title', 'x'], '找不到'), ([info, '--option', 'A=甲'], '只有要使用者決定'),
                          ([plain, '--topic', 'x'], '只有完成摘要'), ([plain, '--title', ' '], '不能是空的'),
                          ([plain, '--recommend', 'Z'], '不存在')):
            with self.assertRaises(SystemExit) as caught:
                self.edit(*argv)
            self.assertIn(why, str(caught.exception.code))

    def test_answer_or_dismissal_of_an_outdated_version_is_refused(self):
        qid = self.ask('--title', 't', '--option', 'A=甲')
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['report', '--title', '摘要'])
        rid = out.getvalue().split('已放進收件匣：')[1].split()[0]
        port = self.start()
        self.edit(qid, '--option', 'A=反過來')
        self.edit(rid, '--body', '更正')
        old = {'question_id': qid, 'choice': 'A', 'rev': 0}
        code, body = self.req(port, '/api/answer', {'answers': [old]})
        self.assertEqual(code, 400)
        self.assertIn('剛剛被更新過', body)
        self.assertEqual(self.req(port, '/api/dismiss', {'ids': [rid], 'revs': {rid: 0}})[0], 400)
        self.assertEqual(self.req(port, '/api/answer', {'answers': [dict(old, rev=1)]})[0], 200)
        self.assertEqual(self.req(port, '/api/dismiss', {'ids': [rid], 'revs': {rid: 1}})[0], 200)


class Reports(Base):
    start = Server.start
    req = Server.req
    TOK = {'X-Inbox-Token': 'tok'}

    def report(self, title='登入頁改版做完了', body='合進 main 了，測試都過。'):
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['report', '--title', title, '--body', body])
        return out.getvalue().split('已放進收件匣：')[1].split()[0]

    def state(self, port):
        return {q['id']: q for q in json.loads(self.req(port, '/api/state', headers=self.TOK)[1])['questions']}

    def test_report_is_stored_as_its_own_kind(self):
        rid = self.report()
        q = inbox.load_questions()[0]
        self.assertEqual((q['id'], q['kind'], q['options'], q['session']), (rid, 'report', [], 'sess-1'))
        self.assertTrue(rid.startswith('r-'))
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['list'])
        self.assertIn('摘要，未讀', out.getvalue())

    def test_reports_on_the_same_topic_share_a_group(self):
        def add(title, *extra):
            with redirect_stdout(io.StringIO()):
                inbox.main(['report', '--title', title] + list(extra))
            return inbox.page_state()['questions'][-1]['group']
        login = add('登入頁改版：審查中')
        self.assertEqual(add('登入頁改版：完成，已合進 main'), login)  # 沒給主題：看標題「：」前面
        self.assertNotEqual(add('匯出報表：完成'), login)
        self.assertNotEqual(add('登入頁改版：完成', '--from', '別的來源'), login)
        self.assertNotEqual(add('完成：登入頁'), add('完成：匯出報表'))  # 狀態字眼不是主題
        self.assertNotEqual(add('10:30 的備份好了'), add('10:45 的備份好了'))  # 時間裡的冒號不算
        line = add('改名前', '--topic', 'L07')
        self.assertEqual(add('改名後：完成', '--topic', ' l07 '), line)
        self.assertNotEqual(add('改名後：完成', '--topic', 'L08'), line)
        self.ask('--title', '題目')
        self.assertNotIn('group', inbox.page_state()['questions'][-1])
        reports = [q for q in inbox.build_state()['questions'] if q['kind'] == 'report']
        text = inbox.notify_text([q for q in reports if q.get('topic')],
                                 {'wait_seconds': 1800, 'url': ''}, time.time())
        self.assertIn('完成摘要 2 則', text)  # 三則、兩個主題

    def test_dismiss_deletes_report_at_once_and_tells_the_agent_nothing(self):
        keep, gone = self.report('留著的'), self.report('要刪的')
        port = self.start(token='tok')
        code, body = self.req(port, '/api/dismiss', {'ids': [gone]}, headers=self.TOK)
        self.assertEqual((code, json.loads(body)), (200, {'removed': 1}))
        self.assertEqual(sorted(self.state(port)), [keep])
        self.assertEqual([p.stem for p in (inbox.home() / 'questions').glob('*.json')], [keep])
        self.assertEqual(inbox.take('sess-1', str(self.project)), [])  # 沒有東西要交給 agent
        code, body = self.req(port, '/api/dismiss', {'ids': [gone]}, headers=self.TOK)  # 重複按不算錯
        self.assertEqual((code, json.loads(body)), (200, {'removed': 0}))

    def test_dismiss_refuses_questions_bad_input_and_missing_token(self):
        rid = self.report()
        qid = self.ask('--title', '要你決定的事', '--option', 'A=甲')
        info = self.ask('--info', '--title', '知會')
        port = self.start(token='tok')
        for ids in ([qid], [info], [rid, qid]):  # 混了一個不是摘要的，整包都不刪
            code, body = self.req(port, '/api/dismiss', {'ids': ids}, headers=self.TOK)
            self.assertEqual(code, 400, ids)
            self.assertIn('只有完成摘要', body)
        for bad in ({'ids': []}, {'ids': 'r-1'}, {'ids': [5]}, {}, [rid]):
            self.assertEqual(self.req(port, '/api/dismiss', bad, headers=self.TOK)[0], 400, bad)
        self.assertEqual(self.req(port, '/api/dismiss', {'ids': [rid]})[0], 401)
        self.assertEqual(self.req(port, '/api/dismiss', {'ids': [rid]},
                                  headers=dict(self.TOK, Origin='http://evil.example'))[0], 403)
        self.assertEqual(len(inbox.load_questions()), 3)  # 什麼都沒被刪

    def test_feedback_closes_report_reaches_agent_and_then_the_report_is_gone(self):
        rid = self.report('匯出報表做完了')
        other = self.ask('--title', '另一題', '--option', 'A=甲')
        port = self.start(token='tok')
        feedback = {'answers': [{'question_id': rid, 'choice': 'ack', 'text': '欄位順序不對，請照舊版'}]}
        self.assertEqual(self.req(port, '/api/answer', feedback, headers=self.TOK)[0], 200)
        self.assertNotIn(rid, self.state(port))  # 使用者這邊算讀完了，畫面上不再出現
        closed = json.loads(self.req(port, '/api/closed', headers=self.TOK)[1])
        self.assertEqual((closed['questions'], closed['closed_count']), ([], 0))  # 收起的摘要不列在「已收起」
        self.assertEqual(self.req(port, '/api/answer', feedback, headers=self.TOK)[0], 400)  # 不能送第二次
        seen = []
        pairs = inbox.take('sess-1', str(self.project), emit=lambda p: seen.append(inbox.format_answers(p)))
        self.assertEqual(len(pairs), 1)
        self.assertIn('完成摘要：匯出報表做完了', seen[0])
        self.assertIn('有意見：欄位順序不對，請照舊版', seen[0])
        self.assertIn('不用再收', seen[0])
        self.assertEqual(sorted(self.state(port)), [other])  # 意見交出去後，摘要連同紀錄一起刪掉
        self.assertEqual([e for e in inbox.read_events() if e.get('question_id') == rid], [])
        self.assertEqual([e for e in inbox.read_events() if e.get('kind') == 'delivered'], [])

    def test_report_feedback_must_have_text_and_cannot_pick_options(self):
        rid = self.report()
        port = self.start(token='tok')
        for bad in ({'question_id': rid}, {'question_id': rid, 'choice': 'ack'},
                    {'question_id': rid, 'choice': 'ack', 'text': '   '}, {'question_id': rid, 'choice': 'A', 'text': 'x'}):
            self.assertEqual(self.req(port, '/api/answer', {'answers': [bad]}, headers=self.TOK)[0], 400, bad)
        self.assertEqual(inbox.read_events(), [])

    def test_unread_report_survives_prune_and_keeps_server_waiting(self):
        rid = self.report()
        self.assertEqual(inbox.prune(1), 0)
        waiting = [q for q in inbox.build_state()['questions'] if not q['closed'] and not q['answers']]
        self.assertEqual([q['id'] for q in waiting], [rid])  # 還沒讀的摘要算「有東西在等」，服務不會閒置結束
        self.assertFalse(inbox.idle_too_long(0, 99 * 3600, 12 * 3600, waiting=len(waiting)))

    def test_mixed_delivery_keeps_the_close_reminder_for_real_questions(self):
        rid = self.report('摘要')
        qid = self.ask('--title', '題目', '--option', 'A=甲')
        port = self.start(token='tok')
        self.req(port, '/api/answer', {'answers': [{'question_id': rid, 'text': '意見'},
                                                   {'question_id': qid, 'choice': 'A'}]}, headers=self.TOK)
        text = inbox.format_answers(inbox.take('sess-1', str(self.project)))
        self.assertIn('inbox close', text)
        self.assertIn('使用者選：A 甲', text)
        self.assertEqual([q['id'] for q in inbox.load_questions()], [qid])  # 題目留著等 agent 收，摘要刪掉


class Replies(Base):
    start = Server.start
    req = Server.req
    TOK = {'X-Inbox-Token': 'tok'}

    def reply(self, title='收件匣重開機會不會不見？', body='不會，資料存在磁碟上。'):
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['reply', '--title', title, '--body', body])
        return out.getvalue().split('已放進收件匣：')[1].split()[0]

    def test_reply_is_its_own_kind_and_listed_as_unread(self):
        aid = self.reply()
        q = inbox.load_questions()[0]
        self.assertEqual((q['kind'], q['options'], q['session']), ('reply', [], 'sess-1'))
        self.assertTrue(aid.startswith('a-'))
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['list'])
        self.assertIn('回覆，未讀', out.getvalue())

    def test_dismiss_deletes_reply_and_tells_agent_nothing(self):
        aid = self.reply()
        port = self.start(token='tok')
        code, body = self.req(port, '/api/dismiss', {'ids': [aid]}, headers=self.TOK)
        self.assertEqual((code, json.loads(body)), (200, {'removed': 1}))
        self.assertEqual(inbox.load_questions(), [])
        self.assertEqual(inbox.take('sess-1', str(self.project)), [])

    def test_follow_up_reaches_agent_then_reply_is_gone(self):
        aid = self.reply('tab 可以分頁嗎？')
        port = self.start(token='tok')
        follow = {'answers': [{'question_id': aid, 'text': '手機上也能滑嗎？'}]}
        self.assertEqual(self.req(port, '/api/answer', follow, headers=self.TOK)[0], 200)
        self.assertEqual(self.req(port, '/api/answer', follow, headers=self.TOK)[0], 400)  # 不能送第二次
        with redirect_stdout(io.StringIO()) as out:
            inbox.main(['list'])
        self.assertEqual(out.getvalue(), '')  # 已經從使用者的畫面消失
        text = inbox.format_answers(inbox.take('sess-1', str(self.project)))
        self.assertIn('你對使用者提問的回覆：tab 可以分頁嗎？', text)
        self.assertIn('追問：手機上也能滑嗎？', text)
        self.assertIn('不用再收', text)
        self.assertEqual(inbox.load_questions(), [])
        self.assertEqual([e for e in inbox.read_events() if e.get('question_id') == aid], [])

    def test_reply_follow_up_needs_text_and_has_no_options(self):
        aid = self.reply()
        port = self.start(token='tok')
        for bad in ({'question_id': aid}, {'question_id': aid, 'text': '  '}, {'question_id': aid, 'choice': 'A', 'text': 'x'}):
            self.assertEqual(self.req(port, '/api/answer', {'answers': [bad]}, headers=self.TOK)[0], 400, bad)




def at(*args):
    """當地時間的 time.time()。勿擾時段照機器的當地時間算，測試也用當地時間組。"""
    return datetime(*args).timestamp()


def item(qid, created, kind='ask', **extra):
    return dict({'id': qid, 'kind': kind, 'title': '機密案名 ' + qid, 'created':
                 datetime.fromtimestamp(created).astimezone().isoformat(timespec='seconds'),
                 'answers': [], 'closed': False}, **extra)


class FakeLine:
    """假的 LINE push API：記下每次請求，照排好的回應一個一個回。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append({'url': req.full_url, 'headers': {k.lower(): v for k, v in req.header_items()},
                              'body': json.loads(req.data.decode('utf-8'))})
        response = self.responses.pop(0) if self.responses else 200
        if isinstance(response, BaseException):
            raise response
        if response != 200:
            message = response[1] if isinstance(response, tuple) else 'error'
            code = response[0] if isinstance(response, tuple) else response
            raise urllib.error.HTTPError(req.full_url, code, 'x', {},
                                         io.BytesIO(json.dumps({'message': message}).encode('utf-8')))
        return io.BytesIO(b'{}')


LINE_SETTINGS = {'enabled': True, 'url': 'https://pc.tail1234.ts.net', 'wait_minutes': 30,
                 'quiet_hours': ['23:00', '07:00']}


class LineNotifySettings(unittest.TestCase):
    def test_off_unless_enabled_is_true(self):
        self.assertFalse(inbox.line_notify_settings({})['enabled'])
        self.assertFalse(inbox.line_notify_settings({'line_notify': {'enabled': 'yes'}})['enabled'])
        self.assertTrue(inbox.line_notify_settings({'line_notify': {'enabled': True}})['enabled'])

    def test_defaults(self):
        s = inbox.line_notify_settings({'line_notify': {'enabled': True}})
        self.assertEqual(s['wait_seconds'], 30 * 60)
        self.assertEqual(s['kinds'], ('ask', 'info', 'reply', 'report'))
        self.assertEqual(s['quiet'], (23 * 60, 7 * 60))
        self.assertEqual(s['url'], '')

    def test_url_must_be_plain_origin(self):
        ok = inbox.line_notify_settings({'line_notify': {'url': 'https://pc.tail1234.ts.net/'}})
        self.assertEqual(ok['url'], 'https://pc.tail1234.ts.net')
        bad = inbox.line_notify_settings({'line_notify': {'url': 'https://pc.tail1234.ts.net/?t=secret'}})
        self.assertEqual(bad['url'], '')  # 帶參數（例如 token）的網址不收
        self.assertTrue(bad['url_invalid'])

    def test_quiet_hours_can_be_turned_off(self):
        self.assertIsNone(inbox.line_notify_settings({'line_notify': {'quiet_hours': None}})['quiet'])
        self.assertIsNone(inbox.line_notify_settings({'line_notify': {'quiet_hours': []}})['quiet'])
        self.assertEqual(inbox.line_notify_settings({'line_notify': {'quiet_hours': ['22:30', '06:00']}})['quiet'],
                         (22 * 60 + 30, 6 * 60))
        # 看不懂就用預設，不要因為打錯字就整晚被吵
        self.assertEqual(inbox.line_notify_settings({'line_notify': {'quiet_hours': ['25:00', 'x']}})['quiet'],
                         (23 * 60, 7 * 60))

    def test_kinds_filter_and_bad_wait(self):
        s = inbox.line_notify_settings({'line_notify': {'kinds': ['ask', 'report', 'nope'], 'wait_minutes': 'x'}})
        self.assertEqual(s['kinds'], ('ask', 'report'))
        self.assertEqual(s['wait_seconds'], 30 * 60)

    def test_quiet_hours_span_midnight(self):
        quiet = (23 * 60, 7 * 60)
        self.assertTrue(inbox.in_quiet_hours(datetime(2026, 12, 14, 23, 0), quiet))
        self.assertTrue(inbox.in_quiet_hours(datetime(2026, 12, 14, 3, 0), quiet))
        self.assertTrue(inbox.in_quiet_hours(datetime(2026, 12, 14, 6, 59), quiet))
        self.assertFalse(inbox.in_quiet_hours(datetime(2026, 12, 14, 7, 0), quiet))
        self.assertFalse(inbox.in_quiet_hours(datetime(2026, 12, 14, 22, 59), quiet))
        self.assertTrue(inbox.in_quiet_hours(datetime(2026, 12, 14, 13, 0), (12 * 60, 14 * 60)))
        self.assertFalse(inbox.in_quiet_hours(datetime(2026, 12, 14, 3, 0), None))


class LineNotifyTiming(unittest.TestCase):
    settings = inbox.line_notify_settings({'line_notify': LINE_SETTINGS})

    def test_newest_item_restarts_the_clock(self):
        # 9:12 放一則，原本 9:42 發；9:37 又放一則，延到 10:07，兩則一起發
        items = [item('q1', at(2026, 12, 14, 9, 12)), item('q2', at(2026, 12, 14, 9, 37))]
        self.assertEqual(inbox.due_batch(items[:1], set(), at(2026, 12, 14, 9, 42), self.settings)[0]['id'], 'q1')
        self.assertEqual(inbox.due_batch(items, set(), at(2026, 12, 14, 9, 42), self.settings), [])
        self.assertEqual(inbox.due_batch(items, set(), at(2026, 12, 14, 10, 6), self.settings), [])
        batch = inbox.due_batch(items, set(), at(2026, 12, 14, 10, 7), self.settings)
        self.assertEqual([q['id'] for q in batch], ['q1', 'q2'])

    def test_responded_and_notified_items_are_left_out(self):
        t = at(2026, 12, 14, 9, 0)
        items = [item('q1', t, answers=[{'choice': 'A'}]), item('q2', t, closed=True),
                 item('q3', t), item('r1', t, kind='report'), item('a1', t, kind='reply'), item('i1', t, kind='info')]
        batch = inbox.due_batch(items, {'q3'}, at(2026, 12, 14, 10, 0), self.settings)
        self.assertEqual(sorted(q['id'] for q in batch), ['a1', 'i1', 'r1'])

    def test_notified_items_do_not_restart_the_clock(self):
        # 9:00 那則已經通知過了；9:50 放的新的從 9:50 算，不被舊的影響
        items = [item('q1', at(2026, 12, 14, 9, 0)), item('q2', at(2026, 12, 14, 9, 50))]
        self.assertEqual(inbox.due_batch(items, {'q1'}, at(2026, 12, 14, 10, 10), self.settings), [])
        batch = inbox.due_batch(items, {'q1'}, at(2026, 12, 14, 10, 20), self.settings)
        self.assertEqual([q['id'] for q in batch], ['q2'])

    def test_kinds_not_listed_are_ignored(self):
        settings = inbox.line_notify_settings({'line_notify': dict(LINE_SETTINGS, kinds=['ask'])})
        items = [item('r1', at(2026, 12, 14, 9, 0), kind='report')]
        self.assertEqual(inbox.due_batch(items, set(), at(2026, 12, 14, 12, 0), settings), [])

    def test_quiet_hours_hold_until_seven(self):
        items = [item('q1', at(2026, 12, 14, 22, 50)), item('q2', at(2026, 12, 15, 1, 0))]
        self.assertEqual(inbox.due_batch(items, set(), at(2026, 12, 14, 23, 20), self.settings), [])
        self.assertEqual(inbox.due_batch(items, set(), at(2026, 12, 15, 6, 59), self.settings), [])
        batch = inbox.due_batch(items, set(), at(2026, 12, 15, 7, 0), self.settings)
        self.assertEqual([q['id'] for q in batch], ['q1', 'q2'])

    def test_text_has_counts_and_link_but_no_titles(self):
        now = at(2026, 12, 14, 11, 5)
        batch = [item('q1', at(2026, 12, 14, 10, 32)), item('i1', at(2026, 12, 14, 10, 33), kind='info'),
                 item('r1', at(2026, 12, 14, 10, 34), kind='report')]
        text = inbox.notify_text(batch, self.settings, now)
        self.assertEqual(text, '收件匣：待回答 2 題、完成摘要 1 則（最早一則 10:32 放入，已超過 30 分鐘）\n'
                               'https://pc.tail1234.ts.net/?openExternalBrowser=1')
        self.assertNotIn('機密案名', text)

    def test_text_shows_date_for_older_items_and_no_link_without_url(self):
        settings = inbox.line_notify_settings({'line_notify': {'enabled': True}})
        text = inbox.notify_text([item('a1', at(2026, 12, 14, 22, 50), kind='reply')], settings,
                                 at(2026, 12, 15, 7, 0))
        self.assertEqual(text, '收件匣：回覆你的問題 1 則（最早一則 12/14 22:50 放入，已超過 30 分鐘）')


class LineNotifier(Base):
    """服務裡的通知流程：用假的 LINE API 跑。"""

    def setUp(self):
        super().setUp()
        self.secret = 'SECRET-CHANNEL-TOKEN'
        self.write_secret()
        self.logs = []
        self.settings = inbox.line_notify_settings({'line_notify': LINE_SETTINGS})
        self.items = [item('q1', at(2026, 12, 14, 9, 12)), item('r1', at(2026, 12, 14, 9, 37), kind='report')]
        self.due = at(2026, 12, 14, 10, 7)

    def write_secret(self, token=None):
        inbox.write_json(inbox.line_secret_path(),
                         {'channel_access_token': token or self.secret, 'user_id': 'U1234'})

    def notifier(self, fake):
        return inbox.LineNotifier(self.settings, opener=fake, log=self.logs.append)

    def state(self):
        return json.loads(inbox.notify_state_path().read_text(encoding='utf-8'))

    def test_sends_once_with_count_only(self):
        fake = FakeLine(200)
        n = self.notifier(fake)
        self.assertEqual(n.tick(self.due, self.items), 2)
        self.assertEqual(len(fake.requests), 1)
        req = fake.requests[0]
        self.assertEqual(req['url'], 'https://api.line.me/v2/bot/message/push')
        self.assertEqual(req['headers']['authorization'], 'Bearer ' + self.secret)
        self.assertTrue(req['headers']['x-line-retry-key'])
        self.assertEqual(req['body']['to'], 'U1234')
        text = req['body']['messages'][0]['text']
        self.assertIn('待回答 1 題、完成摘要 1 則', text)
        self.assertNotIn('機密案名', text)
        self.assertEqual(self.state()['notified'], ['q1', 'r1'])
        # 同一批不會再發
        self.assertEqual(n.tick(self.due + 3600, self.items), 0)
        self.assertEqual(len(fake.requests), 1)
        self.assertNotIn(self.secret, ' '.join(self.logs))
        self.assertNotIn(self.secret, inbox.notify_state_path().read_text(encoding='utf-8'))

    def test_waits_for_newest_item(self):
        fake = FakeLine()
        self.assertEqual(self.notifier(fake).tick(at(2026, 12, 14, 10, 0), self.items), 0)
        self.assertEqual(fake.requests, [])

    def test_disabled_or_missing_secret_sends_nothing(self):
        fake = FakeLine()
        off = inbox.LineNotifier(inbox.line_notify_settings({}), opener=fake, log=self.logs.append)
        self.assertEqual(off.tick(self.due, self.items), 0)
        inbox.line_secret_path().unlink()
        n = self.notifier(fake)
        self.assertEqual(n.tick(self.due, self.items), 0)
        self.assertEqual(n.tick(self.due + 30, self.items), 0)
        self.assertEqual(fake.requests, [])
        self.assertEqual(len(self.logs), 1)  # 缺 line.json 只記一次

    def test_network_error_retries_with_same_key(self):
        fake = FakeLine(urllib.error.URLError('down'), urllib.error.URLError('down'), 200)
        n = self.notifier(fake)
        self.assertEqual(n.tick(self.due, self.items), 0)
        self.assertEqual(n.tick(self.due + 30, self.items), 0)
        # 重試期間又進來一則：這次照舊送原本那批，新的那則留給下一批
        later = self.items + [item('q9', self.due + 40)]
        self.assertEqual(n.tick(self.due + 60, later), 2)
        keys = {r['headers']['x-line-retry-key'] for r in fake.requests}
        self.assertEqual(len(keys), 1)
        self.assertEqual(len({r['body']['messages'][0]['text'] for r in fake.requests}), 1)
        self.assertEqual(self.state()['notified'], ['q1', 'r1'])
        self.assertIsNone(self.state()['pending'])
        self.assertEqual(len([m for m in self.logs if '沒送出' in m]), 1)

    def test_retry_survives_restart(self):
        self.assertEqual(self.notifier(FakeLine(urllib.error.URLError('down'))).tick(self.due, self.items), 0)
        key = self.state()['pending']['key']
        fake = FakeLine(200)
        self.assertEqual(self.notifier(fake).tick(self.due + 30, self.items), 2)
        self.assertEqual(fake.requests[0]['headers']['x-line-retry-key'], key)

    def test_conflict_means_already_sent(self):
        n = self.notifier(FakeLine((409, 'The retry key is already accepted')))
        self.assertEqual(n.tick(self.due, self.items), 2)
        self.assertEqual(self.state()['notified'], ['q1', 'r1'])

    def test_rate_limit_and_server_errors_retry(self):
        fake = FakeLine((429, 'The API rate limit has been exceeded. Try again later.'), 500, 200)
        n = self.notifier(fake)
        self.assertEqual(n.tick(self.due, self.items), 0)
        self.assertEqual(n.tick(self.due + 30, self.items), 0)
        self.assertEqual(n.tick(self.due + 60, self.items), 2)
        self.assertEqual(len({r['headers']['x-line-retry-key'] for r in fake.requests}), 1)

    def test_bad_token_pauses_until_secret_changes(self):
        fake = FakeLine((401, 'Authentication failed'), 200)
        n = self.notifier(fake)
        self.assertEqual(n.tick(self.due, self.items), 0)
        self.assertEqual(n.tick(self.due + 30, self.items), 0)
        self.assertEqual(n.tick(self.due + 60, self.items), 0)
        self.assertEqual(len(fake.requests), 1)  # 不反覆重試
        self.assertEqual(len([m for m in self.logs if 'LINE 拒絕' in m]), 1)
        self.write_secret('NEW-TOKEN')
        path = inbox.line_secret_path()
        bumped = path.stat().st_mtime + 5  # 有些檔案系統的時間精度很粗，明確推後
        os.utime(path, (bumped, bumped))
        self.assertEqual(n.tick(self.due + 90, self.items), 2)
        self.assertEqual(fake.requests[1]['headers']['authorization'], 'Bearer NEW-TOKEN')
        self.assertNotIn(self.secret, ' '.join(self.logs))

    def test_quota_pauses_until_next_month(self):
        fake = FakeLine((429, 'You have reached your monthly limit.'), 200)
        n = self.notifier(fake)
        self.assertEqual(n.tick(self.due, self.items), 0)
        self.assertEqual(self.state()['quota_month'], '2026-12')
        later = self.items + [item('q9', at(2026, 12, 20, 9, 0))]
        self.assertEqual(n.tick(at(2026, 12, 20, 12, 0), later), 0)
        self.assertEqual(len(fake.requests), 1)
        # 服務重開也記得這個月用完了
        self.assertEqual(self.notifier(fake).tick(at(2026, 12, 31, 12, 0), later), 0)
        self.assertEqual(len(fake.requests), 1)
        # 下個月 1 日勿擾時段結束後恢復，用完那段時間累積的一起發
        self.assertEqual(self.notifier(fake).tick(at(2027, 1, 1, 7, 0), later), 3)
        self.assertEqual(len([m for m in self.logs if '額度用完' in m]), 1)

    def test_with_real_questions(self):
        qid = self.ask('--title', '要不要上線', '--option', 'A=要', '--option', 'B=不要')
        fake = FakeLine(200)
        # 不設勿擾時段：這個測試跑在幾點都要過
        self.settings = inbox.line_notify_settings({'line_notify': dict(LINE_SETTINGS, quiet_hours=None)})
        n = self.notifier(fake)
        self.assertEqual(n.tick(time.time()), 0)  # 剛放進來，還沒滿 30 分鐘
        self.assertEqual(n.tick(time.time() + 31 * 60), 1)
        self.assertEqual(self.state()['notified'], [qid])
        self.assertNotIn('要不要上線', fake.requests[0]['body']['messages'][0]['text'])

    def test_answered_question_is_not_notified(self):
        qid = self.ask('--title', '要不要上線', '--option', 'A=要')
        self.answer(qid)
        fake = FakeLine(200)
        self.assertEqual(self.notifier(fake).tick(time.time() + 3 * 3600), 0)
        self.assertEqual(fake.requests, [])

    def test_line_test_command(self):
        inbox.write_json(inbox.home() / 'config.json', {'token': 'inbox-token', 'line_notify': LINE_SETTINGS})
        fake = FakeLine(200)
        with mock.patch('urllib.request.urlopen', fake), redirect_stdout(io.StringIO()) as out:
            inbox.main(['line-test'])
        self.assertIn('已送出', out.getvalue())
        text = fake.requests[0]['body']['messages'][0]['text']
        self.assertIn('https://pc.tail1234.ts.net/?openExternalBrowser=1', text)
        self.assertNotIn('inbox-token', text)
        self.assertNotIn(self.secret, out.getvalue())

    def test_line_test_without_secret(self):
        inbox.line_secret_path().unlink()
        with self.assertRaises(SystemExit) as raised:
            inbox.main(['line-test'])
        self.assertIn('line.json', str(raised.exception))



class ServerLog(Base):
    def test_each_line_gets_a_timestamp(self):
        out = io.StringIO()
        stamped = inbox.Stamped(out)
        stamped.write('第一行\n第二')
        stamped.write('行接著寫\n')
        stamped.write('')
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        for line, text in zip(lines, ('第一行', '第二行接著寫')):
            self.assertRegex(line, r'^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] ' + text + '$')

    def test_serve_does_not_start_a_second_server(self):
        with mock.patch.object(inbox, 'server_alive', return_value=True), \
                mock.patch.object(inbox, 'serve') as serve, \
                mock.patch.object(sys, 'stdout', io.StringIO()) as out, \
                mock.patch.object(sys, 'stderr', io.StringIO()):
            inbox.cmd_serve(None)
            serve.assert_not_called()
            self.assertIn('已經有收件匣服務在跑', out.getvalue())


class Autostart(Base):
    def fake_cache(self, versions):
        """做一個假的 plugin 快取：每個版本的 inbox.py 只把自己的版本、參數、資料夾寫進 ran.json。"""
        root = Path(self.tmp.name) / 'cache' / 'claude-pm' / 'inbox'
        record = Path(self.tmp.name) / 'ran.json'
        for v in versions:
            d = root / v / 'inbox'
            d.mkdir(parents=True)
            (d / 'inbox.py').write_text(
                'import json, os, sys\n'
                'print("started")\n'
                'json.dump({"version": %r, "argv": sys.argv[1:], "home": os.environ.get("CLAUDE_INBOX_HOME")},'
                ' open(%r, "w"))\n' % (v, str(record)), encoding='utf-8')
        return root, record

    def test_launcher_runs_newest_cached_version(self):
        root, record = self.fake_cache(['0.7.9', '0.7.10', '0.6.0', 'not-a-version'])
        launcher = inbox.write_launcher(root / '0.7.9' / 'inbox' / 'inbox.py')
        self.assertEqual(launcher, inbox.home() / 'autostart.py')
        env = {k: v for k, v in os.environ.items() if k != 'CLAUDE_INBOX_HOME'}
        done = subprocess.run([sys.executable, str(launcher)], env=env, timeout=60)
        self.assertEqual(done.returncode, 0)
        ran = json.loads(record.read_text())
        self.assertEqual(ran['version'], '0.7.10')  # 照版本號比，不是照字母
        self.assertEqual(ran['argv'], ['serve'])
        self.assertTrue(os.path.samefile(ran['home'], inbox.home()))  # 資料夾跟著啟動程式走（Windows 可能給短檔名）
        self.assertIn('started', (inbox.home() / 'server.log').read_text(encoding='utf-8'))

    def test_launcher_falls_back_when_not_installed_from_cache(self):
        source = Path(self.tmp.name) / 'repo' / 'inbox' / 'inbox.py'
        source.parent.mkdir(parents=True)
        record = Path(self.tmp.name) / 'ran.json'
        source.write_text('import json, sys\njson.dump(sys.argv[1:], open(%r, "w"))\n' % str(record),
                          encoding='utf-8')
        launcher = inbox.write_launcher(source)
        subprocess.run([sys.executable, str(launcher)], timeout=60, check=True)
        self.assertEqual(json.loads(record.read_text()), ['serve'])

    @unittest.skipIf(os.name == 'nt', '這裡測非 Windows 的提示')
    def test_autostart_is_windows_only_elsewhere(self):
        with self.assertRaises(SystemExit) as caught:
            inbox.main(['autostart', 'on'])
        self.assertIn('只支援 Windows', str(caught.exception.code))

    @unittest.skipUnless(os.name == 'nt', '只在 Windows 上跑：實際註冊、查詢、取消工作排程')
    def test_register_status_and_remove_scheduled_task(self):
        name = 'Claude Inbox test %d' % os.getpid()
        with mock.patch.dict(os.environ, {'CLAUDE_INBOX_TASK': name}):
            try:
                for extra, when in (([], '登入時'), (['--at-startup'], '開機時')):
                    with redirect_stdout(io.StringIO()) as out:
                        inbox.main(['autostart', 'on'] + extra)
                    self.assertIn('已設定：' + when, out.getvalue())
                    with redirect_stdout(io.StringIO()) as out:
                        inbox.main(['autostart', 'status'])
                    self.assertIn('已設定：' + when, out.getvalue())
                    self.assertIn(name, out.getvalue())
                    self.assertTrue((inbox.home() / 'autostart.py').is_file())
                # 真的觸發排程：它要能在沒有視窗、沒有我們的環境變數下把服務叫起來
                config = inbox.load_config()
                config['port'] = 7861
                (inbox.home() / 'config.json').write_text(json.dumps(config), encoding='utf-8')
                code, out = inbox.run_powershell('Start-ScheduledTask -TaskName %s\n"ok"' % inbox.ps_quote(name))
                self.assertEqual((code, out), (0, 'ok'))
                up = False
                for _ in range(60):
                    time.sleep(0.5)
                    if inbox.server_alive(inbox.load_config()):
                        up = True
                        break
                log = (inbox.home() / 'server.log').read_text(encoding='utf-8') if (inbox.home() / 'server.log').exists() else ''
                self.assertTrue(up, log)
                self.assertRegex(log, r'\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] 收件匣服務已啟動')
                with redirect_stdout(io.StringIO()):
                    inbox.main(['stop'])
            finally:
                with redirect_stdout(io.StringIO()) as out:
                    inbox.main(['autostart', 'off'])
            self.assertIn('已取消', out.getvalue())
            with redirect_stdout(io.StringIO()) as out:
                inbox.main(['autostart', 'status'])
            self.assertIn('沒有設定', out.getvalue())
            with redirect_stdout(io.StringIO()) as out:
                inbox.main(['autostart', 'off'])
            self.assertIn('本來就沒有', out.getvalue())

class UpdateScriptFile(unittest.TestCase):
    def test_script_is_ascii_with_crlf(self):
        # 非 ASCII 字在 cmd 裡常變亂碼；換行必須是 CRLF，cmd 才解析得對
        data = (Path(__file__).resolve().parent.parent / 'scripts' / 'update-inbox.bat').read_bytes()
        self.assertTrue(data.isascii())
        self.assertNotIn(b'\n', data.replace(b'\r\n', b''))

@unittest.skipUnless(os.name == 'nt', '只在 Windows 上跑')
class UpdateScript(unittest.TestCase):
    """scripts/update-inbox.bat：用假的 claude 與假的各版 inbox.py，確認它挑最新版並依序 stop、start。"""

    def test_picks_newest_version_and_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            fakebin = tmp / 'bin'
            fakebin.mkdir()
            (fakebin / 'claude.cmd').write_text('@echo claude %*\r\n@exit /b 0\r\n', encoding='ascii')
            log = tmp / 'calls.log'
            cache = tmp / 'profile' / '.claude' / 'plugins' / 'cache' / 'claude-pm' / 'inbox'
            for version in ('0.7.9', '0.7.10', '0.6.0', 'not-a-version'):
                d = cache / version / 'inbox'
                d.mkdir(parents=True)
                (d / 'inbox.py').write_text(
                    'import sys\nopen(%r, "a", encoding="utf-8").write("%s " + " ".join(sys.argv[1:]) + "\\n")\n'
                    % (str(log), version), encoding='utf-8')
            env = dict(os.environ, USERPROFILE=str(tmp / 'profile'),
                       PATH=str(fakebin) + os.pathsep + os.environ['PATH'])
            script = Path(__file__).resolve().parent.parent / 'scripts' / 'update-inbox.bat'
            done = subprocess.run(['cmd', '/c', str(script)], input=b'\r\n', env=env,
                                  capture_output=True, timeout=120)
            out = done.stdout.decode('utf-8', 'replace')
            self.assertIn('claude plugin marketplace update claude-pm', out)
            self.assertIn('claude plugin update inbox@claude-pm', out)
            self.assertEqual(log.read_text(encoding='utf-8').split('\n')[:2],
                             ['0.7.10 stop', '0.7.10 start'], out)  # 0.7.10 比 0.7.9 新，不是照字母排
            self.assertNotIn('[ERROR]', out)

if __name__ == '__main__':
    unittest.main()
