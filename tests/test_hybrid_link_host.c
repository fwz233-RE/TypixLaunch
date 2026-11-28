/* Production APP/display state machine with queue and SDK fakes. */
#define main legacy_harness_main
#include "test_link_update_host.c"
#undef main

static mix_frame_t receive_app(unsigned kind,uint32_t sid,const void *p,unsigned n){
    mix_frame_t f={.channel=MIX_CH_APP,.type=kind,.epoch=epoch,.session=sid,.sequence=++seq,.length=n};
    if(n)memcpy(f.payload,p,n);assert(xQueueSend(rxq,&f,0));mix_link_tick(now,&view);return f;
}
static void listed(unsigned total,unsigned index,const char *id,const char *title,unsigned mode){
    uint8_t p[128]={1};mix_put32(p+1,42);p[5]=total;p[6]=index;p[7]=mode;p[8]=1;
    mix_put16(p+9,64);mix_put16(p+11,20);size_t il=strlen(id),tl=strlen(title);
    p[13]=il;p[14]=tl;memcpy(p+15,id,il);memcpy(p+15+il,title,tl);
    receive_app(MIX_APP_LIST,apps_request,p,15+il+tl);
}
static void identity_reply(unsigned kind){
    uint8_t p[5+MIX_APP_ID_MAX];size_t n=active_identity(p);
    receive_app(kind,session,p,n);
}
static mix_frame_t open_dynamic(unsigned mode){
    listed(1,0,"desktop","Linux desktop",mode);xQueueReset(controlq);
    assert(mix_link_open_registered(0,42));mix_frame_t f;assert(saw(MIX_APP_OPEN,session,&f));
    receive_app(MIX_APP_OPENED,session,f.payload,f.length);return f;
}
static void negotiate(void){
    uint8_t v=1;tick(now+1);assert(display_caps_pending);
    receive_app(MIX_DISPLAY_CAPS,1,&v,1);assert(!mix_link_display_supported());
    v=2;receive_app(MIX_DISPLAY_CAPS,0,&v,1);assert(!mix_link_display_supported());
    v=1;receive_app(MIX_DISPLAY_CAPS,0,&v,0);assert(!mix_link_display_supported());
    receive_app(MIX_DISPLAY_CAPS,0,&v,1);assert(mix_link_display_supported());
}
static mix_frame_t start_yield(void){
    xQueueReset(controlq);assert(mix_link_display_yield());mix_frame_t f;
    assert(saw(MIX_DISPLAY_YIELD,session,&f));assert(f.length==9+strlen(active_entry.id));
    assert(mix_get32(f.payload+f.length-4)!=0);return f;
}
static void ack_yield(const mix_frame_t *f){receive_app(MIX_DISPLAY_YIELDED,session,f->payload,f->length);}
static void display_test(void){
    open_dynamic(1);uint32_t held=session;
    assert(display_wanted&&!display_ready&&!mix_link_display_supported());
    mix_link_display_claimed(true);mix_frame_t initial;
    assert(saw(MIX_DISPLAY_CLAIM,session,&initial)&&initial.length==5+strlen(active_entry.id));
    identity_reply(MIX_DISPLAY_CLAIMED);assert(display_ready);
    xQueueReset(controlq);assert(!mix_link_display_yield());
    assert(!closing&&session==held&&!saw(MIX_DISPLAY_RELEASE,session,NULL));
    negotiate();xQueueReset(inputq);
    assert(mix_link_display_input((const uint8_t*)"x",1)&&inputq->count);
    mix_io_t held_input={.generation=epoch,.input_generation=input_generation,
        .tx={.type=MIX_INPUT,.epoch=epoch},.tx_held=true,.length=20,.off=5};
    mix_frame_t first=start_yield();uint32_t first_id=handoff_id;
    assert(io_sync(&held_input)&&!held_input.tx_held&&!held_input.length&&held_input.delimiter_pending);
    assert(!inputq->count&&reset_input&&display_wanted&&display_ready);
    assert(!mix_link_display_input((const uint8_t*)"x",1)&&!mix_link_display_reclaim());
    assert(mix_link_display_yield()&&handoff_id==first_id);
    mix_frame_t wrong=first;wrong.type=MIX_DISPLAY_YIELDED;wrong.epoch--;wrong.sequence=++seq;
    handle(&wrong);assert(!mix_link_display_yielded());
    receive_app(MIX_DISPLAY_YIELDED,session+1,first.payload,first.length);assert(!mix_link_display_yielded());
    wrong=first;wrong.payload[0]++;receive_app(MIX_DISPLAY_YIELDED,session,wrong.payload,wrong.length);
    assert(!mix_link_display_yielded());
    wrong=first;wrong.payload[5]++;receive_app(MIX_DISPLAY_YIELDED,session,wrong.payload,wrong.length);
    assert(!mix_link_display_yielded());
    wrong=first;mix_put32(wrong.payload+wrong.length-4,0);
    receive_app(MIX_DISPLAY_YIELDED,session,wrong.payload,wrong.length);assert(!mix_link_display_yielded());
    receive_app(MIX_DISPLAY_YIELDED,session,first.payload,first.length-1);assert(!mix_link_display_yielded());
    tick(now+5001);assert(session==held&&!closing&&!io_fault&&display_yield_pending);
    receive_app(MIX_ERROR,session,"denied",6);assert(session==held&&!closing&&handoff_id==first_id);
    assert(mix_link_display_yield());ack_yield(&first);
    assert(mix_link_display_yielded()&&!display_wanted&&!display_ready&&view.app_busy&&session==held);
    xQueueReset(controlq);assert(mix_link_display_reclaim());
    assert(display_wanted&&!display_ready&&!saw(MIX_DISPLAY_CLAIM,session,NULL));
    ack_yield(&first);assert(display_wanted&&!display_ready);
    mix_link_display_claimed(false);assert(session==held&&!closing);
    mix_link_display_claimed(true);mix_frame_t claim;
    assert(saw(MIX_DISPLAY_CLAIM,session,&claim)&&claim.length==first.length&&
        !memcmp(claim.payload,first.payload,first.length));
    identity_reply(MIX_DISPLAY_CLAIMED);assert(!display_ready);
    wrong=claim;mix_put32(wrong.payload+wrong.length-4,first_id+1);
    receive_app(MIX_DISPLAY_CLAIMED,session,wrong.payload,wrong.length);assert(!display_ready);
    tick(now+5001);assert(display_claim_pending&&claim_timed_out&&display_wanted&&session==held&&!closing);
    mix_link_display_claimed(true);receive_app(MIX_ERROR,session,"old error",9);
    assert(display_claim_pending&&session==held&&!closing);
    receive_app(MIX_DISPLAY_CLAIMED,session,claim.payload,claim.length);
    assert(display_ready&&!display_is_yielded&&!display_reclaiming&&session==held);
    mix_frame_t second=start_yield();assert(handoff_id!=first_id);
    ack_yield(&first);receive_app(MIX_DISPLAY_CLAIMED,session,claim.payload,claim.length);
    assert(display_yield_pending&&!display_is_yielded);
    ack_yield(&second);assert(mix_link_display_yielded());
    assert(!strcmp(mix_link_notice(),"Linux display ready"));
    pending_update=7;assert(!mix_link_display_reclaim());pending_update=0;
    ota_session=8;assert(!mix_link_display_reclaim());ota_session=0;
    ota_state=MIX_OTA_RECEIVING;assert(!mix_link_display_reclaim());ota_state=MIX_OTA_IDLE;
    assert(mix_link_display_reclaim());mix_link_display_claimed(true);
    assert(saw(MIX_DISPLAY_CLAIM,session,&claim));receive_app(MIX_DISPLAY_CLAIMED,session,claim.payload,claim.length);
    assert(display_ready&&mix_link_display_input((const uint8_t*)"y",1));
    xQueueReset(controlq);controlq->count=controlq->capacity;
    assert(!mix_link_display_yield()&&!io_fault&&!inputq->count);uint32_t queued_id=handoff_id;
    xQueueReset(controlq);mix_frame_t third=start_yield();assert(handoff_id==queued_id);ack_yield(&third);
    uint32_t old_epoch=epoch;xQueueReset(controlq);transport_open=false;tick(now+1);
    assert(!session&&!mix_link_display_supported()&&!mix_link_display_yielded()&&!controlq->count);
    transport_open=true;tick(now+1);assert(epoch!=old_epoch);
    frame(MIX_CH_CONTROL,MIX_HELLO_ACK,0,4,epoch,++seq);
    ack_yield(&third);assert(!session&&!display_wanted);
}
int main(int argc,char **argv){
    assert(argc==2);setup();
    if(!strcmp(argv[1],"manifest")){
        listed(2,0,"shell","Shell",0);assert(!apps_count&&apps_staged==1);
        listed(2,1,"desktop","Desktop",1);assert(apps_count==2&&apps_generation==42);
        assert(mix_link_apps_refresh());listed(2,0,"shell","Shell",0);listed(2,1,"shell","Duplicate",0);
        assert(apps_state==MIX_APPS_ERROR&&apps_count==2);
        assert(mix_link_apps_refresh());listed(1,0,"shell","bad\x1btitle",0);assert(apps_state==MIX_APPS_ERROR);
        assert(mix_link_apps_refresh());listed(1,0,"shell","\xc0\x80",0);assert(apps_state==MIX_APPS_ERROR);
        assert(mix_link_apps_refresh());listed(1,0,".bad","Bad",0);assert(apps_state==MIX_APPS_ERROR);
        assert(mix_link_apps_refresh());listed(1,0,"notes","Notes",2);assert(!mix_link_open_registered(0,42));
    }else if(!strcmp(argv[1],"snapshot")){
        listed(1,0,"desktop","Desktop",1);assert(mix_link_apps_refresh());
        transport_open=false;tick(now+1);assert(apps_count==1&&apps_state==MIX_APPS_OFFLINE);
        assert(!mix_link_open_registered(0,42));transport_open=true;tick(now+1);
        frame(MIX_CH_CONTROL,MIX_HELLO_ACK,0,4,epoch,++seq);assert(!mix_link_open_registered(0,42));
        listed(1,0,"desktop","Desktop",1);assert(mix_link_open_registered(0,42));
    }else if(!strcmp(argv[1],"terminal")){
        mix_frame_t request=open_dynamic(0);assert(terminal_open&&view.app_busy&&saw(MIX_CREDIT,session,NULL));
        uint32_t held=session;mix_link_stop_app();assert(closing&&!terminal_open);
        xQueueReset(controlq);tick(now+500);assert(saw(MIX_APP_STOP,held,NULL));
        uint8_t p[5+MIX_APP_ID_MAX];size_t n=active_identity(p);p[0]++;
        receive_app(MIX_APP_STOPPED,session,p,n);assert(closing&&session==held);
        receive_app(MIX_APP_OPENED,session,request.payload,request.length);assert(!terminal_open);
        identity_reply(MIX_APP_STOPPED);assert(!session&&!view.app_busy);
    }else if(!strcmp(argv[1],"display"))display_test();
    else {
        assert(mix_link_open_app(MIX_APP_SHELL));opened(session);uint32_t held=session;
        uint8_t old[17]={1,2};receive_app(129,session,old,sizeof(old));receive_app(131,0,old,sizeof(old));
        receive_app(123,0,old,3);assert(session==held&&terminal_open&&!closing);
        assert(mix_link_input((const uint8_t*)"x",1)&&mix_link_net_scan());
        assert(!saw(122,0,NULL)&&!saw(132,0,NULL));
    }
    printf("PASS hybrid %s\n",argv[1]);return 0;
}
