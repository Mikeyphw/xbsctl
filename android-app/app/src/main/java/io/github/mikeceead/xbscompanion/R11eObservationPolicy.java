package io.github.mikeceead.xbscompanion;

/** Exact-envelope binding and bounded liveness, independent of Android APIs. */
final class R11eObservationPolicy {
    static final long MAX_AGE_MS = 120_000L;
    private R11eObservationPolicy() {}
    static boolean fresh(long now, long at) {
        return at > 0 && now >= at && now - at <= MAX_AGE_MS;
    }
    static boolean sameEnvelope(String key,long seq,String digest,String otherKey,long otherSeq,String otherDigest) {
        return key != null && key.matches("[0-9a-f]{16}") && digest != null && digest.matches("[0-9a-f]{64}")
            && seq > 0 && seq == otherSeq && key.equals(otherKey) && digest.equals(otherDigest);
    }
    static boolean advanced(String key,long seq,long issued,String priorKey,long priorSeq,long started) {
        // Rotation is not an acknowledgement of an earlier request.
        return key != null && key.equals(priorKey) && seq > priorSeq && issued >= started;
    }
}
