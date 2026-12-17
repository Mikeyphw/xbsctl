package io.github.mikeceead.xbscompanion;

import org.junit.Test;
import static org.junit.Assert.*;

public final class R11eObservationPolicyTest {
    private static final String KEY="0123456789abcdef", OTHER="fedcba9876543210";
    private static final String DIGEST="a".repeat(64), OTHER_DIGEST="b".repeat(64);
    @Test public void separateStateAndEnvelopeCannotBePaired(){
        assertTrue(R11eObservationPolicy.sameEnvelope(KEY,5,DIGEST,KEY,5,DIGEST));
        assertFalse(R11eObservationPolicy.sameEnvelope(KEY,5,DIGEST,KEY,6,DIGEST));
        assertFalse(R11eObservationPolicy.sameEnvelope(KEY,5,DIGEST,KEY,5,OTHER_DIGEST));
        assertFalse(R11eObservationPolicy.sameEnvelope(KEY,5,DIGEST,OTHER,5,DIGEST));
        assertFalse(R11eObservationPolicy.sameEnvelope("",0,"","",0,""));
    }
    @Test public void heartbeatFreshnessAndCompletionRequireOriginalIdentity(){
        long now=1_000_000L;
        assertTrue(R11eObservationPolicy.fresh(now,now-120_000));
        assertFalse(R11eObservationPolicy.fresh(now,now-120_001));
        assertFalse(R11eObservationPolicy.fresh(now,now+1));
        assertTrue(R11eObservationPolicy.advanced(KEY,6,now,KEY,5,now-1));
        assertFalse(R11eObservationPolicy.advanced(OTHER,6,now,KEY,5,now-1));
        assertFalse(R11eObservationPolicy.advanced(KEY,5,now,KEY,5,now-1));
        assertFalse(R11eObservationPolicy.advanced(KEY,6,now-2,KEY,5,now-1));
    }
    @Test public void exactEventAndQuotedSafeOffAreBound(){
        assertEquals("manual", R05aCommandPolicy.expectedEvent("XBSctl --json start --wait --timeout 12"));
        assertEquals("manual", R05aCommandPolicy.expectedEvent("xbs event stop"));
        assertEquals("custom.profile", R05aCommandPolicy.expectedEvent("xbs --json event run 'custom.profile'"));
        assertEquals("charging", R05aCommandPolicy.expectedEvent("XBSctl stop \"charging\" --wait"));
        assertEquals("resume", R05aCommandPolicy.expectedAction("xbs --json runtime safe 'off'"));
        assertEquals("", R05aCommandPolicy.expectedEvent("XBSctl start 'template'"));
    }
}
