import json
from pathlib import Path
import runpy
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
API = runpy.run_path(str(ROOT / 'bin/agentstack-herdr-compact'))


def fixture(monkeypatch, *, line='❯ ', parent='Parent-Curie'):
    monkeypatch.setenv('AGENTSTACK_PROJECT_KEY', '/project')
    monkeypatch.setenv('AGENT_NAME', 'Parent-Curie')
    target = SimpleNamespace(target=object(), identity=('terminal-fixture', 1), binding={
        'project_key': '/project', 'launch_env': {'PARENT_AGENT': parent},
    })
    targets = SimpleNamespace(client=object(), lookup=lambda name: target,
                              still_current=lambda value: value is target)
    editor = SimpleNamespace(last_observation=SimpleNamespace(
        foreground_process_group_id=900, revision=1, cursor_x=2, cursor_y=0, lines=[line]),
        capture=lambda: SimpleNamespace(editor='claude', empty=line == '❯ ', bracketed=True,
                                        scrolled=False, draft=line.removeprefix('❯ ')))
    return targets, editor


def test_compact_refuses_mismatched_parent_without_observing_editor(monkeypatch, capsys):
    targets, _ = fixture(monkeypatch, parent='Another-Child')

    def no_editor(*args, **kwargs):
        raise AssertionError('unowned child editor was accessed')

    assert API['run'](targets, 'Child-Turing', None, editor_factory=no_editor) == 2
    assert json.loads(capsys.readouterr().out)['reason'] == 'HERDR_TARGET_NOT_OWNED'


def test_compact_refuses_pending_input_and_changed_editor_evidence(monkeypatch, capsys):
    targets, editor = fixture(monkeypatch)
    make_editor = lambda *args, **kwargs: editor
    assert API['run'](targets, 'Child-Turing', None, editor_factory=make_editor) == 0
    digest = json.loads(capsys.readouterr().out)['state_digest']
    editor.last_observation.revision += 1
    assert API['run'](targets, 'Child-Turing', digest, editor_factory=make_editor) == 2
    assert json.loads(capsys.readouterr().out)['reason'] == 'HERDR_TARGET_STATE_CHANGED'

    targets, editor = fixture(monkeypatch, line='❯ unfinished draft')
    assert API['run'](targets, 'Child-Turing', None, editor_factory=make_editor) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed['refusal'] == 'HERDR_TARGET_INPUT_NOT_EMPTY'
    assert API['run'](targets, 'Child-Turing', observed['state_digest'], editor_factory=make_editor) == 2
    assert json.loads(capsys.readouterr().out)['reason'] == 'HERDR_TARGET_INPUT_NOT_EMPTY'


def test_compact_checks_confirmation_again_under_the_submission_lock(monkeypatch, capsys):
    targets, editor = fixture(monkeypatch)
    make_editor = lambda *args, **kwargs: editor
    assert API['run'](targets, 'Child-Turing', None, editor_factory=make_editor) == 0
    digest = json.loads(capsys.readouterr().out)['state_digest']

    def terminal_submit(terminal, admit, text, *, operator, on_wait, claim_handoff):
        assert terminal is editor and admit() and text == '/compact' and operator is True
        assert claim_handoff(resuming=False) is True
        editor.last_observation.revision += 1
        assert claim_handoff(resuming=False) is False
        on_wait('prior_delivery_unconfirmed')
        return 'unknown'

    monkeypatch.setitem(API['run'].__globals__, 'submit_terminal', terminal_submit)
    assert API['run'](targets, 'Child-Turing', digest, editor_factory=make_editor) == 2
    assert json.loads(capsys.readouterr().out)['reason'] == 'HERDR_TARGET_STATE_CHANGED'
