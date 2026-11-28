/* Real framebuffer/UI regression coverage; included by the shared host harness.
 * No ESP peripherals, transport READY fabrication or real desktop execution. */
static void boot_test_reset(mix_view_t *v) {
 boot_cancel();v->firmware_on_trial=false;v->linux_display=false;v->app_error[0]=0;
 desktop_test_reset(v);modal=0;notice_visible=false;touch_test=false;
 boot_state=BOOT_OFF;boot_configured=false;boot_visible=false;boot_open_accepted=false;
 boot_target=1;v->linux_online=false;view=*v;
 mix_ui_boot_start(true);assert(boot_state==BOOT_WAIT_HOST);
 mix_ui_boot_update(v,clk,false);mix_ui_tick(v,step(1));no_action();
}
static void boot_test_tick(mix_view_t *v,uint32_t delta,bool owned) {
 step(delta);mix_ui_boot_update(v,clk,owned);
 if(!owned)mix_ui_tick(v,clk);
}
static void boot_test_catalog(mix_view_t *v) {
 boot_test_reset(v);v->linux_online=true;
 boot_test_tick(v,BOOT_LOCAL_GRACE_MS,false);
 assert(boot_state==BOOT_DESKTOP&&desktop_pending&&stop_to_home);
 /* Consuming STOP alone is not an ACK. */
 expect_action(MIX_ACTION_APP_STOP);v->app_busy=true;
 boot_test_tick(v,1,false);assert(stop_to_home);no_action();
 v->app_busy=false;boot_test_tick(v,1,false);
 assert(!stop_to_home&&page==PAGE_APP_CENTER);
 expect_action(MIX_ACTION_APPS_REFRESH);host_apps_state=MIX_APPS_LOADING;
 mix_ui_apps_refresh_result(true);boot_test_tick(v,1,false);no_action();
}
static void boot_test_queue_open(mix_view_t *v) {
 boot_test_catalog(v);host_apps_fill(2,811);
 snprintf(host_apps[1].id,sizeof(host_apps[1].id),"mixos-desktop");
 host_apps[1].mode=MIX_APP_MODE_LINUX_DISPLAY;
 boot_test_tick(v,1,false);
 assert(boot_state==BOOT_OPEN&&!desktop_pending&&page==PAGE_APP);
}
static void boot_test_idle_forever(mix_view_t *v) {
 drain();v->app_busy=v->app_closing=false;
 v->maintenance_busy=false;v->ota_state=0;v->firmware_on_trial=false;
 v->linux_online=true;v->app_error[0]=0;
 if(locked){mix_ui_lock_key();drain();}
 boot_test_tick(v,100001,false);drain();
 if(modal)type("\r");
 mix_ui_boot_start(true); /* Public init is idempotent, even after failure. */
 for(int i=0;i<4;i++){boot_test_tick(v,100001,false);no_action();}
 assert(!boot_active()&&!desktop_pending&&page!=PAGE_APP);
}
static void test_boot_policy_runtime(mix_view_t *v) {
 /* Default and non-power-on resets never arm; an explicit later preference
  * save still cannot change this boot's decision. */
 for(int eligible=0;eligible<2;eligible++) {
  boot_test_reset(v);boot_cancel();boot_configured=false;
  boot_target=eligible?0:1;mix_ui_boot_start(eligible!=0);
  v->linux_online=true;boot_test_tick(v,100001,false);
  assert(boot_state==BOOT_OFF);no_action();
 }
 boot_test_reset(v);
 boot_test_tick(v,BOOT_LOCAL_GRACE_MS-2,false);assert(boot_state==BOOT_WAIT_HOST);no_action();
 boot_test_tick(v,30000,false);assert(boot_state==BOOT_WAIT_HOST);no_action();
 boot_test_tick(v,BOOT_HOST_WAIT_MS,false);
 assert(boot_state==BOOT_DONE&&page==PAGE_HOME&&modal==MODAL_DESKTOP_UNAVAILABLE);no_action();
 boot_test_idle_forever(v);
 /* All real local input can revoke the wait, without activating a Home card
  * underneath it or producing a speculative STOP when no session was owned. */
 for(int local=0;local<8;local++) {
  boot_test_reset(v);
  if(local==0){tap(300,540);assert(!touch_block_until_up);}
  if(local==1)type("4");
  if(local==2)navigation_settings();
  if(local==3)navigation_back();
  if(local==4)mix_ui_home_toggle();
  if(local==5)mix_ui_lock_key();
  if(local==6)mix_ui_app_center();
  if(local==7){go_section(SEC_BOOT);page=PAGE_SETTINGS;}
  assert(!boot_active());
  if(local!=6)no_action();else drain();
  boot_test_idle_forever(v);
 }
 /* Fresh safety guards cancel waiting, catalog refresh and a queued OPEN,
  * including trial state changing before the queued action can be consumed. */
 for(int phase=0;phase<3;phase++)for(int guard=0;guard<3;guard++) {
  if(phase==0)boot_test_reset(v);else if(phase==1)boot_test_catalog(v);else boot_test_queue_open(v);
  v->maintenance_busy=guard==0;v->ota_state=guard==1;v->firmware_on_trial=guard==2;
  boot_test_tick(v,1,false);assert(!boot_active()&&!desktop_pending);
  if(phase)expect_action(MIX_ACTION_APP_STOP);
  no_action();boot_test_idle_forever(v);
 }
 /* Exact identity, mode, live generation and accepted refresh are required. */
 for(int bad=0;bad<7;bad++) {
  boot_test_catalog(v);host_apps_fill(2,812);
  snprintf(host_apps[1].id,sizeof(host_apps[1].id),"%s",bad==0?"mixos-desktop-fake":"mixos-desktop");
  host_apps[1].mode=bad==1?MIX_APP_MODE_TERMINAL:MIX_APP_MODE_LINUX_DISPLAY;
  if(bad==2)host_app_generation=0;
  if(bad==3)host_apps_state=MIX_APPS_ERROR;
  if(bad==4)v->linux_online=false;
  if(bad==5)mix_ui_apps_refresh_result(false);
  if(bad==6){desktop_refresh_accepted=false;boot_test_tick(v,1,false);assert(boot_active());no_action();}
  boot_test_tick(v,bad==6?35000:1,false);
  assert(!boot_active()&&page==PAGE_HOME&&modal==MODAL_DESKTOP_UNAVAILABLE);
  expect_action(MIX_ACTION_APP_STOP);no_action();boot_test_idle_forever(v);
 }
 /* A late/never-completed refresh is bounded, including a busy STOP. */
 boot_test_catalog(v);boot_test_tick(v,35000,false);
 assert(!boot_active());expect_action(MIX_ACTION_APP_STOP);boot_test_idle_forever(v);
 boot_test_reset(v);v->linux_online=true;boot_test_tick(v,3000,false);
 v->app_busy=true;boot_test_tick(v,35000,false);
 assert(!boot_active());expect_action(MIX_ACTION_APP_STOP);no_action();boot_test_idle_forever(v);
 /* Cancellation after OPEN was queued must remove that OPEN, not just hide
  * the screen. After actual admission the same operation requests STOP. */
 for(int taken=0;taken<2;taken++) {
  boot_test_queue_open(v);
  if(taken){expect_action(MIX_ACTION_REGISTERED_OPEN);mix_ui_registered_open_result(true);v->app_busy=true;}
  tap(500,540);assert(!boot_active()&&page==PAGE_HOME);
  expect_action(MIX_ACTION_APP_STOP);no_action();boot_test_idle_forever(v);
 }
 /* Link rejection, async failure/exit, loss and timeout all return locally. */
 for(int failure=0;failure<5;failure++) {
  boot_test_queue_open(v);mix_action_t a;
  assert(mix_ui_take_action(&a)&&a.kind==MIX_ACTION_REGISTERED_OPEN&&a.value==1&&a.generation==811);
  no_action();mix_ui_registered_open_result(failure!=0);v->app_busy=true;
  if(failure==1)snprintf(v->app_error,sizeof(v->app_error),"host startup failed");
  if(failure==2)v->app_busy=false;
  if(failure==3)v->linux_online=false;
  boot_test_tick(v,failure==4?BOOT_OPEN_WAIT_MS:1,false);
  assert(!boot_active()&&page==PAGE_HOME&&modal==MODAL_DESKTOP_UNAVAILABLE);
  expect_action(MIX_ACTION_APP_STOP);no_action();boot_test_idle_forever(v);
 }
 /* Merely publishing linux_display does not mean CLAIM completed. */
 boot_test_queue_open(v);expect_action(MIX_ACTION_REGISTERED_OPEN);mix_ui_registered_open_result(true);
 v->app_busy=true;v->linux_display=true;v->running_app=MIX_APP_DYNAMIC;
 snprintf(v->running_app_id,sizeof(v->running_app_id),"mixos-desktop");
 v->app_mode=MIX_APP_MODE_LINUX_DISPLAY;v->app_generation=811;
 boot_test_tick(v,1,false);assert(boot_state==BOOT_OPEN);no_action();
 boot_test_tick(v,1,true);assert(boot_state==BOOT_DONE);no_action();
 mix_ui_return_home();expect_action(MIX_ACTION_APP_STOP);v->app_busy=false;
 boot_test_tick(v,1,false);assert(page==PAGE_HOME&&!stop_to_home);boot_test_idle_forever(v);
 /* Unsigned elapsed arithmetic is intentional across the millisecond wrap. */
 clk=UINT32_MAX-100;boot_test_reset(v);boot_test_tick(v,BOOT_HOST_WAIT_MS,false);
 assert(!boot_active()&&modal==MODAL_DESKTOP_UNAVAILABLE);boot_test_idle_forever(v);
 puts("boot policy passed: cold-power opt-in, grace/offline wait, one attempt, exact identity/generation, accepted refresh/OPEN, reliable STOP, local cancellation, trial/OTA/maintenance, timeout/wrap and no reentry");
}
static void test_boot_prefs_runtime(mix_view_t *v) {
 desktop_test_reset(v);memset(nvs_store,0,sizeof(nvs_store));memset(nvs_staged,0,sizeof(nvs_staged));
 load_prefs();assert(boot_target==0&&geometry==1&&lock_delay_seconds==30);
 boot_configured=false;mix_ui_boot_start(true);assert(boot_state==BOOT_OFF);
 navigate(PAGE_SETTINGS);go_section(SEC_BOOT);settle(v);
 for(int th=0;th<MIX_THEME_COUNT;th++)for(int lang=0;lang<2;lang++) {
  theme=(uint8_t)th;language=(uint8_t)lang;notice_visible=false;draw_all();present(0,H);
  mix_ui_touch(720,280,true);assert(boot_target==0);no_action();
  assert(screen[250*W+540]==blend565(P.raised,P.text,26));
  mix_ui_touch_cancel();mix_ui_touch(720,280,false);assert(boot_target==0);
  mix_ui_touch(720,280,true);mix_ui_touch(750,280,true);mix_ui_touch(720,280,false);assert(boot_target==0);
  for(int failure=0;failure<3;failure++) {
   if(failure==0)nvs_fail_open=1;
   if(failure==1)nvs_fail_set=1;
   if(failure==2)nvs_fail_commit=1;
   tap(720,280);assert(boot_target==0&&notice_visible&&boot_state==BOOT_OFF);no_action();
   assert(strstr(notice,lang?"保存失败":"Save failed"));
   notice_visible=false;
  }
  tap(720,280);assert(boot_target==1&&notice_visible&&boot_state==BOOT_OFF);no_action();
  uint8_t stored=0;assert(nvs_get_u8(1,"boot",&stored)==ESP_OK&&stored==1);
  /* Other preference writes cannot overwrite startup choice. */
  save_prefs();load_prefs();assert(boot_target==1&&theme==th&&language==lang);
  notice_visible=false;nvs_fail_commit=1;tap(240,280);assert(boot_target==1&&notice_visible);no_action();
  notice_visible=false;tap(240,280);assert(boot_target==0&&boot_state==BOOT_OFF);no_action();
 }
 /* Missing/type/read/open failures and every invalid byte fail closed. */
 nvs_handle_t h;
 for(int val=0;val<256;val++) {
  assert(nvs_open("mixui",NVS_READWRITE,&h)==ESP_OK);
  assert(nvs_set_u8(h,"boot",(uint8_t)val)==ESP_OK&&nvs_commit(h)==ESP_OK);nvs_close(h);
  load_prefs();assert(boot_target==(val==1));
 }
 const char *keys[]={"theme","lang","term","lock_delay","boot"};
 assert(nvs_open("mixui",NVS_READWRITE,&h)==ESP_OK);
 for(unsigned i=0;i<5;i++)assert(nvs_set_u8(h,keys[i],255)==ESP_OK);
 assert(nvs_commit(h)==ESP_OK);nvs_close(h);load_prefs();
 assert(theme==0&&language==0&&geometry==1&&lock_delay_seconds==30&&boot_target==0);
 set_boot_target(1);nvs_fail_get=5;load_prefs();assert(boot_target==0&&geometry==1);
 nvs_fail_open=1;load_prefs();assert(boot_target==0&&geometry==1);
 memset(nvs_store,0,sizeof(nvs_store));load_prefs();notice_visible=false;
 puts("boot preferences passed: default ESP, 256-byte validation, isolated NVS commit/read/open failures, UI rollback, bilingual press/release/cancel and next-boot-only choice");
}
static void test_device_status_runtime(mix_view_t *v) {
 desktop_test_reset(v);navigate(PAGE_SETTINGS);layout_metrics=true;fake_font=true;
 assert(settings_category(5)==SEC_DEVICE&&settings_category(6)==SEC_BOOT&&settings_category(7)==SEC_ABOUT);
 v->keyboard_online=true;v->keyboard_overflows=123;v->free_psram=4*1048576;
 v->audio_ready=true;v->mic_l=0.25f;v->mic_r=0.75f;v->headphone_valid=true;
 v->sensors_checked=0xffff;v->sensors_present=0xaaaa;
 v->linux_online=true;v->linux_cpu=37;v->linux_temp=54;
 v->linux_mem_used_kib=1024*1234;v->linux_mem_total_kib=1024*4096;v->linux_uptime_s=123456;
 snprintf(v->host_ip,sizeof(v->host_ip),"192.168.1.200");view=*v;
 for(int th=0;th<MIX_THEME_COUNT;th++)for(int lang=0;lang<2;lang++) {
  theme=(uint8_t)th;language=(uint8_t)lang;notice_visible=false;
  go_section(SEC_DEVICE);draw_all();present(0,H);memcpy(checkpoint,fb,sizeof(checkpoint));
  mix_ui_touch(480,130,true);assert(device_page==0);
  assert(screen[96*W+400]==blend565(P.raised,P.text,26));
  assert_region_equal(checkpoint,screen,0,CONTENT_H,W,H);
  mix_ui_touch(510,130,true);mix_ui_touch(480,130,false);assert(device_page==0);
  mix_ui_touch(480,130,true);mix_ui_touch_cancel();mix_ui_touch(480,130,false);assert(device_page==0);
  for(int sub=0;sub<3;sub++) {
   tap(160+sub*324,130);assert(device_page==sub);no_action();
   text_count=0;record_text=true;record_body_only=true;draw_all();record_text=false;record_body_only=false;
   assert_layout_text(false);
   for(unsigned i=0;i<text_count;i++)assert(text_calls[i].size>=SET_SMALL);
   for(unsigned i=0;i<settings_button_count;i++) {
    button_region_t r=settings_buttons[i];assert(r.x>=0&&r.x+r.w<=W&&r.y>=0&&r.y+r.h<=CONTENT_H&&r.h==120);
   }
   if(sub==0) {
    assert(recorded_text_has("PSRAM 4.00 MiB"));
    assert(recorded_text_has(lang?"重新同步 123":"Resyncs 123"));
    assert(recorded_text_has("L")&&recorded_text_has("R"));
    assert(fb[380*W+112]==P.accent&&fb[380*W+592]==P.accent);
   } else if(sub==1) {
    for(int i=0;i<16;i++) {
     char value[80];snprintf(value,sizeof(value),"%02d  %s",i,lang?(i%2?"在位":"未连接"):(i%2?"Present":"Absent"));
     assert(recorded_text_has(value));
    }
   } else {
    assert(recorded_text_has("Linux CPU 37%")&&recorded_text_has("54.0 C"));
    assert(recorded_text_has("RAM 1234 / 4096 MiB")&&recorded_text_has("IP 192.168.1.200"));
    assert(recorded_text_has(lang?"运行时间 123456 s":"Uptime 123456 s"));
   }
  }
  go_section(SEC_BOOT);text_count=0;record_text=true;settings_draw();record_text=false;assert_layout_text(false);
 }
 /* Subpage changes end the touch test; all actions keep confirmation and
  * press-origin cancellation. The runtime page preserves live OTA progress. */
 theme=language=0;go_section(SEC_DEVICE);settle(v);tap(100,540);assert(touch_test);
 tap(800,130);assert(device_page==2&&!touch_test);tap(100,540);assert(modal==MIX_ACTION_JOB_START);
 type("\r");expect_action(MIX_ACTION_JOB_START);
 v->job_running=true;settle(v);tap(100,540);assert(modal==MIX_ACTION_JOB_CANCEL);type("\r");expect_action(MIX_ACTION_JOB_CANCEL);
 v->ota_state=1;v->ota_percent=63;mix_ui_tick(v,step(1));
 text_count=0;record_text=true;settings_draw();record_text=false;assert(recorded_text_has("Firmware receiving 63%"));
 v->ota_state=0;v->job_running=false;settle(v);
 tap(500,540);assert(page==PAGE_APP&&current_app==MIX_APP_SHELL);expect_action(MIX_ACTION_APP_OPEN);
 footer_tap(1);expect_action(MIX_ACTION_TERMINAL_CLOSE);layout_metrics=false;
 puts("device status passed: 12 themes, bilingual three fixed subpages, all 16 sensors, audio/keyboard/PSRAM/Linux metrics, 120px feedback targets, footer bounds, diagnostics/terminal and live OTA");
}
