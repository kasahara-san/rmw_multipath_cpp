#!/usr/bin/env python3
"""Build the real upstream implementation with small, checked native changes.

No forwarding library or dlsym wrapper is used. All upstream RMW API sources
are compiled into the independently registered implementation.
"""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from upstream_fixes import apply as api_fixes
from qos_fixes import apply as qos_fixes
from discovery_fixes import apply as discovery_fixes

COMMIT = '93828796adeeb0dfd0bae3baffafd741cb322863'


def main():
    checkout, target, extension = map(Path, sys.argv[1:])
    head = subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip()
    if head != COMMIT:
        raise ValueError('upstream commit mismatch: ' + head)
    if subprocess.check_output(['git', '-C', str(checkout), 'status', '--porcelain'], text=True).strip():
        raise ValueError('upstream checkout must be unmodified')
    source = checkout / 'rmw_zenoh_cpp'
    target.mkdir(parents=True, exist_ok=True)
    for path in source.rglob('*'):
        if path.is_file():
            destination = target / str(path.relative_to(source)).replace('rmw_zenoh_cpp', 'rmw_multipath_cpp')
            destination.parent.mkdir(parents=True, exist_ok=True)
            content = path.read_text().replace('rmw_zenoh_cpp', 'rmw_multipath_cpp').replace('RMW_ZENOH_CPP', 'RMW_MULTIPATH_CPP')
            if path.name == 'CMakeLists.txt':
                content=content.replace('ament_package()',
                    f'target_sources(rmw_zenohd PRIVATE "{extension}/router_control.cpp" "{extension}/default_runtime.cpp")\n'
                    f'target_include_directories(rmw_zenohd PRIVATE "{extension}")\nament_package()')
                content = content.replace('ament_export_targets(export_rmw_multipath_cpp)',
                    'find_package(nlohmann_json REQUIRED)\n'
                    f'target_sources(rmw_multipath_cpp PRIVATE "{extension}/native_policy.cpp" "{extension}/native_telemetry.cpp" "{extension}/default_runtime.cpp")\n'
                    f'target_include_directories(rmw_multipath_cpp PRIVATE "{extension}")\n'
                    'target_link_libraries(rmw_multipath_cpp PRIVATE nlohmann_json::nlohmann_json)\n'
                    f'add_executable(multipath_config_check "{extension}/config_check.cpp")\n'
                    'target_link_libraries(multipath_config_check PRIVATE zenohcxx::zenohc)\n'
                    f'add_executable(multipath_key_probe "{extension}/key_probe.cpp")\n'
                    'target_link_libraries(multipath_key_probe PRIVATE zenohcxx::zenohc)\n'
                    f'add_executable(multipath_scout "{extension}/scout.cpp")\n'
                    'target_link_libraries(multipath_scout PRIVATE zenohcxx::zenohc)\n'
                    'install(TARGETS multipath_scout DESTINATION lib/${PROJECT_NAME})\n'
                    'install(TARGETS multipath_config_check multipath_key_probe DESTINATION lib/${PROJECT_NAME})\n'
                    'ament_export_targets(export_rmw_multipath_cpp)')
            if path.relative_to(source).as_posix()=='src/zenohd/main.cpp':
                marker="  // Wait until it's time to exit."
                assert content.count(marker)==1
                content='#include "router_control.hpp"\n'+content.replace(marker,'  rmw_multipath_cpp::multipath::RouterControl control(session);\n\n'+marker)
            if path.name == 'rmw_context_impl_s.cpp':
                needle = 'new Data(domain_id, enclave)'
                assert content.count(needle) == 1
                content = content.replace(needle, 'new Data(rmw_multipath_cpp::multipath::wire_domain(domain_id), enclave)')
                content = '#include "native_policy.hpp"\n' + content
            if path.name == 'zenoh_config.cpp':
                content = '#include "default_runtime.hpp"\n' + content
                needle = "  configured_uri = envar_uri[0] != '\\0' ? envar_uri : default_uri;"
                assert content.count(needle) == 1
                content = content.replace(needle,
                    '  const std::string automatic = std::string(envar_name) == "ZENOH_SESSION_CONFIG_URI" && !envar_uri[0] ?\n'
                    '    multipath::default_runtime_value("session_config") : "";\n'
                    "  configured_uri = envar_uri[0] != '\\0' ? envar_uri : !automatic.empty() ? automatic.c_str() : default_uri;")
                needle = '  // If unset, use the default.\n  return default_value;'
                assert content.count(needle) == 1
                # Preserve upstream's Router availability check.  The v3
                # architecture has exactly one local Router; zero attempts
                # means wait indefinitely as documented by upstream.
            if path.name == 'rmw_publisher_data.cpp':
                needle = '  adv_pub_opts.publisher_options = pub_opts;'
                assert content.count(needle) == 1
                content = content.replace(needle, '  multipath::publisher_options(topic_name, pub_opts);\n' + needle)
                content = '#include "native_policy.hpp"\n' + content
            if path.name == 'rmw_client_data.cpp':
                needle = '  auto querier = session->declare_querier(querier_ke, std::move(options));'
                assert content.count(needle) == 1
                content = content.replace(needle, '  multipath::query_options(service_name, options);\n' + needle)
                content = '#include "native_policy.hpp"\n' + content
            if path.name in {'rmw_publisher_data.cpp', 'rmw_subscription_data.cpp',
                             'rmw_client_data.cpp', 'rmw_service_data.cpp'}:
                content = '#include "native_telemetry.hpp"\n' + content
                def checked(old, new, count=1):
                    nonlocal content
                    assert content.count(old) == count, (path, old, content.count(old))
                    content = content.replace(old, new)
                topic = 'entity_->topic_info().value().name_'
                if path.name == 'rmw_publisher_data.cpp':
                    # Both regular and serialized publishing, only after a successful put.
                    marker = '  return RMW_RET_OK;\n}\n\n///=============================================================================\n'
                    for method in ('publish(', 'publish_serialized_message('):
                        start = content.index('rmw_ret_t PublisherData::' + method)
                        end = content.index(marker, start)
                        content = content[:end] + (
                            '  if (result == Z_OK) {multipath::payload("topic", ' + topic +
                            ', "tx", data_length); }\n') + content[end:]
                if path.name == 'rmw_subscription_data.cpp':
                    content = '#include \"native_policy.hpp\"\n'.replace('\\\"','\"') + content
                    checked('    adv_sub_opts.query_timeout_ms = std::numeric_limits<uint64_t>::max();',
                            '    adv_sub_opts.query_timeout_ms = multipath::history_query_timeout();')
                    checked('  *taken = true;', '  multipath::payload("topic", ' + topic +
                            ', "rx", payload_data.size());\n  *taken = true;', 2)
                if path.name == 'rmw_client_data.cpp':
                    checked('  *taken = true;',
                            '  multipath::payload("service", ' + topic + ', "rx", payload.size());\n'
                            '  multipath::rpc(' + topic + ', entity_->liveliness_keyexpr(), '
                            'request_header->request_id.sequence_number, "response", payload.size());\n'
                            '  *taken = true;')
                    checked('  querier_.get(',
                            '  multipath::rpc(' + topic + ', entity_->liveliness_keyexpr(), '
                            '*sequence_id, "request", data_length);\n  querier_.get(')
                    checked('      "ClientData unable to call get");',
                            '      "ClientData unable to call get");\n'
                            '    multipath::rpc(' + topic + ', entity_->liveliness_keyexpr(), '
                            '*sequence_id, "send_error", 0);')
                    marker = '  return RMW_RET_OK;\n}\n\n///=============================================================================\nClientData::~'
                    checked(marker, '  multipath::payload("service", ' + topic +
                            ', "tx", data_length);\n' + marker)
                if path.name == 'rmw_service_data.cpp':
                    checked('  *taken = true;', '  multipath::payload("service", ' + topic +
                            ', "rx", payload_data.size());\n  *taken = true;')
                    marker = '  return RMW_RET_OK;\n}\n\n///=============================================================================\nServiceData::~'
                    checked(marker, '  multipath::payload("service", ' + topic +
                            ', "tx", data_length);\n' + marker)
            content = discovery_fixes(path.name, qos_fixes(path.name, api_fixes(path.name, content)))
            # Avoid needless CMake rebuilds when preparation is rerun.
            if not destination.exists() or destination.read_text() != content:
                destination.write_text(content)
    shutil.copy2(extension / 'package.xml', target / 'package.xml')
    shutil.copy2(checkout / 'LICENSE', target / 'LICENSE')
    (target / 'UPSTREAM_PROVENANCE.json').write_text(json.dumps({
        'repository': 'https://github.com/ros2/rmw_zenoh', 'tag': '0.1.11', 'commit': head,
        'changes': ['package/library/identifier/namespace isolation', 'explicit logical-domain mapping',
                    'publisher priority/express without ROS QoS rewriting', 'query priority/express/timeout', 'optional nonblocking local payload/RPC telemetry', 'checked Humble API argument validation and standard ROS QoS compatibility'],
    }, indent=2) + '\n')


if __name__ == '__main__':
    main()
