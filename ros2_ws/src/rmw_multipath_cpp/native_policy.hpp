// SPDX-License-Identifier: Apache-2.0
#ifndef MULTIPATH_NATIVE_POLICY_HPP_
#define MULTIPATH_NATIVE_POLICY_HPP_
#include <cstddef>
#include <string>
#include <zenoh.hxx>
namespace rmw_multipath_cpp::multipath
{
unsigned history_query_timeout();
std::size_t wire_domain(std::size_t ros_domain);
void publisher_options(const std::string & topic, zenoh::Session::PublisherOptions & options);
void query_options(const std::string & service, zenoh::Session::QuerierOptions & options);
}
#endif
