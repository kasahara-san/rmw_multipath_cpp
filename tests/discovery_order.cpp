// SPDX-License-Identifier: Apache-2.0
#include <array>
#include <fstream>
#include <iostream>
#include <iterator>
#include <optional>
#include <string>
#include <zenoh.hxx>
int main(int argc,char **argv) {
  if(argc!=6 && argc!=7)return 2;
  auto session=zenoh::Session::open(zenoh::Config::from_file(argv[1]));
  std::array<uint8_t,16> gid{};
  for(size_t i=0;i<gid.size();++i)gid[i]=std::stoi(std::string(argv[5]+i*2,2),nullptr,16);
  std::ifstream stream(argv[4],std::ios::binary);
  std::vector<uint8_t> payload((std::istreambuf_iterator<char>(stream)),{});
  auto publisher=session.declare_publisher(zenoh::KeyExpr(argv[3]));
  std::cout<<"READY"<<std::endl;std::string command;std::getline(std::cin,command);
  auto attachment=zenoh::ext::Serializer();attachment.serialize(int64_t(1));attachment.serialize(int64_t(0));attachment.serialize(gid);
  auto options=zenoh::Publisher::PutOptions::create_default();options.attachment=std::move(attachment).finish();
  publisher.put(zenoh::Bytes(std::move(payload)),std::move(options));std::cout<<"DATA_SENT"<<std::endl;std::getline(std::cin,command);
  auto token=session.liveliness_declare_token(zenoh::KeyExpr(argv[2]));std::cout<<"METADATA_SENT"<<std::endl;
  if(argc==7) {
    std::ifstream second(argv[6],std::ios::binary);
    std::vector<uint8_t> payload2((std::istreambuf_iterator<char>(second)),{});
    auto a=zenoh::ext::Serializer();a.serialize(int64_t(2));a.serialize(int64_t(0));a.serialize(gid);
    auto o=zenoh::Publisher::PutOptions::create_default();o.attachment=std::move(a).finish();
    publisher.put(zenoh::Bytes(std::move(payload2)),std::move(o));
  }
  std::getline(std::cin,command);
}
