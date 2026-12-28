#include "transport_internal.h"
#include "http_debug_log.h"
#include "upstream_failure_kind.h"

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <ctime>
#include <iomanip>
#include <sstream>

namespace {

// Upstream Retry-After: delta-seconds or an HTTP-date.  Absent or
// unparseable hints read as 0 (the caller applies its own avoid window);
// usable ones clamp into [1, 86400] so a far-future date cannot hold a key
// out longer than a day.
int parse_retry_after_seconds(const std::string &value) {
    if (value.empty()) return 0;
    bool digits_only = true;
    for (unsigned char c : value)
        if (!std::isdigit(c)) digits_only = false;
    if (digits_only) {
        const long seconds = std::strtol(value.c_str(), nullptr, 10);
        return static_cast<int>(std::clamp<long>(seconds, 1, 86400));
    }
    std::tm tm{};
    std::istringstream stream(value);
    stream >> std::get_time(&tm, "%a, %d %b %Y %H:%M:%S GMT");
    if (stream.fail()) return 0;
    tm.tm_isdst = 0;
    const std::time_t when = timegm(&tm);
    if (when <= 0) return 0;
    const long seconds = static_cast<long>(when - std::time(nullptr));
    if (seconds <= 0) return 1;
    return static_cast<int>(std::min<long>(seconds, 86400));
}

}  // namespace

namespace upstream_metrics_detail {

// ClientPool is intentionally private to the forwarding implementation.  A
// narrow read-only bridge lets the dedicated metrics TU aggregate pool data
// without exposing the pool or its mutation methods as a public API.
UpstreamClient::TransportMetrics pool_metrics() {
    return ClientPool::instance().metrics();
}

}  // namespace upstream_metrics_detail

UpstreamClient::ForwardResult
UpstreamClient::forward(const std::string &method,
                        const std::string &base_url,
                        const std::string &upstream_key,
                        const std::string &path,
                        const std::string &body,
                        const std::string &content_type,
                        std::function<bool(const char *, size_t)> on_chunk,
                        const ForwardOptions &opts) {
    ForwardResult result;
    auto t0 = std::chrono::steady_clock::now();

    std::string scheme_host;   // "https://uni-api.cstcloud.cn"
    std::string url_path;      // "/v1"

    size_t scheme_end = base_url.find("://");
    if (scheme_end == std::string::npos) {
        result.status_code = 502;
        result.failure_kind = UpstreamFailureKind::Configuration;
        result.error = "Invalid base_url: no scheme";
        return result;
    }
    scheme_end += 3;  // past "://"
    if (scheme_end >= base_url.size()) {
        result.status_code = 502;
        result.failure_kind = UpstreamFailureKind::Configuration;
        result.error = "Invalid base_url: missing host";
        return result;
    }

    size_t path_start = base_url.find('/', scheme_end);
    if (path_start == std::string::npos) {
        scheme_host = base_url;
        url_path = "";
    } else {
        scheme_host = base_url.substr(0, path_start);
        url_path = base_url.substr(path_start);
        while (url_path.size() > 1 && url_path.back() == '/')
            url_path.pop_back();
    }

    std::string full_path = opts.path_is_full ? path : url_path + path;
    const std::string debug_target = scheme_host + full_path;
    const bool streaming = static_cast<bool>(on_chunk);
    const long long deadline_started_ms = now_ms();
    const TimeoutChoice connection_timeout =
        connection_timeout_for(streaming, opts);

    const OriginParts origin_parts = parse_origin(scheme_host);
    if (!origin_parts.valid) {
        result.status_code = 502;
        result.failure_kind = UpstreamFailureKind::Configuration;
        result.error = "Invalid upstream origin";
        return result;
    }
    const int64_t configured_lease_budget =
        opts.attempt_budget_ms > 0 ? opts.attempt_budget_ms :
        static_cast<int64_t>(std::max(opts.non_streaming_total_timeout,
                                     opts.streaming_first_byte_timeout)) * 1000;
    const int lease_budget_ms = static_cast<int>(
        std::clamp<int64_t>(configured_lease_budget, 1, 5000));
    auto origin_lease = OriginLimiter::instance().acquire(
        origin_parts.origin, lease_budget_ms);
    if (!origin_lease) {
        result.status_code = 503;
        result.failure_kind = UpstreamFailureKind::OriginCapacity;
        result.error = "Upstream connection lease budget exhausted";
        return result;
    }

    auto watch = std::make_shared<ForwardWatch>();
    watch->semantic_seen = opts.semantic_seen;
    watch->semantic_progress = opts.semantic_progress;
    watch->downstream_socket = opts.downstream_socket;
    watch->cancel_on_read_eof = streaming || opts.downstream_fin_is_disconnect;

    std::vector<std::string> dns_addresses;
    const auto dns_started = std::chrono::steady_clock::now();
    if (numeric_host(origin_parts.hostname)) {
        dns_addresses.push_back(origin_parts.hostname);
    } else {
        const int64_t dns_deadline_ms = deadline_after(
            deadline_started_ms, connection_timeout.seconds * 1000LL);
        auto dns = DnsResolver::instance().resolve(
            origin_parts.hostname, dns_deadline_ms,
            [&watch] {
                return !watch->running.load(std::memory_order_acquire) ||
                       watch->expired.load(std::memory_order_acquire);
            });
        switch (dns.status) {
            case DnsResolution::Status::Ok:
                dns_addresses = std::move(dns.addresses);
                break;
            case DnsResolution::Status::TimedOut:
                result.status_code = 504;
                result.is_timeout = true;
                result.failure_kind = UpstreamFailureKind::DnsTimeout;
                result.timeout_secs = connection_timeout.seconds;
                result.error = "Upstream DNS deadline exceeded";
                return result;
            default:
                result.status_code = 502;
                result.failure_kind = UpstreamFailureKind::DnsFailure;
                result.error = dns.error.empty() ? "Upstream DNS lookup failed"
                                                 : dns.error;
                return result;
        }
    }
    if (dns_addresses.empty()) {
        result.status_code = 502;
        result.failure_kind = UpstreamFailureKind::DnsNoAddress;
        result.error = "Upstream DNS returned no usable addresses";
        return result;
    }
    const int dns_ms = static_cast<int>(
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now() - dns_started).count());
    upstream_metrics::dns_lookups.fetch_add(1, std::memory_order_relaxed);
    upstream_metrics::dns_total_ms.fetch_add(static_cast<std::uint64_t>(
        std::max(0, dns_ms)), std::memory_order_relaxed);

    httplib::Headers headers;
    if (opts.auth_scheme == "x-api-key") {
        headers = {
            {"x-api-key", upstream_key},
            {"anthropic-version", "2023-06-01"},
            {"Content-Type", content_type},
        };
    } else if (opts.auth_scheme == "x-goog-api-key") {
        headers = {
            {"x-goog-api-key", upstream_key},
            {"Content-Type", content_type},
        };
    } else {
        headers = {
            {"Authorization", "Bearer " + upstream_key},
            {"Content-Type", content_type},
        };
    }
    if (!opts.anthropic_beta.empty())
        headers.emplace("anthropic-beta", opts.anthropic_beta);
    // Sub-type headers come from the profile's decorator; the default
    // profile's decorator adds nothing, so this is unconditional.
    UpstreamHeaderList profile_headers;
    opts.upstream_profile->decorate_headers(profile_headers,
                                            opts.upstream_session);
    for (const auto &header : profile_headers)
        headers.emplace(header.first, header.second);

    if (streaming) {
        watch->set_initial_deadlines(deadline_started_ms,
                                     opts.streaming_first_byte_timeout,
                                     opts.streaming_semantic_timeout,
                                     opts.streaming_idle_timeout);
    } else {
        watch->set_initial_deadlines(deadline_started_ms,
                                     opts.non_streaming_total_timeout, 0, 0);
    }
    const bool need_watchdog = streaming
        ? (opts.streaming_first_byte_timeout > 0 ||
           opts.streaming_semantic_timeout > 0 ||
           opts.streaming_idle_timeout > 0)
        : opts.non_streaming_total_timeout > 0;
    const int backstop_sec = streaming
        ? (need_watchdog
               ? std::max({3600, opts.streaming_first_byte_timeout,
                           opts.streaming_semantic_timeout,
                           opts.streaming_idle_timeout})
               : NO_TIMEOUT_SECS)
        : (opts.non_streaming_timeout > 0 ? opts.non_streaming_timeout
                                          : NO_TIMEOUT_SECS);
    if (need_watchdog || opts.downstream_socket >= 0)
        ForwardWatchdog::instance().add(watch);

    struct TimingSample {
        int connect_ms = 0;
        int tls_ms = 0;
    };
    auto timing = std::make_shared<TimingSample>();

    auto configure_client = [&](httplib::Client *cli) {
        cli->set_connection_timeout(connection_timeout.seconds, 0);
        cli->set_write_timeout(30, 0);
        cli->enable_server_certificate_verification(true);
        cli->set_read_timeout(backstop_sec, 0);
        cli->set_socket_options([watch](::socket_t sock) {
            watch->install_socket(sock);
        });
        cli->set_timing_callback([timing](int phase, int elapsed_ms) {
            if (phase == 1) timing->connect_ms = elapsed_ms;
            else if (phase == 2) timing->tls_ms = elapsed_ms;
        });
        watch->attach_client(cli);
    };

    auto is_connect_error = [](httplib::Error e) {
        return e == httplib::Error::Connection ||
               e == httplib::Error::SSLConnection ||
               e == httplib::Error::ConnectionTimeout;
    };
    // A pooled keep-alive socket the provider closed while idle fails the next
    // request with Read/Write before any response byte arrives (a response
    // status of 0 means no response line was parsed).  Only that reused-socket
    // window earns the one-shot fresh-connection retry.
    //
    // A non-streaming call additionally qualifies after the response head
    // arrived: it buffers the whole body before answering, so a provider that
    // dies mid-body (04-C-15) has still handed the client nothing and the same
    // one-shot retry is safe.  A streaming call keeps the strict
    // response_status == 0 gate because it forwards bytes as they arrive.
    auto is_stale_reused_error = [](bool reused, int response_status,
                                    bool timed_out, httplib::Error e,
                                    bool response_buffered) {
        return reused && !timed_out &&
               (e == httplib::Error::Read || e == httplib::Error::Write) &&
               (response_status == 0 || response_buffered);
    };

    // Set by acquire() below on every attempt: whether this request is riding
    // a pooled keep-alive socket.
    bool connection_reused = false;
    auto attempt = [&](httplib::Client &cli) -> bool {
        result = ForwardResult{};
        timing->connect_ms = 0;
        timing->tls_ms = 0;
        if (streaming) {
        BoundedTailBuffer accumulated(opts.streaming_body_buffer_limit);
        SseProgressFallback progress_fallback;
        bool client_connected = true;
        bool first_chunk = true;
        std::size_t response_chunk_index = 0;
        std::chrono::steady_clock::time_point t_first;
        std::chrono::steady_clock::time_point request_sent;

        int upstream_status = 0;

        // ContentReceiverWithProgress: (data, len, offset, total) -> bool
        auto receiver = [&](const char *data, size_t len,
                            uint64_t /*offset*/, uint64_t /*total*/) -> bool {
            const auto received_at = std::chrono::steady_clock::now();
            const long long received_ms = now_ms();
            const bool fallback_progress = opts.semantic_progress
                ? false : progress_fallback.feed(data, len);
            if (!watch->begin_chunk(received_ms, fallback_progress))
                return false;
            // A chunk can arm the semantic idle deadline, which the event-driven
            // watchdog may already be sleeping past (it derived its poll timeout
            // when the watch was added).  Wake it so the wait is re-derived;
            // extending an armed deadline needs no wake-up.
            if (watch->take_idle_deadline_armed())
                ForwardWatchdog::instance().changed();
            if (first_chunk) {
                t_first = received_at;
                first_chunk = false;
            }
            tb_http_debug::response_chunk(
                "upstream", debug_target, ++response_chunk_index, data, len);
            const bool successful_status =
                upstream_status >= 200 && upstream_status < 300;
            if (!successful_status) accumulated.append(data, len);
            if (client_connected && successful_status) {
                client_connected = on_chunk(data, len);
                // The response is now committed downstream: from here on the
                // watchdog may read a clean FIN from the client as "gone"
                // (04-C-16).  A failed write is handled by the existing
                // cancellation path, so only a successful hand-off counts.
                if (client_connected) watch->mark_downstream_started();
            }
            watch->end_chunk(now_ms(), fallback_progress);
            if (watch->take_idle_deadline_armed())
                ForwardWatchdog::instance().changed();
            return client_connected;
        };

        httplib::Request req;
        req.method = method;
        req.path = full_path;
        req.headers = headers;
        req.body = body;
        req.response_handler = [&](const httplib::Response &r) -> bool {
            upstream_status = r.status;
            tb_http_debug::response_headers("upstream", debug_target,
                                           r.status, r.headers);
            return true;  // always read the body; the receiver decides
        };
        req.content_receiver = receiver;

        httplib::Response upstream_res;
        httplib::Error err;
        tb_http_debug::request("upstream", req.method, debug_target,
                               req.headers, req.body);
        request_sent = std::chrono::steady_clock::now();
        bool ok = cli.send(req, upstream_res, err);

        auto t1 = std::chrono::steady_clock::now();
        result.duration_ms = static_cast<int>(
            std::chrono::duration_cast<std::chrono::milliseconds>(t1 - t0).count());
        if (!first_chunk) {
            result.first_byte_ms = static_cast<int>(
                std::chrono::duration_cast<std::chrono::milliseconds>(t_first - request_sent).count());
            result.ttft_ms = result.first_byte_ms;
        } else {
            result.first_byte_ms = result.duration_ms;
            result.ttft_ms = result.duration_ms;  // no chunks received
        }
        result.body_truncated = accumulated.truncated();
        result.body = accumulated.take();
        tb_http_debug::exchange_result(
            "upstream", debug_target,
            upstream_status != 0 ? upstream_status : upstream_res.status, ok,
            ok ? std::string() : std::string(httplib::to_string(err)),
            result.duration_ms, result.body.size());

        if (watch->client_disconnected.load(std::memory_order_acquire)) {
            result.status_code = 499;
            result.client_disconnected = true;
            result.success = false;
            result.failure_kind = UpstreamFailureKind::None;
            result.error = "Client disconnected";
        } else if (ok && !watch->expired.load(std::memory_order_acquire)) {
            result.status_code = upstream_res.status;
            const bool successful_status = upstream_res.status >= 200 &&
                                           upstream_res.status < 300;
            // Only a 2xx body can be a truncated stream; an error response
            // carries no SSE terminal event by design.
            const bool truncated = successful_status && opts.terminal_seen &&
                !opts.terminal_seen->load(std::memory_order_acquire);
            result.success = successful_status && !truncated;
            if (truncated)
                result.failure_kind = UpstreamFailureKind::StreamTruncated;
            else if (!result.success)
                result.failure_kind = UpstreamFailureKind::HttpStatus;
            if (!result.success)
                result.error = truncated
                    ? "Upstream stream truncated before terminal event"
                    : "Upstream returned " + std::to_string(upstream_res.status);
            if (upstream_res.status >= 400) {
                result.usage_limit = is_usage_limit_error(result.body);
                result.usage_limit_terminal =
                    is_terminal_quota_error(result.body);
                result.limit_window = usage_limit_window(result.body);
                result.retry_after_seconds = parse_retry_after_seconds(
                    upstream_res.get_header_value("Retry-After"));
            }
        } else {
            const bool terminal_rescue = streaming &&
                err == httplib::Error::Read &&
                !watch->expired.load(std::memory_order_acquire) &&
                opts.terminal_seen &&
                opts.terminal_seen->load(std::memory_order_acquire);
            if (terminal_rescue) {
                // The terminal event was parsed and forwarded; the body then
                // ended without the chunked terminator (a sloppy close).
                // Every protocol-level byte arrived, so this is a completed
                // transport payload rather than a read failure.
                result.status_code = upstream_res.status;
                result.success = upstream_res.status >= 200 &&
                                 upstream_res.status < 300;
                if (!result.success)
                    result.failure_kind = UpstreamFailureKind::HttpStatus;
                result.error.clear();
                return false;
            }
            result.is_timeout = watch->expired.load(std::memory_order_acquire) ||
                                err == httplib::Error::ConnectionTimeout;
            result.failure_kind = classify_transport_failure(err,
                                                              result.is_timeout,
                                                              true);
            if (result.is_timeout) {
                switch (watch->expired_reason.load(std::memory_order_acquire)) {
                    case 1:
                        result.timeout_secs = opts.streaming_first_byte_timeout;
                        break;
                    case 2:
                        result.timeout_secs = opts.streaming_semantic_timeout;
                        break;
                    case 3:
                        result.timeout_secs = opts.streaming_idle_timeout;
                        break;
                    default:
                        result.timeout_secs = connection_timeout.seconds;
                        break;
                }
            }
            result.status_code = result.is_timeout ? 504 : 502;
            result.success = false;
            const int reason =
                watch->expired_reason.load(std::memory_order_acquire);
            if (reason == 1)
                result.error = "Upstream first-byte deadline exceeded";
            else if (reason == 2)
                result.error = "Upstream first-semantic deadline exceeded";
            else if (reason == 3)
                result.error =
                    "Upstream semantic-progress idle deadline exceeded";
            else if (err == httplib::Error::ConnectionTimeout)
                result.error = "Upstream connection deadline exceeded";
            else
                result.error = "Upstream request failed: " +
                               std::string(httplib::to_string(err));
            return !ok && !watch->expired.load(std::memory_order_acquire) &&
                   !watch->client_disconnected.load(std::memory_order_acquire) &&
                   (is_connect_error(err) ||
                    is_stale_reused_error(connection_reused, upstream_status,
                                          result.is_timeout, err,
                                          /*response_buffered=*/false));
        }
    } else {
        int upstream_status = 0;
        bool response_too_large = false;
        std::string response_body;
        std::chrono::steady_clock::time_point request_sent;
        response_body.reserve(std::min<std::size_t>(body.size() * 2,
                                                     opts.non_streaming_body_limit));
        httplib::Request req;
        req.method = method;
        req.path = full_path;
        req.headers = headers;
        req.body = body;
        req.response_handler = [&](const httplib::Response &response) {
            upstream_status = response.status;
            tb_http_debug::response_headers("upstream", debug_target,
                                           response.status, response.headers);
            result.first_byte_ms = static_cast<int>(
                std::chrono::duration_cast<std::chrono::milliseconds>(
                    std::chrono::steady_clock::now() - request_sent).count());
            return true;
        };
        req.content_receiver = [&](const char *data, size_t len,
                                    uint64_t, uint64_t) {
            if (opts.non_streaming_body_limit > 0 &&
                response_body.size() + len > opts.non_streaming_body_limit) {
                response_too_large = true;
                return false;
            }
            response_body.append(data, len);
            return true;
        };
        httplib::Response upstream_res;
        httplib::Error request_error;
        tb_http_debug::request("upstream", req.method, debug_target,
                               req.headers, req.body);
        request_sent = std::chrono::steady_clock::now();
        const bool ok = cli.send(req, upstream_res, request_error);

        auto t1 = std::chrono::steady_clock::now();
        result.duration_ms = static_cast<int>(
            std::chrono::duration_cast<std::chrono::milliseconds>(t1 - t0).count());
        if (result.first_byte_ms == 0 && ok)
            result.first_byte_ms = result.duration_ms;
        result.ttft_ms = result.duration_ms;  // non-streaming: no first-token concept
        tb_http_debug::response_body("upstream", debug_target, response_body);
        tb_http_debug::exchange_result(
            "upstream", debug_target,
            upstream_status != 0 ? upstream_status : upstream_res.status, ok,
            ok ? std::string() : std::string(httplib::to_string(request_error)),
            result.duration_ms, response_body.size());

        if (watch->client_disconnected.load(std::memory_order_acquire)) {
            result.status_code = 499;
            result.client_disconnected = true;
            result.success = false;
            result.failure_kind = UpstreamFailureKind::None;
            result.error = "Client disconnected";
        } else if (ok && !watch->expired.load(std::memory_order_acquire)) {
            result.status_code = upstream_status != 0
                ? upstream_status : upstream_res.status;
            result.body = std::move(response_body);
            result.success = (result.status_code >= 200 && result.status_code < 300);
            if (!result.success)
                result.failure_kind = UpstreamFailureKind::HttpStatus;
            if (result.status_code >= 400) {
                result.usage_limit = is_usage_limit_error(result.body);
                result.usage_limit_terminal =
                    is_terminal_quota_error(result.body);
                result.limit_window = usage_limit_window(result.body);
                result.retry_after_seconds = parse_retry_after_seconds(
                    upstream_res.get_header_value("Retry-After"));
            }
            if (response_too_large) {
                result.body_too_large = true;
                result.success = false;
                result.failure_kind = UpstreamFailureKind::ResponseTooLarge;
                result.body.clear();
                result.error = "Upstream response exceeded the non-streaming body limit";
            } else if (!result.success) {
                result.error = "Upstream returned " + std::to_string(result.status_code);
            }
        } else {
            const auto request_err = request_error;
            const bool idle_read_timeout =
                request_err == httplib::Error::Read &&
                opts.non_streaming_timeout > 0 &&
                result.duration_ms + 100 >= opts.non_streaming_timeout * 1000;
            result.is_timeout = watch->expired.load(std::memory_order_acquire) ||
                                request_err == httplib::Error::ConnectionTimeout ||
                                idle_read_timeout;
            result.failure_kind = classify_transport_failure(request_err,
                                                              result.is_timeout,
                                                              false);
            if (watch->expired.load(std::memory_order_acquire))
                result.timeout_secs = opts.non_streaming_total_timeout;
            else if (request_err == httplib::Error::ConnectionTimeout)
                result.timeout_secs = connection_timeout.seconds;
            else if (idle_read_timeout)
                result.timeout_secs = opts.non_streaming_timeout;
            result.status_code = result.is_timeout ? 504 : 502;
            result.success = false;
            if (watch->expired.load(std::memory_order_acquire))
                result.error = "Upstream total deadline exceeded";
            else if (request_err == httplib::Error::ConnectionTimeout)
                result.error = "Upstream connection deadline exceeded";
            else if (idle_read_timeout)
                result.error = "Upstream read-idle deadline exceeded";
            else
                result.error = "Upstream request failed: " +
                    std::string(httplib::to_string(request_err));
            return !ok &&
                   !watch->expired.load(std::memory_order_acquire) &&
                   !watch->client_disconnected.load(std::memory_order_acquire) &&
                   (is_connect_error(request_err) ||
                    is_stale_reused_error(connection_reused, upstream_status,
                                          result.is_timeout, request_err,
                                          /*response_buffered=*/true));
        }
    }
        return false;
    };
    std::set<std::string> tried_addresses;
    size_t addr_index = 0;
    auto acquire = [&]() -> PooledLease {
        if (auto pooled = ClientPool::instance().take(origin_parts.origin)) {
            connection_reused = true;
            return PooledLease(std::move(*pooled));
        }
        connection_reused = false;
        for (size_t i = addr_index; i < dns_addresses.size(); ++i) {
            if (tried_addresses.count(dns_addresses[i])) continue;
            std::string error;
            auto made = make_client(origin_parts, dns_addresses[i], error);
            if (made) {
                ClientPool::instance().note_created();
                return PooledLease(std::move(*made));
            }
        }
        return PooledLease(std::nullopt);
    };

    PooledLease lease(std::nullopt);
    bool retried_reused_connection = false;
    for (;;) {
        if (!lease.valid()) {
            lease = acquire();
            if (!lease.valid()) {
                result.status_code = 502;
                result.failure_kind = UpstreamFailureKind::Connect;
                result.error = "Unable to establish upstream client";
                return result;
            }
            configure_client(lease.client());
        }
        const bool retry = attempt(*lease.client());
        result.dns_ms = dns_ms;
        result.connect_ms = timing->connect_ms;
        result.tls_ms = timing->tls_ms;
        result.lease_wait_ms = origin_lease.wait_ms();
        result.connection_reused = connection_reused;
        upstream_metrics::connect_total_ms.fetch_add(
            static_cast<std::uint64_t>(std::max(0, result.connect_ms)),
            std::memory_order_relaxed);
        upstream_metrics::tls_total_ms.fetch_add(
            static_cast<std::uint64_t>(std::max(0, result.tls_ms)),
            std::memory_order_relaxed);
        if (connection_reused)
            upstream_metrics::reused_connections.fetch_add(1, std::memory_order_relaxed);
        else
            upstream_metrics::new_connections.fetch_add(1, std::memory_order_relaxed);
        if (retry) {
            const std::string failed_address = lease.address();
            if (connection_reused && !retried_reused_connection &&
                !failed_address.empty()) {
                // An idle pooled socket can be closed by the provider between
                // requests.  Replace only that socket and retry the exact
                // resolver-selected address before affecting DNS health.
                // Observable: a retry that used to be skipped (response head
                // already parsed on a buffered call) is now visible.
                TB_LOG_DEBUG(
                    "[Upstream] retrying once on a fresh connection "
                    "(reused=%d status=%d error=%s)\n",
                    connection_reused ? 1 : 0, result.status_code,
                    result.error.empty() ? "-" : result.error.c_str());
                retried_reused_connection = true;
                ClientPool::instance().invalidate(origin_parts.origin,
                                                  failed_address);
                watch->attach_client(nullptr);
                lease.discard();
                std::string error;
                auto fresh = make_client(origin_parts, failed_address, error);
                if (fresh) {
                    ClientPool::instance().note_created();
                    lease = PooledLease(std::move(*fresh));
                    connection_reused = false;
                    configure_client(lease.client());
                    continue;
                }
            }
            if (failed_address.empty()) break;
            tried_addresses.insert(failed_address);
            DnsResolver::instance().mark_failed(origin_parts.hostname,
                                                 failed_address);
            ClientPool::instance().invalidate(origin_parts.origin,
                                              failed_address);
            watch->attach_client(nullptr);
            lease.discard();
            while (addr_index < dns_addresses.size() &&
                   tried_addresses.count(dns_addresses[addr_index]))
                ++addr_index;
            if (addr_index < dns_addresses.size()) continue;
        }
        break;
    }

    watch->finish();
    ForwardWatchdog::instance().changed();

    // Never return a cancelled, timed-out, truncated or transport-errored
    // socket to the keep-alive pool: its stream framing or shutdown state may
    // already be dirty, which would force the next request onto a dead socket.
    if (result.client_disconnected || result.is_timeout ||
        watch->expired.load(std::memory_order_acquire) ||
        result.failure_kind == UpstreamFailureKind::Read ||
        result.failure_kind == UpstreamFailureKind::Write ||
        result.failure_kind == UpstreamFailureKind::Connect ||
        result.failure_kind == UpstreamFailureKind::Tls ||
        result.failure_kind == UpstreamFailureKind::StreamTruncated ||
        result.failure_kind == UpstreamFailureKind::ResponseTooLarge) {
        lease.discard();
    }

    if (result.success && !numeric_host(origin_parts.hostname) && lease.valid())
        DnsResolver::instance().mark_success(origin_parts.hostname,
                                             lease.address());

    // The request body is deliberately not retained on failure: it can carry
    // prompts and inline media, and the journal records metadata only.
    return result;
}

void UpstreamClient::invalidate_connections() {
    ClientPool::instance().clear();
}

void UpstreamClient::invalidate_connections(
    const std::unordered_set<std::string> &origins) {
    ClientPool::instance().invalidate_origins(origins);
}
