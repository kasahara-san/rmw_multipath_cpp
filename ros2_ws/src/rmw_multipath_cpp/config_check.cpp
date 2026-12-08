// SPDX-License-Identifier: Apache-2.0
#include <iostream>
#include <zenoh.hxx>
#include <cstdint>
extern "C" uint32_t z_multipath_qos_guard_version() __attribute__((weak));
extern "C" int32_t z_multipath_reconnect_priority(const z_loaned_session_t *, uint8_t) __attribute__((weak));
extern "C" int32_t z_multipath_retry_wan_endpoints(const z_loaned_session_t *) __attribute__((weak));
int main(int argc, char ** argv)
{
  const bool dump=argc==3 && std::string(argv[1])=="--dump";
  const bool guard=argc==3 && std::string(argv[1])=="--require-priority-guard";
  const bool classes=argc==3 && std::string(argv[1])=="--require-class-guard";
  if (argc != 2 && !dump && !guard && !classes) {return 2;}
  if ((guard||classes) && (!z_multipath_qos_guard_version || !z_multipath_reconnect_priority ||
      !z_multipath_retry_wan_endpoints || z_multipath_qos_guard_version()<(classes ? 25u : 3u))) {
    std::cerr << "Build/source the private Zenoh priority guard SDK before strict WAN configuration\n";return 1;
  }
  zenoh::try_init_log_from_env();
  zenoh::ZResult result;
  auto config = zenoh::Config::from_file(argv[(dump||guard||classes) ? 2 : 1], &result);
  (void)config;
  if (result != Z_OK) {std::cerr << "Invalid Zenoh configuration\n"; return 1;}
  if(dump)std::cout << config.to_string() << std::endl;
  else std::cout << "Zenoh configuration accepted\n";
  return 0;
}
