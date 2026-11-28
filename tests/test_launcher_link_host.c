/* Real link state machine: native pixels, catalog caching and shared controls. */
#include <assert.h>
#include <stdbool.h>
#include <stdlib.h>
static bool fail_icon_alloc;
static unsigned icon_allocations,icon_live,icon_peak;
static void *icon_test_malloc(size_t n){
 assert(n==12288);if(fail_icon_alloc)return NULL;
 void *p=malloc(n);if(p){++icon_allocations;++icon_live;if(icon_live>icon_peak)icon_peak=icon_live;assert(icon_live<=128);}return p;
}
static void icon_test_free(void *p){if(p){assert(icon_live);--icon_live;}free(p);}
#define malloc icon_test_malloc
#define free icon_test_free
#define main original_link_main
#include "test_link_update_host.c"
#undef main
#undef malloc
#undef free

static mix_frame_t app_frame(unsigned kind,uint32_t sid,const void *p,unsigned n){
 mix_frame_t f={.channel=MIX_CH_APP,.type=kind,.epoch=epoch,.session=sid,.sequence=++seq,.length=n};
 if(n)memcpy(f.payload,p,n);
 handle(&f);return f;
}
static mix_app_entry_t entry(unsigned id){
 mix_app_entry_t e={.mode=1,.icon=1,.cols=64,.rows=20};
 snprintf(e.id,sizeof(e.id),"app-%u",id);snprintf(e.title,sizeof(e.title),"app-%u",id);return e;
}
static mix_frame_t list_entry(unsigned count,unsigned index,uint32_t generation,const mix_app_entry_t *e){
 uint8_t p[128]={1};size_t il=strlen(e->id),tl=strlen(e->title);
 mix_put32(p+1,generation);p[5]=(uint8_t)count;p[6]=(uint8_t)index;p[7]=e->mode;p[8]=e->icon;
 mix_put16(p+9,e->cols);mix_put16(p+11,e->rows);p[13]=(uint8_t)il;p[14]=(uint8_t)tl;
 memcpy(p+15,e->id,il);memcpy(p+15+il,e->title,tl);
 return app_frame(MIX_APP_LIST,apps_request,p,(unsigned)(15+il+tl));
}
static void publish_list(unsigned count,uint32_t generation,bool reverse){
 assert(count<=MIX_APPS_MAX&&apps_request);
 uint8_t p[128]={1};mix_put32(p+1,generation);p[5]=(uint8_t)count;
 if(!count)app_frame(MIX_APP_LIST,apps_request,p,7);
 for(unsigned i=0;i<count;i++){
  mix_app_entry_t e=entry(reverse?count-i-1:i);list_entry(count,i,generation,&e);
 }
 assert(apps_count==count&&apps_generation==generation&&apps_state==MIX_APPS_READY);
 xQueueReset(controlq);
}
static void list_ready(unsigned count){
 if(!apps_request)assert(mix_link_apps_refresh());
 publish_list(count,42,false);
}
static void complete_icon(unsigned index,uint8_t value){
 xQueueReset(controlq);icon_pump();assert(icons.request&&icons.slot==index);
 uint32_t sid=icons.request;
 while(icons.request){
  uint8_t p[512];mix_put32(p,icons.generation);p[4]=(uint8_t)index;
  mix_put16(p+5,(uint16_t)icons.offset);p[7]=0;memset(p+8,value,504);
  unsigned n=MIX_APP_ICON_BYTES-icons.offset;if(n>504)n=504;
  app_frame(MIX_APP_ICON_DATA,sid,p,8+n);
  xQueueReset(controlq);if(icons.request)icon_pump();
 }
 const uint8_t *pixels=mix_link_icon_pixels(icons.generation,index);assert(pixels);
 for(unsigned i=0;i<MIX_APP_ICON_BYTES;i++)assert(pixels[i]==value);
}
static mix_frame_t partial_icon(unsigned index){
 xQueueReset(controlq);icon_pump();assert(icons.request&&icons.slot==index&&icons.waiting);
 uint8_t p[512];mix_put32(p,icons.generation);p[4]=(uint8_t)index;
 mix_put16(p+5,(uint16_t)icons.offset);p[7]=0;memset(p+8,0x5a,504);
 mix_frame_t f=app_frame(MIX_APP_ICON_DATA,icons.request,p,sizeof(p));
 assert(icons.offset==504&&!mix_link_icon_pixels(icons.generation,index));return f;
}
static void icon_status(unsigned index,unsigned status,unsigned length){
 xQueueReset(controlq);icon_pump();assert(icons.waiting&&icons.slot==index);
 uint8_t p[512]={0};mix_put32(p,icons.generation);p[4]=(uint8_t)index;
 mix_put16(p+5,(uint16_t)icons.offset);p[7]=(uint8_t)status;
 app_frame(MIX_APP_ICON_DATA,icons.request,p,length);
}
static void assert_snapshot(unsigned count,uint32_t generation){
 const mix_app_entry_t *entries=NULL;uint32_t actual=0;
 assert(mix_link_app_list(&entries,&actual)==(int)count&&entries==apps&&actual==generation);
}
static void assert_cache_empty(void){
 for(unsigned i=0;i<MIX_APPS_MAX;i++)assert(!icons.pixels[i]&&!icons.state[i]);
 assert(!icons.count&&!icons.request&&!icons.generation);
}
int main(int argc,char **argv){
 assert(argc==2);setup();
 if(!strcmp(argv[1],"icons")){
  list_ready(25);mix_link_icon_watch(42,0,12);assert(!icons.pixels[0]&&icons.count==12);
  icon_pump();mix_frame_t request;assert(saw(MIX_APP_ICON_REQUEST,icons.request,&request));
  uint32_t sid=icons.request,revision=icons.revision;assert(request.length==7&&mix_get16(request.payload+5)==0);
  uint8_t p[512];memcpy(p,request.payload,7);p[7]=0;memset(p+8,0x5a,504);
  app_frame(MIX_APP_ICON_DATA,sid+1,p,512);assert(icons.offset==0);
  p[0]++;app_frame(MIX_APP_ICON_DATA,sid,p,512);assert(icons.offset==0);p[0]--;
  mix_put16(p+5,504);app_frame(MIX_APP_ICON_DATA,sid,p,512);assert(icons.offset==0);mix_put16(p+5,0);
  while(icons.request){
   unsigned offset=icons.offset,n=MIX_APP_ICON_BYTES-offset;if(n>504)n=504;
   mix_put16(p+5,(uint16_t)offset);app_frame(MIX_APP_ICON_DATA,sid,p,8+n);
   if(offset==0)assert(!mix_link_icon_pixels(42,0));
   xQueueReset(controlq);if(icons.request)icon_pump();
  }
  assert(icons.revision==revision+1&&mix_link_icon_pixels(42,0));
  for(unsigned i=0;i<MIX_APP_ICON_BYTES;i++)assert(mix_link_icon_pixels(42,0)[i]==0x5a);
  assert(!mix_link_icon_pixels(43,0)&&!mix_link_icon_pixels(42,12));
  mix_link_icon_watch(42,12,12);assert(mix_link_icon_pixels(42,0));icon_pump();uint32_t next=icons.request;
  app_frame(MIX_APP_ICON_DATA,sid,p,8);assert(icons.request==next&&icons.offset==0);
  mix_put32(p,42);p[4]=12;mix_put16(p+5,0);p[7]=1;app_frame(MIX_APP_ICON_DATA,next,p,8);
  assert(icons.state[12]==ICON_UNAVAILABLE&&!icons.pixels[12]&&!mix_link_icon_pixels(42,12));
  xQueueReset(controlq);icon_pump();p[4]=13;p[7]=0;app_frame(MIX_APP_ICON_DATA,icons.request,p,9);
  assert(icons.state[13]==2&&!icons.pixels[13]); /* malformed data never partially publishes */
  mix_link_icon_watch(42,24,1);xQueueReset(controlq);icon_pump();
  for(int i=0;i<3;i++){now+=2001;xQueueReset(controlq);icon_pump();}
  assert(icons.state[24]==2&&!icons.pixels[24]&&!io_fault);
  mix_link_icon_watch(42,0,12);session=123;icon_pump();assert(!icons.request);session=0;
  controlq->count=controlq->capacity;icon_pump();assert(!icons.waiting&&!io_fault);xQueueReset(controlq);
  unsigned allocations=icon_allocations;controlq->count=controlq->capacity-4;
  icon_pump();assert(!icons.request&&icon_allocations==allocations&&!io_fault);
  controlq->count=controlq->capacity-5;icon_pump();
  assert(icons.waiting&&uxQueueSpacesAvailable(controlq)==4&&!io_fault);xQueueReset(controlq);
  assert(mix_link_apps_refresh());assert(!icons.count&&!icons.request);
  mix_link_icon_watch(42,0,13);assert(!icons.count);
 }else if(!strcmp(argv[1],"iconscache")){
  list_ready(25);mix_link_icon_watch(42,0,12);
  for(unsigned i=0;i<12;i++)complete_icon(i,(uint8_t)(i+1));
  const uint8_t *first=mix_link_icon_pixels(42,0);uint32_t revision=icons.revision;
  icon_pump();assert(!icons.request&&!controlq->count);
  mix_link_icon_watch(42,12,12);complete_icon(12,0x7a);
  mix_link_icon_watch(42,0,12);icon_pump();assert(!icons.request&&!controlq->count);
  assert(mix_link_icon_pixels(42,0)==first&&icons.revision==revision+1);
  /* Leaving for Home/settings/an application preserves all completed pages. */
  mix_link_icon_watch(0,0,0);assert(!icons.count&&mix_link_icon_pixels(42,12));
  list_ready(25);mix_link_icon_watch(42,0,12);icon_pump();
  assert(!icons.request&&!controlq->count&&mix_link_icon_pixels(42,0)==first);
  /* Cancel an incomplete icon, fence its old request, then fetch only the miss. */
  mix_link_icon_watch(42,12,12);icon_pump();uint32_t old=icons.request;assert(icons.slot==13);
  uint8_t p[512];mix_put32(p,42);p[4]=13;mix_put16(p+5,0);p[7]=0;memset(p+8,0x5a,504);
  app_frame(MIX_APP_ICON_DATA,old,p,512);assert(icons.offset==504&&!mix_link_icon_pixels(42,13));
  mix_link_icon_watch(0,0,0);assert(!icons.pixels[13]&&mix_link_icon_pixels(42,12));
  mix_link_icon_watch(42,12,12);xQueueReset(controlq);icon_pump();
  assert(icons.request!=old&&icons.slot==13&&icons.offset==0);
  app_frame(MIX_APP_ICON_DATA,old,p,512);assert(!icons.offset);
  complete_icon(13,0x6b);
  /* A malformed refresh cannot evict the previous valid snapshot. */
  assert(mix_link_apps_refresh());app_frame(MIX_APP_LIST,apps_request,p,1);
  assert(apps_state==MIX_APPS_ERROR&&mix_link_icon_pixels(42,0)==first);
  list_ready(25);assert(mix_link_icon_pixels(42,0)==first);
  /* Reordering in the same generation moves ownership, never reuses indices. */
  unsigned allocations=icon_allocations,live=icon_live;
  assert(mix_link_apps_refresh());publish_list(25,42,true);
  assert(mix_link_icon_pixels(42,24)==first&&!mix_link_icon_pixels(42,0));
  assert(mix_link_icon_pixels(42,12)[0]==0x7a&&mix_link_icon_pixels(42,11)[0]==0x6b);
  assert(icon_allocations==allocations&&icon_live==live);
  mix_link_icon_watch(42,0,12);complete_icon(0,0x11);const uint8_t *reordered=mix_link_icon_pixels(42,0);
  assert(mix_link_apps_refresh());publish_list(25,43,true);
  assert(mix_link_icon_pixels(43,0)==reordered&&mix_link_icon_pixels(43,24)==first);
  assert(!mix_link_icon_pixels(42,0));
  mix_link_icon_watch(43,0,1);icon_pump();assert(!icons.request&&!controlq->count);
  assert(mix_link_apps_refresh());publish_list(0,43,false);assert_cache_empty();assert(!icon_live);
  list_ready(1);mix_link_icon_watch(42,0,1);complete_icon(0,0x33);
  first=mix_link_icon_pixels(42,0);transport_open=false;mix_link_tick(now,&view);
  assert(apps_state==MIX_APPS_OFFLINE&&apps_count==1&&apps_generation==42);
  assert(mix_link_icon_pixels(42,0)==first&&!mix_link_open_registered(0,42));
 }else if(!strcmp(argv[1],"iconslimit")){
  list_ready(MIX_APPS_MAX);
  for(unsigned first=0;first<MIX_APPS_MAX;first+=MIX_APP_ICON_PAGE){
   unsigned count=MIX_APPS_MAX-first;if(count>MIX_APP_ICON_PAGE)count=MIX_APP_ICON_PAGE;
   mix_link_icon_watch(42,first,count);
   for(unsigned i=first;i<first+count;i++)complete_icon(i,(uint8_t)i);
  }
  for(unsigned i=0;i<MIX_APPS_MAX;i++)assert(mix_link_icon_pixels(42,i)&&mix_link_icon_pixels(42,i)[0]==i);
  assert(!mix_link_icon_pixels(42,MIX_APPS_MAX)&&!mix_link_icon_pixels(42,~0u));
  list_ready(MIX_APPS_MAX);
  for(unsigned first=0;first<MIX_APPS_MAX;first+=MIX_APP_ICON_PAGE){
   unsigned count=MIX_APPS_MAX-first;if(count>MIX_APP_ICON_PAGE)count=MIX_APP_ICON_PAGE;
   mix_link_icon_watch(42,first,count);icon_pump();assert(!icons.request&&!controlq->count);
  }
  mix_link_icon_watch(42,~0u,12);assert(!icons.count&&mix_link_icon_pixels(42,127));
  mix_link_icon_watch(42,127,2);assert(!icons.count);
  mix_link_icon_watch(41,0,12);assert(!icons.count);
  const uint8_t *saved[MIX_APPS_MAX];
  for(unsigned i=0;i<MIX_APPS_MAX;i++)saved[i]=mix_link_icon_pixels(42,i);
  unsigned allocations=icon_allocations;
  assert(mix_link_apps_refresh());publish_list(128,43,true);
  for(unsigned i=0;i<MIX_APPS_MAX;i++)assert(mix_link_icon_pixels(43,i)==saved[127-i]);
  assert(icon_allocations==allocations&&icon_live==128&&icon_peak==128);
  assert(mix_link_apps_refresh());publish_list(127,42,false);
  for(unsigned i=0;i<127;i++)assert(mix_link_icon_pixels(42,i)==saved[i]);
  assert(!icons.pixels[127]&&icon_live==127&&icon_allocations==allocations);
  assert(mix_link_apps_refresh());publish_list(128,44,false);
  assert(!mix_link_icon_pixels(44,127));mix_link_icon_watch(44,127,1);complete_icon(127,0xfe);
  assert(icon_live==128&&icon_peak==128&&icon_allocations==allocations+1);
 }else if(!strcmp(argv[1],"iconsmemory")){
  list_ready(2);mix_link_icon_watch(42,0,2);complete_icon(0,0x44);
  fail_icon_alloc=true;icon_pump();assert(icons.state[1]==2&&!icons.request&&!icons.pixels[1]&&!io_fault);
  assert(mix_link_icon_pixels(42,0));icon_pump();assert(!controlq->count);
  fail_icon_alloc=false;mix_link_icon_watch(0,0,0);mix_link_icon_watch(42,0,2);
  complete_icon(1,0x55);assert(mix_link_icon_pixels(42,0));
 }else if(!strcmp(argv[1],"iconsreconnect")){
  list_ready(25);mix_link_icon_watch(42,0,12);complete_icon(0,0x10);complete_icon(1,0x11);
  const uint8_t *first=mix_link_icon_pixels(42,0),*second=mix_link_icon_pixels(42,1);
  mix_link_icon_watch(42,12,12);complete_icon(12,0x1c);const uint8_t *page2=mix_link_icon_pixels(42,12);
  mix_frame_t old=partial_icon(13);uint32_t old_epoch=epoch,old_request=old.session;
  unsigned allocations=icon_allocations;assert(icon_live==4);
  transport_open=false;mix_link_tick(now,&view);
  assert(!online&&!epoch&&apps_state==MIX_APPS_OFFLINE);assert_snapshot(25,42);
  assert(icon_live==3&&!icons.request&&!icons.waiting&&!icons.offset&&!icons.sent_at&&!icons.retries);
  assert(!icons.pixels[13]&&mix_link_icon_pixels(42,0)==first&&mix_link_icon_pixels(42,12)==page2);
  assert(!mix_link_apps_refresh()&&!mix_link_open_registered(0,42));
  mix_link_icon_watch(42,0,12);icon_pump();assert(icons.count==12&&!icons.request&&!controlq->count);
  mix_link_icon_watch(42,12,12);icon_pump();assert(!icons.request&&icon_allocations==allocations);
  transport_open=true;mix_link_tick(now,&view);
  assert(epoch!=old_epoch&&!online&&apps_state==MIX_APPS_OFFLINE);assert_snapshot(25,42);
  assert(!mix_link_open_registered(0,42));
  frame(MIX_CH_CONTROL,MIX_HELLO_ACK,0,4,epoch,++seq);xQueueReset(controlq);
  assert(online&&apps_state==MIX_APPS_LOADING);assert_snapshot(25,42);
  mix_link_icon_watch(42,12,12);icon_pump();assert(!icons.request&&!mix_link_open_registered(12,42));
  old.sequence=++seq;handle(&old);assert(!icons.pixels[13]);
  old.epoch=epoch;old.sequence=++seq;handle(&old);assert(!icons.pixels[13]);
  publish_list(25,42,false);
  assert(mix_link_icon_pixels(42,0)==first&&mix_link_icon_pixels(42,1)==second&&mix_link_icon_pixels(42,12)==page2);
  mix_link_icon_watch(42,12,12);icon_pump();assert(icons.request!=old_request&&icons.slot==13&&!icons.offset);
  /* A current request session cannot make a previous epoch reply valid. */
  mix_frame_t wrong_epoch=old;wrong_epoch.epoch=old_epoch;wrong_epoch.session=icons.request;
  wrong_epoch.sequence=++seq;handle(&wrong_epoch);assert(!icons.offset);
  old.sequence=++seq;handle(&old);assert(!icons.offset);complete_icon(13,0x1d);
  /* A restart without a physical unplug also retains the complete snapshot. */
  old_epoch=epoch;restart_link();assert(epoch!=old_epoch&&!online&&!icons.request);
  assert_snapshot(25,42);assert(mix_link_icon_pixels(42,0)==first&&!mix_link_open_registered(0,42));
  frame(MIX_CH_CONTROL,MIX_HELLO_ACK,0,4,epoch,++seq);publish_list(25,99,true);
  assert_snapshot(25,99);assert(mix_link_icon_pixels(99,24)==first&&mix_link_icon_pixels(99,23)==second);
  assert(mix_link_icon_pixels(99,12)==page2&&mix_link_icon_pixels(99,11)[0]==0x1d);
  assert(!mix_link_icon_pixels(42,0));
  assert(!mix_link_open_registered(24,42)&&mix_link_open_registered(24,99));
  assert(!strcmp(active_entry.id,"app-0"));
 }else if(!strcmp(argv[1],"iconsmetadata")){
  list_ready(8);mix_link_icon_watch(42,0,8);const uint8_t *saved[8];
  for(unsigned i=0;i<8;i++){complete_icon(i,(uint8_t)(0x30+i));saved[i]=mix_link_icon_pixels(42,i);}
  mix_app_entry_t changed[9];changed[0]=entry(7);changed[7]=entry(6);
  for(unsigned i=1;i<=6;i++)changed[i]=entry(i-1);
  strcpy(changed[1].title,"New title");changed[2].mode=0;changed[3].icon=2;
  changed[4].cols=80;changed[5].rows=24;strcpy(changed[6].id,"new-id");
  unsigned allocations=icon_allocations;assert(mix_link_apps_refresh());fail_icon_alloc=true;
  for(unsigned i=0;i<8;i++){
   list_entry(8,i,42,&changed[i]);
   if(i<7){assert_snapshot(8,42);assert(mix_link_icon_pixels(42,0)==saved[0]&&icon_live==8);}
  }
  fail_icon_alloc=false;xQueueReset(controlq);
  assert(apps_state==MIX_APPS_READY&&icon_live==2&&icon_allocations==allocations);
  assert(mix_link_icon_pixels(42,0)==saved[7]&&mix_link_icon_pixels(42,7)==saved[6]);
  for(unsigned i=1;i<=6;i++)assert(!mix_link_icon_pixels(42,i)&&icons.state[i]==ICON_PENDING);
  mix_link_icon_watch(42,0,8);for(unsigned i=1;i<=6;i++)complete_icon(i,(uint8_t)(0x60+i));
  changed[8]=entry(99);assert(mix_link_apps_refresh());
  for(unsigned i=0;i<9;i++)list_entry(9,i,43,&changed[i]);
  assert_snapshot(9,43);assert(icon_live==8&&!mix_link_icon_pixels(43,8));
  mix_link_icon_watch(43,0,9);complete_icon(8,0x99);
  const uint8_t *new_id=mix_link_icon_pixels(43,6);
  assert(mix_link_apps_refresh());list_entry(2,0,44,&changed[6]);list_entry(2,1,44,&changed[0]);
  assert(icon_live==2&&mix_link_icon_pixels(44,0)==new_id&&mix_link_icon_pixels(44,1)==saved[7]);
  assert(!icons.pixels[2]&&!icons.pixels[8]);
 }else if(!strcmp(argv[1],"iconsrefresh")){
  list_ready(3);mix_link_icon_watch(42,0,3);complete_icon(0,0x40);
  const uint8_t *first=mix_link_icon_pixels(42,0);mix_frame_t old=partial_icon(1);
  assert(mix_link_apps_refresh());assert(!icons.request&&!icons.pixels[1]&&icon_live==1);
  uint32_t request=apps_request;mix_app_entry_t e=entry(2);
  mix_frame_t staged=list_entry(3,0,43,&e);
  assert(apps_state==MIX_APPS_LOADING&&apps_staged==1);assert_snapshot(3,42);
  assert(mix_link_icon_pixels(42,0)==first&&!mix_link_open_registered(0,42));
  mix_link_icon_watch(42,0,3);xQueueReset(controlq);icon_pump();assert(!icons.request&&!controlq->count);
  old.sequence=++seq;handle(&old);assert(!icons.pixels[1]);
  /* A malformed or contradictory partial list must not discard cached hits. */
  uint8_t empty[7]={1};mix_put32(empty+1,43);app_frame(MIX_APP_LIST,request,empty,sizeof(empty));
  assert(apps_state==MIX_APPS_ERROR);assert_snapshot(3,42);assert(mix_link_icon_pixels(42,0)==first);
  assert(!mix_link_open_registered(0,42));
  assert(mix_link_apps_refresh());e=entry(2);list_entry(3,0,43,&e);
  now+=5001;xQueueReset(controlq);hybrid_tick();assert(apps_state==MIX_APPS_ERROR);
  assert_snapshot(3,42);assert(mix_link_icon_pixels(42,0)==first);
  assert(mix_link_apps_refresh());assert(apps_request!=request);
  staged.sequence=++seq;handle(&staged);assert(!apps_staged&&apps_state==MIX_APPS_LOADING);
  publish_list(3,43,true);assert(mix_link_icon_pixels(43,2)==first&&!mix_link_icon_pixels(43,0));
  mix_link_icon_watch(43,0,3);icon_pump();uint32_t fresh=icons.request;
  old.sequence=++seq;handle(&old);assert(icons.request==fresh&&!icons.offset);
  /* Request ID, generation, index and offset all remain independently fenced. */
  old.session=fresh;old.sequence=++seq;handle(&old);assert(!icons.offset);
  mix_put32(old.payload,43);old.sequence=++seq;handle(&old);assert(!icons.offset);
  old.payload[4]=0;mix_put16(old.payload+5,504);old.sequence=++seq;handle(&old);assert(!icons.offset);
  complete_icon(0,0x42);assert(mix_link_icon_pixels(43,2)==first);
  /* Losing a connection halfway through a list retains the prior full list. */
  assert(mix_link_apps_refresh());e=entry(99);list_entry(2,0,44,&e);
  transport_open=false;mix_link_tick(now,&view);assert_snapshot(3,43);
  assert(!apps_request&&!apps_staged&&!apps_expected&&!apps_stage_generation&&!apps_at);
  assert(mix_link_icon_pixels(43,2)==first&&icon_live==2);
 }else if(!strcmp(argv[1],"iconsfailures")){
  list_ready(7);mix_link_icon_watch(42,0,7);complete_icon(0,0xa0);
  const uint8_t *first=mix_link_icon_pixels(42,0);
  icon_status(1,1,8);assert(icons.state[1]==ICON_UNAVAILABLE&&!icons.pixels[1]);
  icon_status(2,1,9);assert(icons.state[2]==ICON_RETRY); /* not a valid negative hit */
  icon_status(3,2,8);assert(icons.state[3]==ICON_RETRY);
  icon_status(4,0,7);assert(icons.state[4]==ICON_RETRY);
  xQueueReset(controlq);icon_pump();assert(icons.slot==5);
  for(unsigned i=0;i<3;i++){now+=2001;xQueueReset(controlq);icon_pump();}
  assert(icons.state[5]==ICON_RETRY&&!icons.pixels[5]);
  icon_status(6,0,9);assert(icons.state[6]==ICON_RETRY);
  xQueueReset(controlq);unsigned allocations=icon_allocations;icon_pump();
  assert(!icons.request&&!controlq->count&&icon_allocations==allocations&&icon_live==1);
  mix_link_icon_watch(0,0,0);mix_link_icon_watch(42,0,7);
  for(unsigned i=2;i<7;i++)complete_icon(i,(uint8_t)(0xa0+i));
  assert(icons.state[1]==ICON_UNAVAILABLE&&icon_live==6&&mix_link_icon_pixels(42,0)==first);
  /* A boot-time miss is stable while paging, but every successful catalog
   * refresh is a recovery opportunity, even with unchanged metadata/IDs. */
  list_ready(7);assert(icons.state[1]==ICON_PENDING);
  mix_link_icon_watch(42,0,7);icon_status(1,1,8);
  assert(mix_link_apps_refresh());publish_list(7,43,true);
  assert(icons.state[5]==ICON_PENDING&&!icons.pixels[5]);
  allocations=icon_allocations;mix_link_icon_watch(43,0,7);icon_status(5,1,8);
  assert(icon_allocations==allocations+1&&icons.state[5]==ICON_UNAVAILABLE);
  restart_link();assert(icons.state[5]==ICON_UNAVAILABLE);
  frame(MIX_CH_CONTROL,MIX_HELLO_ACK,0,4,epoch,++seq);publish_list(7,44,true);
  assert(icons.state[5]==ICON_PENDING);mix_link_icon_watch(44,0,7);
  complete_icon(5,0xb1);assert(icon_live==7);
  for(unsigned i=0;i<7;i++)assert(mix_link_icon_pixels(44,i));
  /* A genuinely changed entry still invalidates completed artwork too. */
  assert(mix_link_apps_refresh());
  for(unsigned i=0;i<7;i++){mix_app_entry_t e=entry(6-i);if(i==5)strcpy(e.title,"New artwork");list_entry(7,i,44,&e);}
  assert(icons.state[5]==ICON_PENDING);mix_link_icon_watch(44,0,7);complete_icon(5,0xc1);assert(icon_live==7);
 }else if(!strcmp(argv[1],"controls")){
  list_ready(1);mix_link_set_controls(70,45);controls_pump();
  mix_frame_t frame;assert(saw(MIX_CONTROLS_SET,controls_request,&frame));
  assert(frame.length==2&&frame.payload[0]==70&&frame.payload[1]==45);
  uint32_t first=controls_request;uint8_t p[3]={50,25,0},b=0,v=0;
  app_frame(MIX_CONTROLS_STATE,first+1,p,3);assert(!mix_link_take_controls(&b,&v));
  p[0]=51;app_frame(MIX_CONTROLS_STATE,first,p,3);assert(!controls_confirmed);p[0]=50;
  app_frame(MIX_CONTROLS_STATE,first,p,3);assert(controls_confirmed&&mix_link_take_controls(&b,&v)&&b==50&&v==25);
  assert(!mix_link_take_controls(&b,&v));mix_link_set_controls(50,25);assert(controls_request==first);
  mix_link_set_controls(80,65);controls_pump();assert(controls_request!=first&&!controls_confirmed);
  app_frame(MIX_CONTROLS_STATE,first,p,3);assert(!mix_link_take_controls(&b,&v));
  p[0]=80;p[1]=65;p[2]=1;app_frame(MIX_CONTROLS_STATE,controls_request,p,3);assert(controls_confirmed&&!controls_changed);
  mix_link_set_controls(0,10);assert(controls_brightness==80);
  hybrid_reset();assert(controls_known&&!controls_request&&!controls_confirmed);
  xQueueReset(controlq);controls_pump();assert(saw(MIX_CONTROLS_SET,controls_request,NULL));
  /* Cooling fan mode selection pumps cleanly and clears on matching ACK. */
  xQueueReset(controlq);mix_link_set_fan_mode(3);assert(metrics.linux_fan_mode==3);
  fan_pump();assert(saw(MIX_FAN_MODE_SET,fan_mode_request,&frame)&&frame.length==1&&frame.payload[0]==3);
  uint8_t fp[2]={3,0};app_frame(MIX_FAN_MODE_STATE,fan_mode_request+1,fp,2);assert(fan_mode_pending);
  app_frame(MIX_FAN_MODE_STATE,fan_mode_request,fp,2);assert(!fan_mode_pending&&metrics.linux_fan_mode==3);
  mix_link_set_fan_mode(9);assert(metrics.linux_fan_mode==3);
 }else assert(!"unknown launcher case");
 icon_clear();assert_cache_empty();assert(!icon_live);
 printf("PASS launcher %s\n",argv[1]);return 0;
}
