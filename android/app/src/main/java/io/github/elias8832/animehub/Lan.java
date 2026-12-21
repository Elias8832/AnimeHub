package io.github.elias8832.animehub;

import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * Sync with the PC over the home network itself (Decision 91). A VPN on the
 * phone carries everything, the home network too, and its server can't reach
 * the PC. Android lets an app send over Wi-Fi past the VPN when the VPN app
 * allows that; the sync only talks to the PC at home, so nothing leaves the
 * home network this way. When the VPN doesn't allow it, the call fails and
 * the hub tries the normal way.
 */
public class Lan {
    static final int MAX_RESPONSE_BYTES = 32 * 1024 * 1024;

    /** The Wi-Fi or Ethernet network under any VPN, or null. */
    static Network home() {
        ConnectivityManager cm = NetCheck.ctx == null ? null : NetCheck.ctx.getSystemService(ConnectivityManager.class);
        if (cm == null) return null;
        for (Network n : cm.getAllNetworks()) {
            NetworkCapabilities caps = cm.getNetworkCapabilities(n);
            if (caps == null || caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) continue;
            if (caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                    || caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)) return n;
        }
        return null;
    }

    /**
     * An unmetered Wi-Fi or Ethernet network under any VPN: the background
     * sync's condition (Decision 121). Judged on the real network, not the
     * VPN, which Android counts as metered unless the VPN app says otherwise.
     */
    public static boolean unmeteredHome() {
        ConnectivityManager cm = NetCheck.ctx == null ? null : NetCheck.ctx.getSystemService(ConnectivityManager.class);
        if (cm == null) return false;
        for (Network n : cm.getAllNetworks()) {
            NetworkCapabilities caps = cm.getNetworkCapabilities(n);
            if (caps == null || caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) continue;
            if ((caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                    || caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET))
                    && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)) return true;
        }
        return false;
    }

    /** True only for RFC1918 private, link-local, or IPv6 ULA (fc00::/7) addresses. */
    static boolean isHomeAddress(InetAddress a) {
        if (a == null || a.isLoopbackAddress() || a.isAnyLocalAddress() || a.isMulticastAddress()) return false;
        if (a.isSiteLocalAddress() || a.isLinkLocalAddress()) return true;
        byte[] b = a.getAddress();
        return b.length == 16 && (b[0] & 0xfe) == 0xfc;
    }

    /** Whether a VPN is up that the home network sits under. */
    public static boolean behindVpn() {
        return !NetCheck.vpn().isEmpty();
    }

    /**
     * One request to the PC over the home network: {status, body, Set-Cookie
     * lines joined by "\n"}. body null: a GET. Throws when there is no home
     * network, the destination is not on the home network, or the VPN won't
     * let the app past it.
     */
    public static String[] call(String url, String body, String cookie, String agent, int timeoutMs) throws IOException {
        Network n = home();
        if (n == null) throw new IOException("no Wi-Fi");
        URL target = new URL(url);
        String scheme = target.getProtocol();
        if (!"http".equalsIgnoreCase(scheme) && !"https".equalsIgnoreCase(scheme)) {
            throw new IOException("not a home network address");
        }
        String host = target.getHost();
        if (host == null || host.isEmpty()) throw new IOException("not a home network address");
        if (host.startsWith("[") && host.endsWith("]")) host = host.substring(1, host.length() - 1);
        InetAddress[] addrs = n.getAllByName(host);
        if (addrs == null || addrs.length == 0) throw new IOException("not a home network address");
        for (InetAddress a : addrs) {
            if (!isHomeAddress(a)) throw new IOException("not a home network address");
        }
        HttpURLConnection c = (HttpURLConnection) n.openConnection(target);
        try {
            c.setConnectTimeout(timeoutMs);
            c.setReadTimeout(timeoutMs);
            c.setInstanceFollowRedirects(false);
            c.setRequestProperty("User-Agent", agent);
            c.setRequestProperty("Accept", "application/json");
            if (cookie != null) c.setRequestProperty("Cookie", cookie);
            if (body != null) {
                byte[] data = body.getBytes(StandardCharsets.UTF_8);
                c.setRequestMethod("POST");
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                c.setFixedLengthStreamingMode(data.length);
                try (OutputStream out = c.getOutputStream()) { out.write(data); }
            }
            int status = c.getResponseCode();
            InputStream in = status >= 400 ? c.getErrorStream() : c.getInputStream();
            ByteArrayOutputStream got = new ByteArrayOutputStream();
            if (in != null) {
                try (InputStream i = in) {
                    byte[] buf = new byte[65536];
                    int total = 0;
                    for (int k; (k = i.read(buf)) > 0; ) {
                        total += k;
                        if (total > MAX_RESPONSE_BYTES) throw new IOException("response too large");
                        got.write(buf, 0, k);
                    }
                }
            }
            List<String> cookies = new ArrayList<>();
            Map<String, List<String>> headers = c.getHeaderFields();
            if (headers != null) {
                for (Map.Entry<String, List<String>> e : headers.entrySet()) {
                    if ("Set-Cookie".equalsIgnoreCase(e.getKey()) && e.getValue() != null) {
                        cookies.addAll(e.getValue());
                    }
                }
            }
            return new String[]{String.valueOf(status), got.toString("UTF-8"),
                    String.join("\n", cookies)};
        } finally {
            c.disconnect();
        }
    }
}
