package io.github.mikeceead.xbscompanion;

import org.json.JSONArray;
import org.json.JSONObject;
import java.util.Iterator;
import java.util.TreeSet;

/** Three-way merge of disjoint JSON changes. Add/delete/array edits conflict as
 * whole values; never use a last-writer-wins merge of competing edits. */
final class R11eConfigMerge {
    private static final Object ABSENT=new Object();
    private R11eConfigMerge(){}
    static JSONObject merge(JSONObject base,JSONObject draft,JSONObject current)throws Exception{
        // Template and header changes alter the meaning of otherwise disjoint
        // event drafts. Require renewed review rather than silently merging
        // a draft validated against different inherited behavior.
        if(!equal(base,draft)&&!equal(base,current)&&!equal(draft,current)){
            JSONObject b=base.optJSONObject("events"),d=draft.optJSONObject("events"),c=current.optJSONObject("events");
            if(b!=null&&d!=null&&c!=null){
                boolean draftEvents=!equal(b,d),currentEvents=!equal(b,c);
                boolean draftTemplate=!equal(value(b,"template"),value(d,"template"));
                boolean currentTemplate=!equal(value(b,"template"),value(c,"template"));
                if((draftEvents&&currentTemplate)||(currentEvents&&draftTemplate)||
                        (draftEvents&&!equal(value(base,"header"),value(current,"header")))||
                        (currentEvents&&!equal(value(base,"header"),value(draft,"header"))))
                    throw new IllegalArgumentException("Configuration conflict: inherited template or header changed. Keep the draft and review current configuration.");
            }
        }
        return (JSONObject)mergeValue(base,draft,current,"config");
    }
    private static Object mergeValue(Object base,Object draft,Object current,String path)throws Exception{
        if(equal(base,draft))return current;
        if(equal(base,current)||equal(draft,current))return draft;
        if(base instanceof JSONObject&&draft instanceof JSONObject&&current instanceof JSONObject){
            JSONObject b=(JSONObject)base,d=(JSONObject)draft,c=(JSONObject)current,out=new JSONObject();
            TreeSet<String> keys=new TreeSet<>();for(JSONObject j:new JSONObject[]{b,d,c}){Iterator<String> it=j.keys();while(it.hasNext())keys.add(it.next());}
            for(String k:keys){Object value=mergeValue(value(b,k),value(d,k),value(c,k),path+"."+k);if(value!=ABSENT)out.put(k,value);}
            return out;
        }
        throw new IllegalArgumentException("Configuration conflict at "+path+". Keep the draft and review current configuration.");
    }
    private static Object value(JSONObject o,String k){return o.has(k)?o.opt(k):ABSENT;}
    private static boolean equal(Object a,Object b){
        if(a==b)return true;if(a==null||b==null||a==ABSENT||b==ABSENT||a==JSONObject.NULL||b==JSONObject.NULL)return false;
        if(a instanceof JSONObject&&b instanceof JSONObject){JSONObject x=(JSONObject)a,y=(JSONObject)b;if(x.length()!=y.length())return false;Iterator<String> it=x.keys();while(it.hasNext()){String k=it.next();if(!equal(value(x,k),value(y,k)))return false;}return true;}
        if(a instanceof JSONArray&&b instanceof JSONArray){JSONArray x=(JSONArray)a,y=(JSONArray)b;if(x.length()!=y.length())return false;for(int i=0;i<x.length();i++)if(!equal(x.opt(i),y.opt(i)))return false;return true;}
        return a.equals(b);
    }
}
