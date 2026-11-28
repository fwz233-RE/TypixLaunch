/* Host-only regressions included after the common UI harness helpers.
 * Exercise the real UI state machine and pixels; no hardware or host desktop.
 * Transport identity/READY/CLAIM and MUX failures have separate test suites. */
static void desktop_test_reset(mix_view_t *v) {
 if(locked)mix_ui_lock_key();
 v->app_busy=v->app_closing=false;
 mix_ui_return_home();drain();mix_ui_tick(v,step(1));
 prepare_home(v);host_apps_fill(2,701);notice_visible=false;
}
static void desktop_test_consent(mix_view_t *v) {
 footer_tap(2);assert(modal==MODAL_DESKTOP&&!desktop_pending);no_action();
 type("\r");assert(!modal&&desktop_pending&&page==PAGE_HOME&&stop_to_home);
 expect_action(MIX_ACTION_APP_STOP);no_action();
 v->app_busy=true;mix_ui_tick(v,step(1));assert(stop_to_home);no_action();
 v->app_busy=false;mix_ui_tick(v,step(1));
 assert(!stop_to_home&&page==PAGE_APP_CENTER&&desktop_pending);
 expect_action(MIX_ACTION_APPS_REFRESH);mix_ui_apps_refresh_result(true);
 host_apps_state=MIX_APPS_LOADING;mix_ui_tick(v,step(1));no_action();
}
static void test_wake_desktop_runtime(mix_view_t *v) {
 desktop_test_reset(v);boot_configured=true;boot_state=BOOT_OFF;boot_visible=false;
 v->linux_online=true;v->app_busy=false;v->app_closing=false;
 mix_ui_wake_power_update(true);mix_ui_wake_desktop(v,clk);assert(boot_state==BOOT_WAIT_HOST&&page==PAGE_HOME);
 /* The wake wait uses the existing local grace period, then refreshes the
  * current catalog before any OPEN. */
 mix_ui_boot_update(v,clk,false);mix_ui_tick(v,step(1));
 mix_ui_boot_update(v,clk+BOOT_LOCAL_GRACE_MS+1,false);assert(boot_state==BOOT_DESKTOP&&desktop_pending);
 mix_ui_tick(v,step(1));
 mix_action_t wake_action;bool refresh_action=false;
 for(int tries=0;tries<4&&!refresh_action;tries++) {
  if(mix_ui_take_action(&wake_action)) {
   if(wake_action.kind==MIX_ACTION_APPS_REFRESH)refresh_action=true;
   else {assert(wake_action.kind==MIX_ACTION_APP_STOP);v->app_busy=false;}
  } else mix_ui_tick(v,step(1));
 }
 assert(refresh_action);
 host_apps_state=MIX_APPS_LOADING;mix_ui_apps_refresh_result(true);
 host_apps_fill(2,900);snprintf(host_apps[1].id,sizeof(host_apps[1].id),"mixos-desktop");
 host_apps[1].mode=MIX_APP_MODE_LINUX_DISPLAY;host_apps_state=MIX_APPS_READY;
 mix_ui_tick(v,step(1));
 assert(boot_state==BOOT_OPEN&&current_app==MIX_APP_DYNAMIC);
 /* A local Escape cancels the one-shot launch and leaves the STOP barrier. */
 mix_ui_key((const uint8_t*)"\033",1);assert(!boot_active()&&!desktop_pending&&page==PAGE_HOME);
 mix_action_t cancel_action;while(mix_ui_take_action(&cancel_action))assert(cancel_action.kind==MIX_ACTION_APP_STOP);
 /* A wake cannot preempt a user-owned application. */
 desktop_test_reset(v);page=PAGE_APP;current_app=MIX_APP_DYNAMIC;v->app_busy=true;
 mix_ui_wake_desktop(v,clk);assert(!desktop_pending&&boot_state==BOOT_DONE);
 v->app_busy=false;mix_ui_return_home();expect_action(MIX_ACTION_APP_STOP);no_action();
 puts("wake desktop passed: unlock-gated state machine, STOP/catalog/exact OPEN, cancellation and no preemption");
}

static void test_desktop_switch_runtime(mix_view_t *v) {
 desktop_test_reset(v);
 /* Merely showing, rejecting or remotely printing confirmation opens nothing. */
 footer_tap(2);assert(modal==MODAL_DESKTOP);no_action();
 mix_ui_notice("Confirm / Enter");mix_terminal_feed((const uint8_t*)"\r",1);
 assert(modal==MODAL_DESKTOP&&!desktop_pending);no_action();
 type("\033");assert(!modal);no_action();
 footer_tap(2);tap(MODAL_CANCEL_X+40,MODAL_BUTTON_Y+40);assert(!modal&&!desktop_pending);no_action();
 for(int bad=0;bad<5;bad++) {
  desktop_test_reset(v);desktop_test_consent(v);
  host_apps_fill(2,702);
  snprintf(host_apps[1].id,sizeof(host_apps[1].id),"%s",bad==0?"desktop-lookalike":"mixos-desktop");
  host_apps[1].mode=bad==1?MIX_APP_MODE_TERMINAL:MIX_APP_MODE_LINUX_DISPLAY;
  if(bad==2)host_apps_state=MIX_APPS_ERROR;
  if(bad==3){v->linux_online=false;host_apps_state=MIX_APPS_OFFLINE;}
  if(bad==4)host_app_generation=0;
  mix_ui_tick(v,step(1));assert(!desktop_pending&&modal==MODAL_DESKTOP_UNAVAILABLE);no_action();
  type("\r");assert(!modal);no_action();
 }
 desktop_test_reset(v);desktop_test_consent(v);
 /* A dequeued refresh that transport refused must not use an old READY list. */
 desktop_refresh_accepted=false;host_apps_fill(2,703);
 snprintf(host_apps[1].id,sizeof(host_apps[1].id),"mixos-desktop");
 host_apps[1].mode=MIX_APP_MODE_LINUX_DISPLAY;
 mix_ui_tick(v,step(1));assert(desktop_pending);no_action();
 mix_ui_apps_refresh_result(false);mix_ui_tick(v,step(1));
 assert(!desktop_pending&&modal==MODAL_DESKTOP_UNAVAILABLE);no_action();
 desktop_test_reset(v);desktop_test_consent(v);
 /* Never use cached READY metadata before this entry's refresh. */
 host_apps_fill(2,703);snprintf(host_apps[1].id,sizeof(host_apps[1].id),"mixos-desktop");
 host_apps[1].mode=MIX_APP_MODE_LINUX_DISPLAY;host_apps_state=MIX_APPS_LOADING;
 mix_ui_tick(v,step(1));assert(desktop_pending);no_action();
 host_apps_state=MIX_APPS_READY;mix_ui_tick(v,step(1));
 mix_action_t a;assert(mix_ui_take_action(&a)&&a.kind==MIX_ACTION_REGISTERED_OPEN&&a.value==1&&a.generation==703);
 assert(!desktop_pending&&current_app==MIX_APP_DYNAMIC&&page==PAGE_APP);
 assert(!strcmp(dynamic_entry.id,"mixos-desktop")&&dynamic_generation==703);no_action();
 /* A changed generation rejects the index, rather than opening another app. */
 host_app_generation++;assert(!mix_link_open_registered((unsigned)a.value,a.generation));
 v->app_busy=true;mix_ui_tick(v,step(1));mix_ui_home_toggle();
 assert(page==PAGE_HOME&&stop_to_home&&!modal);expect_action(MIX_ACTION_APP_STOP);
 mix_ui_return_home();no_action(); /* consumed STOP remains the ACK barrier */
 mix_ui_tick(v,step(1));assert(stop_to_home&&page==PAGE_HOME);no_action();
 v->app_busy=false;mix_ui_tick(v,step(1));assert(!stop_to_home&&page==PAGE_HOME);no_action();
 /* Cancel during STOP, catalog loading, maintenance, OTA, lock or wraparound. */
 for(int cancel=0;cancel<6;cancel++) {
  desktop_test_reset(v);desktop_test_consent(v);
  if(cancel==0)footer_tap(1);
  if(cancel==1)type("\033");
  if(cancel==2)v->maintenance_busy=true;
  if(cancel==3)v->ota_state=1;
  if(cancel==4)mix_ui_lock_key();
  if(cancel==5){desktop_requested_at=UINT32_MAX-100;clk=34900;}
  mix_ui_tick(v,step(1));assert(!desktop_pending);no_action();
 }
 desktop_test_reset(v);
 /* Back/Home and Escape revoke only the pending desktop launch; neither
  * may bypass STOP consumption or accept another Home card before its ACK. */
 for(int cancel=0;cancel<3;cancel++) {
  desktop_test_reset(v);footer_tap(2);type("\r");
  if(cancel<2)footer_tap(cancel);else type("\033");
  assert(!desktop_pending&&stop_to_home);
  expect_action(MIX_ACTION_APP_STOP);v->app_busy=true;mix_ui_tick(v,step(1));
  assert(stop_to_home&&page==PAGE_HOME);no_action();
  v->app_busy=false;mix_ui_tick(v,step(1));no_action();
  assert(page==PAGE_HOME&&!stop_to_home);
 }
 /* Queue-full retry must preserve intent and emit exactly one OPEN later. */
 desktop_test_reset(v);desktop_test_consent(v);
 host_apps_fill(2,704);snprintf(host_apps[1].id,sizeof(host_apps[1].id),"mixos-desktop");
 host_apps[1].mode=MIX_APP_MODE_LINUX_DISPLAY;
 for(int i=0;i<7;i++)queue(MIX_ACTION_INPUT_RESET);
 mix_ui_tick(v,step(1));assert(desktop_pending);
 for(int i=0;i<7;i++){mix_action_t queued;assert(mix_ui_take_action(&queued)&&queued.kind==MIX_ACTION_INPUT_RESET);}
 no_action();
 mix_ui_tick(v,step(1));expect_action(MIX_ACTION_REGISTERED_OPEN);no_action();
 desktop_test_reset(v);
 puts("desktop switch passed: local consent, fixed identity/mode, generation binding, STOP barrier, refresh, cancellation, queue retry and Home return");
}
static void test_modal_background_runtime(mix_view_t *v) {
 desktop_test_reset(v);navigate(PAGE_SETTINGS);layout_metrics=true;fake_font=true;
 const int dialogs[]={MIX_ACTION_JOB_START,MIX_ACTION_JOB_CANCEL,MIX_ACTION_INPUT_RESET,
                      MIX_ACTION_NET_FORGET,MODAL_DESKTOP,MODAL_DESKTOP_UNAVAILABLE};
 for(int th=0;th<MIX_THEME_COUNT;th++)for(int lang=0;lang<2;lang++)for(int d=0;d<6;d++) {
  theme=(uint8_t)th;language=(uint8_t)lang;
  go_section(SEC_DEVICE);device_page=d==2?0:2;modal=0;
  text_count=0;record_text=true;draw_all();record_text=false;
  unsigned background_text_count=text_count;
  memcpy(checkpoint,fb,sizeof(checkpoint));
  modal=dialogs[d];draw_all();
  /* The background keeps its geometry; only the 32% black scrim changes its
   * pixels. It must not shrink or recolour controls as another component. */
  for(int y=0;y<H;y++)for(int x=0;x<W;x++)
   if(!inside(x,y,MODAL_X,MODAL_Y,MODAL_W,MODAL_H))
    assert(fb[y*W+x]==blend565(checkpoint[y*W+x],0,MODAL_SCRIM_ALPHA));
  assert(fb[(MODAL_Y+90)*W+MODAL_X+20]==P.raised&&P.raised!=P.accent);
  assert(fb[(MODAL_BUTTON_Y+16)*W+MODAL_ACCEPT_X+80]==P.raised); /* no filled action */
  text_count=0;record_text=true;draw_all();record_text=false;
  /* Redrawing cannot darken the background again. */
  assert(fb[10*W+10]==blend565(checkpoint[10*W+10],0,MODAL_SCRIM_ALPHA));
  for(unsigned i=background_text_count;i<text_count;i++)if(text_calls[i].y>=MODAL_Y+MODAL_PAD&&
     text_calls[i].y<MODAL_BUTTON_Y&&text_calls[i].x>=MODAL_X+MODAL_PAD){
   assert(text_calls[i].x+text_calls[i].width<=MODAL_X+MODAL_W-MODAL_PAD);
  }
  resolve_modal(false);draw_all();assert(!memcmp(checkpoint,fb,sizeof(checkpoint)));no_action();
  if(d<4){
   modal=dialogs[d];draw_all();resolve_modal(true);expect_action((mix_action_kind_t)dialogs[d]);
   draw_all();assert(!memcmp(checkpoint,fb,sizeof(checkpoint)));no_action();
  }
 }
 layout_metrics=false;theme=language=0;
 int x=MODAL_ACCEPT_X+80,y=MODAL_BUTTON_Y+16;
 assert(MODAL_BUTTON_H==120);
 modal=MIX_ACTION_INPUT_RESET;draw_all();
 mix_ui_touch(x,y,true);assert(modal&&modal_pressed==1);no_action();
 assert(screen[y*W+x]==blend565(P.raised,P.accent,26));
 mix_ui_touch(x+30,y,true);mix_ui_touch(x,y,false);assert(modal);no_action();
 mix_ui_touch(x,y,true);mix_ui_touch_cancel();mix_ui_touch(x,y,false);assert(modal);no_action();
 tap(x,MODAL_BUTTON_Y+MODAL_BUTTON_H);assert(modal);no_action();
 tap(x,MODAL_BUTTON_Y+MODAL_BUTTON_H-1);assert(!modal);expect_action(MIX_ACTION_INPUT_RESET);
 modal=MIX_ACTION_INPUT_RESET;tap(MODAL_CANCEL_X+40,MODAL_BUTTON_Y+MODAL_BUTTON_H-1);assert(!modal);no_action();
 puts("modal background passed: 12 themes, bilingual M3 surface/scrim/text actions, fixed background geometry and accept/reject restoration");
}
static void test_pager_feedback_runtime(mix_view_t *v) {
 desktop_test_reset(v);host_apps_fill(25,720);page=PAGE_APP_CENTER;center_refresh();center_page=1;
 for(int th=0;th<MIX_THEME_COUNT;th++)for(int lang=0;lang<2;lang++) {
  theme=(uint8_t)th;language=(uint8_t)lang;draw_all();present(0,H);
  mix_ui_touch(100,600,true);assert(center_page==1);no_action();
  assert(screen[600*W+50]==blend565(P.card,P.text,26));
  mix_ui_touch(130,600,true);assert(screen[600*W+50]==P.card);
  mix_ui_touch(100,600,false);assert(center_page==1);no_action();
  mix_ui_touch(900,600,true);assert(screen[600*W+800]==blend565(P.card,P.text,26));
  mix_ui_touch(900,600,false);assert(center_page==2&&screen[600*W+800]==P.card);no_action();
  mix_ui_touch(900,600,true);assert(screen[600*W+800]==P.card);
  mix_ui_touch(900,600,false);assert(center_page==2);no_action();
  center_page=1;draw_all();mix_ui_touch(100,600,true);mix_ui_touch_cancel();
  mix_ui_touch(100,600,false);draw_all();assert(center_page==1&&fb[600*W+50]==P.card);no_action();
 }
 theme=language=0;desktop_test_reset(v);
 puts("pager feedback passed: 12 themes, bilingual immediate press/release pixels, disabled and cancelled contacts");
}
