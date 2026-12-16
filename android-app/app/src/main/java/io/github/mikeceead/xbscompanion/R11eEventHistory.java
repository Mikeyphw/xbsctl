package io.github.mikeceead.xbscompanion;

import org.json.JSONArray;
import org.json.JSONObject;
import java.util.ArrayList;
import java.util.List;

/** Validated history is attached only to an authenticated root-verifier observation. */
final class R11eEventHistory {
    static final int MAX_RECORDS=64, MAX_CHARS=96_000;
    final String epoch;
    final long floor;
    final List<Record> records;
    static final class Record {
        final long sequence, issuedAt;
        final boolean newChange;
        final XbsSnapshot snapshot;
        Record(long seq,long at,boolean change,XbsSnapshot snap){sequence=seq;issuedAt=at;newChange=change;snapshot=snap;}
    }
    private R11eEventHistory(String epoch,long floor,List<Record> records){this.epoch=epoch;this.floor=floor;this.records=records;}
    static R11eEventHistory parse(Object raw,long ceiling)throws Exception {
        if (!(raw instanceof JSONObject)) throw new IllegalArgumentException("Invalid history object");
        JSONObject h=(JSONObject)raw;
        String epoch=h.getString("epoch");long floor=integer(h,"floor");JSONArray rows=h.getJSONArray("records");
        if(!epoch.matches("[0-9a-f]{32}")||floor<0||floor>ceiling||rows.length()>MAX_RECORDS||h.toString().length()>MAX_CHARS)throw new IllegalArgumentException("Invalid history bounds");
        List<Record> result=new ArrayList<>();long prior=floor;
        for(int i=0;i<rows.length();i++){
            JSONObject r=rows.getJSONObject(i);long seq=integer(r,"sequence"),at=integer(r,"issued_at");
            if(seq<=prior||seq>ceiling||at<=0||!(r.get("new_change") instanceof Boolean))throw new IllegalArgumentException("Invalid history sequence");
            JSONObject snap=new JSONObject().put("available",true).put("event",r.getJSONObject("event")).put("status",r.getJSONObject("status"));
            result.add(new Record(seq,at,r.getBoolean("new_change"),XbsSnapshot.parse(snap.toString())));prior=seq;
        }
        return new R11eEventHistory(epoch,floor,result);
    }
    private static long integer(JSONObject obj,String name)throws Exception{
        Object value=obj.get(name);if(!(value instanceof Number)||!value.toString().matches("[0-9]+"))throw new IllegalArgumentException("Invalid history integer");return Long.parseLong(value.toString());
    }
}
