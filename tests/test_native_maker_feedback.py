"""Actual candidate UI methods; no device, model, process, or playback calls."""
import ast
from concurrent.futures import Future
import json
from pathlib import Path
import sys
import tempfile
import textwrap
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT=Path(__file__).parents[1]/'studio'
sys.path.insert(0,str(ROOT/'handheld'))
from native_feedback import related_jobs,work_message,newer_build,note_context,load_context,save_context,session_label,write_draft,read_draft,DRAFT_HEADER,failure_details
from maker_panel import editor_return_label,failed_note_message
SOURCE=ast.parse((ROOT/'handheld/native.py').read_text())
CLASS=next(n for n in SOURCE.body if isinstance(n,ast.ClassDef) and n.name=='Arcade')
NS=dict(time=time,uuid4=uuid4,api=Mock(),sdl=Mock(),editor_return_label=editor_return_label,
        related_jobs=related_jobs,work_message=work_message,newer_build=newer_build,
        note_context=note_context,load_context=load_context,save_context=save_context,session_label=session_label,write_draft=write_draft,read_draft=read_draft,failed_note_message=failed_note_message,failure_details=failure_details)
for n in SOURCE.body:
 if isinstance(n,ast.Assign):
  try:
   value=ast.literal_eval(n.value)
   for target in n.targets:
    if isinstance(target,ast.Name):NS[target.id]=value
  except (ValueError,TypeError):pass
exec(compile(ast.Module(body=[CLASS],type_ignores=[]),str(ROOT/'handheld/native.py'),'exec'),NS)
Arcade=NS['Arcade']

class Pool:
 def __init__(self):self.calls=[]
 def submit(self,*args):
  f=Future();self.calls.append((args,f));return f

class Screen:
 def __init__(self):self.window=2;self.id=2;self.texts=[]
 def wrap(self,text,size,width):return textwrap.wrap(str(text),width=max(1,int(width/(size*.55)))) or ['']
 def text_width(self,text,size,bold=False):return len(text)*size*.5
 def text(self,text,*args,**kwargs):self.texts.append(text)
 def __getattr__(self,k):return Mock()

class MakerTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
 def app(self):
  a=Arcade.__new__(Arcade)
  build=lambda v,p='p',lineage=7:{'version':v,'lineage':lineage,'note':'Rendered traversal checks pass; audio not checked.',
        'game':{'project_id':p,'format':'native','validation':'bounded test','title':'Example game','tagline':'Explore'}}
  attrs=dict(state={'builds':[build(99,'other',99),build(8),build(7)],'projects':{},'turns':[], 'feedback':[], 'native_jobs':[]},
   version=7,mode='edit',view=None,pending=None,capture=None,delivery=None,transcript='',heard='',retry=False,sent_draft=None,
   native_bound_project='p',native_evidence={'id':'e7','project_id':'p','session_id':'s7','version':7,'reused_capture':True},
   native_capture_task=None,native_editor_loading=False,native_editor_intent=None,native_return_label='Back to pause menu',
   native_finish_task=None,native_finish_context=None,native_review_version=None,native_review_page=0,native_review_section='changes',activity_page=0,activity_details=False,native_draft_context=None,
   native_record_prefix='',native_attached=False,native_inputs_released=False,native_input_restore=None,
   native_handoff=SimpleNamespace(editor_open=True,editor_closing=False,session_id='s7',last_status={'project_id':'p','session_id':'s7','build_id':7,'paused':True},
       phase='playing',active=True,playing=True,close_editor=Mock(),update=Mock()),
   base='local-unused',pool=Pool(),draft_path=Path(self.temp.name)/'draft',dirty=False,status='Paused view saved.',
   studio_focus='type',screen_visible=True,screen_guard=SimpleNamespace(last_user_activity=None,resume=Mock()),
   desktop=False,provider_browser=None,input_stream=None,provider_profile={},signin_symbols=False,signin_shift=False,
   bottom=Screen(),top=Screen(),project_history=None,history_request=None,project_request=None,
   voice_available=True,keys=set(),builder_hidden=False,ready_version=None,activity_id=None,stars=[],
   update_audio_launch=Mock(),update_provider=Mock(),update_covers=Mock(),send_controls=Mock(),
   fetch=None,last_fetch=10000,player=None,game=None,audio_launch=None,editing_since=0,
   restore_native_inputs=Mock(),native_confirm_context=None,library_version=None,project_status='',
   provider_status='',screen_browser_paused=False,reader_index=0,reader_page=0,library_archive=False,last_touch=None)
  a.__dict__.update(attrs);return a
 def test_fresh_settings_focuses_connectable_provider(self):
  a=self.app();a.view='settings';a.provider_task=None;a.provider_profile={}
  with patch.dict(NS,providers=SimpleNamespace(LABELS={'chatgpt':'Codex subscription'})):
   self.assertEqual(a.default_focus(),'provider:chatgpt')
 def turn(self,**changes):
  value={'id':'t7','intent':'edit','status':'waiting','target_version':7,'build_version':None,'native_project_id':'p',
         'text':'Clarify the ladder','reply':'An earlier reply','activity':['Checking traversal'],'created':2}
  return {**value,**changes}
 def job(self,**changes):
  return {**{'job_id':'j7','project_id':'p','state':'waiting_resources','created':2,'reason':'Waiting for memory while the game is running: 210 MiB available;640 MiB needed including reserve.',
             'message':'Your game has priority. Building is waiting for enough room.','resources':{'foreground_active':True,'session_id':'s7'},'render_seconds':0},**changes}
 def test_wait_reason_scoped_to_bound_project_and_actual_session(self):
  a=self.app();a.state['native_jobs']=[self.job(project_id='other',reason='Secret other project'),self.job()]
  a.state['turns']=[self.turn()];a.delivery=('edit','t7');a.update_studio_receipt()
  self.assertIn('waiting for you to finish playing',a.status);self.assertNotIn('Secret',a.status)
  a.draw_activity();self.assertNotIn('MiB',' '.join(a.bottom.texts));a.activity_details=True;a.draw_activity();self.assertIn(self.job()['reason'],' '.join(a.bottom.texts))
  self.assertNotIn('Secret',' '.join(a.bottom.texts))
 def test_foreign_session_wait_does_not_claim_current_game_blocks_job(self):
  msg=work_message([self.job(resources={'foreground_active':True,'session_id':'other'})],'Example game','s7')
  self.assertNotIn('finish playing',msg);self.assertIn('more room on the device',msg)
 def test_graphics_wait_explains_closure_without_mutating_game(self):
  a=self.app();a.state['native_jobs']=[self.job(render_seconds=20)]
  a.draw_native_editor();self.assertIn('graphics check',' '.join(a.bottom.texts));self.assertFalse(a.pool.calls)
 def test_activity_before_partial_reply(self):
  a=self.app();a.state['turns']=[self.turn(status='working',reply='Old completed prose')]
  a.draw_native_editor();text=' '.join(a.bottom.texts)
  self.assertIn('Checking traversal',text);self.assertNotIn('Old completed prose',text)
 def test_unrelated_turn_not_selected_for_activity(self):
  a=self.app();a.state['turns']=[self.turn(id='foreign',native_project_id='other',target_version=99,status='working')]
  self.assertIsNone(a.activity_job);a.action('activity');self.assertEqual(a.view,'activity')
 def test_only_same_project_newer_build_offered(self):
  a=self.app();self.assertEqual(a.native_update_build()['version'],8)
  a.action('native_update');self.assertEqual(a.native_review_version,8);self.assertFalse(a.pool.calls)
 def test_reported_checks_and_old_server_fallback(self):
  a=self.app();a.action('native_update');self.assertIn('Rendered traversal',' '.join(a.native_review_lines()))
  a.action('native_review_section');text=' '.join(a.native_review_lines())
  self.assertIn('Builder’s reported status',text);self.assertIn('not available',text)
  a.state['builds'][1]['reported_checks']='Verified two viewport captures; controls untested.'
  self.assertIn('controls untested',' '.join(a.native_review_lines()))
 def test_every_maker_control_dpad_reachable(self):
  a=self.app()
  for voice in [True,False]:
   a.voice_available=voice;a.studio_focus=a.default_focus();seen={a.studio_focus};queue=list(seen)
   while queue:
    start=queue.pop()
    for direction in [(1,0),(-1,0),(0,1),(0,-1)]:
     a.studio_focus=start;a.move_studio_focus(direction=direction)
     if a.studio_focus not in seen:seen.add(a.studio_focus);queue.append(a.studio_focus)
   self.assertEqual(seen,set(a.action_layout()))
 def test_finish_requires_distinct_confirmation_default_is_keep(self):
  a=self.app();a.action('native_finish');self.assertEqual(a.view,'native_finish');self.assertEqual(a.studio_focus,'back');self.assertFalse(a.pool.calls)
  a.action('back');self.assertTrue(a.native_handoff.editor_open);self.assertFalse(a.pool.calls)
 def test_touch_routes_through_same_confirmation(self):
  a=self.app();x,y,w,h=a.action_layout()['native_finish'];a.touch(x+w/2,y+h/2)
  self.assertEqual(a.view,'native_finish');self.assertFalse(a.pool.calls)
  x,y,w,h=a.action_layout()['native_finish_confirm'];a.touch(x+w/2,y+h/2)
  body=a.pool.calls[-1][0][-1];self.assertEqual(body['action'],'stop');self.assertEqual(body['session_id'],'s7')
 def test_finish_ack_does_not_claim_process_ended_or_start_update(self):
  a=self.app();a.action('native_update');a.action('native_update_finish');a.action('native_finish_confirm')
  self.assertEqual(a.native_finish_context['review_version'],8)
  a.native_finish_task.set_result({'session_id':'s7','running':True});a.update_native_editor()
  self.assertIn('Waiting',a.status);self.assertEqual(a.version,7);self.assertEqual(len(a.pool.calls),1)
 def test_stop_timeout_preserves_draft_context_and_allows_retry(self):
  a=self.app();a.save_draft('Ladder entry was unclear');before=dict(a.native_draft_context)
  a.action('native_finish');a.action('native_finish_confirm');a.native_finish_task.set_exception(RuntimeError('timeout'))
  a.update_native_editor();self.assertIn('not confirmed',a.status);self.assertEqual(a.transcript,'Ladder entry was unclear');self.assertEqual(a.native_draft_context,before)
  self.assertIn('native_resume',a.action_layout());self.assertIn('native_finish',a.action_layout())
 def test_changed_generation_cannot_be_stopped_by_old_confirmation(self):
  a=self.app();a.action('native_finish');a.native_handoff.session_id='s8';a.action('native_finish_confirm')
  self.assertFalse(a.pool.calls);self.assertIn('changed',a.status)
 def test_removed_update_never_closes_original_game(self):
  a=self.app();a.action('native_update');a.action('native_update_finish');a.state['builds']=[a.state['builds'][-1]]
  a.action('native_finish_confirm');self.assertFalse(a.pool.calls);self.assertIn('no longer available',a.status)
 def test_actual_return_keeps_old_note_context_and_only_selects_review(self):
  a=self.app();a.save_draft('Look at this moment');a.action('native_update');a.action('native_update_finish');a.action('native_finish_confirm')
  a.restore_from_native('closed')
  self.assertEqual(a.library_version,8);self.assertEqual(a.version,7);self.assertIsNone(a.native_evidence)
  self.assertEqual(a.native_draft_context['evidence_id'],'e7');self.assertEqual(a.transcript,'Look at this moment')
  self.assertIsNone(a.native_finish_task);self.assertEqual(a.view,'game');self.assertEqual(len(a.pool.calls),1)
 def test_old_note_submits_to_old_build_after_new_game_capture(self):
  a=self.app();a.save_draft('Old ladder observation');a.version=8;a.native_evidence={'id':'e8','version':8,'project_id':'p','session_id':'s8'}
  a.native_handoff.session_id='s8';a.submit_words();body=a.pool.calls[-1][0][-1]
  self.assertEqual(body['version'],7);self.assertEqual(body['evidence_id'],'e7')
  a.save_draft('');a.native_handoff.last_status.update(session_id='s8',build_id=8);a.save_draft('New observation');a.submit_words()
  body=a.pool.calls[-1][0][-1];self.assertEqual(body['version'],8);self.assertEqual(body['evidence_id'],'e8')
 def test_persisted_context_and_mismatch_fail_closed(self):
  a=self.app();a.save_draft('Saved unsent note');context=load_context(a.draft_path,a.transcript)
  self.assertEqual(context['version'],7);self.assertEqual(context['evidence_id'],'e7')
  a.native_draft_context=load_context(a.draft_path,'other text');a.submit_words();self.assertFalse(a.pool.calls);self.assertIn('could not be verified',a.status)
 def test_pending_send_can_complete_after_playtest_closes(self):
  a=self.app();a.save_draft('Submitted observation');a.submit_words();sent=a.pending[1]
  a.action('native_finish');a.action('native_finish_confirm');a.restore_from_native('closed');a.native_handoff.editor_open=False
  self.assertIs(a.pending[1],sent);sent.set_result({'id':'t7','kind':'edit'})
  a.update(1);self.assertEqual(a.transcript,'');self.assertIsNone(a.native_draft_context);self.assertEqual(a.delivery,('edit','t7'))
 def test_late_failed_send_preserves_note_after_playtest_closes(self):
  a=self.app();a.save_draft('Keep after failed send');a.submit_words();sent=a.pending[1]
  a.action('native_finish');a.action('native_finish_confirm');a.restore_from_native('closed');a.native_handoff.editor_open=False
  sent.set_exception(RuntimeError('offline'));a.update(1)
  self.assertEqual(a.transcript,'Keep after failed send');self.assertEqual(a.native_draft_context['evidence_id'],'e7');self.assertTrue(a.retry)
 def test_recording_cannot_be_discarded_by_finish(self):
  a=self.app();a.capture=object();a.pending=('recording',Future());a.action('native_finish')
  self.assertIsNone(a.view);self.assertFalse(a.pool.calls)

 def test_first_native_note_record_failure_cannot_leave_unbound_text(self):
  a=self.app()
  with patch('native_feedback.os.fsync',side_effect=OSError('interrupted')):
   with self.assertRaises(OSError):a.save_draft('Build7 ladder')
  self.assertFalse(a.draft_path.exists());self.assertEqual(read_draft(a.draft_path),('',None))
 def test_atomic_replacement_failure_retains_exact_previous_note_and_context(self):
  a=self.app();a.save_draft('Original build7 note');before=a.draft_path.read_bytes()
  with patch('native_feedback.os.replace',side_effect=OSError('replacement interrupted')):
   with self.assertRaises(OSError):a.save_draft('New build7 note')
  self.assertEqual(a.draft_path.read_bytes(),before)
  text,context=read_draft(a.draft_path);self.assertEqual(text,'Original build7 note');self.assertEqual(context['evidence_id'],'e7')
 def test_legacy_generic_and_bound_sidecar_drafts_read_compatibly(self):
  a=self.app();a.draft_path.write_text('Generic old idea')
  self.assertEqual(read_draft(a.draft_path),('Generic old idea',None))
  context={'project_id':'p','version':7,'session_id':'s7','evidence_id':'e7'}
  save_context(a.draft_path,'Generic old idea',context)
  self.assertEqual(read_draft(a.draft_path),('Generic old idea',context))
 def test_one_record_survives_lost_sidecar_and_retains_old_build_on_restart(self):
  a=self.app();a.save_draft('Build7 ladder')
  sidecar=a.draft_path.with_name(a.draft_path.name+'.context.json');self.assertFalse(sidecar.exists())
  a.transcript,a.native_draft_context=read_draft(a.draft_path);a.version=8;a.submit_words()
  body=a.pool.calls[-1][0][-1];self.assertEqual(body['version'],7);self.assertEqual(body['evidence_id'],'e7')
 def test_damaged_new_record_never_becomes_generic(self):
  a=self.app()
  for value in ('{"text":"old note"}', '{"text":"old note","context":7}', '{incomplete'):
   a.draft_path.write_text(DRAFT_HEADER+value);a.transcript,a.native_draft_context=read_draft(a.draft_path)
   a.version=8;a.submit_words();self.assertFalse(a.pool.calls);self.assertTrue(a.native_draft_context['unavailable'])
 def test_lost_directory_sync_ack_retains_complete_bound_record(self):
  a=self.app()
  with patch('native_feedback.os.fsync',side_effect=[None,OSError('directory sync failed')]):
   with self.assertRaises(OSError):a.save_draft('Build7 durable or old')
  text,context=read_draft(a.draft_path);self.assertEqual(text,'Build7 durable or old');self.assertEqual(context['version'],7)
 def test_actual_startup_draft_assignments_show_words_not_record_json(self):
  a=self.app();a.save_draft('Build7 words in the editor')
  init=next(node for node in CLASS.body if isinstance(node,ast.FunctionDef) and node.name=='__init__')
  selected=[node for node in init.body if isinstance(node,ast.Assign) and
            ((isinstance(node.targets[0],ast.Tuple) and any(isinstance(t,ast.Attribute) and t.attr=='native_draft_context' for t in node.targets[0].elts))
             or isinstance(node.targets[0],ast.Attribute) and node.targets[0].attr=='transcript')]
  self.assertEqual(len(selected),2)
  restarted=SimpleNamespace();ns={'self':restarted,'draft_path':a.draft_path,'read_draft':read_draft,'DRAFT_LIMIT':8000}
  exec(compile(ast.Module(body=selected,type_ignores=[]),'actual-startup','exec'),ns)
  self.assertEqual(restarted.transcript,'Build7 words in the editor');self.assertEqual(restarted.native_draft_context['version'],7)
 def test_replacement_applied_but_ack_lost_leaves_complete_new_pair(self):
  a=self.app();a.save_draft('Previous words')
  import native_feedback
  actual=native_feedback.os.replace
  def lost_ack(source,target):actual(source,target);raise OSError('replace acknowledgement lost')
  with patch('native_feedback.os.replace',side_effect=lost_ack):
   with self.assertRaises(OSError):a.save_draft('New words')
  text,context=read_draft(a.draft_path);self.assertEqual(text,'New words');self.assertEqual(context['evidence_id'],'e7')
 def test_file_sync_failure_preserves_existing_complete_pair(self):
  a=self.app();a.save_draft('Original words');before=a.draft_path.read_bytes()
  with patch('native_feedback.os.fsync',side_effect=OSError('file sync failed')):
   with self.assertRaises(OSError):a.save_draft('New words')
  self.assertEqual(a.draft_path.read_bytes(),before);self.assertEqual(read_draft(a.draft_path)[0],'Original words')
 def test_empty_record_clears_note_and_stale_legacy_context(self):
  a=self.app();a.save_draft('Bound note');a.save_draft('')
  self.assertEqual(read_draft(a.draft_path),('',None))
  a.native_handoff.editor_open=False;a.save_draft('Generic new idea');self.assertEqual(read_draft(a.draft_path),('Generic new idea',None))
 def test_empty_voice_does_not_submit_or_overwrite_existing_note(self):
  a=self.app();a.save_draft('Existing note');a.native_record_prefix=a.transcript
  f=Future();f.set_result('');a.pending=('recording',f);a.update(1)
  self.assertEqual(a.transcript,'Existing note');self.assertEqual(a.native_draft_context['version'],7);self.assertFalse(a.pool.calls)
 def test_voice_appends_to_existing_bound_note(self):
  a=self.app();a.save_draft('Existing note');a.native_record_prefix=a.transcript
  f=Future();f.set_result('More detail');a.pending=('recording',f);a.update(1)
  body=a.pool.calls[-1][0][-1];self.assertEqual(body['text'],'Existing note\nMore detail');self.assertEqual(body['evidence_id'],'e7')
 def test_long_checks_change_notes_and_activity_have_reachable_pages(self):
  a=self.app();a.state['builds'][1]['note']='Long change note. '*150
  a.state['builds'][1]['reported_checks']='Long reported check. '*150
  a.action('native_update');self.assertIn('native_review_next',a.action_layout())
  a.action('native_review_next');self.assertEqual(a.native_review_page,1);self.assertIn('native_review_back',a.action_layout())
  a.action('native_review_section');self.assertEqual(a.native_review_page,0);self.assertIn('native_review_next',a.action_layout())
  a.action('back');a.state['turns']=[self.turn(activity=['Long current status. '*250])]
  a.action('activity');self.assertIn('activity_next',a.action_layout());a.action('activity_next');self.assertEqual(a.activity_page,1)
  self.assertIn('activity_back',a.action_layout());a.state['turns']=[];a.draw_activity();self.assertEqual(a.activity_page,0)
 def test_resume_after_failed_stop_clears_old_update_intent(self):
  a=self.app();a.action('native_update');a.action('native_update_finish');a.action('native_finish_confirm')
  a.native_finish_task.set_exception(RuntimeError('timeout'));a.update_native_editor();a.action('native_resume')
  self.assertIsNone(a.native_finish_context);a.native_handoff.close_editor.assert_called_once()
 def test_pause_label_comes_from_current_supervisor_status(self):
  self.assertIn('Game paused',session_label({'paused':True},7))
  self.assertIn('Game running',session_label({'paused':False},7))
  self.assertIn('Checking game pause',session_label({},7))

 def test_dpad_reaches_paged_decision_controls_and_touch_paginates(self):
  a=self.app();a.state['builds'][1]['note']='Many changes. '*200;a.action('native_update')
  for view in ['native_update','native_finish','activity']:
   a.open_view(view)
   if view=='native_finish':a.native_confirm_context={'review_version':8}
   if view=='activity':a.state['turns']=[self.turn(activity=['Many details. '*300])]
   a.studio_focus=a.default_focus();seen={a.studio_focus};queue=list(seen)
   while queue:
    origin=queue.pop()
    for direction in [(1,0),(-1,0),(0,1),(0,-1)]:
     a.studio_focus=origin;a.move_studio_focus(direction=direction)
     if a.studio_focus not in seen:seen.add(a.studio_focus);queue.append(a.studio_focus)
   self.assertEqual(seen,set(a.action_layout()))
  a.open_view('native_update');x,y,w,h=a.action_layout()['native_review_next'];a.touch(x+w/2,y+h/2)
  self.assertEqual(a.native_review_page,1)
 def test_first_atomic_replace_failure_never_retargets_on_restart(self):
  a=self.app()
  import native_feedback
  real=native_feedback.os.replace
  def replace(source,target):
   if Path(target)==a.draft_path:raise OSError('first text interrupted')
   return real(source,target)
  with patch('native_feedback.os.replace',side_effect=replace):
   with self.assertRaises(OSError):a.save_draft('Build7 first note')
  self.assertFalse(a.draft_path.exists());self.assertIsNone(load_context(a.draft_path,''))

if __name__=='__main__':unittest.main()
