package cn.spiderman.edgewatch;

import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.security.*;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.regex.*;
import javax.net.ssl.*;

/** Single-use LAN endpoint from the user's bound chat. No DNS or redirect. */
final class Session implements Closeable {
    static final String BOT_PREFIX = "【松果独立值守】";
    static final long LEGACY_TTL_MS = 120000L;
    private static final long HEARTBEAT_INTERVAL_MS = 1000L;
    private static final int MAX_MESSAGE_LENGTH = 8192;

    private static final Pattern EDGE1 = Pattern.compile(
        "EDGE1[|]([0-9.]{7,15})[|]([0-9]{1,5})[|]([a-f0-9]{64})[|]([a-zA-Z0-9_-]{43})");
    // deadline_ms is an epoch-millisecond decimal around 13 digits long.
    private static final Pattern EDGE2 = Pattern.compile(
        "EDGE2[|]([0-9.]{7,15})[|]([0-9]{1,5})[|]([a-f0-9]{64})[|]([a-zA-Z0-9_-]{43})"
        + "[|](video|speak|talk)[|]([VPS]{1,3})[|]([0-9]{12,14})");

    /** Immutable, validated ticket. The token and pin are never logged or displayed. */
    static final class Ticket {
        final String line;
        final String address;
        final int port;
        final String pinHex;
        final String token;
        final String purpose;
        final String flags;
        final long deadlineMs;
        final boolean edge2;

        private Ticket(String line, String address, int port, String pinHex, String token,
                       String purpose, String flags, long deadlineMs, boolean edge2) {
            this.line = line;
            this.address = address;
            this.port = port;
            this.pinHex = pinHex;
            this.token = token;
            this.purpose = purpose;
            this.flags = flags;
            this.deadlineMs = deadlineMs;
            this.edge2 = edge2;
        }

        boolean canVideo() { return "video".equals(purpose); }
        boolean canPhone() { return flags.indexOf('P') >= 0; }
        boolean canSite() { return flags.indexOf('S') >= 0; }
        boolean isLoopback() { return "127.0.0.1".equals(address); }
        long remainingMs(long nowMs) { return deadlineMs > nowMs ? deadlineMs - nowMs : 0L; }
        long remainingMs() { return remainingMs(System.currentTimeMillis()); }

        String hello() {
            return edge2 ? "EDGE2 " + purpose + " " + token : "EDGE1 " + token;
        }
    }

    private final Socket raw = new Socket();
    private volatile SSLSocket socket;
    private DataInputStream input;
    private DataOutputStream output;
    private volatile Ticket ticket;
    private boolean attempted;
    private volatile boolean closed;
    private volatile boolean heartbeatRunning;
    private volatile Thread heartbeatThread;

    Session() {}

    Session(Ticket parsed) {
        if (parsed == null) throw new IllegalArgumentException();
        ticket = parsed;
    }

    private static int port(String value) {
        int port = Integer.parseInt(value);
        return port >= 1 && port <= 65535 ? port : -1;
    }

    /** Only RFC1918 IPv4 or the exact loopback test address; no hostnames or octal forms. */
    private static boolean privateAddress(String ip) {
        String[] octets = ip.split("[.]", -1);
        if (octets.length != 4) return false;
        for (String part : octets) {
            if (part.isEmpty() || part.length() > 3 || (part.length() > 1 && part.startsWith("0"))
                    || Integer.parseInt(part) > 255) return false;
        }
        int second = Integer.parseInt(octets[1]);
        return octets[0].equals("10")
            || (octets[0].equals("192") && second == 168)
            || (octets[0].equals("172") && second >= 16 && second <= 31)
            || ip.equals("127.0.0.1");
    }

    private static boolean flagsAllowed(String purpose, String flags) {
        if ("video".equals(purpose)) {
            return flags.equals("V") || flags.equals("VP") || flags.equals("VS") || flags.equals("VPS");
        }
        if ("speak".equals(purpose)) return flags.equals("P");
        if ("talk".equals(purpose)) return flags.equals("PS");
        return false;
    }

    private static String firstNonEmptyLine(String text) {
        for (String candidate : text.split("\\r\\n|\\r|\\n", -1)) {
            candidate = candidate.trim();
            if (!candidate.isEmpty()) return candidate;
        }
        return null;
    }

    /**
     * Pure parsing: shared text is never connected to, and later explanation lines are ignored.
     * The first non-empty line after the optional standalone prefix must be one complete ticket.
     */
    static Ticket parseTicket(CharSequence message, long nowMs) {
        if (message == null || message.length() > MAX_MESSAGE_LENGTH) return null;
        String text = message.toString().trim();
        if (text.startsWith(BOT_PREFIX)) text = text.substring(BOT_PREFIX.length());
        String line = firstNonEmptyLine(text);
        if (line == null) return null;

        Matcher one = EDGE1.matcher(line);
        if (one.matches()) {
            String ip = one.group(1);
            int port = port(one.group(2));
            if (port < 0 || !privateAddress(ip)) return null;
            long deadline = nowMs > Long.MAX_VALUE - LEGACY_TTL_MS ? Long.MAX_VALUE : nowMs + LEGACY_TTL_MS;
            // Legacy tickets can only ever be video (with both audio directions board-gated).
            return new Ticket(line, ip, port, one.group(3), one.group(4), "video", "VPS", deadline, false);
        }

        Matcher two = EDGE2.matcher(line);
        if (!two.matches()) return null;
        String ip = two.group(1);
        int port = port(two.group(2));
        String purpose = two.group(5), flags = two.group(6);
        if (port < 0 || !privateAddress(ip) || !flagsAllowed(purpose, flags)) return null;
        long deadline;
        try {
            deadline = Long.parseLong(two.group(7));
        } catch (NumberFormatException e) {
            return null;
        }
        if (deadline <= 0 || deadline <= nowMs) return null;
        return new Ticket(line, ip, port, two.group(3), two.group(4), purpose, flags, deadline, true);
    }

    static Ticket parseTicket(CharSequence message) {
        return parseTicket(message, System.currentTimeMillis());
    }

    /** Returns only the validated ticket line, never the surrounding bot explanation. */
    static String ticket(CharSequence message) {
        Ticket parsed = parseTicket(message);
        return parsed == null ? null : parsed.line;
    }

    String purpose() { Ticket t = ticket; return t == null ? null : t.purpose; }
    String flags() { Ticket t = ticket; return t == null ? null : t.flags; }
    long deadlineMs() { Ticket t = ticket; return t == null ? 0L : t.deadlineMs; }
    boolean canVideo() { Ticket t = ticket; return t != null && t.canVideo(); }
    boolean canPhone() { Ticket t = ticket; return t != null && t.canPhone(); }
    boolean canSite() { Ticket t = ticket; return t != null && t.canSite(); }

    long remainingMs(long nowMs) {
        Ticket t = ticket;
        return t == null ? 0L : t.remainingMs(nowMs);
    }

    long remainingMs() {
        return remainingMs(System.currentTimeMillis());
    }

    void connect(String message) throws Exception {
        Ticket parsed = parseTicket(message);
        if (parsed == null) throw new IOException();
        connect(parsed);
    }

    void connect(Ticket parsed) throws Exception {
        if (parsed == null) throw new IOException();
        synchronized (this) {
            if (attempted) throw new IOException();
            attempted = true;
        }
        if (ticket == null) ticket = parsed;
        else if (ticket != parsed) throw new IOException();
        if (parsed.remainingMs(System.currentTimeMillis()) <= 0) throw new IOException();

        final byte[] pin = new byte[32];
        for (int i = 0; i < pin.length; i++)
            pin[i] = (byte) Integer.parseInt(parsed.pinHex.substring(i * 2, i * 2 + 2), 16);
        TrustManager trust = new X509TrustManager() {
            public void checkClientTrusted(X509Certificate[] c, String type) throws CertificateException {
                throw new CertificateException();
            }
            public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
            public void checkServerTrusted(X509Certificate[] chain, String type) throws CertificateException {
                if (chain == null || chain.length != 1) throw new CertificateException();
                chain[0].checkValidity();
                try {
                    byte[] actual = MessageDigest.getInstance("SHA-256").digest(chain[0].getEncoded());
                    if (!MessageDigest.isEqual(pin, actual)) throw new CertificateException();
                } catch (NoSuchAlgorithmException e) { throw new CertificateException(e); }
            }
        };
        SSLContext context = SSLContext.getInstance("TLS");
        context.init(null, new TrustManager[]{trust}, null);
        InetAddress address = InetAddress.getByName(parsed.address);
        if (!(address.isSiteLocalAddress() || parsed.isLoopback())
                || !parsed.address.equals(address.getHostAddress())) throw new IOException();
        raw.connect(new InetSocketAddress(address, parsed.port), 4000);
        raw.setSoTimeout(3000);
        raw.setTcpNoDelay(true);
        socket = (SSLSocket) context.getSocketFactory().createSocket(raw, parsed.address, parsed.port, true);
        socket.startHandshake();
        if (parsed.remainingMs(System.currentTimeMillis()) <= 0) throw new IOException();
        input = new DataInputStream(new BufferedInputStream(socket.getInputStream()));
        output = new DataOutputStream(new BufferedOutputStream(socket.getOutputStream()));

        // The first packet is always the versioned hello. Only a video session asks for a frame.
        send(parsed.hello().getBytes(StandardCharsets.US_ASCII));
        if (parsed.canVideo()) send(new byte[]{'N'});
        else startHeartbeat();
    }

    /** Pure-audio keepalive; the board answers each N with K. Closed with the session. */
    private void startHeartbeat() {
        heartbeatRunning = true;
        Thread thread = new Thread(() -> {
            try {
                while (heartbeatRunning && !closed) {
                    try {
                        Thread.sleep(HEARTBEAT_INTERVAL_MS);
                    } catch (InterruptedException e) {
                        break;
                    }
                    if (!heartbeatRunning || closed || remainingMs() <= 0) break;
                    try {
                        send(new byte[]{'N'});
                    } catch (IOException e) {
                        close();
                        break;
                    }
                }
            } finally {
                heartbeatRunning = false;
            }
        }, "edge-audio-heartbeat");
        thread.setDaemon(true);
        heartbeatThread = thread;
        thread.start();
    }

    byte[] read() throws IOException {
        if (input == null) throw new IOException();
        int size = input.readInt();
        if (size < 1 || size > 1048576) throw new IOException();
        byte[] data = new byte[size];
        input.readFully(data);
        return data;
    }

    synchronized void send(byte[] data) throws IOException {
        if (output == null || raw.isClosed() || closed) throw new IOException();
        output.writeInt(data.length);
        output.write(data);
        output.flush();
    }

    public void close() {
        closed = true;
        heartbeatRunning = false;
        Thread beat = heartbeatThread;
        heartbeatThread = null;
        try { raw.close(); } catch (IOException ignored) {}
        try { if (socket != null) socket.close(); } catch (IOException ignored) {}
        if (beat != null && beat != Thread.currentThread()) beat.interrupt();
    }
}
