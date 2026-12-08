// SPDX-License-Identifier: Apache-2.0
#include <atomic>
#include <chrono>
#include <iostream>
#include <thread>
#include <zenoh.hxx>
int main(int argc,char **argv) {
  if(argc!=3)return 2;
  auto session=zenoh::Session::open(zenoh::Config::from_file(argv[1]));
  std::atomic<unsigned> count{0},shared{0};std::atomic<size_t> bytes{0};
  auto sub=session.declare_subscriber(zenoh::KeyExpr(argv[2]),[&](const zenoh::Sample & sample) {
    bytes.store(sample.get_payload().size());
    if(sample.get_payload().as_shm().has_value())++shared;
    ++count;
  },zenoh::closures::none);
  auto end=std::chrono::steady_clock::now()+std::chrono::seconds(20);
  while(count<3 && std::chrono::steady_clock::now()<end)std::this_thread::sleep_for(std::chrono::milliseconds(50));
  bool pass=shared>0 && bytes>=65536 && count>=3;
  std::cout<<"RESULT={\"status\":\""<<(pass?"PASS":"FAIL")<<"\",\"samples\":"<<count<<",\"shared_memory_samples\":"<<shared<<",\"payload_bytes\":"<<bytes<<"}"<<std::endl;
  return pass?0:1;
}
