package io.github.mikeceead.xbscompanion;

import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Bundle;
import org.json.JSONArray;
import org.json.JSONObject;
import java.util.List;

final class TaskerEventDispatcher {
    private static final String[] TASKER_PACKAGES = {"net.dinglisch.android.taskerm", "net.dinglisch.android.tasker"};
    private TaskerEventDispatcher() {}

    interface DispatchBackend {
        String identity(Context c,String host);
        void send(Context c,String host,String activity,Bundle pass);
    }
    private static final DispatchBackend REAL=new DispatchBackend(){
        public String identity(Context c,String host){return TaskerAuthorization.dispatchIdentity(c,host);}
        public void send(Context c,String host,String activity,Bundle pass){sendTo(c,host,activity,pass);}
    };
    /** One pending record per host. A send begun before process death cannot
     * be distinguished from a completed broadcast: report UNKNOWN, never replay it. */
    static void enqueue(Context c,JSONObject journal,List<XbsEvent> events,XbsSnapshot snapshot)throws Exception {
        enqueue(c,journal,events,snapshot,REAL);
    }
    static void enqueue(Context c,JSONObject journal,List<XbsEvent> events,XbsSnapshot snapshot,DispatchBackend backend)throws Exception {
        JSONArray queue=journal.optJSONArray("outbox");if(queue==null)queue=new JSONArray();
        if(queue.length()!=0)throw new IllegalStateException("Outstanding dispatch batch");
        for(XbsEvent event:events)for(String host:TASKER_PACKAGES){
            String identity=backend.identity(c,host);if(identity.isEmpty())continue;
            queue.put(new JSONObject().put("host",host).put("identity",identity).put("event",event.toJson()).put("phase","pending"));
        }
        journal.put("outbox",queue);
        if(queue.length()>0)journal.put("dispatch_snapshot",R11eHistoryConsumer.compact(snapshot));
    }
    static boolean drain(Context c,JSONObject journal)throws Exception{
        return drain(c,journal,REAL);
    }
    static boolean drain(Context c,JSONObject journal,DispatchBackend backend)throws Exception{
        JSONArray queue=journal.optJSONArray("outbox");if(queue==null)return true;
        while(queue.length()>0){
            JSONObject item=queue.getJSONObject(0);String phase=item.getString("phase"),host=item.getString("host");
            String outcome;
            if("sending".equals(phase))outcome="unknown_after_interruption";
            else if(!"pending".equals(phase))throw new IllegalStateException("Unknown dispatch phase");
            else if(!AppSettings.taskerEventsEnabled(c)||!item.getString("identity").equals(backend.identity(c,host)))outcome="suppressed_host_or_setting";
            else {
                XbsEvent event=XbsEvent.fromJson(item.getJSONObject("event"));
                XbsSnapshot snap=XbsSnapshot.parse(journal.getJSONObject("dispatch_snapshot").toString());
                Bundle pass=event==null?null:TaskerConditionProtocol.passThrough(event,snap);
                if(pass==null)outcome="invalid_event_payload";
                else {
                    item.put("phase","sending");if(!XbsStateStore.saveJournal(c,journal))return false;
                    try{backend.send(c,host,TaskerEventEditActivity.class.getName(),pass);outcome="broadcast_submitted";}
                    catch(RuntimeException failure){outcome="unknown_send_failure";}
                }
            }
            JSONArray receipts=journal.optJSONArray("dispatch_receipts");if(receipts==null)receipts=new JSONArray();
            receipts.put(new JSONObject().put("event_id",item.getJSONObject("event").optString("event_id","")).put("host",host).put("outcome",outcome).put("at",System.currentTimeMillis()));
            while(receipts.length()>32)receipts.remove(0);journal.put("dispatch_receipts",receipts);
            queue.remove(0);
            if(queue.length()==0)journal.remove("dispatch_snapshot");
            journal.put("last_dispatch",outcome);
            if(outcome.startsWith("unknown"))journal.put("unknown_dispatches",journal.optLong("unknown_dispatches",0)+1);
            if(!XbsStateStore.saveJournal(c,journal))return false;
            ExternalEntryStore.record(c,"tasker_event_dispatch",outcome,host,"broadcast_submitted".equals(outcome),true);
        }
        return true;
    }
    private static void sendTo(Context c,String host,String activity,Bundle pass){
        Intent intent=new Intent(TaskerConditionProtocol.ACTION_REQUEST_QUERY).setPackage(host);
        intent.putExtra(TaskerConditionProtocol.EXTRA_ACTIVITY,activity);
        if(pass!=null)intent.putExtra(TaskerConditionProtocol.EXTRA_PASS_THROUGH,pass);
        c.sendBroadcast(intent);
    }

    static void eventChanged(Context context, XbsEvent event, XbsSnapshot snapshot) {
        if (!AppSettings.taskerEventsEnabled(context) || event == null) return;
        Bundle pass = TaskerConditionProtocol.passThrough(event, snapshot);
        if (pass != null) sendRequest(context, TaskerEventEditActivity.class.getName(), pass);
        sendRequest(context, TaskerStateEditActivity.class.getName(), null);
    }

    static void stateChanged(Context context) {
        if (!AppSettings.taskerEventsEnabled(context)) return;
        sendRequest(context, TaskerStateEditActivity.class.getName(), null);
    }

    private static void sendRequest(Context context, String activity, Bundle passThrough) {
        PackageManager pm = context.getPackageManager();
        for (String packageName : TASKER_PACKAGES) {
            try {
                pm.getPackageInfo(packageName, 0);
                if (!TaskerAuthorization.trustedHost(context, packageName)) continue;
                Intent intent = new Intent(TaskerConditionProtocol.ACTION_REQUEST_QUERY);
                intent.setPackage(packageName);
                intent.putExtra(TaskerConditionProtocol.EXTRA_ACTIVITY, activity);
                if (passThrough != null) intent.putExtra(TaskerConditionProtocol.EXTRA_PASS_THROUGH, passThrough);
                context.sendBroadcast(intent);
            } catch (PackageManager.NameNotFoundException ignored) {}
        }
    }
}
