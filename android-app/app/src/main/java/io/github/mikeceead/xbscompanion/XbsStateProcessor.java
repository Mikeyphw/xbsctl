package io.github.mikeceead.xbscompanion;

import android.content.Context;
import java.util.ArrayList;
import java.util.List;

final class XbsStateProcessor {
    private XbsStateProcessor() {}
    private static final java.util.concurrent.ExecutorService REFRESH_WORKER=java.util.concurrent.Executors.newSingleThreadExecutor();
    private static final java.util.concurrent.atomic.AtomicBoolean REFRESH_PENDING=new java.util.concurrent.atomic.AtomicBoolean();
    private static long lastRequestedElapsed=-1;

    /** Nonblocking refresh for a signed Tasker condition or a listening tile.
     * Never solicit root permission from a background entry point. */
    static void requestRefresh(Context context) {
        Context app=context.getApplicationContext();
        if (!XbsRootApi.cachedRootStatus(app).granted && !XbsStateStore.current(app).observation.authenticated()) return;
        long now=android.os.SystemClock.elapsedRealtime();
        synchronized(REFRESH_PENDING) {
            if (REFRESH_PENDING.get() || (lastRequestedElapsed>=0 && now-lastRequestedElapsed<10_000L)) return;
            REFRESH_PENDING.set(true);
            lastRequestedElapsed=now;
        }
        try {
            REFRESH_WORKER.execute(()->{
                try { refresh(app,true); }
                finally { REFRESH_PENDING.set(false); }
            });
        } catch (RuntimeException rejected) { REFRESH_PENDING.set(false); }
    }

    // Serialize acquisition and commit, not just individual preference writes.
    static synchronized XbsSnapshot refresh(Context context, boolean emitFeedback) {
        XbsSnapshot observation = XbsRootApi.readSnapshot(context);
        process(context, observation, emitFeedback);
        return observation;
    }

    static synchronized XbsEvent process(Context context, XbsSnapshot current, boolean emitFeedback) {
        XbsSnapshot previous = XbsStateStore.current(context);
        boolean stateChanged = !current.equivalentState(previous);
        List<XbsEvent> delivered = new ArrayList<>();
        XbsEvent journal = current.lastChange;
        long now = System.currentTimeMillis();
        boolean currentTrusted = R11eStateTrust.trusted(current, current.observation, now);
        boolean previousTrusted = R11eStateTrust.trusted(previous, previous.observation, now);
        if(currentTrusted && !current.configGenerationStamp().equals(previous.configGenerationStamp()))XbsConfigApi.invalidateExternalGeneration(context);
        if(currentTrusted && current.history!=null){
            XbsEvent event=R11eHistoryConsumer.consume(context,current,emitFeedback);
            if(AppSettings.monitorEnabled(context))new NotificationController(context).postStatus(XbsStateStore.current(context));
            if(emitFeedback && (event!=null || stateChanged || currentTrusted!=previousTrusted))TaskerEventDispatcher.stateChanged(context);
            return event;
        }
        boolean comparable = currentTrusted && previousTrusted
            && current.observation.keyId.equals(previous.observation.keyId);
        // Do not interpret loss/recovery of transport as profile starts/stops or replay
        // the previous boot's last change when first attaching to a daemon.
        if (comparable && journal != null && (previous.lastChange == null || !journal.id.equals(previous.lastChange.id))
                && XbsStateStore.events(context).stream().noneMatch(old -> old.id.equals(journal.id))) delivered.add(journal);
        for (XbsEvent event : comparable ? synthesizeAll(previous, current) : java.util.Collections.<XbsEvent>emptyList()) {
            boolean duplicate = false; for (XbsEvent existing : delivered) if (existing.type.equals(event.type) && existing.name.equals(event.name) && existing.state.equals(event.state)) { duplicate=true; break; }
            if (!duplicate) delivered.add(event);
        }
        // Keep the actual daemon transition ID, not the ID of a synthesized UI event.
        XbsSnapshot stored = current;
        if (!XbsStateStore.save(context, stored, delivered)) return null;
        if (AppSettings.monitorEnabled(context)) new NotificationController(context).postStatus(stored);
        if (emitFeedback) {
            for (XbsEvent event : delivered) {
                EventFeedbackController.onEvent(context, event);
                if (event.isImportant()) new NotificationController(context).postImportant(event);
                TaskerEventDispatcher.eventChanged(context, event, stored);
            }
            if (delivered.isEmpty() && (stateChanged || currentTrusted != previousTrusted)) TaskerEventDispatcher.stateChanged(context);
        }
        return delivered.isEmpty() ? null : delivered.get(0);
    }

    private static List<XbsEvent> synthesizeAll(XbsSnapshot previous, XbsSnapshot current) {
        List<XbsEvent> out = new ArrayList<>(); if (previous == null) return out;
        if (previous.available != current.available) out.add(current.available ? XbsEvent.runtime("runtime","recovered","Runtime recovered","info") : XbsEvent.runtime("runtime","unavailable","Runtime unavailable","error"));
        if (previous.paused != current.paused) out.add(current.paused ? XbsEvent.runtime("runtime","paused","Runtime paused","warning") : XbsEvent.runtime("runtime","resumed","Runtime resumed","info"));
        if (previous.safeMode != current.safeMode) out.add(XbsEvent.runtime("safe_mode",current.safeMode?"active":"inactive",current.safeMode?"Safe mode enabled":"Safe mode disabled",current.safeMode?"warning":"info"));
        for (String name : current.active) if (!previous.active.contains(name)) out.add(XbsEvent.profile(name,true));
        for (String name : previous.active) if (!current.active.contains(name)) out.add(XbsEvent.profile(name,false));
        return out;
    }
}
