// SPDX-License-Identifier: Apache-2.0
#ifndef MULTIPATH_NATIVE_TELEMETRY_HPP_
#define MULTIPATH_NATIVE_TELEMETRY_HPP_
#include <cstddef>
#include <cstdint>
#include <string>
namespace rmw_multipath_cpp::multipath
{
// Optional local telemetry. Never changes RMW return values, blocks on IO, or throws.
void payload(const char * kind, const std::string & name, const char * direction,
  std::size_t bytes) noexcept;
void rpc(const std::string & name, const std::string & client, int64_t sequence,
  const char * event, std::size_t bytes) noexcept;
unsigned query_timeout(const std::string & service);
}
#endif
