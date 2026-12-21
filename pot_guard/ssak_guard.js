// SPDX-License-Identifier: GPL-3.0-only
//
// Hardened entry point for bgutil-ytdlp-pot-provider (GPL-3.0-only,
// https://github.com/Brainicism/bgutil-ytdlp-pot-provider).
// Modified by 싹싹김치, 2026-12: this file REPLACES the upstream server/build/main.js.
// prepare_bundle.py copies it next to the pinned upstream session_manager.js.
//
// Contract with main.py (PotProvider):
//   stdin  : first line {"token": "<secret>"}; the pipe then stays open as a lifeline.
//            EOF means the app is gone, so this process exits. Never use argv for the token.
//   stdout : exactly one line {"ready": true, "port": N, "pid": N}
//   HTTP   : 127.0.0.1 on an OS-assigned port, "Authorization: Bearer <secret>" on every route.
//            Failures answer with a fixed code only; upstream details never leave this process.
//
// Residual risk (docs/LICENSE_COMPLIANCE_NOTES.md, section 5): the interpreter script fetched from
// www.google.com runs inside this process. Node 22's --permission blocks files, child
// processes, workers and addons, but it is not a sandbox for hostile JavaScript and it does not
// restrict the network. The URL allowlist below only governs requests made through our fetch.
import { AsyncLocalStorage } from "node:async_hooks";
import { createHash, timingSafeEqual } from "node:crypto";
import { createServer } from "node:http";
import { createInterface } from "node:readline";

const HOST = "127.0.0.1";
const MIN_TOKEN_LENGTH = 32;
const MAX_BODY_BYTES = 1024 * 1024;
const MAX_PROGRAM_CHARS = 512 * 1024;
const MAX_CONTENT_BINDING_CHARS = 4096;
const MAX_CONTEXT_CHARS = 128 * 1024;
const MAX_REMOTE_BYTES = 16 * 1024 * 1024;
const MAX_CLIENT_FIELDS = 64;
const MAX_CLIENT_FIELD_CHARS = 8192;
const MAX_MINTERS = 8; // cached BotGuard VMs, oldest evicted first
const MAX_ACTIVE_JOBS = 6; // 3 downloads + 2 analyses + 1 spare
const MAX_CONNECTIONS = 32;

const HEADERS_TIMEOUT_MS = 5000;
const REQUEST_TIMEOUT_MS = 10000; // time to receive the request, not to answer it
const KEEP_ALIVE_TIMEOUT_MS = 5000;
const FETCH_TIMEOUT_MS = 15000;
const JOB_TIMEOUT_MS = 40000;
const SOCKET_IDLE_TIMEOUT_MS = JOB_TIMEOUT_MS + 5000; // a socket is idle while its job runs

// The only outbound requests the token flow needs. The interpreter JavaScript that
// upstream evaluates can therefore only come from Google's own script path.
const INTERPRETER_URL = /^\/\/www\.google\.com\/js\/(?:th|bg)\/[A-Za-z0-9_-]{16,128}\.js$/;
const ATT_GET_URL = "https://www.youtube.com/youtubei/v1/att/get?prettyPrint=false";
const GENERATE_IT_URL =
    "https://jnn-pa.googleapis.com/$rpc/google.internal.waa.v1.Waa/GenerateIT";

class RequestError extends Error {
    constructor(status, message) {
        super(message);
        this.status = status;
    }
}

const isObject = (value) =>
    value !== null && typeof value === "object" && !Array.isArray(value);

function die(message) {
    process.stderr.write(`pot guard: ${message}\n`);
    process.exit(1);
}

function readBootstrap() {
    return new Promise((resolve) => {
        const lines = createInterface({ input: process.stdin });
        let received = false;
        lines.once("line", (line) => {
            received = true;
            resolve(line);
        });
        lines.once("close", () => {
            if (!received) die("no bootstrap token on stdin");
            process.exit(0); // the parent closed the pipe or died
        });
    });
}

function makeTokenCheck(token) {
    // Hash both sides so timingSafeEqual always compares equal lengths.
    const digest = (value) => createHash("sha256").update(value, "utf8").digest();
    const expected = digest(`Bearer ${token}`);
    return (header) => timingSafeEqual(digest(String(header ?? "")), expected);
}

// Used for both sources: the web page challenge sent by the app and the /att/get answer.
export function validateChallenge(challenge) {
    if (!isObject(challenge)) throw new RequestError(400, "invalid challenge");
    const { program, globalName, interpreterHash } = challenge;
    const url = isObject(challenge.interpreterUrl)
        ? challenge.interpreterUrl.privateDoNotAccessOrElseTrustedResourceUrlWrappedValue
        : undefined;
    if (typeof program !== "string" || !program || program.length > MAX_PROGRAM_CHARS)
        throw new RequestError(400, "invalid challenge program");
    if (typeof globalName !== "string" || !/^[A-Za-z_$][\w$]{0,63}$/.test(globalName))
        throw new RequestError(400, "invalid challenge globalName");
    if (typeof url !== "string" || !INTERPRETER_URL.test(url))
        throw new RequestError(400, "untrusted challenge interpreter URL");
    // Only the format is checked. Google publishes no way to verify the script bytes, so trust
    // rests on TLS to www.google.com plus the fixed script path.
    if (interpreterHash !== undefined && interpreterHash !== null
        && (typeof interpreterHash !== "string" || interpreterHash.length > 256))
        throw new RequestError(400, "invalid challenge interpreterHash");
    // Rebuild instead of forwarding: inline interpreterJavascript and unknown keys are dropped.
    return {
        program,
        globalName,
        interpreterHash,
        interpreterUrl: { privateDoNotAccessOrElseTrustedResourceUrlWrappedValue: url },
    };
}

// /att/get needs only the flat client description; nested page data is dropped.
function validateContext(context) {
    if (!isObject(context) || !isObject(context.client)
        || JSON.stringify(context).length > MAX_CONTEXT_CHARS)
        throw new RequestError(400, "invalid innertube_context");
    for (const key of ["remoteHost", "visitorData", "clientName", "clientVersion"])
        if (context.client[key] !== undefined && context.client[key] !== null
            && typeof context.client[key] !== "string")
            throw new RequestError(400, `invalid innertube_context.client.${key}`);
    const client = Object.entries(context.client).filter(([, value]) =>
        ["string", "number", "boolean"].includes(typeof value));
    if (client.length > MAX_CLIENT_FIELDS
        || client.some(([key, value]) => !/^[A-Za-z]\w{0,63}$/.test(key)
            || String(value).length > MAX_CLIENT_FIELD_CHARS))
        throw new RequestError(400, "invalid innertube_context.client");
    return { client: Object.fromEntries(client) };
}

// GenerateIT answers [integrityToken, ttlSeconds, mintRefreshThreshold, fallbackToken].
export function validateIntegrityToken(data) {
    if (!Array.isArray(data) || typeof data[0] !== "string" || !data[0]
        || data[0].length > 16384 || !Number.isFinite(data[1]) || data[1] <= 0
        || data[1] > 7 * 86400)
        throw new Error("invalid integrity token response");
    return data.slice(0, 4);
}

const ALLOWED_FIELDS = new Set([
    "bypass_cache", "challenge", "content_binding", "innertube_context",
    // The yt-dlp plugin always sends these keys; only their "off" values are accepted.
    "proxy", "source_address", "disable_tls_verification",
]);

export function validateGetPot(body) {
    if (!isObject(body)) throw new RequestError(400, "JSON object required");
    for (const key of Object.keys(body))
        if (!ALLOWED_FIELDS.has(key)) throw new RequestError(400, "unsupported field");
    for (const key of ["proxy", "source_address", "disable_tls_verification"])
        if (body[key]) throw new RequestError(400, `${key} is not allowed`);
    if (body.bypass_cache !== undefined && body.bypass_cache !== null
        && typeof body.bypass_cache !== "boolean")
        throw new RequestError(400, "invalid bypass_cache");

    const context = body.innertube_context == null
        ? undefined : validateContext(body.innertube_context);
    const contentBinding = body.content_binding || context?.client.visitorData;
    if (typeof contentBinding !== "string" || !contentBinding
        || contentBinding.length > MAX_CONTENT_BINDING_CHARS)
        throw new RequestError(400, "invalid content_binding");
    return {
        contentBinding,
        bypassCache: body.bypass_cache === true,
        challenge: body.challenge == null ? undefined : validateChallenge(body.challenge),
        context,
    };
}

function readJson(request) {
    if (!/^application\/json(?:\s*;|$)/i.test(request.headers["content-type"] ?? ""))
        throw new RequestError(415, "application/json required");
    if (Number(request.headers["content-length"] ?? 0) > MAX_BODY_BYTES)
        throw new RequestError(413, "request too large");
    return new Promise((resolve, reject) => {
        const chunks = [];
        let size = 0;
        request.on("data", (chunk) => {
            size += chunk.length;
            if (size > MAX_BODY_BYTES) {
                reject(new RequestError(413, "request too large"));
                request.removeAllListeners("data");
                request.resume();
                return;
            }
            chunks.push(chunk);
        });
        request.on("error", reject);
        request.on("end", () => {
            try {
                resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
            } catch {
                reject(new RequestError(400, "invalid JSON"));
            }
        });
    });
}

/** Replaces upstream's fetch: same retries, but allowlisted, size-limited and cancellable. */
export function makeFetch(axios, signal, maxRetries, intervalMs) {
    const pause = (ms) => new Promise((resolve) => {
        const done = () => {
            clearTimeout(timer);
            signal.removeEventListener("abort", done);
            resolve();
        };
        const timer = setTimeout(done, ms);
        signal.addEventListener("abort", done);
    });
    return async (url, options) => {
        if (typeof url !== "string"
            || !(url === ATT_GET_URL || url === GENERATE_IT_URL
                || (url.startsWith("https:") && INTERPRETER_URL.test(url.slice("https:".length)))))
            throw new Error("outbound URL is not allowed");
        for (let attempt = 1; ; attempt++) {
            signal.throwIfAborted();
            let response;
            try {
                response = await axios.request({
                    url,
                    method: options?.method ?? "GET",
                    headers: options?.headers,
                    data: options?.body,
                    signal,
                    timeout: FETCH_TIMEOUT_MS,
                    proxy: false,
                    maxRedirects: 0,
                    maxContentLength: MAX_REMOTE_BYTES,
                    responseType: "text",
                    transformResponse: [(body) => body],
                });
            } catch (error) {
                if (signal.aborted || attempt >= maxRetries) throw error;
                await pause(intervalMs);
                continue;
            }
            const body = response.data;
            if (typeof body !== "string" || !body) throw new Error("empty upstream response");
            return {
                ok: true,
                status: response.status,
                text: async () => body,
                json: async () => {
                    const data = JSON.parse(body);
                    if (url === GENERATE_IT_URL) return validateIntegrityToken(data);
                    return { bgChallenge: validateChallenge(data?.bgChallenge) };
                },
            };
        }
    };
}

/** Runs one token job with a deadline. A cancelled job keeps its slot until it really stops. */
function makeJobRunner(currentSignal) {
    let active = 0;
    return async (clientGone, job) => {
        if (active >= MAX_ACTIVE_JOBS) throw new RequestError(503, "busy");
        active += 1;
        const controller = new AbortController();
        const abort = () => controller.abort();
        clientGone.addEventListener("abort", abort);
        if (clientGone.aborted) abort();
        let timer;
        const deadline = new Promise((_, reject) => {
            timer = setTimeout(() => {
                abort();
                reject(new RequestError(504, "token_timeout"));
            }, JOB_TIMEOUT_MS);
        });
        const work = currentSignal.run(controller.signal, job);
        try {
            // After the deadline only a BotGuard VM that never answers can still be pending;
            // releasing the slot keeps the server usable.
            return await Promise.race([work, deadline]);
        } finally {
            work.catch(() => {});
            clearTimeout(timer);
            clientGone.removeEventListener("abort", abort);
            active -= 1;
        }
    };
}

// Upstream wraps every stage in a fixed outer message; map it to a code and drop the rest.
const FAILURE_CODES = [
    ["Could not get BotGuard challenge", "challenge_failed"],
    ["Failed to create BG client", "botguard_failed"],
    ["Failed to generate an integrity token", "integrity_token_failed"],
    ["Failed to mint POT", "mint_failed"],
];
function failureCode(error) {
    const message = String(error?.message ?? "");
    return FAILURE_CODES.find(([prefix]) => message.startsWith(prefix))?.[1] ?? "token_failed";
}

async function main() {
    let bootstrap;
    try {
        bootstrap = JSON.parse(await readBootstrap());
    } catch {
        die("invalid bootstrap message");
    }
    const token = bootstrap?.token;
    if (typeof token !== "string" || token.length < MIN_TOKEN_LENGTH)
        die("missing or weak token");
    const authorized = makeTokenCheck(token);
    bootstrap = undefined;

    // stdout carries only the ready line, and tokens are never logged.
    for (const name of ["debug", "log", "info", "warn", "error"]) console[name] = () => {};

    const [{ SessionManager }, { VERSION }, { default: axios }] = await Promise.all([
        import("./session_manager.js"), import("./utils.js"), import("axios"),
    ]);

    const currentSignal = new AsyncLocalStorage();
    const runJob = makeJobRunner(currentSignal);
    class GuardedSessionManager extends SessionManager {
        getFetch(_proxySpec, maxRetries, intervalMs) {
            return makeFetch(axios, currentSignal.getStore(), maxRetries, intervalMs);
        }
    }
    const sessions = new GuardedSessionManager(false);
    const trimMinters = () => {
        for (const key of sessions.minterCache.keys()) {
            if (sessions.minterCache.size <= MAX_MINTERS) break;
            sessions.minterCache.delete(key); // Map keeps insertion order: oldest first
        }
    };

    const routes = {
        "GET /ping": () => ({ server_uptime: process.uptime(), version: VERSION }),
        "POST /get_pot": async (request, clientGone) => {
            const input = validateGetPot(await readJson(request));
            return runJob(clientGone, async () => {
                try {
                    return await sessions.generatePoToken(
                        input.contentBinding, "", input.bypassCache, undefined, false,
                        input.challenge, input.context);
                } finally {
                    trimMinters();
                }
            });
        },
        "POST /invalidate_caches": () => void sessions.invalidateCaches(),
        "POST /invalidate_it": () => void sessions.invalidateIT(),
    };

    let expectedHost;
    const server = createServer({
        // Node checks header/request deadlines only this often (default 30 s).
        connectionsCheckingInterval: 1000,
        headersTimeout: HEADERS_TIMEOUT_MS,
        requestTimeout: REQUEST_TIMEOUT_MS,
        keepAliveTimeout: KEEP_ALIVE_TIMEOUT_MS,
    }, async (request, response) => {
        const gone = new AbortController();
        response.on("close", () => {
            if (!response.writableFinished) gone.abort();
        });
        const reply = (status, payload) => {
            const body = payload === undefined ? "" : JSON.stringify(payload);
            response.writeHead(status, {
                "Content-Type": "application/json",
                "Content-Length": Buffer.byteLength(body),
                "Cache-Control": "no-store",
                // An error may leave part of the request unread; do not reuse that socket.
                ...(status >= 400 ? { Connection: "close" } : {}),
            });
            response.end(body);
        };
        try {
            if (!authorized(request.headers.authorization))
                return reply(401, { error: "unauthorized" });
            // Browsers always send Origin on cross-site POST; a rebinding page sends its own Host.
            if (request.headers.host !== expectedHost || request.headers.origin !== undefined)
                return reply(403, { error: "forbidden" });
            const route = Object.hasOwn(routes, `${request.method} ${request.url}`)
                ? routes[`${request.method} ${request.url}`] : undefined;
            if (!route) return reply(404, { error: "not found" });
            const result = await route(request, gone.signal);
            return reply(result === undefined ? 204 : 200, result);
        } catch (error) {
            if (error instanceof RequestError)
                return reply(error.status, { error: error.message });
            return reply(500, { error: failureCode(error) });
        }
    });
    server.timeout = SOCKET_IDLE_TIMEOUT_MS;
    server.maxConnections = MAX_CONNECTIONS;
    server.on("error", (error) => die(`listen failed (${error.code ?? "unknown"})`));
    server.listen({ host: HOST, port: 0, exclusive: true }, () => {
        const { port } = server.address();
        expectedHost = `${HOST}:${port}`;
        process.stdout.write(`${JSON.stringify({ ready: true, port, pid: process.pid })}\n`);
    });
}

await main();
