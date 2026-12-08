// SPDX-License-Identifier: Apache-2.0
#include <iostream>
#include <optional>
#include <string>
#include <zenoh.hxx>
int main(int argc,char **argv) {
  if(argc!=4)return 2;
  auto session=zenoh::Session::open(zenoh::Config::from_file(argv[1]));
  std::optional<zenoh::LivelinessToken> node(session.liveliness_declare_token(zenoh::KeyExpr(argv[2])));
  std::optional<zenoh::LivelinessToken> publisher(session.liveliness_declare_token(zenoh::KeyExpr(argv[3])));
  std::string command;std::cout<<"READY"<<std::endl;std::getline(std::cin,command);
  node.reset();std::cout<<"NODE_REMOVED"<<std::endl;std::getline(std::cin,command);
  publisher.reset();std::cout<<"ALL_REMOVED"<<std::endl;std::getline(std::cin,command);
}
