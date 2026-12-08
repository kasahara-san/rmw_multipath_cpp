// SPDX-License-Identifier: Apache-2.0
#include "default_runtime.hpp"
#include <cerrno>
#include <csignal>
#include <sys/stat.h>
#include <unistd.h>
#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <nlohmann/json.hpp>
#include <stdexcept>
#include <thread>

#ifndef RMW_MULTIPATH_REPOSITORY_CONFIG
#define RMW_MULTIPATH_REPOSITORY_CONFIG ""
#endif

namespace rmw_multipath_cpp::multipath {
namespace {
std::string env(const char * name) {
  const char * value = std::getenv(name); return value ? value : "";
}
std::string text(const std::string & path) {
  std::ifstream f(path); std::string line; std::getline(f, line); return line;
}
class Runtime {
public:
  nlohmann::json data;
  Runtime() {
    // Explicit experiment configurations retain their existing semantics.
    if (!env("ZENOH_SESSION_CONFIG_URI").empty() ||
      !env("RMW_MULTIPATH_POLICY_FILE").empty()) {return;}
    std::string config = env("RMW_MULTIPATH_CONFIG_FILE");
    if (config.empty()) {
      // Same order as control/multipath/config.py:config_search_paths().
      // Without any file the upstream rmw_zenoh behavior is kept.
      std::string home = env("XDG_CONFIG_HOME");
      if (home.empty()) {home = env("HOME") + "/.config";}
      // <repository>/config/node.json5 of the checkout this RMW was built from.
      std::string repository = env("RMW_MULTIPATH_REPOSITORY");
      repository = repository.empty() ? std::string{RMW_MULTIPATH_REPOSITORY_CONFIG} :
        repository + "/config/node.json5";
      for (const auto & candidate : {repository, home + "/rmw_multipath/node.json5",
          home + "/rmw_multipath/config.yaml", std::string{"/etc/rmw-multipath/node.json5"},
          std::string{"/etc/ros/multipath/config.yaml"}}) {
        if (std::filesystem::is_regular_file(candidate)) {config = candidate; break;}
      }
      if (config.empty()) {return;}
    }
    config = std::filesystem::canonical(config).string();
    std::string dir = env("XDG_RUNTIME_DIR");
    if (dir.empty()) {dir = "/run/user/" + std::to_string(::getuid());}
    const auto publication = dir + "/rmw_multipath/default.json";
    const auto boot = text("/proc/sys/kernel/random/boot_id");
    std::string error = "launcher has not published a usable Router connection";
    const auto end = std::chrono::steady_clock::now() + std::chrono::seconds(10);
    do {
      try {
        struct stat st{};
        if (::lstat(publication.c_str(), &st) != 0 || !S_ISREG(st.st_mode) ||
          st.st_uid != ::getuid() || (st.st_mode & 0022)) {
          throw std::runtime_error("manager publication missing or has unsafe ownership/permissions");
        }
        std::ifstream file(publication); nlohmann::json candidate; file >> candidate;
        const auto now = std::chrono::duration<double>(
          std::chrono::system_clock::now().time_since_epoch()).count();
        if (candidate.at("schema_version") != 2 || candidate.at("config") != config ||
          candidate.at("boot_id") != boot || candidate.at("valid_until").get<double>() < now ||
          !candidate.at("local_ready").get<bool>()) {
          throw std::runtime_error("manager publication is stale or belongs to a different configuration");
        }
        const auto pid = candidate.at("router_pid").get<pid_t>();
        if (pid <= 1 || (::kill(pid, 0) != 0 && errno != EPERM)) {
          throw std::runtime_error("published Zenoh Router process is not running");
        }
        const auto process = "/proc/" + std::to_string(pid);
        if (::stat(process.c_str(), &st) != 0 || st.st_uid != ::getuid()) {
          throw std::runtime_error("published Zenoh Router process has unsafe ownership");
        }
        const auto socket = candidate.at("local_socket").get<std::string>();
        if (::lstat(socket.c_str(), &st) != 0 || !S_ISSOCK(st.st_mode) ||
          st.st_uid != ::getuid()) {throw std::runtime_error("local Zenoh Router socket unavailable");}
        for (const char * name : {"session_config", "native_policy"}) {
          const auto path = candidate.at(name).get<std::string>();
          if (::stat(path.c_str(), &st) != 0 || !S_ISREG(st.st_mode) ||
            st.st_uid != ::getuid() || (st.st_mode & 0022)) {
            throw std::runtime_error("generated RMW configuration has unsafe ownership/permissions");
          }
        }
        data = std::move(candidate); return;
      } catch (const std::exception & e) {error = e.what();}
      std::this_thread::sleep_for(std::chrono::milliseconds(100));
    } while (std::chrono::steady_clock::now() < end);
    throw std::runtime_error("rmw_multipath Router not ready: " + error +
      "; start `ros2 run rmw_multipath_cpp rmw_zenohd`");
  }
  static const Runtime & get() {static const Runtime r; return r;}
};
}
std::string default_runtime_value(const std::string & name) {
  const auto & data = Runtime::get().data;
  return data.is_null() ? std::string{} : data.value(name, std::string{});
}
bool default_runtime_selected() {return !Runtime::get().data.is_null();}
}
