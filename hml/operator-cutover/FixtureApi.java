/*
 * Fixture HTTP local do ensaio I04 (hml/operator-cutover/rehearse.py).
 *
 * Simula somente os contratos HTTP usados no ensaio: sessao individual
 * (CEO/atendente), fila/historico, posse, envio idempotente, criacao de conta,
 * conciliacao administrativa default-off e o cenario legado anterior a troca.
 * Nao acessa rede externa, nao usa credenciais reais e persiste estado apenas
 * no diretorio temporario do ensaio. Arquivo de teste, sem valor de producao.
 */

import com.sun.net.httpserver.Headers;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.concurrent.Executors;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public final class FixtureApi {
    private static final Object LOCK = new Object();
    private static final Pattern EMAIL = Pattern.compile("\"email\"\\s*:\\s*\"([^\"]*)\"");
    private static final Pattern PASSWORD = Pattern.compile("\"password\"\\s*:\\s*\"([^\"]*)\"");
    private static final Pattern NAME = Pattern.compile("\"name\"\\s*:\\s*\"([^\"]*)\"");
    private static final Pattern ROLE = Pattern.compile("\"role\"\\s*:\\s*\"([^\"]*)\"");
    private static final Pattern TEXT = Pattern.compile("\"text\"\\s*:\\s*\"([^\"]*)\"");
    private static final Pattern CONV_MESSAGE =
            Pattern.compile("^/api/operator/conversations/([^/]+)/messages$");
    private static final Pattern CONV_ASSUME =
            Pattern.compile("^/api/operator/conversations/([^/]+)/assume$");
    private static final Pattern CONV_DETAIL =
            Pattern.compile("^/api/operator/conversations/([^/]+)$");

    private static Path modePath;
    private static Path statePath;
    private static String origin;
    private static String legacyToken;
    private static String reconcileToken;
    private static String sessionCeoToken;
    private static String sessionAttendantToken;
    private static String pocToken;

    private static final List<Account> accounts = new ArrayList<>();
    private static final List<Message> messages = new ArrayList<>();
    private static final List<String> audits = new ArrayList<>();
    private static final Map<String, Idem> idempotency = new LinkedHashMap<>();
    private static final Map<String, String> sessions = new LinkedHashMap<>();
    private static final String CONTACT_ID = "poc:legado-sem-dono";
    private static final String CONVERSATION_ID = "conv-legado-1";
    private static String convMode = "HUMAN";
    private static int convVersion = 5;
    private static String attendanceState = "ASSUMED:null";
    private static int legacyWrites = 0;
    private static int sendCalls = 0;

    private static final class Account {
        String id;
        String name;
        String email;
        String role;
        boolean active;

        Account(String id, String name, String email, String role, boolean active) {
            this.id = id;
            this.name = name;
            this.email = email;
            this.role = role;
            this.active = active;
        }
    }

    private static final class Message {
        String author;
        String text;
        String eventId;
        String createdAt;

        Message(String author, String text, String eventId, String createdAt) {
            this.author = author;
            this.text = text;
            this.eventId = eventId;
            this.createdAt = createdAt;
        }
    }

    private static final class Idem {
        String owner;
        String contactId;
        String text;
        String eventId;
        String sentAt;
    }

    public static void main(String[] args) throws Exception {
        if (args.length != 4) {
            throw new IllegalArgumentException("uso: FixtureApi <porta> <config> <modo> <estado>");
        }
        int port = Integer.parseInt(args[0]);
        Path configPath = Path.of(args[1]);
        modePath = Path.of(args[2]);
        statePath = Path.of(args[3]);
        Properties config = new Properties();
        try (var reader = Files.newBufferedReader(configPath, StandardCharsets.UTF_8)) {
            config.load(reader);
        }
        origin = config.getProperty("origin", "");
        legacyToken = config.getProperty("legacyToken", "");
        reconcileToken = config.getProperty("reconcileToken", "");
        sessionCeoToken = config.getProperty("sessionTokenCeo", "");
        sessionAttendantToken = config.getProperty("sessionTokenAttendant", "");
        pocToken = config.getProperty("pocToken", "");
        synchronized (LOCK) {
            loadState();
        }
        HttpServer server = HttpServer.create(new InetSocketAddress("0.0.0.0", port), 0);
        server.createContext("/", FixtureApi::handleExchange);
        server.setExecutor(Executors.newSingleThreadExecutor());
        server.start();
    }

    private static void handleExchange(HttpExchange exchange) throws IOException {
        synchronized (LOCK) {
            CURRENT = exchange;
            try {
                handle(exchange);
            } catch (RuntimeException failure) {
                sendJson(exchange, 500, "{\"error\":\"fixture_error\"}");
            } finally {
                CURRENT = null;
                exchange.close();
            }
        }
    }

    private static String mode() {
        try {
            return Files.readString(modePath, StandardCharsets.UTF_8).trim();
        } catch (IOException failure) {
            return "legacy";
        }
    }

    private static void handle(HttpExchange exchange) throws IOException {
        String method = exchange.getRequestMethod();
        String path = exchange.getRequestURI().getPath();
        String currentMode = mode();

        if (path.equals("/__fixture/health") && method.equals("GET")) {
            sendText(exchange, 200, "ok");
            return;
        }
        if (path.equals("/__fixture/state") && method.equals("GET")) {
            sendJson(exchange, 200, stateJson(currentMode));
            return;
        }
        if (path.equals("/api/v1/health") && method.equals("GET")) {
            sendText(exchange, 200, "OK");
            return;
        }
        if (path.equals("/api/v1/readiness") && method.equals("GET")) {
            sendText(exchange, 200, "READY");
            return;
        }
        if (path.equals("/api/webhook") && method.equals("GET")) {
            sendText(exchange, 200, "webhook-meta");
            return;
        }
        if (path.equals("/api/webhook") && method.equals("POST")) {
            sendText(exchange, 200, "webhook-meta-post");
            return;
        }
        if (path.equals("/api/payments/asaas/webhook") && method.equals("POST")) {
            sendText(exchange, 200, "webhook-asaas");
            return;
        }
        if (method.equals("GET") && (path.startsWith("/pagamento/dados-fiscais/")
                || path.startsWith("/briefing/") || path.startsWith("/briefing-assets/")
                || path.startsWith("/termos/") || path.startsWith("/consentimento-menores/")
                || path.startsWith("/fiscal-assets/") || path.startsWith("/consentimento-assets/"))) {
            sendText(exchange, 200, "client-page");
            return;
        }
        if (path.startsWith("/api/poc/")) {
            if (currentMode.equals("legacy") && validBearer(pocToken)) {
                sendJson(exchange, 200, "{\"status\":\"poc-simulated\"}");
            } else {
                error(exchange, 404, "not_found");
            }
            return;
        }

        if (currentMode.equals("legacy")) {
            handleLegacy(exchange, method, path);
            return;
        }
        if (!currentMode.equals("cutover") && !currentMode.equals("reconcile")) {
            error(exchange, 404, "not_found");
            return;
        }
        handleCutover(exchange, method, path, currentMode);
    }

    private static void handleLegacy(HttpExchange exchange, String method, String path)
            throws IOException {
        if (!path.startsWith("/api/operator/")) {
            error(exchange, 404, "not_found");
            return;
        }
        if (path.startsWith("/api/operator/admin/")) {
            error(exchange, 404, "not_found");
            return;
        }
        if (!validBearer(legacyToken)) {
            error(exchange, 401, "unauthorized");
            return;
        }
        if (path.equals("/api/operator/conversations") && method.equals("GET")) {
            sendJson(exchange, 200,
                    "{\"legacy\":true,\"conversations\":[{\"contactId\":\"" + CONTACT_ID + "\"}]}");
            return;
        }
        if (CONV_MESSAGE.matcher(path).matches() && method.equals("POST")) {
            legacyWrites++;
            saveState();
            sendJson(exchange, 200, "{\"legacy\":true,\"duplicate\":false}");
            return;
        }
        sendJson(exchange, 200, "{\"legacy\":true}");
    }

    private static void handleCutover(HttpExchange exchange, String method, String path,
                                      String currentMode) throws IOException {
        if (path.equals("/api/operator/admin/legacy-attendance/reconcile")
                && method.equals("POST")) {
            handleReconcile(exchange, currentMode);
            return;
        }
        if (path.equals("/api/operator/session")) {
            if (method.equals("POST")) {
                handleLogin(exchange);
                return;
            }
            if (method.equals("GET")) {
                Account account = currentAccount();
                if (account == null) {
                    error(exchange, 401, "session_required");
                    return;
                }
                sendJson(exchange, 200, personJson(account));
                return;
            }
            if (method.equals("DELETE")) {
                handleLogout(exchange);
                return;
            }
            error(exchange, 404, "not_found");
            return;
        }
        if (!path.startsWith("/api/operator/")) {
            error(exchange, 404, "not_found");
            return;
        }
        if (path.equals("/api/operator/accounts")) {
            if (method.equals("GET")) {
                handleListAccounts(exchange);
                return;
            }
            if (method.equals("POST")) {
                handleCreateAccount(exchange);
                return;
            }
            error(exchange, 404, "not_found");
            return;
        }
        if (path.equals("/api/operator/conversations") && method.equals("GET")) {
            Account account = currentAccount();
            if (account == null) {
                error(exchange, 401, "session_required");
                return;
            }
            sendJson(exchange, 200, queueJson());
            return;
        }
        Matcher detail = CONV_DETAIL.matcher(path);
        if (detail.matches() && method.equals("GET")) {
            Account account = currentAccount();
            if (account == null) {
                error(exchange, 401, "session_required");
                return;
            }
            handleConversationDetail(exchange, detail.group(1));
            return;
        }
        Matcher assume = CONV_ASSUME.matcher(path);
        if (assume.matches() && method.equals("POST")) {
            handleAssume(exchange, assume.group(1));
            return;
        }
        Matcher message = CONV_MESSAGE.matcher(path);
        if (message.matches() && method.equals("POST")) {
            handleMessage(exchange, message.group(1));
            return;
        }
        error(exchange, 404, "not_found");
    }

    private static void handleLogin(HttpExchange exchange) throws IOException {
        if (!validOrigin()) {
            error(exchange, 403, "origin_not_allowed");
            return;
        }
        String body = readBody(exchange);
        String email = extract(EMAIL, body).trim().toLowerCase();
        String password = extract(PASSWORD, body);
        Account account = findAccountByEmail(email);
        if (account == null || !account.active || password.isBlank()) {
            error(exchange, 401, "invalid_credentials");
            return;
        }
        String prefix = account.role.equals("CEO") ? sessionCeoToken : sessionAttendantToken;
        if (prefix.isBlank()) {
            error(exchange, 401, "invalid_credentials");
            return;
        }
        String token = prefix + "-" + java.util.UUID.randomUUID().toString().replace("-", "");
        sessions.put(token, account.id);
        saveState();
        Headers headers = exchange.getResponseHeaders();
        headers.add("Set-Cookie", "__Host-urbana-operator=" + token
                + "; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=3600");
        sendJson(exchange, 200, personJson(account));
    }

    private static void handleLogout(HttpExchange exchange) throws IOException {
        if (!validOrigin()) {
            error(exchange, 403, "origin_not_allowed");
            return;
        }
        String token = sessionToken();
        if (token == null || !sessions.containsKey(token)) {
            error(exchange, 401, "session_required");
            return;
        }
        sessions.remove(token);
        saveState();
        exchange.getResponseHeaders().add("Set-Cookie",
                "__Host-urbana-operator=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict");
        exchange.getResponseHeaders().set("Cache-Control", "no-store");
        exchange.sendResponseHeaders(204, -1);
    }

    private static void handleListAccounts(HttpExchange exchange) throws IOException {
        Account actor = currentAccount();
        if (actor == null) {
            error(exchange, 401, "session_required");
            return;
        }
        if (!actor.role.equals("CEO")) {
            error(exchange, 403, "forbidden");
            return;
        }
        StringBuilder body = new StringBuilder("[");
        for (int index = 0; index < accounts.size(); index++) {
            Account account = accounts.get(index);
            if (index > 0) body.append(',');
            body.append(accountJson(account, true));
        }
        body.append(']');
        sendJson(exchange, 200, body.toString());
    }

    private static void handleCreateAccount(HttpExchange exchange) throws IOException {
        Account actor = currentAccount();
        if (actor == null) {
            error(exchange, 401, "session_required");
            return;
        }
        if (!validOrigin()) {
            error(exchange, 403, "origin_not_allowed");
            return;
        }
        if (!actor.role.equals("CEO")) {
            error(exchange, 403, "forbidden");
            return;
        }
        String bodyText = readBody(exchange);
        String name = extract(NAME, bodyText).trim();
        String email = extract(EMAIL, bodyText).trim().toLowerCase();
        String role = extract(ROLE, bodyText).trim();
        if (role.isEmpty()) role = "ATTENDANT";
        if (!role.equals("ATTENDANT")) {
            error(exchange, 400, "invalid_role");
            return;
        }
        if (name.isEmpty() || email.isEmpty()) {
            error(exchange, 400, "invalid_request");
            return;
        }
        if (findAccountByEmail(email) != null) {
            error(exchange, 409, "email_in_use");
            return;
        }
        String id = "conta-" + (accounts.size() + 1);
        Account created = new Account(id, name, email, role, true);
        accounts.add(created);
        saveState();
        String payload = accountJson(created, true);
        payload = payload.substring(0, payload.length() - 1)
                + ",\"accessCode\":\"codigo-sintetico-nao-usar\"}";
        sendJson(exchange, 201, payload);
    }

    private static void handleConversationDetail(HttpExchange exchange, String contactId)
            throws IOException {
        if (!contactId.equals(CONTACT_ID)) {
            domainError(exchange, 404, "NOT_FOUND", "Conversa inexistente.");
            return;
        }
        Account account = currentAccount();
        if (account == null) {
            error(exchange, 401, "session_required");
            return;
        }
        if (!convMode.equals("HUMAN")) {
            domainError(exchange, 409, "NOT_HUMAN", "Conversa fora do modo humano.");
            return;
        }
        StringBuilder body = new StringBuilder();
        body.append("{\"contactId\":\"").append(CONTACT_ID).append("\",\"ownership\":\"HUMAN\",");
        body.append("\"status\":\"").append(status()).append("\",\"version\":").append(convVersion);
        body.append(",\"responsible\":").append(responsibleJson());
        body.append(",\"conversation\":{\"mode\":\"").append(convMode)
                .append("\",\"version\":").append(convVersion).append("},\"messages\":[");
        for (int index = 0; index < messages.size(); index++) {
            Message message = messages.get(index);
            if (index > 0) body.append(',');
            body.append("{\"eventId\":\"").append(esc(message.eventId))
                    .append("\",\"author\":\"").append(esc(message.author))
                    .append("\",\"text\":\"").append(esc(message.text))
                    .append("\",\"createdAt\":\"").append(esc(message.createdAt)).append("\"}");
        }
        body.append("]}");
        sendJson(exchange, 200, body.toString());
    }

    private static void handleAssume(HttpExchange exchange, String contactId) throws IOException {
        Account account = currentAccount();
        if (account == null) {
            error(exchange, 401, "session_required");
            return;
        }
        if (!validOrigin()) {
            error(exchange, 403, "origin_not_allowed");
            return;
        }
        if (!contactId.equals(CONTACT_ID)) {
            domainError(exchange, 404, "NOT_FOUND", "Conversa inexistente.");
            return;
        }
        if (!convMode.equals("HUMAN")) {
            domainError(exchange, 409, "NOT_HUMAN", "Conversa fora do modo humano.");
            return;
        }
        boolean duplicate = false;
        if (attendanceState.equals("NONE")) {
            attendanceState = "ASSUMED:" + account.id;
        } else if (attendanceState.equals("ASSUMED:" + account.id)) {
            duplicate = true;
        } else {
            domainError(exchange, 409, "ALREADY_ASSUMED", "Conversa ja assumida.");
            return;
        }
        saveState();
        sendJson(exchange, 200, "{\"contactId\":\"" + CONTACT_ID
                + "\",\"status\":\"ASSUMED\",\"assumedAt\":\"" + Instant.now()
                + "\",\"duplicate\":" + duplicate + "}");
    }

    private static void handleMessage(HttpExchange exchange, String contactId) throws IOException {
        Account account = currentAccount();
        if (account == null) {
            error(exchange, 401, "session_required");
            return;
        }
        if (!validOrigin()) {
            error(exchange, 403, "origin_not_allowed");
            return;
        }
        if (!contactId.equals(CONTACT_ID)) {
            domainError(exchange, 404, "NOT_FOUND", "Conversa inexistente.");
            return;
        }
        String key = header("Idempotency-Key");
        if (key == null || key.isBlank() || key.codePointCount(0, key.length()) > 128) {
            error(exchange, 400, "invalid_idempotency_key");
            return;
        }
        String keyTrim = key.trim();
        String body = readBody(exchange);
        String text = extract(TEXT, body);
        if (text.isBlank() || text.codePointCount(0, text.length()) > 8000) {
            error(exchange, 400, "invalid_text");
            return;
        }
        if (!convMode.equals("HUMAN")) {
            domainError(exchange, 409, "NOT_HUMAN", "Conversa fora do modo humano.");
            return;
        }
        if (attendanceState.equals("NONE")) {
            domainError(exchange, 409, "NOT_ASSUMED", "Conversa ainda sem pessoa responsavel.");
            return;
        }
        if (!attendanceState.equals("ASSUMED:" + account.id)) {
            domainError(exchange, 409, "ALREADY_ASSUMED",
                    "Outra pessoa e responsavel ou registro legado sem autor.");
            return;
        }
        Idem existing = idempotency.get(keyTrim);
        if (existing != null) {
            if (!existing.owner.equals(account.id) || !existing.contactId.equals(contactId)
                    || !existing.text.equals(text)) {
                domainError(exchange, 409, "IDEMPOTENCY_CONFLICT",
                        "Chave ja vinculada a outra operacao.");
                return;
            }
            sendJson(exchange, 200, sentJson(existing, true));
            return;
        }
        String eventId = "urn:urbana:outbound:fixture-" + (messages.size() + 1);
        String sentAt = Instant.now().toString();
        Idem idem = new Idem();
        idem.owner = account.id;
        idem.contactId = contactId;
        idem.text = text;
        idem.eventId = eventId;
        idem.sentAt = sentAt;
        idempotency.put(keyTrim, idem);
        messages.add(new Message(account.id, text, eventId, sentAt));
        sendCalls++;
        saveState();
        sendJson(exchange, 200, sentJson(idem, false));
    }

    private static void handleReconcile(HttpExchange exchange, String currentMode)
            throws IOException {
        if (!currentMode.equals("reconcile")) {
            error(exchange, 404, "not_found");
            return;
        }
        String authorization = header("Authorization");
        String token = authorization != null && authorization.startsWith("Bearer ")
                ? authorization.substring(7).trim() : "";
        if (reconcileToken.isBlank() || !constantTimeEquals(reconcileToken, token)) {
            error(exchange, 401, "admin_required");
            return;
        }
        int examined = 0;
        int released = 0;
        int skipped = 0;
        String now = Instant.now().toString();
        if (attendanceState.equals("ASSUMED:null") && convMode.equals("HUMAN")) {
            examined = 1;
            released = 1;
            attendanceState = "NONE";
            audits.add("event=operator_attendance_reconcile at=" + now
                    + " action=reconcile operatorId=legacy-reconciliation"
                    + " conversationRef=" + CONVERSATION_ID + " result=released");
        }
        audits.add("event=operator_attendance_reconcile at=" + now
                + " action=reconcile_summary operatorId=legacy-reconciliation result=ok"
                + " examined=" + examined + " released=" + released + " skipped=" + skipped);
        saveState();
        sendJson(exchange, 200, "{\"examined\":" + examined + ",\"released\":" + released
                + ",\"skipped\":" + skipped + "}");
    }

    private static String status() {
        return attendanceState.equals("NONE") ? "WAITING" : "ASSUMED";
    }

    private static String responsibleJson() {
        if (attendanceState.equals("NONE") || attendanceState.equals("ASSUMED:null")) {
            return "null";
        }
        String operatorId = attendanceState.substring("ASSUMED:".length());
        Account account = findAccountById(operatorId);
        String name = account == null ? "null" : "\"" + esc(account.name) + "\"";
        String masked = operatorId.length() <= 4 ? operatorId
                : operatorId.substring(operatorId.length() - 4);
        return "{\"name\":" + name + ",\"maskedReference\":\"op_****" + esc(masked) + "\"}";
    }

    private static String queueJson() {
        int waiting = status().equals("WAITING") ? 1 : 0;
        return "{\"waitingCount\":" + waiting
                + ",\"conversations\":[{\"contactId\":\"" + CONTACT_ID
                + "\",\"status\":\"" + status() + "\",\"version\":" + convVersion
                + ",\"responsible\":" + responsibleJson() + "}]}";
    }

    private static String personJson(Account account) {
        return "{\"id\":\"" + esc(account.id) + "\",\"name\":\"" + esc(account.name)
                + "\",\"email\":\"" + esc(account.email) + "\",\"role\":\"" + account.role + "\"}";
    }

    private static String accountJson(Account account, boolean includeActive) {
        return "{\"id\":\"" + esc(account.id) + "\",\"name\":\"" + esc(account.name)
                + "\",\"email\":\"" + esc(account.email) + "\",\"role\":\"" + account.role
                + "\"" + (includeActive ? ",\"active\":" + account.active : "") + "}";
    }

    private static String sentJson(Idem idem, boolean duplicate) {
        return "{\"contactId\":\"" + CONTACT_ID + "\",\"eventId\":\"" + esc(idem.eventId)
                + "\",\"status\":\"SENT\",\"duplicate\":" + duplicate
                + ",\"message\":\"Mensagem enviada.\",\"text\":\"" + esc(idem.text)
                + "\",\"sentAt\":\"" + esc(idem.sentAt) + "\"}";
    }

    private static String stateJson(String currentMode) {
        StringBuilder body = new StringBuilder();
        body.append("{\"mode\":\"").append(esc(currentMode)).append("\"");
        body.append(",\"accountsCount\":").append(accounts.size()).append(",\"accounts\":[");
        for (int i = 0; i < accounts.size(); i++) {
            Account account = accounts.get(i);
            if (i > 0) body.append(',');
            body.append("{\"id\":\"").append(esc(account.id))
                    .append("\",\"email\":\"").append(esc(account.email))
                    .append("\",\"role\":\"").append(account.role)
                    .append("\",\"active\":").append(account.active).append('}');
        }
        body.append("],\"conversation\":{\"contactId\":\"").append(CONTACT_ID)
                .append("\",\"id\":\"").append(CONVERSATION_ID)
                .append("\",\"mode\":\"").append(convMode)
                .append("\",\"version\":").append(convVersion)
                .append(",\"status\":\"").append(status())
                .append("\",\"attendancePresent\":").append(!attendanceState.equals("NONE"))
                .append(",\"operatorId\":")
                .append(attendanceState.startsWith("ASSUMED:")
                        && !attendanceState.equals("ASSUMED:null")
                        ? "\"" + esc(attendanceState.substring("ASSUMED:".length())) + "\""
                        : "null")
                .append(",\"messageCount\":").append(messages.size())
                .append(",\"messages\":[");
        for (int i = 0; i < messages.size(); i++) {
            Message message = messages.get(i);
            if (i > 0) body.append(',');
            body.append("{\"author\":\"").append(esc(message.author))
                    .append("\",\"text\":\"").append(esc(message.text))
                    .append("\",\"eventId\":\"").append(esc(message.eventId)).append("\"}");
        }
        body.append("]},\"auditCount\":").append(audits.size()).append(",\"audits\":[");
        for (int i = 0; i < audits.size(); i++) {
            if (i > 0) body.append(',');
            body.append('"').append(esc(audits.get(i))).append('"');
        }
        body.append("],\"legacyWrites\":").append(legacyWrites)
                .append(",\"sendCalls\":").append(sendCalls)
                .append(",\"idempotencyCount\":").append(idempotency.size())
                .append(",\"activeSessions\":").append(sessions.size())
                .append('}');
        return body.toString();
    }

    private static Account currentAccount() {
        String token = sessionToken();
        if (token == null) return null;
        String accountId = sessions.get(token);
        if (accountId == null) return null;
        Account account = findAccountById(accountId);
        return account == null || !account.active ? null : account;
    }

    private static String sessionToken() {
        String cookie = header("Cookie");
        if (cookie == null) return null;
        for (String part : cookie.split(";")) {
            String trimmed = part.trim();
            if (trimmed.startsWith("__Host-urbana-operator=")) {
                return trimmed.substring("__Host-urbana-operator=".length());
            }
        }
        return null;
    }

    private static boolean validOrigin() {
        String requestOrigin = header("Origin");
        return origin != null && !origin.isBlank() && origin.equals(requestOrigin);
    }

    private static boolean validBearer(String expected) {
        String authorization = header("Authorization");
        if (authorization == null || !authorization.startsWith("Bearer ")) return false;
        String presented = authorization.substring("Bearer ".length()).trim();
        return !presented.isBlank() && constantTimeEquals(expected, presented);
    }

    private static boolean constantTimeEquals(String expected, String presented) {
        if (expected == null || expected.isBlank() || presented == null) return false;
        return MessageDigest.isEqual(expected.getBytes(StandardCharsets.UTF_8),
                presented.getBytes(StandardCharsets.UTF_8));
    }

    private static Account findAccountByEmail(String email) {
        for (Account account : accounts) {
            if (account.email.equals(email)) return account;
        }
        return null;
    }

    private static Account findAccountById(String id) {
        for (Account account : accounts) {
            if (account.id.equals(id)) return account;
        }
        return null;
    }

    private static HttpExchange CURRENT;

    private static String header(String name) {
        return CURRENT.getRequestHeaders().getFirst(name);
    }

    private static String readBody(HttpExchange exchange) throws IOException {
        return new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
    }

    private static String extract(Pattern pattern, String body) {
        Matcher matcher = pattern.matcher(body == null ? "" : body);
        if (!matcher.find()) return "";
        return matcher.group(1);
    }

    private static String esc(String value) {
        if (value == null) return "";
        StringBuilder out = new StringBuilder();
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            switch (c) {
                case '\\' -> out.append("\\\\");
                case '"' -> out.append("\\\"");
                case '\n' -> out.append("\\n");
                case '\r' -> out.append("\\r");
                case '\t' -> out.append("\\t");
                default -> {
                    if (c < 0x20) {
                        out.append(String.format("\\u%04x", (int) c));
                    } else {
                        out.append(c);
                    }
                }
            }
        }
        return out.toString();
    }

    private static void error(HttpExchange exchange, int status, String code) throws IOException {
        sendJson(exchange, status, "{\"error\":\"" + esc(code) + "\"}");
    }

    private static void domainError(HttpExchange exchange, int status, String code, String message)
            throws IOException {
        sendJson(exchange, status, "{\"code\":\"" + esc(code) + "\",\"message\":\""
                + esc(message) + "\"}");
    }

    private static void sendText(HttpExchange exchange, int status, String body) throws IOException {
        byte[] payload = body.getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "text/plain; charset=utf-8");
        exchange.getResponseHeaders().set("Cache-Control", "no-store");
        exchange.sendResponseHeaders(status, payload.length);
        try (OutputStream out = exchange.getResponseBody()) {
            out.write(payload);
        }
    }

    private static void sendJson(HttpExchange exchange, int status, String body) throws IOException {
        byte[] payload = body.getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
        exchange.getResponseHeaders().set("Cache-Control", "no-store");
        exchange.getResponseHeaders().set("X-Content-Type-Options", "nosniff");
        exchange.sendResponseHeaders(status, payload.length);
        try (OutputStream out = exchange.getResponseBody()) {
            out.write(payload);
        }
    }

    private static void loadState() throws IOException {
        Properties props = new Properties();
        if (Files.isRegularFile(statePath)) {
            try (var reader = Files.newBufferedReader(statePath, StandardCharsets.UTF_8)) {
                props.load(reader);
            }
        }
        if (!props.containsKey("accounts.count")) {
            seed();
            saveState();
            return;
        }
        int accountCount = Integer.parseInt(props.getProperty("accounts.count", "0"));
        for (int i = 0; i < accountCount; i++) {
            String prefix = "account." + i + ".";
            accounts.add(new Account(
                    props.getProperty(prefix + "id"),
                    props.getProperty(prefix + "name"),
                    props.getProperty(prefix + "email"),
                    props.getProperty(prefix + "role"),
                    Boolean.parseBoolean(props.getProperty(prefix + "active"))));
        }
        int messageCount = Integer.parseInt(props.getProperty("messages.count", "0"));
        for (int i = 0; i < messageCount; i++) {
            String prefix = "message." + i + ".";
            messages.add(new Message(
                    props.getProperty(prefix + "author"),
                    props.getProperty(prefix + "text"),
                    props.getProperty(prefix + "eventId"),
                    props.getProperty(prefix + "createdAt")));
        }
        int auditCount = Integer.parseInt(props.getProperty("audits.count", "0"));
        for (int i = 0; i < auditCount; i++) {
            audits.add(props.getProperty("audit." + i, ""));
        }
        int idemCount = Integer.parseInt(props.getProperty("idempotency.count", "0"));
        for (int i = 0; i < idemCount; i++) {
            String prefix = "idem." + i + ".";
            Idem idem = new Idem();
            idem.owner = props.getProperty(prefix + "owner");
            idem.contactId = props.getProperty(prefix + "contactId");
            idem.text = props.getProperty(prefix + "text");
            idem.eventId = props.getProperty(prefix + "eventId");
            idem.sentAt = props.getProperty(prefix + "sentAt");
            idempotency.put(props.getProperty(prefix + "key"), idem);
        }
        int sessionCount = Integer.parseInt(props.getProperty("sessions.count", "0"));
        for (int i = 0; i < sessionCount; i++) {
            sessions.put(props.getProperty("session." + i + ".token"),
                    props.getProperty("session." + i + ".accountId"));
        }
        convMode = props.getProperty("conversation.mode", "HUMAN");
        convVersion = Integer.parseInt(props.getProperty("conversation.version", "5"));
        attendanceState = props.getProperty("conversation.attendance", "ASSUMED:null");
        legacyWrites = Integer.parseInt(props.getProperty("counter.legacyWrites", "0"));
        sendCalls = Integer.parseInt(props.getProperty("counter.sendCalls", "0"));
    }

    private static void seed() {
        accounts.add(new Account("conta-ceo", "CEO Sintetica", "ceo@urbana.test", "CEO", true));
        accounts.add(new Account("conta-atendente", "Atendente Sintetica",
                "atendente@urbana.test", "ATTENDANT", true));
        messages.add(new Message("CONTACT", "historico-sintetico-preservado",
                "evt-hist-1", "2026-12-23T11:00:00Z"));
        convMode = "HUMAN";
        convVersion = 5;
        attendanceState = "ASSUMED:null";
    }

    private static void saveState() {
        Properties props = new Properties();
        props.setProperty("accounts.count", Integer.toString(accounts.size()));
        for (int i = 0; i < accounts.size(); i++) {
            Account account = accounts.get(i);
            String prefix = "account." + i + ".";
            props.setProperty(prefix + "id", account.id);
            props.setProperty(prefix + "name", account.name);
            props.setProperty(prefix + "email", account.email);
            props.setProperty(prefix + "role", account.role);
            props.setProperty(prefix + "active", Boolean.toString(account.active));
        }
        props.setProperty("messages.count", Integer.toString(messages.size()));
        for (int i = 0; i < messages.size(); i++) {
            Message message = messages.get(i);
            String prefix = "message." + i + ".";
            props.setProperty(prefix + "author", message.author);
            props.setProperty(prefix + "text", message.text);
            props.setProperty(prefix + "eventId", message.eventId);
            props.setProperty(prefix + "createdAt", message.createdAt);
        }
        props.setProperty("audits.count", Integer.toString(audits.size()));
        for (int i = 0; i < audits.size(); i++) {
            props.setProperty("audit." + i, audits.get(i));
        }
        props.setProperty("idempotency.count", Integer.toString(idempotency.size()));
        int idemIndex = 0;
        for (Map.Entry<String, Idem> entry : idempotency.entrySet()) {
            String prefix = "idem." + idemIndex++ + ".";
            Idem idem = entry.getValue();
            props.setProperty(prefix + "key", entry.getKey());
            props.setProperty(prefix + "owner", idem.owner);
            props.setProperty(prefix + "contactId", idem.contactId);
            props.setProperty(prefix + "text", idem.text);
            props.setProperty(prefix + "eventId", idem.eventId);
            props.setProperty(prefix + "sentAt", idem.sentAt);
        }
        props.setProperty("sessions.count", Integer.toString(sessions.size()));
        int sessionIndex = 0;
        for (Map.Entry<String, String> entry : sessions.entrySet()) {
            String prefix = "session." + sessionIndex++ + ".";
            props.setProperty(prefix + "token", entry.getKey());
            props.setProperty(prefix + "accountId", entry.getValue());
        }
        props.setProperty("conversation.mode", convMode);
        props.setProperty("conversation.version", Integer.toString(convVersion));
        props.setProperty("conversation.attendance", attendanceState);
        props.setProperty("counter.legacyWrites", Integer.toString(legacyWrites));
        props.setProperty("counter.sendCalls", Integer.toString(sendCalls));
        try {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            props.store(out, "fixture local do ensaio I04; sem valor de producao");
            Files.write(statePath, out.toByteArray());
        } catch (IOException failure) {
            throw new IllegalStateException("falha ao persistir estado da fixture", failure);
        }
    }
}
