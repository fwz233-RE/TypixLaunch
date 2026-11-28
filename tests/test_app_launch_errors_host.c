/* Production link errors survive terminal close; display errors retain session. */
#define main original_link_main
#include "test_link_update_host.c"
#undef main
static void deliver(mix_frame_t *f){assert(xQueueSend(rxq,f,0)==pdTRUE);mix_link_tick(now,&view);}
static void remote_error(unsigned channel,uint32_t sid,const char *reason){
 mix_frame_t f={.channel=channel,.type=MIX_ERROR,.epoch=epoch,.session=sid,.sequence=++seq};
 f.length=(uint16_t)strlen(reason);memcpy(f.payload,reason,f.length);deliver(&f);
}
int main(int argc,char **argv){
 assert(argc==2||argc==3);setup();
 if(!strcmp(argv[1],"refusal")){
  assert(mix_link_open_app(MIX_APP_SHELL));uint32_t sid=session;
  remote_error(MIX_CH_CONTROL,sid,"terminal already open or close acknowledgement pending");
  assert(closing&&strstr(app_error,"close acknowledgement"));
  frame(MIX_CH_TERMINAL,MIX_CLOSED,sid,0,epoch,++seq);
  assert(!session&&strstr(view.app_error,"close acknowledgement"));
  assert(mix_link_open_app(MIX_APP_SHELL));assert(!app_error[0]);
  remote_error(MIX_CH_CONTROL,sid,"stale failure");assert(!app_error[0]);
  remote_error(MIX_CH_TERMINAL,session,"session creation failed: executable unavailable");
  assert(strstr(app_error,"executable unavailable"));
 }else if(!strcmp(argv[1],"timeout")){
  assert(mix_link_open_app(MIX_APP_SHELL));uint32_t sid=session;tick(now+5001);
  assert(closing&&strstr(view.app_error,"timed out"));
  frame(MIX_CH_TERMINAL,MIX_CLOSED,sid,0,epoch,++seq);
  assert(!view.app_busy&&strstr(view.app_error,"timed out"));
 }else if(!strcmp(argv[1],"exit")){
  assert(mix_link_open_app(MIX_APP_SHELL));opened(session);
  uint8_t p[4];mix_put32(p,127);mix_frame_t f={.channel=MIX_CH_TERMINAL,.type=MIX_EXIT,
   .epoch=epoch,.session=session,.sequence=++seq,.length=4};memcpy(f.payload,p,4);deliver(&f);
  assert(!session&&strstr(app_error,"returned an error")&&!terminal_exit_serial);
  assert(!view.app_busy&&strstr(view.app_error,"returned an error"));
  assert(mix_link_open_app(MIX_APP_SHELL));assert(!app_error[0]);
 }else if(!strcmp(argv[1],"dynamic")){
  apps_state=MIX_APPS_READY;apps_request=0;apps_count=1;apps_generation=42;
  apps[0]=(mix_app_entry_t){.id="desktop",.title="Desktop",.cols=80,.rows=28,.mode=1};
  assert(mix_link_open_registered(0,42));uint32_t held=session;
  remote_error(MIX_CH_APP,held,"display failure: session cleanup is pending");
  assert(!closing&&session==held&&strstr(app_error,"session cleanup"));
  mix_frame_t request;assert(saw(MIX_APP_OPEN,held,&request));
  request.type=MIX_APP_OPENED;request.sequence=++seq;deliver(&request);
  mix_link_display_claimed(false);assert(strstr(app_error,"handoff failed")&&!closing);
  mix_link_display_claimed(true);assert(display_claim_pending);
  remote_error(MIX_CH_CONTROL,held,"old display error");assert(display_claim_pending&&session==held&&!closing);
 }else assert(!"unknown launch error case");
 printf("PASS launch error %s\n",argv[1]);return 0;
}
