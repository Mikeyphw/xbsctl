package io.github.mikeceead.xbscompanion;

/** State and authentication must originate from the same read. */
final class R11eStateTrust {
    private R11eStateTrust() {}
    static boolean trusted(XbsSnapshot snap, EventBridgeReport report, long now) {
        if (snap == null || !snap.available || !snap.daemonLive() || report == null) return false;
        EventBridgeReport own = snap.observation;
        return own.authenticated() && report.authenticated() && !own.securityFailure && !report.securityFailure
            && own.issuedAt == report.issuedAt
            && R11eObservationPolicy.fresh(now,snap.capturedAt)
            && R11eObservationPolicy.fresh(now,own.capturedAt)
            && R11eObservationPolicy.fresh(now,own.issuedAt)
            && R11eObservationPolicy.sameEnvelope(own.keyId,own.sequence,own.envelopeDigest,
                report.keyId,report.sequence,report.envelopeDigest);
    }
    static boolean sameObservation(XbsSnapshot a, XbsSnapshot b) {
        EventBridgeReport x=a.observation,y=b.observation;
        return x.mode.equals(y.mode) && x.reasonCode.equals(y.reasonCode)
            && x.keyId.equals(y.keyId) && x.sequence==y.sequence && x.envelopeDigest.equals(y.envelopeDigest);
    }
}
