// SPDX-License-Identifier: Apache-2.0
#include "router_control.hpp"
#include <arpa/inet.h>
#include <cerrno>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <poll.h>
#include <nlohmann/json.hpp>
#include <stdexcept>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
extern "C" uint32_t z_multipath_qos_guard_version() __attribute__((weak));
extern "C" int32_t z_multipath_reconnect_priority(const z_loaned_session_t *, uint8_t) __attribute__((weak));
extern "C" int32_t z_multipath_reconnect_class(const z_loaned_session_t *, uint16_t) __attribute__((weak));
extern "C" int32_t z_multipath_retry_wan_endpoints(const z_loaned_session_t *) __attribute__((weak));
namespace rmw_multipath_cpp::multipath {
RouterControl::RouterControl(zenoh::Session & session):session_(session) {
  const char * configured=std::getenv("RMW_MULTIPATH_ROUTER_CONTROL_SOCKET");
  if (!configured || !*configured) {return;}
  const bool class_links=std::getenv("RMW_MULTIPATH_CLASS_LINKS") &&
    std::strcmp(std::getenv("RMW_MULTIPATH_CLASS_LINKS"), "1")==0;
  if (!z_multipath_qos_guard_version || !z_multipath_reconnect_priority ||
    !z_multipath_retry_wan_endpoints || z_multipath_qos_guard_version()<(class_links ? 25u : 3u)) {
    throw std::runtime_error("Private Zenoh priority guard/link control SDK is required");
  }
  path_=configured;sockaddr_un address{};address.sun_family=AF_UNIX;
  if (path_[0]!='/' || path_.size()>=sizeof(address.sun_path)) {throw std::runtime_error("invalid router control socket");}
  const auto parent=path_.substr(0,path_.find_last_of('/'));struct stat st{};
  if (::stat(parent.c_str(),&st) || st.st_uid!=::getuid() || (st.st_mode&0077)) {throw std::runtime_error("router control directory is not private");}
  if (::lstat(path_.c_str(),&st)==0) {
    if (!S_ISSOCK(st.st_mode) || st.st_uid!=::getuid()) {throw std::runtime_error("router control path has another owner/type");}
    int probe=::socket(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC,0);std::strcpy(address.sun_path,path_.c_str());
    const int result=::connect(probe,reinterpret_cast<sockaddr *>(&address),sizeof(address));const int error=errno;::close(probe);
    if (result==0 || (error!=ECONNREFUSED && error!=ENOENT)) {throw std::runtime_error("router control socket is already owned");}
    ::unlink(path_.c_str());
  }
  std::strcpy(address.sun_path,path_.c_str());fd_=::socket(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC|SOCK_NONBLOCK,0);
  if (fd_<0 || ::bind(fd_,reinterpret_cast<sockaddr *>(&address),sizeof(address)) || ::chmod(path_.c_str(),0600) || ::listen(fd_,4)) {
    if (fd_>=0) {::close(fd_);fd_=-1;}throw std::runtime_error("could not bind private router control socket");
  }
  worker_=std::thread([this]{run();});
}
void RouterControl::run() {
  while (!stop_.load()) {
    pollfd item{fd_,POLLIN,0};if (::poll(&item,1,100)<=0) {continue;}
    const int client=::accept4(fd_,nullptr,nullptr,SOCK_CLOEXEC);if (client<0) {continue;}
    timeval timeout{1,0};::setsockopt(client,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof(timeout));::setsockopt(client,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof(timeout));
    ucred credential{};socklen_t size=sizeof(credential);uint8_t priority=0;
    if (::getsockopt(client,SOL_SOCKET,SO_PEERCRED,&credential,&size)==0 && credential.uid==::getuid() && ::read(client,&priority,1)==1) {
      if (priority==255) {
        nlohmann::json links=nlohmann::json::array();
        try {
          for (const auto & link:session_.get_links()) {
            nlohmann::json row={{"source",link.get_src()},{"destination",link.get_dst()},{"streamed",link.is_streamed()},{"interfaces",link.get_interfaces()}};
            auto range=link.get_priorities();row["priorities"]=range?nlohmann::json::array({range->first,range->second}):nlohmann::json(nullptr);
            auto reliability=link.get_reliability();row["reliability"]=reliability?nlohmann::json(static_cast<int>(*reliability)):nlohmann::json(nullptr);
            links.push_back(row);
          }
        } catch (const std::exception & error) {links={{"error",error.what()}};}
        const std::string payload=links.dump();const uint32_t length=htonl(payload.size());
        if (::send(client,&length,sizeof(length),MSG_NOSIGNAL)==sizeof(length)) {
          size_t sent=0;while (sent<payload.size()) {const auto n=::send(client,payload.data()+sent,payload.size()-sent,MSG_NOSIGNAL);if (n<=0) {break;}sent+=n;}
        }
      } else if (priority==253) {
        const int32_t count=z_multipath_retry_wan_endpoints ?
          z_multipath_retry_wan_endpoints(zenoh::interop::as_loaned_c_ptr(session_)) : -EINVAL;
        const uint32_t response=htonl(static_cast<uint32_t>(count));::send(client,&response,sizeof(response),MSG_NOSIGNAL);
      } else if (priority==254) {
        uint16_t port=0;size_t got=0;
        while (got<sizeof(port)) {const auto n=::read(client,reinterpret_cast<char *>(&port)+got,sizeof(port)-got);if (n<=0) {break;}got+=n;}
        const int32_t count=got==sizeof(port) && z_multipath_reconnect_class ?
          z_multipath_reconnect_class(zenoh::interop::as_loaned_c_ptr(session_),ntohs(port)) : -EINVAL;
        const uint32_t response=htonl(static_cast<uint32_t>(count));::send(client,&response,sizeof(response),MSG_NOSIGNAL);
      } else {
        const int32_t count=priority<=7 ? z_multipath_reconnect_priority(zenoh::interop::as_loaned_c_ptr(session_),priority) : -EINVAL;
        const uint32_t response=htonl(static_cast<uint32_t>(count));::send(client,&response,sizeof(response),MSG_NOSIGNAL);
      }
    }
    ::close(client);
  }
}
RouterControl::~RouterControl() {
  stop_.store(true);if (worker_.joinable()) {worker_.join();}
  if (fd_>=0) {::close(fd_);::unlink(path_.c_str());}
}
}
