package io.github.mikeceead.xbscompanion;

import android.content.Context;
import org.json.JSONObject;
import java.util.ArrayList;
import java.util.List;

/** A cursor and dispatch outbox share the same durable preference commit as UI events.
 * The latest UI snapshot is never replaced with a historical observation. */
final class R11eHistoryConsumer {
    static final int MAX_JOURNAL=512_000;
    private R11eHistoryConsumer(){}
    static XbsEvent consume(Context c,XbsSnapshot current,boolean feedback){
        XbsEvent first=null;
        try {
            JSONObject journal=XbsStateStore.historyJournal(c);
            // Reconcile outstanding sends even if the new envelope is a duplicate.
            if(!TaskerEventDispatcher.drain(c,journal))return null;
            R11eEventHistory h=current.history;
            String key=current.observation.keyId;
            long seq=current.observation.sequence;
            String epoch=journal.optString("epoch","");
            long cursor=journal.optLong("cursor",0);
            if(epoch.isEmpty()||!epoch.equals(h.epoch)||!key.equals(journal.optString("key",""))){
                boolean changed=!epoch.isEmpty();
                XbsSnapshot old=XbsStateStore.current(c);
                boolean sameKey=changed?key.equals(journal.optString("key","")):
                    old.observation.authenticated()&&key.equals(old.observation.keyId)&&old.observation.sequence<seq;
                journal.put("epoch",h.epoch).put("key",key);
                List<XbsEvent> notices=new ArrayList<>();
                if(changed){notices.add(gap(h.epoch,seq,"Authenticated history epoch changed"));journal.put("history_gaps",journal.optLong("history_gaps",0)+1);}
                if(!sameKey){
                    journal.put("cursor",seq).put("baseline",compact(current));
                    XbsStateStore.saveHistory(c,current,notices,journal);return null;
                }
                if(!changed){cursor=old.observation.sequence;journal.put("baseline",compact(old));}
                else journal.remove("baseline");
                journal.put("cursor",cursor);
                if(!XbsStateStore.saveHistory(c,current,notices,journal))return null;
            }
            if(seq<cursor)return null;
            XbsSnapshot before=baseline(journal);
            if(cursor<h.floor){
                journal.put("cursor",h.floor).remove("baseline");
                journal.put("history_gaps",journal.optLong("history_gaps",0)+1);
                if(!XbsStateStore.saveHistory(c,current,java.util.Collections.singletonList(gap(h.epoch,h.floor,"Some transitions are outside retained history")),journal))return null;
                cursor=h.floor;before=null;
            }
            for(R11eEventHistory.Record r:h.records){
                if(r.sequence<=cursor)continue;
                List<XbsEvent> events=events(h.epoch,before,r,seq);
                journal.put("cursor",r.sequence).put("baseline",compact(r.snapshot));
                if(feedback&&AppSettings.taskerEventsEnabled(c))TaskerEventDispatcher.enqueue(c,journal,events,r.snapshot);
                if(journal.toString().length()>MAX_JOURNAL-16_384){
                    // Explicit loss, never an indefinitely blocked cursor for an oversized record.
                    journal.remove("outbox");journal.remove("dispatch_snapshot");journal.put("history_gaps",journal.optLong("history_gaps",0)+1);
                    events.add(gap(h.epoch,r.sequence,"Tasker outbox exceeded its bounded capacity"));
                }
                if(!XbsStateStore.saveHistory(c,current,events,journal))return first;
                if(first==null&&!events.isEmpty())first=events.get(0);
                if(feedback){for(XbsEvent event:events){EventFeedbackController.onEvent(c,event);if(event.isImportant())new NotificationController(c).postImportant(event);}}
                if(!TaskerEventDispatcher.drain(c,journal))return first;
                cursor=r.sequence;before=r.snapshot;
            }
            journal.put("cursor",seq).put("baseline",compact(current));
            XbsStateStore.saveHistory(c,current,java.util.Collections.emptyList(),journal);
        }catch(Exception invalid){ExternalEntryStore.record(c,"event_history","journal_unavailable","",false,false);}
        return first;
    }
    static JSONObject compact(XbsSnapshot s)throws Exception{
        JSONObject root=new JSONObject(s.rawJson),event=root.optJSONObject("event"),status=root.optJSONObject("status");
        JSONObject e=new JSONObject(),st=new JSONObject();
        if(event!=null)for(String k:new String[]{"safe_mode","last_change","active","inactive","profiles"})if(event.has(k))e.put(k,event.get(k));
        if(status!=null)for(String k:new String[]{"mode","active_events","active_profiles","daemon_running","config_sha256","disk_config_sha256","config_conflict"})if(status.has(k))st.put(k,status.get(k));
        return new JSONObject().put("event",e).put("status",st).put("available",s.available);
    }
    private static XbsSnapshot baseline(JSONObject journal){JSONObject obj=journal.optJSONObject("baseline");return obj==null?null:XbsSnapshot.parse(obj.toString());}
    private static XbsEvent gap(String epoch,long seq,String reason){return new XbsEvent("history-gap-"+epoch+"-"+seq,"history_gap","runtime","unknown",System.currentTimeMillis()/1000L,"warning",reason,true,"{}");}
    static List<XbsEvent> events(String epoch,XbsSnapshot before,R11eEventHistory.Record r,long latest){
        List<XbsEvent> events=new ArrayList<>();XbsSnapshot after=r.snapshot;
        if(r.newChange&&after.lastChange!=null){XbsEvent e=after.lastChange;events.add(new XbsEvent(e.id,e.type,e.name,e.state,e.timestamp,e.severity,e.message,r.sequence<latest,e.payloadJson));}
        // Availability loss/recovery is not a profile stop/start. For a gap,
        // only explicit newly introduced daemon events are replayable.
        if(before!=null&&before.available&&after.available){
            if(before.paused!=after.paused)add(events,epoch,r,"runtime","runtime",after.paused?"paused":"resumed",latest);
            if(before.safeMode!=after.safeMode)add(events,epoch,r,"safe_mode","safe_mode",after.safeMode?"active":"inactive",latest);
            for(String n:after.active)if(!before.active.contains(n))add(events,epoch,r,"profile",n,"active",latest);
            for(String n:before.active)if(!after.active.contains(n))add(events,epoch,r,"profile",n,"inactive",latest);
        }
        return events;
    }
    private static void add(List<XbsEvent> events,String epoch,R11eEventHistory.Record r,String type,String name,String state,long latest){
        for(XbsEvent e:events)if(e.type.equals(type)&&e.name.equals(name)&&e.state.equals(state))return;
        events.add(new XbsEvent("history-"+epoch+"-"+r.sequence+"-"+type+"-"+name+"-"+state,type,name,state,r.issuedAt,"info",XbsSnapshot.pretty(name)+" "+state,r.sequence<latest,"{}"));
    }
}
