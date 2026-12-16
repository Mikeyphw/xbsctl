package io.github.mikeceead.xbscompanion;

import android.content.Context;
import android.os.Bundle;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import java.security.KeyStore;
import java.security.SecureRandom;
import java.util.Base64;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;

/** Android-Keystore-backed HMAC signing for bounded Tasker configurations. */
final class TaskerAuthorization {
    private static final String KEYSTORE = "AndroidKeyStore";
    private static final String ALIAS = "xbs_tasker_config_hmac_v2";
    private static final String CONTINUITY_TAG = "key_continuity_v1";
    private static final SecureRandom RANDOM = new SecureRandom();
    private TaskerAuthorization() {}

    static TaskerHostIdentity editorIdentity(android.app.Activity activity) { return TaskerHostIdentity.fromEditor(activity); }

    static boolean sign(Context context, Bundle bundle, TaskerHostIdentity host) {
        if (bundle == null || host == null || !host.valid) return false;
        bundle.putString(TaskerRequestPolicy.KEY_VERSION, String.valueOf(TaskerRequestPolicy.VERSION));
        bundle.putString(TaskerRequestPolicy.KEY_HOST_PACKAGE, host.packageName);
        bundle.putString(TaskerRequestPolicy.KEY_HOST_CERT, host.certificateSha256);
        if (bundle.getString(TaskerRequestPolicy.KEY_NONCE, "").isEmpty()) bundle.putString(TaskerRequestPolicy.KEY_NONCE, nonce());
        java.util.Set<String> allowed = TaskerRequestPolicy.actionKeys();
        if (TaskerConditionProtocol.KIND_EVENT.equals(bundle.getString(TaskerConditionProtocol.KEY_KIND, ""))
            || TaskerConditionProtocol.KIND_STATE.equals(bundle.getString(TaskerConditionProtocol.KEY_KIND, ""))) {
            allowed = TaskerRequestPolicy.conditionKeys();
        }
        if (!TaskerConfigCodec.validTypes(bundle, allowed)) return false;
        SecretKey signingKey = key(true);
        String signature = TaskerRequestPolicy.sign(TaskerConfigCodec.strings(bundle), signingKey);
        if (signature.isEmpty()) return false;
        bundle.putString(TaskerRequestPolicy.KEY_SIGNATURE, signature);
        return rememberHost(context, host, signingKey);
    }

    static TaskerRequestPolicy.Validation verify(Context context, Bundle bundle, boolean condition) {
        if (bundle == null) return TaskerRequestPolicy.Validation.reject("missing_config");
        java.util.Set<String> allowed = condition ? TaskerRequestPolicy.conditionKeys() : TaskerRequestPolicy.actionKeys();
        if (!TaskerConfigCodec.validTypes(bundle, allowed)) return TaskerRequestPolicy.Validation.reject("invalid_bundle_type");
        SecretKey key = key(false);
        if (key == null) return TaskerRequestPolicy.Validation.reject("signing_key_unavailable");
        if (!keyMatchesPin(context, key)) return TaskerRequestPolicy.Validation.reject("signing_key_continuity_changed");
        TaskerRequestPolicy.Validation result = condition
            ? TaskerRequestPolicy.validateCondition(TaskerConfigCodec.strings(bundle))
            : TaskerRequestPolicy.validateAction(TaskerConfigCodec.strings(bundle), java.util.Collections.emptySet(), false);
        if (!result.valid) return result;
        result = TaskerRequestPolicy.verify(TaskerConfigCodec.strings(bundle), allowed, key);
        if (!result.valid) return result;
        TaskerHostIdentity installed = TaskerHostIdentity.installed(context, bundle.getString(TaskerRequestPolicy.KEY_HOST_PACKAGE, ""));
        if (!installed.matches(bundle.getString(TaskerRequestPolicy.KEY_HOST_PACKAGE, ""), bundle.getString(TaskerRequestPolicy.KEY_HOST_CERT, ""))) {
            return TaskerRequestPolicy.Validation.reject("host_identity_changed");
        }
        return result;
    }

    static boolean trustedHost(Context context, String packageName) {
        if (context == null || !TaskerHostIdentity.supportedPackage(packageName)) return false;
        android.content.SharedPreferences prefs = context.getApplicationContext()
            .getSharedPreferences("tasker_host_pin_v2", Context.MODE_PRIVATE);
        String pinnedPackage = prefs.getString("package", "");
        String pinnedCertificate = prefs.getString("certificate", "");
        TaskerHostIdentity installed = TaskerHostIdentity.installed(context, packageName);
        return installed.matches(pinnedPackage, pinnedCertificate) && keyMatchesPin(context, key(false));
    }


    // Bind queued delivery to the authorized certificate AND existing non-exportable key.
    // The domain-separated local continuity token is not included in broadcasts or diagnostics.
    static String dispatchIdentity(Context context,String host){
        if(!trustedHost(context,host))return "";
        TaskerHostIdentity installed=TaskerHostIdentity.installed(context,host);
        String tag=continuityTag(key(false));
        if(!installed.valid||tag.isEmpty())return "";
        try{return java.util.Base64.getEncoder().encodeToString(java.security.MessageDigest.getInstance("SHA-256").digest((host+":"+installed.certificateSha256+":"+tag).getBytes(java.nio.charset.StandardCharsets.UTF_8)));}
        catch(Exception invalid){return "";}
    }

    static HostPinStatus pinStatus(Context context) {
        if (context == null) return new HostPinStatus(false, false, "", "Context unavailable");
        android.content.SharedPreferences prefs = context.getApplicationContext().getSharedPreferences("tasker_host_pin_v2", Context.MODE_PRIVATE);
        String packageName = prefs.getString("package", ""); String certificate = prefs.getString("certificate", "");
        if (packageName.isEmpty() && certificate.isEmpty()) return new HostPinStatus(true, false, "", "No Tasker host is configured");
        if (!TaskerHostIdentity.supportedPackage(packageName) || certificate.length() != 64) return new HostPinStatus(false, true, packageName, "Pinned Tasker identity is incomplete");
        TaskerHostIdentity installed = TaskerHostIdentity.installed(context, packageName);
        if (!installed.matches(packageName, certificate)) return new HostPinStatus(false, true, packageName, "Installed Tasker signer does not match the pin");
        SecretKey existing = key(false);
        if (continuityTag(existing).isEmpty()) return new HostPinStatus(false, true, packageName, "Tasker signing key unavailable; previously signed configurations cannot be verified");
        if (!keyMatchesPin(context, existing)) return new HostPinStatus(false, true, packageName, "Tasker signing key changed; existing configurations require explicit reauthorization");
        String detail = prefs.getString(CONTINUITY_TAG, "").isEmpty()
            ? "Pinned Tasker signer and usable signing key verified; legacy key continuity not established"
            : "Pinned Tasker signer and signing-key continuity verified";
        return new HostPinStatus(true, true, packageName, detail);
    }

    static final class HostPinStatus {
        final boolean ready,configured; final String packageName,detail;
        HostPinStatus(boolean r,boolean c,String p,String d){ready=r;configured=c;packageName=p==null?"":p;detail=d==null?"":d;}
    }

    // A domain-separated HMAC tag stays in the private app sandbox; no key
    // material or tag is exported, logged, or included in diagnostic text.
    // Diagnostics and verification never create or rotate the AndroidKeyStore key.
    static String continuityTag(java.security.Key existing) {
        if (existing == null) return "";
        try {
            javax.crypto.Mac mac = javax.crypto.Mac.getInstance("HmacSHA256");
            mac.init(existing);
            byte[] tag = mac.doFinal("xbs-tasker-key-continuity-v1\n".getBytes(java.nio.charset.StandardCharsets.UTF_8));
            StringBuilder out = new StringBuilder(64);
            for (byte b : tag) out.append(String.format(java.util.Locale.US, "%02x", b & 0xff));
            return out.toString();
        } catch (Exception error) { return ""; }
    }

    static boolean matchesContinuity(String recorded, java.security.Key existing) {
        String observed = continuityTag(existing);
        if (observed.isEmpty() || recorded == null) return false;
        // Legacy installations have no tag; a genuine old signed configuration
        // must still verify against the existing key and installed host signer.
        return recorded.isEmpty() || java.security.MessageDigest.isEqual(
            recorded.getBytes(java.nio.charset.StandardCharsets.US_ASCII),
            observed.getBytes(java.nio.charset.StandardCharsets.US_ASCII));
    }

    private static boolean keyMatchesPin(Context context, SecretKey existing) {
        if (context == null) return false;
        try {
            return matchesContinuity(context.getApplicationContext()
                .getSharedPreferences("tasker_host_pin_v2", Context.MODE_PRIVATE)
                .getString(CONTINUITY_TAG, ""), existing);
        } catch (RuntimeException malformed) { return false; }
    }

    private static boolean rememberHost(Context context, TaskerHostIdentity host, SecretKey existing) {
        if (context == null || host == null || !host.valid) return false;
        String tag = continuityTag(existing);
        if (tag.isEmpty()) return false;
        return context.getApplicationContext().getSharedPreferences("tasker_host_pin_v2", Context.MODE_PRIVATE)
            .edit().putString("package", host.packageName).putString("certificate", host.certificateSha256)
            .putString(CONTINUITY_TAG, tag).commit();
    }

    private static synchronized SecretKey key(boolean create) {
        try {
            KeyStore store = KeyStore.getInstance(KEYSTORE); store.load(null);
            java.security.Key existing = store.getKey(ALIAS, null);
            if (existing instanceof SecretKey) return (SecretKey)existing;
            if (!create) return null;
            KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_HMAC_SHA256, KEYSTORE);
            generator.init(new KeyGenParameterSpec.Builder(ALIAS,
                KeyProperties.PURPOSE_SIGN | KeyProperties.PURPOSE_VERIFY)
                .setDigests(KeyProperties.DIGEST_SHA256).setUserAuthenticationRequired(false).build());
            return generator.generateKey();
        } catch (Exception error) { return null; }
    }

    private static String nonce() { byte[] bytes=new byte[18];RANDOM.nextBytes(bytes);return Base64.getUrlEncoder().withoutPadding().encodeToString(bytes); }
}
