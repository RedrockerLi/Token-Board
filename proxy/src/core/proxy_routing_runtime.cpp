#include "proxy_server_internal.h"
#include "usage_parser.h"

std::vector<UpstreamCandidate> ProxyServer::resolve_candidates_cached(
    const Router::RouteResult &route, std::string &model) {
    model = fmt::strip_one_m_suffix_for_upstream(model);
    return resolve_candidates_uncached(router_, route, model);
}

// ── add_cors_headers ─────────────────────────────────────────────────────

void ProxyServer::add_cors_headers(httplib::Response &res) {
    res.set_header("Access-Control-Allow-Origin", "*");
    res.set_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
    res.set_header("Access-Control-Allow-Headers",
                   "Authorization, Content-Type, X-API-Key, X-Goog-Api-Key, "
                   "X-Session-ID, X-Conversation-ID");
}

// ── Format resolution helpers ────────────────────────────────────────────

/// Resolve the harness (client-side) format from the incoming request URL path.
/// Each chat endpoint has a canonical wire format:
///   /v1/chat/completions → OpenAI, /v1/responses → OpenAI Responses,
///   /v1/messages → Anthropic.
///
/// A client whose base URL already ends in `/v1` (e.g.
/// `ANTHROPIC_BASE_URL=http://host:8800/v1`) appends the endpoint again,
/// producing `/v1/v1/messages`.  Tolerate that double `/v1` prefix (mirrors
/// cc-switch, which registers `/v1/v1/chat/completions` etc.).
ir::ApiFormat harness_format_from_path(const std::string &path) {
    return endpoint_policy_for_path(path).client_format;
}

/// Parsed exactly once at the HTTP boundary and shared by routing, validation,
/// conversion, streaming and session affinity.
std::vector<CandidateRequestBody> candidate_request_bodies(
    const std::shared_ptr<const std::string> &original_body,
    const json &parsed,
    const std::string &requested_model,
    const std::vector<UpstreamCandidate> &candidates,
    ir::ApiFormat client_format) {
    std::vector<CandidateRequestBody> bodies;
    bodies.reserve(candidates.size());
    for (const auto &candidate : candidates) {
        // Cross-format attempts build their body lazily from the shared IR in
        // the stream callback.  Do not eagerly serialize an unused OpenAI-
        // shaped body for those candidates.
        if (ir::parse_api_format(candidate.account().api_format) != client_format) {
            bodies.emplace_back();
            continue;
        }
        if (candidate.upstream_model() == requested_model ||
            client_format == ir::ApiFormat::Google) {
            // Gemini names the model in the URL, never in the body, so a model
            // rewrite leaves the request bytes untouched.
            bodies.push_back(original_body);
            continue;
        }
        // Same-format model rewrites are deliberately lazy. The deferred
        // stream provider may never try this candidate after an earlier
        // healthy key succeeds; serializing here would waste CPU and memory.
        // Keep the slot empty and let StreamPipeline cache the first actual
        // (format,model) attempt. `parsed` is retained in the function
        // signature for compatibility with non-stream callers.
        (void)parsed;
        bodies.emplace_back();
    }
    return bodies;
}

/// Resolved upstream target (path + auth/path options) for a route.
UpstreamTarget resolve_upstream_target(const EndpointPolicy &policy,
                                       const std::string &api_format,
                                       const std::string &base_url,
                                       const std::string &endpoint_path,
                                       const std::string &model,
                                       bool streaming,
                                       const std::string &auth_header,
                                       const Database::TimeoutConfig &tc) {
    UpstreamTarget t;
    resolve_upstream_path(policy, api_format, base_url, endpoint_path, model,
                          streaming, t.path, t.opts.path_is_full);
    t.opts.auth_scheme = resolve_auth_scheme(api_format, auth_header);
    t.opts.streaming_first_byte_timeout = tc.streaming_first_byte_timeout;
    t.opts.streaming_semantic_timeout = tc.streaming_first_byte_timeout;
    t.opts.streaming_idle_timeout = tc.streaming_idle_timeout;
    t.opts.non_streaming_timeout = tc.non_streaming_timeout;
    t.opts.non_streaming_total_timeout = tc.non_streaming_timeout;
    return t;
}

std::string resolve_auth_scheme(const std::string &api_format,
                                const std::string &configured) {
    const auto format = ir::parse_api_format(api_format);
    // Gemini documents `x-goog-api-key`; Vertex-style gateways expect a bearer
    // token, which the explicit setting can still select.
    const char *automatic = format == ir::ApiFormat::Anthropic ? "x-api-key"
        : format == ir::ApiFormat::Google ? "x-goog-api-key"
        : "bearer";
    // Snapshot loading already emits these canonical spellings for normal
    // configuration. Keep the hot path allocation-free for that common case.
    if (configured == "bearer" || configured == "x-api-key" ||
        configured == "x-goog-api-key")
        return configured;
    if (configured == "auto") return automatic;
    std::string scheme = configured;
    std::transform(scheme.begin(), scheme.end(), scheme.begin(),
                   [](unsigned char value) {
                       return static_cast<char>(std::tolower(value));
                   });
    if (scheme.empty() || scheme == "auto") return automatic;
    if (scheme == "x-api-key" || scheme == "bearer" || scheme == "x-goog-api-key")
        return scheme;
    // UpstreamClient supports only these three wire forms. Preserve the
    // historical safe default for malformed configuration rather than
    // accidentally sending an unsupported authentication header.
    return "bearer";
}

/// Per-format timeout config for a client request, mirroring cc-switch's
/// per-app-type timeouts keyed here by the client's wire format.
Database::TimeoutConfig ProxyServer::timeout_config_cached(
    EndpointKind kind) {
    return router_.timeout_config(endpoint_policy(kind).name);
}

std::uint64_t ProxyServer::request_started(std::uint64_t request_id,
                                           const std::string &model,
                                           bool streaming) {
    // Zero is the invalid sentinel. The handler allocates the request ID before
    // validation so the same ID is available for early failures and upstream
    // attempts; retain a safe fallback for internal callers.
    const std::uint64_t id = request_id == 0 ? allocate_request_id() : request_id;
    {
        std::lock_guard<std::mutex> lock(live_requests_mutex_);
        live_requests_.emplace(id, LiveRequest{model, streaming});
    }
    in_flight_count_.fetch_add(1, std::memory_order_relaxed);
    return id;
}

void ProxyServer::request_finished(std::uint64_t request_id) {
    if (request_id == 0) return;
    bool removed = false;
    {
        std::lock_guard<std::mutex> lock(live_requests_mutex_);
        removed = live_requests_.erase(request_id) != 0;
    }
    if (removed) in_flight_count_.fetch_sub(1, std::memory_order_relaxed);
}

/// Retries share one pre-response budget.  Without this clamp, N unhealthy
/// keys each consume the full configured timeout and turn a 60s request into
/// an N×60s stall.  A successfully committed stream is not cut off here; its
/// normal idle timeout continues to protect the established stream.
bool clamp_to_remaining_budget(Database::TimeoutConfig &tc,
                                      std::chrono::steady_clock::time_point deadline,
                                      bool streaming) {
    auto remaining = std::chrono::duration_cast<std::chrono::milliseconds>(
        deadline - std::chrono::steady_clock::now()).count();
    if (remaining <= 0) return false;
    const int seconds = std::max(1, static_cast<int>((remaining + 999) / 1000));
    int &field = streaming ? tc.streaming_first_byte_timeout
                           : tc.non_streaming_timeout;
    field = field > 0 ? std::min(field, seconds) : seconds;
    return true;
}

/// Non-streaming usage parser dispatcher by upstream api_format.
std::optional<UsageAccounting>
parse_usage_for_format(const std::string &api_format, const std::string &body) {
    const auto format = ir::parse_api_format(api_format);
    const auto wire = fmt::parse_usage_for_format(format, body);
    if (!wire) return std::nullopt;
    return UsageAccounting::from_ir(wire->usage, format, wire->model);
}

/// Project the format/IR usage into the database-compatible accounting shape.
UsageAccounting usage_from_ir(const ir::Usage &u,
                              ir::ApiFormat upstream_fmt) {
    return UsageAccounting::from_ir(u, upstream_fmt);
}

std::string model_for_success_log(const std::string &response_model,
                                  const UpstreamCandidate &candidate) {
    return response_model.empty() ? candidate.upstream_model() : response_model;
}

std::string model_from_stream_event(const ir::StreamEvent &event) {
    if (event.type != ir::StreamEventType::MessageStart ||
        !event.extra.contains("model") || !event.extra["model"].is_string())
        return {};
    return event.extra["model"].get<std::string>();
}

/// True when a clean TCP FIN before the first response byte unambiguously
/// means the client closed the connection (every streaming request and every
/// HTTP/1.1 Keep-Alive request).
bool downstream_fin_is_disconnect(const httplib::Request &req, bool streaming) {
    if (streaming) return true;
    if (req.version != "HTTP/1.1") return false;
    std::string conn = req.get_header_value("Connection");
    std::transform(conn.begin(), conn.end(), conn.begin(),
                   [](unsigned char c) {
                       return static_cast<char>(std::tolower(c));
                   });
    return conn.find("close") == std::string::npos;
}

/// Check whether the client disconnected while we waited for upstream.
bool client_disconnected(const httplib::Request &req,
                                std::uint64_t inflight_id,
                                const std::string &model) {
    if (client_socket_gone(req.client_socket,
                           downstream_fin_is_disconnect(req, false))) {
        TB_LOG_DEBUG("[Proxy] Client gone, drop response "
                        "(inflight=%llu, model=%s)\n",
                static_cast<unsigned long long>(inflight_id), model.c_str());
        return true;
    }
    return false;
}

/// True if the client socket is already closed.  Used as a final race-safe
/// check after the process-wide watchdog has cancelled an upstream request,
/// and during bounded concurrency grace waits.
bool client_socket_gone(int sock, bool fin_is_disconnect) {
    if (sock == INVALID_SOCKET) return false;
    struct pollfd pfd;
    pfd.fd = sock;
#ifdef POLLRDHUP
    pfd.events = fin_is_disconnect ? (POLLIN | POLLRDHUP) : POLLIN;
#else
    pfd.events = POLLIN;
#endif
    pfd.revents = 0;
    if (poll(&pfd, 1, 0) <= 0) return false;
    if (pfd.revents & (POLLHUP | POLLERR | POLLNVAL)) return true;
#ifdef POLLRDHUP
    if (fin_is_disconnect && (pfd.revents & POLLRDHUP)) {
        char probe = 0;
        const ssize_t got = ::recv(sock, &probe, 1, MSG_PEEK | MSG_DONTWAIT);
        return got == 0 ||
               (got < 0 && errno != EAGAIN && errno != EWOULDBLOCK &&
                errno != EINTR);
    }
#endif
    return false;
}

UpstreamClient::ForwardResult forward_endpoint_attempt(
    UpstreamClient &upstream, const EndpointPolicy &policy,
    const UpstreamCandidate &candidate, bool streaming,
    const std::string &body, const std::string &content_type,
    int remaining_budget_ms, const Database::TimeoutConfig &timeouts,
    int client_socket,
    const std::function<bool(const char *, size_t)> &on_chunk,
    const std::function<void(ForwardOptions &)> &configure) {
    auto bounded = timeouts;
    const int seconds = std::max(1, (remaining_budget_ms + 999) / 1000);
    if (policy.timeout_class == TimeoutClass::Streaming)
        bounded.streaming_first_byte_timeout = std::min(
            bounded.streaming_first_byte_timeout, seconds);
    else
        bounded.non_streaming_timeout = std::min(
            bounded.non_streaming_timeout, seconds);
    // The target model (not the client's) names the upstream resource: for
    // Gemini it is a path variable, and for every other wire the body rewrite
    // uses the same value.
    auto target = resolve_upstream_target(
        policy,
        candidate.account().api_format, candidate.account().base_url,
        candidate.account().endpoint_path, candidate.upstream_model(),
        streaming, candidate.account().auth_header, bounded);
    target.opts.attempt_budget_ms = remaining_budget_ms;
    target.opts.downstream_socket = client_socket;
    if (configure) configure(target.opts);
    const std::string method = policy.http_method == HttpMethod::Get
        ? "GET" : "POST";
    return upstream.forward(method, candidate.account().base_url,
                            candidate.key(), target.path, body, content_type,
                            on_chunk, target.opts);
}

// ── handle_chat_request ──────────────────────────────────────────────────

/// Entry point for /v1/chat/completions, /v1/messages and /v1/responses.
/// The harness format comes from the incoming request URL path; when it matches
/// the account's api_format we use the passthrough fast path, otherwise we
/// convert via the IR codecs.
///
/// Candidate handling: plain accounts have one candidate; aggregate accounts
/// may have several (same model → several upstreams, priority order).  The
/// first candidate that is not cooling down and has a free concurrency slot
/// wins.  Non-streaming requests fall back to the next candidate when the
/// upstream answers 429 (plan accounts then cool down for 5h) or 5xx before
/// anything was sent to the client.  Streaming requests are one-shot: once
/// the chunked provider starts, headers are committed, so no fallback.
