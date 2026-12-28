struct DnsResolution {
    enum class Status { Ok, Failed, TimedOut, Canceled, Saturated };
    Status status = Status::Failed;
    std::vector<std::string> addresses;
    std::string error;
};

/// Fixed-size asynchronous resolver with per-host single-flight and TTL cache.
/// libc getaddrinfo() is not portably cancellable, so a hung NSS backend may
/// occupy one of the fixed workers, but it can never create unbounded threads,
/// queue entries, or block a request beyond that request's own deadline.
class DnsResolver {
public:
    using LookupFn = std::function<std::pair<std::vector<std::string>,
                                             std::string>(const std::string &)>;

    static DnsResolver &instance() {
        // Deliberately process-lifetime: joining a worker stuck inside an
        // uncancellable NSS module would otherwise hang graceful shutdown.
        static DnsResolver *resolver = new DnsResolver();
        return *resolver;
    }

    explicit DnsResolver(LookupFn lookup_fn = &default_lookup,
                         size_t worker_count = DNS_WORKER_COUNT,
                         int64_t success_ttl_ms = DNS_SUCCESS_TTL_MS,
                         int64_t stale_retry_ms = DNS_STALE_RETRY_MS)
        : lookup_fn_(std::move(lookup_fn)),
          success_ttl_ms_(success_ttl_ms),
          stale_retry_ms_(stale_retry_ms) {
        workers_.reserve(worker_count);
        for (size_t i = 0; i < worker_count; ++i)
            workers_.emplace_back([this] { worker_loop(); });
    }

    ~DnsResolver() {
        {
            std::lock_guard<std::mutex> lock(queue_mutex_);
            stop_ = true;
        }
        queue_cv_.notify_all();
        for (auto &worker : workers_)
            if (worker.joinable()) worker.join();
    }

    template <typename Canceled>
    DnsResolution resolve(const std::string &host, int64_t deadline_ms,
                          Canceled &&canceled) {
        if (numeric_host(host)) {
            return DnsResolution{DnsResolution::Status::Ok, {host}, {}};
        }

        auto entry = entry_for(host);
        if (!entry) {
            return DnsResolution{DnsResolution::Status::Saturated, {},
                                 "DNS cache is saturated"};
        }

        std::unique_lock<std::mutex> lock(entry->mutex);
        bool waited_for_lookup = false;
        uint64_t start_generation = entry->generation;
        for (;;) {
            const int64_t now = now_ms();
            entry->last_access_ms = now;
            if (canceled()) {
                return DnsResolution{DnsResolution::Status::Canceled, {},
                                     "DNS wait canceled"};
            }
            if (deadline_ms != 0 && now >= deadline_ms) {
                return DnsResolution{DnsResolution::Status::TimedOut, {},
                                     "DNS deadline exceeded"};
            }

            if (now < entry->expires_ms && !entry->addresses.empty()) {
                return DnsResolution{DnsResolution::Status::Ok,
                                     ordered_addresses_locked(*entry, now), {}};
            }

            if (waited_for_lookup && entry->generation != start_generation) {
                if (!entry->addresses.empty()) {
                    return DnsResolution{DnsResolution::Status::Ok,
                                         ordered_addresses_locked(*entry, now),
                                         {}};
                }
                return DnsResolution{DnsResolution::Status::Failed, {},
                                     entry->error.empty()
                                         ? "DNS lookup failed"
                                         : entry->error};
            }

            if (!entry->resolving) {
                start_generation = entry->generation;
                entry->resolving = true;
                if (!enqueue(host, entry)) {
                    entry->resolving = false;
                    return DnsResolution{DnsResolution::Status::Saturated, {},
                                         "DNS resolver queue is saturated"};
                }
            }
            waited_for_lookup = true;

            int64_t wait_ms = 10;
            if (deadline_ms != 0)
                wait_ms = std::max<int64_t>(
                    1, std::min<int64_t>(wait_ms, deadline_ms - now));
            entry->cv.wait_for(lock, std::chrono::milliseconds(wait_ms));
        }
    }

    void mark_failed(const std::string &host, const std::string &address) {
        if (host.empty() || address.empty() || numeric_host(host)) return;
        std::shared_ptr<Entry> entry;
        {
            std::lock_guard<std::mutex> lock(cache_mutex_);
            auto it = cache_.find(host);
            if (it == cache_.end()) return;
            entry = it->second;
        }
        std::lock_guard<std::mutex> lock(entry->mutex);
        const int64_t now = now_ms();
        entry->failed_until_ms[address] = now + DNS_ADDRESS_BACKOFF_MS;
        if (!entry->addresses.empty() &&
            now - entry->last_refresh_ms >= DNS_MIN_REFRESH_INTERVAL_MS &&
            std::all_of(entry->addresses.begin(), entry->addresses.end(),
                        [&](const std::string &candidate) {
                            auto it = entry->failed_until_ms.find(candidate);
                            return it != entry->failed_until_ms.end() &&
                                   now < it->second;
                        })) {
            // Force a DNS refresh in case the provider rotated its addresses,
            // rate-limited so a down single-IP host cannot flood the resolver.
            entry->expires_ms = 0;
        }
    }

    void mark_success(const std::string &host, const std::string &address) {
        if (host.empty() || address.empty() || numeric_host(host)) return;
        std::shared_ptr<Entry> entry;
        {
            std::lock_guard<std::mutex> lock(cache_mutex_);
            auto it = cache_.find(host);
            if (it == cache_.end()) return;
            entry = it->second;
        }
        std::lock_guard<std::mutex> lock(entry->mutex);
        entry->failed_until_ms.erase(address);
    }

private:
    struct Entry {
        std::mutex mutex;
        std::condition_variable cv;
        std::vector<std::string> addresses;
        std::unordered_map<std::string, int64_t> failed_until_ms;
        std::string error;
        int64_t expires_ms = 0;
        int64_t last_success_ms = 0;
        int64_t last_refresh_ms = 0;
        int64_t last_access_ms = 0;
        uint64_t generation = 0;
        size_t next_address = 0;
        bool resolving = false;
    };

    struct Job {
        std::string host;
        std::shared_ptr<Entry> entry;
    };

    /// Healthy addresses first (rotated by next_address), followed by backed-off
    /// addresses ordered by soonest expiry.  Backoff never turns into a local
    /// refusal when every address is backed off (including single-IP hosts).
    static std::vector<std::string> ordered_addresses_locked(
        Entry &entry, int64_t now) {
        std::vector<std::string> healthy;
        std::vector<std::pair<int64_t, std::string>> backed_off;
        const size_t count = entry.addresses.size();
        healthy.reserve(count);
        const size_t start = entry.next_address++ % count;
        for (size_t i = 0; i < count; ++i) {
            const auto &address = entry.addresses[(start + i) % count];
            auto failed = entry.failed_until_ms.find(address);
            if (failed == entry.failed_until_ms.end() ||
                now >= failed->second) {
                if (failed != entry.failed_until_ms.end())
                    entry.failed_until_ms.erase(failed);
                healthy.push_back(address);
            } else {
                backed_off.emplace_back(failed->second, address);
            }
        }
        std::stable_sort(
            backed_off.begin(), backed_off.end(),
            [](const auto &a, const auto &b) { return a.first < b.first; });
        for (auto &item : backed_off)
            healthy.push_back(std::move(item.second));
        return healthy;
    }

    std::shared_ptr<Entry> entry_for(const std::string &host) {
        std::lock_guard<std::mutex> lock(cache_mutex_);
        auto found = cache_.find(host);
        if (found != cache_.end()) return found->second;

        if (cache_.size() >= DNS_CACHE_MAX_HOSTS) {
            auto victim = cache_.end();
            int64_t oldest = std::numeric_limits<int64_t>::max();
            for (auto it = cache_.begin(); it != cache_.end(); ++it) {
                if (it->second.use_count() != 1) continue;
                std::unique_lock<std::mutex> entry_lock(it->second->mutex,
                                                       std::try_to_lock);
                if (!entry_lock || it->second->resolving) continue;
                if (it->second->last_access_ms < oldest) {
                    oldest = it->second->last_access_ms;
                    victim = it;
                }
            }
            if (victim == cache_.end()) return nullptr;
            cache_.erase(victim);
        }

        auto entry = std::make_shared<Entry>();
        entry->last_access_ms = now_ms();
        cache_.emplace(host, entry);
        return entry;
    }

    bool enqueue(const std::string &host,
                 const std::shared_ptr<Entry> &entry) {
        {
            std::lock_guard<std::mutex> lock(queue_mutex_);
            if (jobs_.size() >= DNS_QUEUE_MAX) return false;
            jobs_.push_back(Job{host, entry});
        }
        queue_cv_.notify_one();
        return true;
    }

    static std::pair<std::vector<std::string>, std::string>
    default_lookup(const std::string &host) {
        struct addrinfo hints{};
        hints.ai_family = AF_UNSPEC;
        hints.ai_socktype = SOCK_STREAM;
        hints.ai_protocol = IPPROTO_TCP;
        struct addrinfo *raw = nullptr;
        const int rc = ::getaddrinfo(host.c_str(), nullptr, &hints, &raw);
        if (rc != 0) {
            return {{}, std::string("DNS lookup failed: ") +
                         ::gai_strerror(rc)};
        }

        std::vector<std::string> addresses;
        std::unordered_set<std::string> seen;
        for (auto *it = raw; it; it = it->ai_next) {
            char text[NI_MAXHOST]{};
            if (::getnameinfo(it->ai_addr, static_cast<socklen_t>(it->ai_addrlen),
                              text, sizeof(text), nullptr, 0,
                              NI_NUMERICHOST) == 0 && seen.insert(text).second)
                addresses.emplace_back(text);
        }
        ::freeaddrinfo(raw);
        if (addresses.empty())
            return {{}, "DNS lookup returned no usable address"};
        return {std::move(addresses), {}};
    }

    void worker_loop() {
        for (;;) {
            Job job;
            {
                std::unique_lock<std::mutex> lock(queue_mutex_);
                queue_cv_.wait(lock, [&] { return stop_ || !jobs_.empty(); });
                if (stop_ && jobs_.empty()) return;
                job = std::move(jobs_.front());
                jobs_.pop_front();
            }

            auto resolved = lookup_fn_(job.host);
            {
                std::lock_guard<std::mutex> lock(job.entry->mutex);
                const int64_t completed_ms = now_ms();
                job.entry->last_refresh_ms = completed_ms;
                if (!resolved.first.empty()) {
                    job.entry->addresses = std::move(resolved.first);
                    job.entry->error.clear();
                    job.entry->last_success_ms = completed_ms;
                    std::unordered_set<std::string> current(
                        job.entry->addresses.begin(),
                        job.entry->addresses.end());
                    for (auto it = job.entry->failed_until_ms.begin();
                         it != job.entry->failed_until_ms.end();) {
                        if (current.find(it->first) == current.end())
                            it = job.entry->failed_until_ms.erase(it);
                        else
                            ++it;
                    }
                    job.entry->expires_ms = completed_ms + success_ttl_ms_;
                    job.entry->next_address = 0;
                } else if (!job.entry->addresses.empty() &&
                           job.entry->last_success_ms > 0 &&
                           completed_ms - job.entry->last_success_ms <=
                               DNS_STALE_MAX_AGE_MS) {
                    // Transient DNS failure on a known host: keep serving the
                    // last valid addresses and retry the refresh shortly.
                    job.entry->error = std::move(resolved.second);
                    job.entry->expires_ms = completed_ms + stale_retry_ms_;
                } else {
                    // Cold failure (no recent addresses): never negative-cache,
                    // so the next request gets a fresh lookup immediately.
                    job.entry->addresses.clear();
                    job.entry->failed_until_ms.clear();
                    job.entry->error = std::move(resolved.second);
                    job.entry->expires_ms = 0;
                    job.entry->next_address = 0;
                }
                ++job.entry->generation;
                job.entry->resolving = false;
            }
            job.entry->cv.notify_all();
        }
    }

    LookupFn lookup_fn_;
    int64_t success_ttl_ms_ = DNS_SUCCESS_TTL_MS;
    int64_t stale_retry_ms_ = DNS_STALE_RETRY_MS;
    std::mutex cache_mutex_;
    std::unordered_map<std::string, std::shared_ptr<Entry>> cache_;
    std::mutex queue_mutex_;
    std::condition_variable queue_cv_;
    std::deque<Job> jobs_;
    bool stop_ = false;
    std::vector<std::thread> workers_;
};
