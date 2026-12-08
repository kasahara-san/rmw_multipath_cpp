"""Checked Humble API/QoS corrections, motivated by unmodified ROS common tests.

The official checkout is never modified. No test expectations are weakened.
"""
import re


def function(text,name,transform):
    match=re.search(r'\n(?:void |bool |int |rmw_ret_t )?'+re.escape(name)+r'\([^;]*?\n\{',text,re.S)
    assert match,name
    start=match.end()-1;end=text.index('\n}',start)+2
    return text[:start]+transform(text[start:end])+text[end:]


def guard(handle):
    return f'''\n  RMW_CHECK_TYPE_IDENTIFIERS_MATCH(
    {handle}, {handle}->implementation_identifier,
    rmw_multipath_cpp::rmw_zenoh_identifier,
    return RMW_RET_INCORRECT_RMW_IMPLEMENTATION);\n'''


def apply(name,text):
    if name=='CMakeLists.txt':
        text=text.replace('find_package(rmw REQUIRED)','find_package(rmw REQUIRED)\nfind_package(rmw_dds_common REQUIRED)')
        text=text.replace('configure_rmw_library(rmw_multipath_cpp)', 'target_include_directories(rmw_multipath_cpp PRIVATE ${rmw_dds_common_INCLUDE_DIRS})\ntarget_link_libraries(rmw_multipath_cpp PRIVATE ${rmw_dds_common_LIBRARIES})\nconfigure_rmw_library(rmw_multipath_cpp)')
    if name=='rmw_qos.cpp':
        # Reuse the standard ROS requested/offered compatibility checker.
        license=text[:text.index('#include')]
        text=license+'''#include "rmw_dds_common/qos.hpp"
extern "C" rmw_ret_t rmw_qos_profile_check_compatible(
  const rmw_qos_profile_t publisher_profile,
  const rmw_qos_profile_t subscription_profile,
  rmw_qos_compatibility_type_t * compatibility, char * reason, size_t reason_size)
{
  return rmw_dds_common::qos_profile_check_compatible(
    publisher_profile, subscription_profile, compatibility, reason, reason_size);
}
'''
    if name=='rmw_zenoh.cpp':
        text='#include "rmw/sanity_checks.h"\n'+text
        for entity in ('publisher','subscription','client','service'):
            text=function(text,'rmw_create_'+entity,lambda b:b.replace('{','''{
  if (qos_profile && (qos_profile->history == RMW_QOS_POLICY_HISTORY_UNKNOWN ||
    qos_profile->reliability == RMW_QOS_POLICY_RELIABILITY_UNKNOWN ||
    qos_profile->durability == RMW_QOS_POLICY_DURABILITY_UNKNOWN ||
    qos_profile->liveliness == RMW_QOS_POLICY_LIVELINESS_UNKNOWN)) {
    RMW_SET_ERROR_MSG("UNKNOWN is an observation value, not a valid requested ROS QoS");
    return nullptr;
  }
''',1))
        for api in ('rmw_get_node_names','rmw_get_node_names_with_enclaves'):
            def fix(b):
                b=b.replace('  RMW_CHECK_ARGUMENT_FOR_NULL(node, RMW_RET_INVALID_ARGUMENT);',
                            '  RMW_CHECK_ARGUMENT_FOR_NULL(node, RMW_RET_INVALID_ARGUMENT);'+guard('node'),1)
                for array in ('node_names','node_namespaces','enclaves'):
                    needle=f'  RMW_CHECK_ARGUMENT_FOR_NULL({array}, RMW_RET_INVALID_ARGUMENT);'
                    if needle in b:
                        b=b.replace(needle,needle+f'''
  if (rmw_check_zero_rmw_string_array({array}) != RMW_RET_OK) {{
    RMW_SET_ERROR_MSG("output array must be zero initialized");
    return RMW_RET_INVALID_ARGUMENT;
  }}''')
                return b
            text=function(text,api,fix)
        for api,entity in [('rmw_get_gid_for_publisher','publisher'),('rmw_get_gid_for_client','client')]:
            text=function(text,api,lambda b,e=entity:b.replace(f'  RMW_CHECK_ARGUMENT_FOR_NULL({e}, RMW_RET_INVALID_ARGUMENT);',f'  RMW_CHECK_ARGUMENT_FOR_NULL({e}, RMW_RET_INVALID_ARGUMENT);'+guard(e),1))
        text=function(text,'rmw_service_server_is_available',lambda b:b.replace(
            '  RMW_CHECK_ARGUMENT_FOR_NULL(client, RMW_RET_INVALID_ARGUMENT);',
            '  RMW_CHECK_ARGUMENT_FOR_NULL(client, RMW_RET_INVALID_ARGUMENT);'+guard('client'),1))
        # The private take helper expects metadata, including for the public no-info API.
        text=function(text,'rmw_take_serialized_message',lambda b:b.replace('  return __rmw_take_serialized(subscription, serialized_message, taken, nullptr);','  rmw_message_info_t info{};\n  return __rmw_take_serialized(subscription, serialized_message, taken, &info);'))
        text=function(text,'rmw_publisher_wait_for_all_acked',lambda b:'''{
  RMW_CHECK_ARGUMENT_FOR_NULL(publisher, RMW_RET_INVALID_ARGUMENT);'''+guard('publisher')+'''
  static_cast<void>(wait_timeout);
  rmw_qos_profile_t qos{};
  rmw_ret_t ret = rmw_publisher_get_actual_qos(publisher, &qos);
  if (ret != RMW_RET_OK) {return ret;}
  if (qos.reliability == RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT) {return RMW_RET_OK;}
  RMW_SET_ERROR_MSG("Zenoh does not expose per-ROS-sample delivery acknowledgements");
  return RMW_RET_UNSUPPORTED;
}''')
    if name in ('rmw_get_topic_names_and_types.cpp','rmw_get_service_names_and_types.cpp'):
        text='#include "detail/identifier.hpp"\n#include "rmw/impl/cpp/macros.hpp"\n'+text
        api='rmw_get_topic_names_and_types' if 'topic' in name else 'rmw_get_service_names_and_types'
        output='topic_names_and_types' if 'topic' in name else 'service_names_and_types'
        def fix(b):
            b=b.replace('  RMW_CHECK_ARGUMENT_FOR_NULL(node, RMW_RET_INVALID_ARGUMENT);','  RMW_CHECK_ARGUMENT_FOR_NULL(node, RMW_RET_INVALID_ARGUMENT);'+guard('node'),1)
            needle=f'  RMW_CHECK_ARGUMENT_FOR_NULL({output}, RMW_RET_INVALID_ARGUMENT);'
            return b.replace(needle,needle+f'''
  if (rmw_names_and_types_check_zero({output}) != RMW_RET_OK) {{
    RMW_SET_ERROR_MSG("output names and types must be zero initialized");
    return RMW_RET_INVALID_ARGUMENT;
  }}''')
        text=function(text,api,fix)
    if name=='rmw_get_topic_endpoint_info.cpp':
        for entity in ('publishers','subscriptions'):
            def fix(b,e=entity):
                needle='  RMW_CHECK_ARGUMENT_FOR_NULL(node, RMW_RET_INVALID_ARGUMENT);'
                return b.replace(needle,needle+f'''
  RMW_CHECK_ARGUMENT_FOR_NULL({e}_info, RMW_RET_INVALID_ARGUMENT);
  if (rmw_topic_endpoint_info_array_check_zero({e}_info) != RMW_RET_OK) {{
    RMW_SET_ERROR_MSG("endpoint array must be zero initialized");
    return RMW_RET_INVALID_ARGUMENT;
  }}''',1)
            text=function(text,'rmw_get_'+entity+'_info_by_topic',fix)
    if name=='graph_cache.cpp':
        needle='''            sub_topic_info.qos_,
            topic_data->info_.qos_,'''
        assert text.count(needle)==1
        text=text.replace(needle,'''            topic_data->info_.qos_,
            sub_topic_info.qos_,''')
    return text
