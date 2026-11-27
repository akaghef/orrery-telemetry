"""Deliver through an isolated Herdr server with a synthetic prompt editor."""
import json
import runpy
from pathlib import Path

import pytest
from test_runtime_target_http import HERDR, server, target


ROOT = Path(__file__).resolve().parents[1]
DELIVERY = runpy.run_path(str(ROOT / 'bin/lib/runtime_delivery.py'))


@pytest.mark.parametrize('target',[True],indirect=True)
@pytest.mark.parametrize('barrier',['prepare','editor-prepare','paste',None])
def test_delivery_worker_rechecks_binding_at_each_handoff(target,monkeypatch,barrier):
    terminal=target['terminal']
    live={**target['live'],'launch_id':'fixture','receipt_nonce':'fixture-proof'}
    launch=dict(phase='running',launch_id='fixture',receipt_nonce='fixture-proof',terminal_transport='global-instance')
    state={'start':terminal.process_start}
    effects=[]
    callbacks=[]
    runtime_api={**target['targets'].api,
        'runtime_herdr_api':lambda:HERDR,'process_start':lambda *a,**kw:state['start']}
    worker=object.__new__(DELIVERY['RuntimeDelivery'])
    worker.api=runtime_api
    worker.client=target['client']
    worker.launch=lambda:launch
    worker.live_rows=lambda _:[(None,live)]

    def prepare(*args,**kwargs):
        assert kwargs['admissible'] is True
        if barrier=='prepare':
            state['start']='absent'
        return dict(state='handoff',attempt_id='fixture-attempt',notification='fixture mail')

    worker.prepare=prepare
    worker.callback=lambda *args,**kw:callbacks.append(kw) or kw
    editor=HERDR['module_api']('pane_submission')['HerdrEditor']
    prepare_editor=editor.prepare
    paste=editor.paste
    press=editor.press_key

    def editor_prepare(self,text):
        result=prepare_editor(self,text)
        effects.append('editor-prepare')
        if barrier=='editor-prepare':
            state['start']='absent'
        return result

    def editor_paste(self,text):
        result=paste(self,text)
        effects.append('paste')
        if barrier=='paste':
            state['start']='absent'
        return result

    def editor_press(self,key):
        effects.append('enter')
        return press(self,key)

    monkeypatch.setattr(editor,'prepare',editor_prepare)
    monkeypatch.setattr(editor,'paste',editor_paste)
    monkeypatch.setattr(editor,'press_key',editor_press)
    result=worker.deliver_terminal(99)
    assert effects=={
        'prepare': [],
        'editor-prepare': ['editor-prepare'],
        'paste': ['editor-prepare','paste'],
        None: ['editor-prepare','paste','enter'],
    }[barrier]
    assert len(callbacks)==1
    assert result==dict(confirmed=barrier is None,known_failure=barrier in ('prepare','editor-prepare'))
    if barrier is None:
        assert [json.loads(line) for line in target['received'].read_text().splitlines()]==['fixture mail']
    else:
        assert not target['received'].exists()
