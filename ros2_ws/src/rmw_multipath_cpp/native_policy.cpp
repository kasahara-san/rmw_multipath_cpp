// SPDX-License-Identifier: Apache-2.0
#include "native_policy.hpp"
#include "default_runtime.hpp"
#include <cstdlib>
#include <fstream>
#include <map>
#include <nlohmann/json.hpp>
#include <regex>
#include <stdexcept>
#include <vector>
#include "rmw/visibility_control.h"

namespace rmw_multipath_cpp::multipath
{
struct Rule
{
  std::regex name;
  unsigned priority;
  bool express;
  unsigned timeout_ms;
};
class Policy
{
public:
  std::map<std::size_t, std::size_t> domains;
  std::vector<Rule> publishers, queries;
  unsigned history_timeout_ms = 5000, default_query_priority = 1, service_timeout_ms = 10000, action_result_timeout_ms = 300000;
  Policy()
  {
    const char * path = std::getenv("RMW_MULTIPATH_POLICY_FILE");
    const std::string automatic = (path == nullptr || *path == '\0') ?
      default_runtime_value("native_policy") : "";
    if (path == nullptr || *path == '\0') {path = automatic.c_str();}
    if (*path == '\0') {return;}
    std::ifstream stream(path);
    if (!stream) {throw std::runtime_error("cannot read RMW_MULTIPATH_POLICY_FILE");}
    nlohmann::json data;
    stream >> data;
    if (data.at("schema_version") != 1) {throw std::runtime_error("unsupported native policy schema");}
    const auto history = data.value("history_query_timeout_ms", 5000);
    if (history < 100 || history > 60000) {throw std::runtime_error("invalid history query timeout");}
    history_timeout_ms = static_cast<unsigned>(history);
    const auto priority = data.value("default_query_priority", 1);
    const auto service_timeout = data.value("service_timeout_ms", 10000);
    const auto result_timeout = data.value("action_result_timeout_ms", 300000);
    if (priority < 1 || priority > 7 || service_timeout < 1 || service_timeout > 3600000 || result_timeout < 1 || result_timeout > 3600000) {throw std::runtime_error("invalid default RPC policy");}
    default_query_priority = static_cast<unsigned>(priority);
    service_timeout_ms = static_cast<unsigned>(service_timeout);
    action_result_timeout_ms = static_cast<unsigned>(result_timeout);
    for (const auto & pair : data.value("domain_map", nlohmann::json::array())) {
      const auto local = pair.at("local").get<int64_t>();
      const auto logical = pair.at("logical").get<int64_t>();
      if (local < 0 || logical < 0 || local > 4294967294LL || logical > 4294967294LL) {
        throw std::runtime_error("invalid logical domain mapping");
      }
      if (!domains.emplace(local, logical).second) {throw std::runtime_error("duplicate local domain");}
    }
    if (!automatic.empty() && !domains.empty()) {
      // The standard ROS default domain works without another environment
      // variable. Other explicit ROS domains retain their configured mapping.
      domains.emplace(0, domains.begin()->second);
    }
    auto load = [](const nlohmann::json & rows, std::vector<Rule> & output) {
        for (const auto & row : rows) {
          const int priority = row.at("priority").get<int>();
          const int timeout = row.value("timeout_ms", 0);
          if (priority < 1 || priority > 7 || timeout < 0 || timeout > 3600000) {
            throw std::runtime_error("invalid native priority or query timeout");
          }
          output.push_back({std::regex(row.at("name_regex").get<std::string>()),
            static_cast<unsigned>(priority), row.value("express", false),
            static_cast<unsigned>(timeout)});
        }
      };
    load(data.value("publishers", nlohmann::json::array()), publishers);
    load(data.value("queries", nlohmann::json::array()), queries);
  }
  static const Policy & get() {static const Policy instance; return instance;}
};

unsigned history_query_timeout() {return Policy::get().history_timeout_ms;}

std::size_t wire_domain(std::size_t ros_domain)
{
  const auto & domains = Policy::get().domains;
  auto entry = domains.find(ros_domain);
  return entry == domains.end() ? ros_domain : entry->second;
}

void publisher_options(const std::string & topic, zenoh::Session::PublisherOptions & options)
{
  for (const auto & rule : Policy::get().publishers) {
    if (std::regex_match(topic, rule.name)) {
      options.priority = static_cast<zenoh::Priority>(rule.priority);
      options.is_express = rule.express;
      return;
    }
  }
  // Reliability/history/durability are always left to the upstream RMW and ROS QoS.
}

unsigned query_timeout(const std::string & service)
{
  for (const auto & rule : Policy::get().queries) {
    if (std::regex_match(service, rule.name) && rule.timeout_ms) {return rule.timeout_ms;}
  }
  const std::string suffix = "/_action/get_result";
  const bool result = service.size() >= suffix.size() && service.compare(service.size()-suffix.size(), suffix.size(), suffix) == 0;
  return result ? Policy::get().action_result_timeout_ms : Policy::get().service_timeout_ms;
}

void query_options(const std::string & service, zenoh::Session::QuerierOptions & options)
{
  // Local RPCs must not wait behind private large maps at the default data
  // priority. Named policies may override this generic Service/Action default.
  options.priority = static_cast<zenoh::Priority>(Policy::get().default_query_priority);
  options.is_express = true;
  options.timeout_ms = query_timeout(service);
  for (const auto & rule : Policy::get().queries) {
    if (std::regex_match(service, rule.name)) {
      options.priority = static_cast<zenoh::Priority>(rule.priority);
      options.is_express = rule.express;
      if (rule.timeout_ms) {options.timeout_ms = rule.timeout_ms;}
      return;
    }
  }
}
}

extern "C" RMW_PUBLIC const char * rmw_multipath_get_upstream_version() {return "rmw_zenoh/0.1.11";}
