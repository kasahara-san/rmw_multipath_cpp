// SPDX-License-Identifier: Apache-2.0
#pragma once
#include <string>
namespace rmw_multipath_cpp::multipath {
// Reads the ordinary user's manager publication. Never starts processes or uses sudo.
std::string default_runtime_value(const std::string & name);
bool default_runtime_selected();
}
