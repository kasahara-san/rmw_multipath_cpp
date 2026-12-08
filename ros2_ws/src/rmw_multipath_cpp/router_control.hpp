// SPDX-License-Identifier: Apache-2.0
#pragma once
#include <atomic>
#include <string>
#include <thread>
#include <zenoh.hxx>
namespace rmw_multipath_cpp::multipath {
class RouterControl {
public:
  explicit RouterControl(zenoh::Session & session);
  ~RouterControl();
private:
  zenoh::Session & session_;
  int fd_ = -1;
  std::string path_;
  std::atomic<bool> stop_{false};
  std::thread worker_;
  void run();
};
}
