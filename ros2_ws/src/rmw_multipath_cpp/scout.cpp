// SPDX-License-Identifier: Apache-2.0
// Uses official Zenoh Scouting. HELLO is a candidate, never authentication.
#include <zenoh.h>
#include <iostream>
#include <mutex>
#include <nlohmann/json.hpp>
#include <string>

namespace {
std::mutex output;
void hello(z_loaned_hello_t * value, void *) {
  z_owned_string_t id;
  const auto zid = z_hello_zid(value);
  z_id_to_string(&zid, &id);
  const auto loan = z_string_loan(&id);
  nlohmann::json record = {{"zid", std::string(z_string_data(loan), z_string_len(loan))},
    {"locators", nlohmann::json::array()}, {"authenticated", false}};
  z_owned_string_array_t locators;
  z_hello_locators(value, &locators);
  const auto list = z_string_array_loan(&locators);
  for (size_t i=0; i<z_string_array_len(list); ++i) {
    const auto s=z_string_array_get(list,i);
    record["locators"].push_back(std::string(z_string_data(s),z_string_len(s)));
  }
  z_string_array_drop(z_string_array_move(&locators));
  z_string_drop(z_string_move(&id));
  std::lock_guard<std::mutex> lock(output);
  std::cout << "HELLO=" << record.dump() << std::endl;
}
}
int main(int argc, char ** argv) {
  if (argc!=3) {std::cerr << "usage: multipath_scout CONFIG_JSON TIMEOUT_MS\n";return 2;}
  try {
    const auto timeout=std::stoul(argv[2]);
    if (timeout<100 || timeout>10000) {return 2;}
    z_owned_config_t config;
    if (zc_config_from_file(&config,argv[1])<0) {return 1;}
    z_owned_closure_hello_t callback;
    z_closure_hello(&callback,hello,nullptr,nullptr);
    z_scout_options_t options;z_scout_options_default(&options);options.timeout_ms=timeout;
    return z_scout(z_config_move(&config),z_closure_hello_move(&callback),&options)<0 ? 1 : 0;
  } catch (const std::exception & e) {std::cerr << e.what() << std::endl;return 2;}
}
