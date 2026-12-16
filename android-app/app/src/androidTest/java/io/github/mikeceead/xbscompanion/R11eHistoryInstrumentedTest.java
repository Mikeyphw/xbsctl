package io.github.mikeceead.xbscompanion;

import android.content.Context;
import android.os.Bundle;
import androidx.test.core.app.ApplicationProvider;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;
import org.junit.runner.RunWith;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import static org.junit.Assert.*;

/** Rootless, actual Android preference storage; broadcasts use a controlled host adapter. */
@RunWith(AndroidJUnit4.class)
public final class R11eHistoryInstrumentedTest {
    static final String EPOCH="1234567890abcdef1234567890abcdef", KEY="0123456789abcdef", DIGEST="a".repeat(64);
    static JSONObject row(long sequence,boolean active)throws Exception{
        JSONObject change=new JSONObject().put("type","profile").put("name","manual").put("state",active?"active":"inactive").put("event_id","daemon-42-"+sequence).put("timestamp",1700000000L+sequence);
        return new JSONObject().put("sequence",sequence).put("issued_at",1700000000L+sequence).put("new_change",true)
            .put("event",new JSONObject().put("active",new JSONArray(active?Collections.singletonList("manual"):Collections.emptyList())).put("inactive",new JSONArray(active?Collections.emptyList():Collections.singletonList("manual"))).put("last_change",change))
            .put("status",new JSONObject().put("mode","normal").put("daemon_running",true));
    }
    static XbsSnapshot observation(long sequence,long floor,JSONObject... rows)throws Exception{
        JSONObject latest=rows[rows.length-1];long now=System.currentTimeMillis();
        XbsSnapshot snap=XbsSnapshot.parse(new JSONObject().put("event",latest.getJSONObject("event")).put("status",latest.getJSONObject("status")).put("available",true).toString());
        snap=snap.withObservation(EventBridgeReport.authenticated(now,"hmac-sha256",KEY,sequence,now,DIGEST,false,false));
        snap.history=R11eEventHistory.parse(new JSONObject().put("epoch",EPOCH).put("floor",floor).put("records",new JSONArray(Arrays.asList(rows))),sequence);return snap;
    }
    static void reset(Context c){assertTrue(c.getSharedPreferences("xbs_state",Context.MODE_PRIVATE).edit().clear().commit());}
    static final class Host implements TaskerEventDispatcher.DispatchBackend{
        final List<String> submitted=new ArrayList<>();String token="fixture-host";
        public String identity(Context c,String host){return TaskerHostIdentity.TASKER.equals(host)?token:"";}
        public void send(Context c,String host,String activity,Bundle pass){assertEquals(TaskerHostIdentity.TASKER,host);assertEquals(TaskerEventEditActivity.class.getName(),activity);assertNotNull(TaskerConditionProtocol.sanitizePassThrough(pass));submitted.add(pass.getString("%xbs_event_id"));}
    }
    @Test public void rapidHistoryConsumptionIsOrderedAndDuplicateSafe()throws Exception{
        Context c=ApplicationProvider.getApplicationContext();reset(c);
        try{
            R11eHistoryConsumer.consume(c,observation(1,0,row(1,false)),false);
            XbsSnapshot latest=observation(4,0,row(1,false),row(2,true),row(3,false),row(4,true));
            R11eHistoryConsumer.consume(c,latest,false);
            List<XbsEvent> events=XbsStateStore.events(c);assertEquals(3,events.size());assertEquals("daemon-42-4",events.get(0).id);assertEquals("daemon-42-3",events.get(1).id);assertEquals("daemon-42-2",events.get(2).id);assertTrue(events.get(1).replayed);assertFalse(events.get(0).replayed);
            assertEquals(4L,XbsStateStore.historyJournal(c).getLong("cursor"));
            R11eHistoryConsumer.consume(c,latest,false);assertEquals(3,XbsStateStore.events(c).size());assertTrue(XbsStateStore.current(c).active.contains("manual"));
            R11eHistoryConsumer.consume(c,observation(7,6,row(7,false)),false);assertEquals(7L,XbsStateStore.historyJournal(c).getLong("cursor"));assertEquals(1L,XbsStateStore.historyJournal(c).getLong("history_gaps"));assertTrue(XbsStateStore.events(c).stream().anyMatch(e->"history_gap".equals(e.type)));
        }finally{reset(c);}
    }
    @Test public void interruptedDispatchNeverReplaysAndPendingResumes()throws Exception{
        Context c=ApplicationProvider.getApplicationContext();reset(c);boolean old=AppSettings.taskerEventsEnabled(c);AppSettings.setTaskerEventsEnabled(c,true);
        try{seedInterruptedDispatch(c);verifyInterruptedDispatch(c);}finally{AppSettings.setTaskerEventsEnabled(c,old);reset(c);}
    }
    static void seedInterruptedDispatch(Context c)throws Exception{
        JSONObject j=new JSONObject().put("epoch",EPOCH).put("key",KEY).put("cursor",2L);XbsSnapshot s=observation(2,0,row(1,true),row(2,false));
        XbsEvent a=XbsEvent.fromChange(row(1,true).getJSONObject("event").getJSONObject("last_change"),true),b=XbsEvent.fromChange(row(2,false).getJSONObject("event").getJSONObject("last_change"),false);
        TaskerEventDispatcher.enqueue(c,j,Arrays.asList(a,b),s,new Host());j.getJSONArray("outbox").getJSONObject(0).put("phase","sending");
        assertTrue(XbsStateStore.saveHistory(c,s,Arrays.asList(a,b),j));
    }
    static void verifyInterruptedDispatch(Context c)throws Exception{
        JSONObject recovered=XbsStateStore.historyJournal(c);assertEquals(2L,recovered.getLong("cursor"));Host host=new Host();assertTrue(TaskerEventDispatcher.drain(c,recovered,host));
        assertEquals(Collections.singletonList("daemon-42-2"),host.submitted);JSONObject saved=XbsStateStore.historyJournal(c);assertEquals(1L,saved.getLong("unknown_dispatches"));assertEquals("unknown_after_interruption",saved.getJSONArray("dispatch_receipts").getJSONObject(0).getString("outcome"));assertEquals(0,saved.getJSONArray("outbox").length());
        assertTrue(TaskerEventDispatcher.drain(c,saved,host));assertEquals(1,host.submitted.size());
    }
    @Test public void disjointProfileEditsMergeButConflictsRefuse()throws Exception{
        JSONObject b=new JSONObject("{\"events\":{\"a\":{\"x\":1},\"b\":{\"y\":1}}}");
        JSONObject d=new JSONObject("{\"events\":{\"a\":{\"x\":2},\"b\":{\"y\":1}}}");
        JSONObject c=new JSONObject("{\"events\":{\"a\":{\"x\":1},\"b\":{\"y\":3}}}");
        JSONObject result=R11eConfigMerge.merge(b,d,c).getJSONObject("events");assertEquals(2,result.getJSONObject("a").getInt("x"));assertEquals(3,result.getJSONObject("b").getInt("y"));
        JSONObject inherited=new JSONObject(b.toString());inherited.getJSONObject("events").put("template",new JSONObject().put("quit",true));
        try{R11eConfigMerge.merge(b,d,inherited);fail("Changed inherited behavior silently merged");}catch(IllegalArgumentException expected){assertTrue(expected.getMessage().contains("inherited template"));}
        JSONObject header=new JSONObject(b.toString()).put("header",new JSONObject().put("essentials_allowlist","changed"));
        try{R11eConfigMerge.merge(b,d,header);fail("Changed header silently merged");}catch(IllegalArgumentException expected){assertTrue(expected.getMessage().contains("header"));}
        c.getJSONObject("events").getJSONObject("a").put("x",4);try{R11eConfigMerge.merge(b,d,c);fail("Concurrent edit silently overwritten");}catch(IllegalArgumentException expected){assertTrue(expected.getMessage().contains("events.a.x"));}
    }
    @Test public void changedHostIdentitySuppressesQueuedBroadcast()throws Exception{
        Context c=ApplicationProvider.getApplicationContext();reset(c);boolean old=AppSettings.taskerEventsEnabled(c);AppSettings.setTaskerEventsEnabled(c,true);
        try{JSONObject j=new JSONObject();Host host=new Host();XbsSnapshot s=observation(1,0,row(1,true));TaskerEventDispatcher.enqueue(c,j,Collections.singletonList(s.lastChange),s,host);assertTrue(XbsStateStore.saveHistory(c,s,Collections.singletonList(s.lastChange),j));host.token="new-pin";assertTrue(TaskerEventDispatcher.drain(c,XbsStateStore.historyJournal(c),host));assertTrue(host.submitted.isEmpty());assertEquals("suppressed_host_or_setting",XbsStateStore.historyJournal(c).getString("last_dispatch"));}finally{AppSettings.setTaskerEventsEnabled(c,old);reset(c);}
    }
}
