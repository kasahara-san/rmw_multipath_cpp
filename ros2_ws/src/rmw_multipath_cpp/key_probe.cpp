// SPDX-License-Identifier: Apache-2.0
#include <chrono>
#include <iostream>
#include <thread>
#include <zenoh.hxx>
int main(int argc, char ** argv)
{
  if(argc != 3) return 2;
  zenoh::try_init_log_from_env();
  auto config=zenoh::Config::from_file(argv[1]);
  auto session=zenoh::Session::open(std::move(config));
  auto opts=zenoh::Session::LivelinessSubscriberOptions::create_default();opts.history=true;
  auto subscriber=session.liveliness_declare_subscriber(zenoh::KeyExpr(argv[2]),
    [](const zenoh::Sample & sample){std::cout << sample.get_keyexpr().as_string_view() << std::endl;},
    zenoh::closures::none,std::move(opts));
  std::this_thread::sleep_for(std::chrono::seconds(3));
}
