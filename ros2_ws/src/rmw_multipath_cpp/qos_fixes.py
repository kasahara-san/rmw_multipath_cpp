"""Standard requested/offered QoS matching and accurate incompatible-QoS events."""
from upstream_fixes import function

GRAPH_HELPERS=r'''
namespace {
rmw_qos_policy_kind_t incompatible_policy(
  const rmw_qos_profile_t & pub, const rmw_qos_profile_t & sub)
{
  if (pub.reliability == RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT &&
    sub.reliability == RMW_QOS_POLICY_RELIABILITY_RELIABLE) {return RMW_QOS_POLICY_RELIABILITY;}
  if (pub.durability == RMW_QOS_POLICY_DURABILITY_VOLATILE &&
    sub.durability == RMW_QOS_POLICY_DURABILITY_TRANSIENT_LOCAL) {return RMW_QOS_POLICY_DURABILITY;}
  if (rmw_time_total_nsec(pub.deadline) > rmw_time_total_nsec(sub.deadline)) {return RMW_QOS_POLICY_DEADLINE;}
  if (pub.liveliness < sub.liveliness ||
    rmw_time_total_nsec(pub.liveliness_lease_duration) > rmw_time_total_nsec(sub.liveliness_lease_duration)) {return RMW_QOS_POLICY_LIVELINESS;}
  return RMW_QOS_POLICY_INVALID;
}
bool compatible(const rmw_qos_profile_t & pub, const rmw_qos_profile_t & sub)
{
  rmw_qos_compatibility_type_t result;
  return rmw_qos_profile_check_compatible(pub, sub, &result, nullptr, 0) == RMW_RET_OK &&
    result != RMW_QOS_COMPATIBILITY_ERROR;
}
}
'''
PUT=r'''{
  if (!entity->topic_info().has_value()) {return;}
  const bool is_pub = is_entity_pub(*entity);
  for (const auto & [_, data] : topic_qos_map) {
    const auto & peers = is_pub ? data->subs_ : data->pubs_;
    for (const auto & other : peers) {
      if (entity->topic_info()->topic_keyexpr_ != other->topic_info()->topic_keyexpr_) {continue;}
      const auto & pub = is_pub ? entity : other;
      const auto & sub = is_pub ? other : entity;
      if (compatible(pub->topic_info()->qos_, sub->topic_info()->qos_)) {
        if (is_entity_local(*pub)) {update_event_counters(pub, ZENOH_EVENT_PUBLICATION_MATCHED, 1);}
        if (is_entity_local(*sub)) {update_event_counters(sub, ZENOH_EVENT_SUBSCRIPTION_MATCHED, 1);}
      } else {
        const auto policy = incompatible_policy(pub->topic_info()->qos_, sub->topic_info()->qos_);
        if (is_entity_local(*pub)) {update_event_counters(pub, ZENOH_EVENT_OFFERED_QOS_INCOMPATIBLE, 1, policy);}
        if (is_entity_local(*sub)) {update_event_counters(sub, ZENOH_EVENT_REQUESTED_QOS_INCOMPATIBLE, 1, policy);}
      }
    }
  }
}'''
DELETE=r'''{
  if (!entity->topic_info().has_value()) {return;}
  const bool is_pub = is_entity_pub(*entity);
  for (const auto & [_, data] : topic_qos_map) {
    const auto & peers = is_pub ? data->subs_ : data->pubs_;
    for (const auto & other : peers) {
      if (!is_entity_local(*other) || entity->topic_info()->topic_keyexpr_ != other->topic_info()->topic_keyexpr_) {continue;}
      const auto & pub = is_pub ? entity : other;
      const auto & sub = is_pub ? other : entity;
      if (compatible(pub->topic_info()->qos_, sub->topic_info()->qos_)) {
        update_event_counters(other, is_pub ? ZENOH_EVENT_SUBSCRIPTION_MATCHED : ZENOH_EVENT_PUBLICATION_MATCHED, -1);
      }
    }
  }
}'''
DELIVER=r'''
bool GraphCache::publication_is_compatible(
  const liveliness::TopicInfo & sub, const std::array<uint8_t, 16> & gid,
  bool ignore_local) const
{
  std::lock_guard<std::mutex> lock(graph_mutex_);
  auto topic = graph_topics_.find(sub.name_);
  if (topic == graph_topics_.end()) {return false;}
  auto type = topic->second.find(sub.type_);
  if (type == topic->second.end()) {return false;}
  for (const auto & [_, data] : type->second) {
    for (const auto & pub : data->pubs_) {
      if (pub->copy_gid() == gid) {
        return !(ignore_local && is_entity_local(*pub)) && compatible(pub->topic_info()->qos_, sub.qos_);
      }
    }
  }
  // Data before discovery is not yet a matched ROS publication.
  return false;
}
'''


def apply(name,text):
    if name=='graph_cache.hpp':
        text=text.replace('  std::string enclave_;','  std::string enclave_;\n  bool node_liveliness_ = false;')
        text=text.replace('std::function<void (int32_t change)>','std::function<void (int32_t change, rmw_qos_policy_kind_t policy)>')
        text=text.replace('  rmw_ret_t count_publishers(','''  bool publication_is_compatible(const liveliness::TopicInfo & sub,
    const std::array<uint8_t, 16> & gid, bool ignore_local) const;

  rmw_ret_t count_publishers(''')
        text=text.replace('    int32_t change);','    int32_t change, rmw_qos_policy_kind_t policy = RMW_QOS_POLICY_INVALID);')
        text=text.replace('  std::mutex events_mutex_;','''  std::unordered_map<std::size_t,
    std::unordered_map<rmw_zenoh_event_type_t, rmw_qos_policy_kind_t>> unregistered_event_policies_;
  std::mutex events_mutex_;''')
    if name=='graph_cache.cpp':
        text=text.replace('    // Nothing to update for a node entity.','    graph_node->node_liveliness_ = true;\n    // Nothing to update for a node entity.')
        def lifetime(body):
            start=body.index('  if (entity->type() == EntityType::Node) {')
            return body[:start]+'''  // Each entity owns its own liveliness token. A node token can vanish
  // on one WAN class while its publishers/services remain reachable on another.
  // Do not erase independently live entities when NN is removed first.
  const auto graph_node = node_it->second;
  if (entity->type() == EntityType::Node) {graph_node->node_liveliness_ = false;}
  else {update_topic_maps_for_del(graph_node, entity);}
  if (!graph_node->node_liveliness_ && graph_node->pubs_.empty() &&
    graph_node->subs_.empty() && graph_node->clients_.empty() && graph_node->services_.empty())
  {
    ns_it->second.erase(node_it); --total_nodes_in_graph_;
    if (ns_it->second.empty()) {graph_.erase(ns_it);}
  }
}'''
        text=function(text,'GraphCache::parse_del',lifetime)
        text='#include "rmw/time.h"\n'+text
        needle='void GraphCache::handle_matched_events_for_put('
        text=text.replace(needle,GRAPH_HELPERS+'\n'+needle,1)
        text=function(text,'GraphCache::handle_matched_events_for_put',lambda _:PUT)
        text=function(text,'GraphCache::handle_matched_events_for_del',lambda _:DELETE)
        text=text.replace('  int32_t change)\n{','  int32_t change, rmw_qos_policy_kind_t policy)\n{')
        text=text.replace('callback_it->second(change);','callback_it->second(change, policy);')
        text=text.replace('    [&]()\n    {\n      auto unregistered_event_changes_it', '    [&]()\n    {\n      unregistered_event_policies_[entity->gid_hash()][event_id] = policy;\n      auto unregistered_event_changes_it')
        text=text.replace('event_callbacks_[entity_gid_hash][event_type](event_changes_it->second);','event_callbacks_[entity_gid_hash][event_type](event_changes_it->second, unregistered_event_policies_[entity_gid_hash][event_type]);')
        text=text.replace('  event_callbacks_.erase(entity_gid_hash);','  event_callbacks_.erase(entity_gid_hash);\n  unregistered_event_policies_.erase(entity_gid_hash);\n  unregistered_event_changes_.erase(entity_gid_hash);')
        needle='bool GraphCache::is_entity_pub('
        text=text.replace(needle,DELIVER+'\n'+needle,1)
    if name=='event.hpp':
        text=text.replace('    int32_t current_count_change);','    int32_t current_count_change, rmw_qos_policy_kind_t policy = RMW_QOS_POLICY_INVALID);')
        text='#include "rmw/qos_policy_kind.h"\n'+text
    if name=='event.cpp':
        text=text.replace('  int32_t current_count_change)\n{','  int32_t current_count_change, rmw_qos_policy_kind_t policy)\n{')
        text=text.replace('    status_to_update.changed = true;','    status_to_update.changed = true;\n    if (policy != RMW_QOS_POLICY_INVALID) {status_to_update.data = std::to_string(policy);}')
    if name=='rmw_event.cpp':
        text=text.replace('](int32_t change)','](int32_t change, rmw_qos_policy_kind_t policy)')
        text=text.replace('        change);','        change, policy);')
        for kind in ('REQUESTED','OFFERED'):
            needle='case rmw_multipath_cpp::ZENOH_EVENT_'+kind+'_QOS_INCOMPATIBLE:'
            start=text.index(needle);end=text.index('return RMW_RET_OK;',start)
            original=text[start:end]
            patched=original.replace('        *taken = true;', '        ei->last_policy_kind = st.data.empty() ? RMW_QOS_POLICY_INVALID : static_cast<rmw_qos_policy_kind_t>(std::stoi(st.data));\n        *taken = true;')
            text=text[:start]+patched+text[end:]
    if name=='rmw_subscription_data.cpp':
        needle='  const rmw_qos_profile_t adapted_qos_profile = entity_->topic_info().value().qos_;'
        # This occurrence appears only in add_new_message; check before its queue lock.
        start=text.index('void SubscriptionData::add_new_message(')
        lock=text.index('  std::lock_guard<std::mutex> lock(mutex_);',start)
        text=text[:lock]+'''  if (!graph_cache_->publication_is_compatible(
    entity_->topic_info().value(), msg->attachment.copy_gid(), sub_options_.ignore_local_publications)) {return;}
''' +text[lock:]
    return text
