// SPDX-License-Identifier: Apache-2.0
#include "native_telemetry.hpp"
#include "default_runtime.hpp"
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <atomic>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <map>
#include <mutex>
#include <nlohmann/json.hpp>
#include <tuple>

namespace rmw_multipath_cpp::multipath
{
namespace
{
using Clock = std::chrono::steady_clock;
struct Counter {uint64_t bytes = 0, messages = 0;};
class Telemetry
{
public:
  int fd = -1;
  sockaddr_un address{};
  std::string instance;
  std::mutex mutex;
  std::map<std::tuple<std::string, std::string, std::string>, Counter> counters;
  uint64_t sequence = 0, failed = 0;
  Telemetry()
  {
    const char * path = std::getenv("RMW_MULTIPATH_TELEMETRY_SOCKET");
    const std::string automatic = (!path || !*path) ? default_runtime_value("telemetry_socket") : "";
    if (!path || !*path) {path = automatic.c_str();}
    if (!path || !*path || std::strlen(path) >= sizeof(address.sun_path)) {return;}
    // The collector checks SCM_CREDENTIALS too. Never send to another user's socket.
    struct stat st{};
    if (::lstat(path, &st) != 0 || !S_ISSOCK(st.st_mode) || st.st_uid != ::getuid() ||
      (st.st_mode & 0077)) {return;}
    address.sun_family = AF_UNIX;
    std::strcpy(address.sun_path, path);
    fd = ::socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    instance = std::to_string(::getpid()) + ":" + std::to_string(
      Clock::now().time_since_epoch().count());
  }
  ~Telemetry() {if (fd >= 0) {::close(fd);}}
  static Telemetry & get() {static Telemetry value; return value;}
  void send(nlohmann::json event)
  {
    event["v"] = 1; event["instance"] = instance;
    event["sequence"] = ++sequence; event["send_failures"] = failed;
    event["monotonic"] = std::chrono::duration<double>(Clock::now().time_since_epoch()).count();
    const auto encoded = event.dump();
    if (encoded.size() > 8192 || ::sendto(fd, encoded.data(), encoded.size(), MSG_DONTWAIT | MSG_NOSIGNAL,
      reinterpret_cast<sockaddr *>(&address), sizeof(address)) < 0) {++failed;}
  }
};
}
void payload(const char * kind, const std::string & name, const char * direction,
  std::size_t bytes) noexcept
{
  try {
    auto & t = Telemetry::get(); if (t.fd < 0) {return;}
    std::lock_guard<std::mutex> lock(t.mutex);
    auto key = std::make_tuple(std::string(kind), name, std::string(direction));
    if (t.counters.size() >= 4096 && !t.counters.count(key)) {++t.failed; return;}
    auto & counter = t.counters[key]; counter.bytes += bytes; ++counter.messages;
    t.send({{"event", "payload"}, {"kind", kind}, {"name", name}, {"direction", direction},
      {"bytes", counter.bytes}, {"messages", counter.messages}});
  } catch (...) { /* Monitoring must never fail a ROS operation. */ }
}
void rpc(const std::string & name, const std::string & client, int64_t sequence,
  const char * event, std::size_t bytes) noexcept
{
  try {
    auto & t = Telemetry::get(); if (t.fd < 0) {return;}
    const unsigned timeout = query_timeout(name);
    std::lock_guard<std::mutex> lock(t.mutex);
    t.send({{"event", event}, {"kind", "service"}, {"name", name},
      {"client", client}, {"request", sequence}, {"payload_bytes", bytes},
      {"timeout_ms", timeout}});
  } catch (...) { }
}
}
