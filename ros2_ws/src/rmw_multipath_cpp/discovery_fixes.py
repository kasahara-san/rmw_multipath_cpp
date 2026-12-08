"""Keep bounded pre-discovery samples until their actual offered QoS is known."""
from upstream_fixes import function

GRAPH=r'''
void GraphCache::register_discovery_callback(std::size_t id, std::function<void()> callback)
{
  std::lock_guard<std::mutex> lock(discovery_mutex_);
  discovery_callbacks_[id] = std::move(callback);
}
void GraphCache::remove_discovery_callback(std::size_t id)
{
  std::lock_guard<std::mutex> lock(discovery_mutex_);
  discovery_callbacks_.erase(id);
}
void GraphCache::notify_discovery_callbacks()
{
  std::vector<std::function<void()>> callbacks;
  {
    std::lock_guard<std::mutex> lock(discovery_mutex_);
    for (const auto & item : discovery_callbacks_) {callbacks.push_back(item.second);}
  }
  // Never invoke a subscription while holding a graph/registry lock.
  for (const auto & callback : callbacks) {callback();}
}
'''
FLUSH=r'''
std::unique_lock<std::mutex> SubscriptionData::discovery_callback_lock(std::mutex & mutex)
{
  std::unique_lock<std::mutex> lock(mutex, std::defer_lock);
  while (!discovery_stopping_.load() && !lock.try_lock()) {
    std::this_thread::sleep_for(std::chrono::microseconds(50));
  }
  if (discovery_stopping_.load() && lock.owns_lock()) {lock.unlock();}
  return lock;
}
void SubscriptionData::flush_pending_discovery()
{
  auto replay_lock = discovery_callback_lock(discovery_flush_mutex_);
  if (!replay_lock.owns_lock()) {return;}
  flush_pending_discovery_locked();
}
void SubscriptionData::flush_pending_discovery_locked()
{
  // Serialize replay with metadata notifications to avoid losing a notification
  // between the unknown-QoS check and requeue. No graph mutex is held here.
  std::deque<std::unique_ptr<Message>> pending;
  {
    auto lock = discovery_callback_lock(mutex_);
    if (!lock.owns_lock() || is_shutdown_) {return;}
    pending.swap(pending_discovery_);
  }
  for (auto & message : pending) {
    const int state = graph_cache_->publication_match_state(
      entity_->topic_info().value(), message->attachment.copy_gid(), sub_options_.ignore_local_publications);
    if (state > 0) {
      add_new_message(std::move(message), entity_->topic_info()->name_, true);
    } else if (state == 0) {
      auto lock = discovery_callback_lock(mutex_);
      if (!lock.owns_lock()) {return;}
      if (!is_shutdown_ && pending_discovery_.size() < discovery_pending_limit()) {
        pending_discovery_.emplace_back(std::move(message));
      }
    }
  }
}
std::size_t SubscriptionData::discovery_pending_limit() const
{
  const auto & qos = entity_->topic_info()->qos_;
  return qos.history == RMW_QOS_POLICY_HISTORY_KEEP_ALL ? 256 : std::max<std::size_t>(1, qos.depth);
}
'''

def apply(name,text):
    if name=='graph_cache.hpp':
        text=text.replace('  bool publication_is_compatible(','''  void register_discovery_callback(std::size_t id, std::function<void()> callback);
  void remove_discovery_callback(std::size_t id);
  void notify_discovery_callbacks();
  int publication_match_state(''')
        text=text.replace('  mutable std::mutex graph_mutex_;','''  std::mutex discovery_mutex_;
  std::unordered_map<std::size_t, std::function<void()>> discovery_callbacks_;
  mutable std::mutex graph_mutex_;''')
    if name=='graph_cache.cpp':
        text=text.replace('bool GraphCache::publication_is_compatible(',GRAPH+'\nint GraphCache::publication_match_state(')
        def tri_state(body):
            body=body.replace('{return false;}','{return 0;}').replace('return false;','return 0;')
            body=body.replace('&& compatible(pub->topic_info()->qos_, sub.qos_);','&& compatible(pub->topic_info()->qos_, sub.qos_) ? 1 : -1;')
            return body.replace('// Data before discovery is not yet a matched ROS publication.','// Metadata may arrive after data; hold that sample without assuming its QoS.')
        text=function(text,'GraphCache::publication_match_state',tri_state)
        def notify(body):
            return body.replace('{','''{
  // Declared before graph_mutex_'s guard, so notification runs after unlock
  // even when parse_put returns early on a newly discovered node/namespace.
  struct Notify {GraphCache * owner; bool run = false; ~Notify() {if (run) {owner->notify_discovery_callbacks();}}} notify{this};''',1)
        text=function(text,'GraphCache::parse_put',lambda body: notify(body).replace('  // Lock the graph mutex before accessing the graph.', '  notify.run = entity->type() == EntityType::Publisher;\n  // Lock the graph mutex before accessing the graph.'))
    if name=='rmw_subscription_data.hpp':
        text=text.replace('std::unique_ptr<Message> msg, const std::string & topic_name);','std::unique_ptr<Message> msg, const std::string & topic_name, bool discovered = false);')
        text=text.replace('  void add_new_message(','''  void flush_pending_discovery();
  void flush_pending_discovery_locked();
  std::unique_lock<std::mutex> discovery_callback_lock(std::mutex & mutex);
  std::size_t discovery_pending_limit() const;
  void add_new_message(''')
        text=text.replace('  std::deque<std::unique_ptr<Message>> message_queue_;','''  std::atomic<bool> discovery_stopping_{false};
  std::mutex discovery_flush_mutex_;
  std::deque<std::unique_ptr<Message>> pending_discovery_;
  std::deque<std::unique_ptr<Message>> message_queue_;''')
    if name=='rmw_subscription_data.cpp':
        text='#include <algorithm>\n#include <thread>\n#include <chrono>\n'+text
        text=text.replace('msg, const std::string & topic_name)', 'msg, const std::string & topic_name, bool discovered)')
        text=text.replace('  sub_ = context_impl->session()->ext().declare_advanced_subscriber(','''  graph_cache_->register_discovery_callback(entity_->gid_hash(), [data_wp]() {
    if (auto data = data_wp.lock()) {data->flush_pending_discovery();}
  });
  sub_ = context_impl->session()->ext().declare_advanced_subscriber(''')
        text=function(text,'SubscriptionData::shutdown',lambda body:body.replace('{', '{\n  discovery_stopping_.store(true);', 1).replace('  if (is_shutdown_ || !initialized_) {','  graph_cache_->remove_discovery_callback(entity_->gid_hash());\n  pending_discovery_.clear();\n  if (is_shutdown_ || !initialized_) {',1))
        old='''  if (!graph_cache_->publication_is_compatible(
    entity_->topic_info().value(), msg->attachment.copy_gid(), sub_options_.ignore_local_publications)) {return;}'''
        assert old in text
        text=text.replace(old,'''  std::unique_lock<std::mutex> arrival_lock(discovery_flush_mutex_, std::defer_lock);
  if (!discovered) {
    arrival_lock = discovery_callback_lock(discovery_flush_mutex_);
    if (!arrival_lock.owns_lock()) {return;}
    // Older held samples must enter the ROS queue before a newly matched one.
    flush_pending_discovery_locked();
  }
  const int match = discovered ? 1 : graph_cache_->publication_match_state(
    entity_->topic_info().value(), msg->attachment.copy_gid(), sub_options_.ignore_local_publications);
  if (match < 0) {return;}
  if (match == 0) {
    {
      auto lock = discovery_callback_lock(mutex_);
      if (!lock.owns_lock() || is_shutdown_) {return;}
      if (pending_discovery_.size() >= discovery_pending_limit()) {pending_discovery_.pop_front();}
      pending_discovery_.emplace_back(std::move(msg));
    }
    // Closes the race where metadata arrived immediately before enqueue.
    flush_pending_discovery_locked();
    return;
  }
  if (!discovered) {flush_pending_discovery_locked();}''')
        text=function(text,'SubscriptionData::add_new_message',lambda body:body.replace('  std::lock_guard<std::mutex> lock(mutex_);','  auto queue_lock = discovery_callback_lock(mutex_);\n  if (!queue_lock.owns_lock()) {return;}',1))
        text=text.replace('void SubscriptionData::add_new_message(',FLUSH+'\nvoid SubscriptionData::add_new_message(',1)
    return text
