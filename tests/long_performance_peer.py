#!/usr/bin/env python3
"""Deterministic ROS 2 workload for the unattended long performance matrix.

No machinery command is used.  Experiment 1 replays original CDR messages
extracted from an MST110CR-namespaced rosbag.  Experiment 2 publishes four
equal-size/equal-rate synthetic topics and probes Service, Action and Cancel.
"""
import argparse
import json
import math
import os
from pathlib import Path
import statistics
import struct
import threading
import time

import rclpy
from example_interfaces.action import Fibonacci
from example_interfaces.srv import AddTwoInts
from rclpy.action import ActionClient, ActionServer, CancelResponse, GoalResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from rclpy.serialization import deserialize_message, serialize_message
from sensor_msgs.msg import PointCloud2
from std_msgs.msg import String


MAGIC = b"RMWMPBAG1\n"
TOPIC_BAG = "/multipath_long/bag"
TOPICS_CLASS = [f"/multipath_long/class{index}" for index in range(1, 5)]
SERVICE = "/multipath_long/add"
ACTION = "/multipath_long/fibonacci"
CANCEL_ACTION = "/multipath_long/cancel_probe"


def percentile(values, fraction):
    if not values: return None
    ordered = sorted(values); index = min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def summary(values):
    values = list(values)
    if not values:
        return {"count": 0, "mean": None, "median": None, "stdev": None,
                "min": None, "p95": None, "p99": None, "max": None}
    return {"count": len(values), "mean": statistics.fmean(values),
            "median": statistics.median(values),
            "stdev": statistics.stdev(values) if len(values) > 1 else 0.0,
            "min": min(values), "p95": percentile(values, .95),
            "p99": percentile(values, .99), "max": max(values)}


def write_snapshot(path, report):
    """Persist measurements before RMW teardown can drain a congested queue."""
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n")
    temporary.replace(path)


def process_totals():
    ticks = rss = 0; rows = []; page = os.sysconf("SC_PAGE_SIZE"); me = os.getpid()
    needles = ("rmw_zenohd", "multipath-mqvpn", "multipath-ssserver",
               "long_performance_peer.py", "mqvpn", "ss-redir")
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit(): continue
        try:
            command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            if int(entry.name) != me and not any(word in command for word in needles): continue
            fields = (entry / "stat").read_text().split(); memory = (entry / "statm").read_text().split()
            ticks += int(fields[13]) + int(fields[14]); rss += int(memory[1]) * page
            rows.append({"pid": int(entry.name), "command": command[:200]})
        except (OSError, ValueError, IndexError): pass
    return {"ticks": ticks, "rss_bytes": rss, "processes": rows}


class ResourceMeter:
    def __init__(self):
        self.started = time.monotonic(); self.first = process_totals(); self.max_rss = self.first["rss_bytes"]
    def sample(self): self.max_rss = max(self.max_rss, process_totals()["rss_bytes"])
    def finish(self):
        end = process_totals(); elapsed = max(.001, time.monotonic() - self.started)
        return {"cpu_percent_one_core": max(0, end["ticks"] - self.first["ticks"]) /
                os.sysconf(os.sysconf_names["SC_CLK_TCK"]) / elapsed * 100,
                "max_rss_bytes": self.max_rss, "elapsed_seconds": elapsed,
                "processes": end["processes"]}


def load_corpus(path):
    records = []
    with Path(path).open("rb") as stream:
        if stream.read(len(MAGIC)) != MAGIC: raise ValueError("invalid corpus magic")
        header = json.loads(stream.read(struct.unpack("!I", stream.read(4))[0]))
        while True:
            fixed = stream.read(12)
            if not fixed: break
            if len(fixed) != 12: raise ValueError("truncated corpus record")
            timestamp, size = struct.unpack("!QI", fixed); value = stream.read(size)
            if len(value) != size: raise ValueError("truncated corpus payload")
            records.append((timestamp, deserialize_message(value, PointCloud2)))
    if len(records) != header["sample_count"]: raise ValueError("corpus count mismatch")
    return header, records


def wait_epoch(epoch_ns):
    while True:
        remaining = (epoch_ns - time.time_ns()) / 1e9
        if remaining <= 0: return
        time.sleep(min(.1, remaining))


def wait_future(future, timeout):
    deadline = time.monotonic() + timeout
    while not future.done():
        if time.monotonic() >= deadline: raise TimeoutError("ROS operation timed out")
        time.sleep(.005)
    return future.result()


def create_rpc_servers(node, group):
    def add(request, response): response.sum = request.a + request.b; return response
    service = node.create_service(AddTwoInts, SERVICE, add, callback_group=group)
    def execute(handle):
        values = [0, 1]
        for _ in range(handle.request.order):
            if handle.is_cancel_requested:
                handle.canceled(); return Fibonacci.Result(sequence=values)
            values.append(values[-1] + values[-2]); handle.publish_feedback(Fibonacci.Feedback(sequence=values))
            time.sleep(.025)
        handle.succeed(); return Fibonacci.Result(sequence=values)
    kwargs = dict(execute_callback=execute, callback_group=group,
                  goal_callback=lambda _: GoalResponse.ACCEPT,
                  cancel_callback=lambda _: CancelResponse.ACCEPT)
    normal = ActionServer(node, Fibonacci, ACTION, **kwargs)
    cancel = ActionServer(node, Fibonacci, CANCEL_ACTION, **kwargs)
    return service, normal, cancel


def server(args):
    node = Node("multipath_long_server", enable_rosout=False, start_parameter_services=False)
    group = ReentrantCallbackGroup(); qos = QoSProfile(depth=32, reliability=ReliabilityPolicy.RELIABLE)
    service, action, cancel_action = create_rpc_servers(node, group)
    executor = MultiThreadedExecutor(num_threads=8); executor.add_node(node)
    spin = threading.Thread(target=executor.spin, daemon=True); spin.start(); meter = ResourceMeter()
    offered = []; corpus_header = None; corpus = None
    if args.experiment == "bag":
        corpus_header, corpus = load_corpus(args.corpus)
        publishers = [(TOPIC_BAG, node.create_publisher(PointCloud2, TOPIC_BAG, qos))]
    else:
        publishers = [(topic, node.create_publisher(String, topic, qos)) for topic in TOPICS_CLASS]
    measure_start = args.start_epoch_ns + int(args.warmup * 1e9)
    measure_end = measure_start + int(args.measure * 1e9)
    observe_end = measure_end + int(args.cooldown * 1e9)
    sequence = {name: 0 for name, _ in publishers}; report = {"schema_version": 1, "role": "server", "status": "FAIL"}
    try:
        wait_epoch(args.start_epoch_ns)
        if args.experiment == "bag":
            next_send = time.monotonic(); index = 0; target_bps = args.target_mbps * 1e6
            while time.time_ns() < measure_end:
                _, message = corpus[index % len(corpus)]; index += 1; now_ns = time.time_ns()
                seq = sequence[TOPIC_BAG]; sequence[TOPIC_BAG] += 1
                message.header.stamp.sec = now_ns // 1_000_000_000
                message.header.stamp.nanosec = now_ns % 1_000_000_000
                message.header.frame_id = f"rmwlong|{seq}|{now_ns}"
                size = len(serialize_message(message)); publishers[0][1].publish(message)
                if measure_start <= now_ns < measure_end:
                    offered.append({"topic": TOPIC_BAG, "sequence": seq, "send_ns": now_ns, "bytes": size})
                next_send += size * 8 / target_bps
                while True:
                    remaining = next_send - time.monotonic()
                    if remaining <= 0: break
                    time.sleep(min(.002, remaining))
                meter.sample()
        else:
            period = 1 / args.class_hz; next_send = time.monotonic(); payload_size = args.class_payload_bytes
            while time.time_ns() < measure_end:
                for name, publisher in publishers:
                    now_ns = time.time_ns(); seq = sequence[name]; sequence[name] += 1
                    prefix = f"{seq}|{now_ns}|{name}|"; value = prefix + "x" * max(1, payload_size - len(prefix))
                    message = String(data=value); size = len(serialize_message(message)); publisher.publish(message)
                    if measure_start <= now_ns < measure_end:
                        offered.append({"topic": name, "sequence": seq, "send_ns": now_ns, "bytes": size})
                next_send += period
                while True:
                    remaining = next_send - time.monotonic()
                    if remaining <= 0: break
                    time.sleep(min(.002, remaining))
                meter.sample()
        wait_epoch(observe_end); report["status"] = "PASS"
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        counts = {}
        for row in offered:
            item = counts.setdefault(row["topic"], {"messages": 0, "bytes": 0})
            item["messages"] += 1; item["bytes"] += row["bytes"]
        report.update(experiment=args.experiment, start_epoch_ns=args.start_epoch_ns,
                      warmup_seconds=args.warmup, measure_seconds=args.measure,
                      cooldown_seconds=args.cooldown, target_mbps=args.target_mbps,
                      class_hz=args.class_hz, class_payload_bytes=args.class_payload_bytes,
                      corpus=corpus_header, offered=counts, offered_records=offered,
                      actual_offered_mbps=sum(x["bytes"] for x in offered) * 8 / args.measure / 1e6,
                      resources=meter.finish())
        report["measurement_complete"] = True
        write_snapshot(args.output, report)
        for _, publisher in publishers: node.destroy_publisher(publisher)
        action.destroy(); cancel_action.destroy(); node.destroy_service(service)
        executor.shutdown(); spin.join(timeout=2); node.destroy_node()
    return report


def parse_string(value):
    sequence, send_ns, _, _ = value.split("|", 3); return int(sequence), int(send_ns)


def client(args):
    node = Node("multipath_long_client", enable_rosout=False, start_parameter_services=False)
    qos = QoSProfile(depth=256, reliability=ReliabilityPolicy.RELIABLE)
    measure_start = args.start_epoch_ns + int(args.warmup * 1e9)
    measure_end = measure_start + int(args.measure * 1e9)
    observe_end = measure_end + int(args.cooldown * 1e9)
    received = []; lock = threading.Lock(); subscriptions = []
    def record(topic, sequence, send_ns, message):
        if not measure_start <= send_ns < measure_end: return
        arrival = time.time_ns(); size = len(serialize_message(message))
        with lock: received.append({"topic": topic, "sequence": sequence, "send_ns": send_ns,
                                    "receive_ns": arrival, "latency_ms": (arrival-send_ns)/1e6, "bytes": size})
    if args.experiment == "bag":
        def bag_callback(message):
            try:
                marker, sequence, send_ns = message.header.frame_id.split("|", 2)
                if marker == "rmwlong": record(TOPIC_BAG, int(sequence), int(send_ns), message)
            except (ValueError, TypeError): pass
        subscriptions.append(node.create_subscription(PointCloud2, TOPIC_BAG, bag_callback, qos))
    else:
        for topic in TOPICS_CLASS:
            subscriptions.append(node.create_subscription(String, topic,
                lambda message, name=topic: record(name, *parse_string(message.data), message), qos))
    service = node.create_client(AddTwoInts, SERVICE)
    normal_action = ActionClient(node, Fibonacci, ACTION)
    cancel_client = ActionClient(node, Fibonacci, CANCEL_ACTION)
    executor = MultiThreadedExecutor(num_threads=8); executor.add_node(node)
    spin = threading.Thread(target=executor.spin, daemon=True); spin.start(); meter = ResourceMeter()
    rpc = {"service": {"issued": 0, "successes": 0, "timeouts": 0, "latency_ms": []},
           "action": {"issued": 0, "successes": 0, "timeouts": 0, "goal_accept_ms": [], "total_ms": [], "feedback": []},
           "cancel": {"issued": 0, "successes": 0, "timeouts": 0, "goal_accept_ms": [], "latency_ms": []}}
    rpc_lock = threading.Lock(); workers = []
    def service_worker():
        wait_epoch(measure_start); next_call = time.monotonic()
        while time.time_ns() < measure_end:
            with rpc_lock: rpc["service"]["issued"] += 1
            started = time.monotonic()
            try:
                response = wait_future(service.call_async(AddTwoInts.Request(a=17, b=25)), args.rpc_timeout)
                if response.sum != 42: raise RuntimeError("incorrect service result")
                with rpc_lock:
                    rpc["service"]["successes"] += 1; rpc["service"]["latency_ms"].append((time.monotonic()-started)*1000)
            except Exception:
                with rpc_lock: rpc["service"]["timeouts"] += 1
            next_call += args.rpc_period
            while time.monotonic() < next_call and time.time_ns() < measure_end: time.sleep(.01)
    def action_worker():
        wait_epoch(measure_start); next_call = time.monotonic()
        while time.time_ns() < measure_end:
            feedback = []; started = time.monotonic()
            with rpc_lock: rpc["action"]["issued"] += 1
            try:
                future = normal_action.send_goal_async(Fibonacci.Goal(order=6),
                    feedback_callback=lambda _: feedback.append(time.monotonic()))
                handle = wait_future(future, args.rpc_timeout)
                if not handle.accepted: raise RuntimeError("goal rejected")
                accepted = (time.monotonic()-started)*1000
                result = wait_future(handle.get_result_async(), args.rpc_timeout)
                if result.status != 4: raise RuntimeError("goal result not succeeded")
                with rpc_lock:
                    rpc["action"]["successes"] += 1; rpc["action"]["goal_accept_ms"].append(accepted)
                    rpc["action"]["total_ms"].append((time.monotonic()-started)*1000); rpc["action"]["feedback"].append(len(feedback))
            except Exception:
                with rpc_lock: rpc["action"]["timeouts"] += 1
            next_call += args.rpc_period
            while time.monotonic() < next_call and time.time_ns() < measure_end: time.sleep(.01)
    def cancel_worker():
        wait_epoch(measure_start); next_call = time.monotonic()
        while time.time_ns() < measure_end:
            started = time.monotonic()
            with rpc_lock: rpc["cancel"]["issued"] += 1
            try:
                # Fibonacci uses int32[] in Humble.  order=100 can overflow in
                # feedback before a delayed Cancel reaches the server under
                # congestion, which measures integer overflow rather than the
                # Cancel transport.  order=40 remains active for about 1 s and
                # stays inside int32.
                handle = wait_future(cancel_client.send_goal_async(Fibonacci.Goal(order=40)), args.rpc_timeout)
                if not handle.accepted: raise RuntimeError("cancel goal rejected")
                accepted = (time.monotonic()-started)*1000; time.sleep(.05); cancel_started = time.monotonic()
                response = wait_future(handle.cancel_goal_async(), args.rpc_timeout)
                if response.return_code != 0: raise RuntimeError("cancel refused")
                result = wait_future(handle.get_result_async(), args.rpc_timeout)
                if result.status != 5: raise RuntimeError("cancel result missing")
                with rpc_lock:
                    rpc["cancel"]["successes"] += 1; rpc["cancel"]["goal_accept_ms"].append(accepted)
                    rpc["cancel"]["latency_ms"].append((time.monotonic()-cancel_started)*1000)
            except Exception:
                with rpc_lock: rpc["cancel"]["timeouts"] += 1
            next_call += args.rpc_period
            while time.monotonic() < next_call and time.time_ns() < measure_end: time.sleep(.01)
    report = {"schema_version": 1, "role": "client", "status": "FAIL"}
    try:
        wait_epoch(args.start_epoch_ns)
        ready_deadline = time.monotonic() + args.warmup
        while time.monotonic() < ready_deadline and not (service.service_is_ready() and normal_action.server_is_ready() and cancel_client.server_is_ready()):
            time.sleep(.05)
        for target in (service_worker, action_worker, cancel_worker):
            thread = threading.Thread(target=target, daemon=True); thread.start(); workers.append(thread)
        while time.time_ns() < observe_end: meter.sample(); time.sleep(.2)
        for thread in workers: thread.join(timeout=args.rpc_timeout + 1)
        report["status"] = "PASS"
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        by_topic = {}
        with lock: rows = list(received)
        for topic in ([TOPIC_BAG] if args.experiment == "bag" else TOPICS_CLASS):
            values = [row for row in rows if row["topic"] == topic]
            ordered = sorted(values, key=lambda row: row["receive_ns"])
            gaps = [(b["receive_ns"]-a["receive_ns"])/1e6 for a,b in zip(ordered,ordered[1:])]
            by_topic[topic] = {"received_messages": len(values), "received_bytes": sum(x["bytes"] for x in values),
                "goodput_mbps": sum(x["bytes"] for x in values)*8/args.measure/1e6,
                "latency_ms": summary(x["latency_ms"] for x in values) if args.latency_valid else None,
                "interarrival_ms": summary(gaps), "max_receive_gap_ms": max(gaps, default=None),
                "unique_sequences": len({x["sequence"] for x in values})}
        for key in ("service", "action", "cancel"):
            issued = rpc[key]["issued"]; rpc[key]["success_rate"] = rpc[key]["successes"] / issued if issued else 0
        rpc["service"]["latency_summary_ms"] = summary(rpc["service"].pop("latency_ms"))
        rpc["action"]["goal_accept_summary_ms"] = summary(rpc["action"].pop("goal_accept_ms"))
        rpc["action"]["total_summary_ms"] = summary(rpc["action"].pop("total_ms"))
        rpc["cancel"]["goal_accept_summary_ms"] = summary(rpc["cancel"].pop("goal_accept_ms"))
        rpc["cancel"]["latency_summary_ms"] = summary(rpc["cancel"].pop("latency_ms"))
        report.update(experiment=args.experiment, start_epoch_ns=args.start_epoch_ns,
                      warmup_seconds=args.warmup, measure_seconds=args.measure, cooldown_seconds=args.cooldown,
                      latency_valid=args.latency_valid, topics=by_topic, received_records=rows, rpc=rpc,
                      resources=meter.finish())
        report["measurement_complete"] = True
        write_snapshot(args.output, report)
        normal_action.destroy(); cancel_client.destroy(); node.destroy_client(service)
        for subscription in subscriptions: node.destroy_subscription(subscription)
        executor.shutdown(); spin.join(timeout=2); node.destroy_node()
    return report


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("role", choices=("server", "client"))
    parser.add_argument("--experiment", choices=("bag", "priority"), required=True)
    parser.add_argument("--start-epoch-ns", type=int, required=True)
    parser.add_argument("--warmup", type=float, default=10); parser.add_argument("--measure", type=float, default=60)
    parser.add_argument("--cooldown", type=float, default=10); parser.add_argument("--target-mbps", type=float, default=8)
    parser.add_argument("--corpus", type=Path); parser.add_argument("--class-hz", type=float, default=5)
    parser.add_argument("--class-payload-bytes", type=int, default=125000)
    parser.add_argument("--rpc-period", type=float, default=2); parser.add_argument("--rpc-timeout", type=float, default=5)
    parser.add_argument("--latency-valid", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--output", type=Path, required=True); args = parser.parse_args()
    if not 0 <= args.warmup <= 30 or not 5 <= args.measure <= 180 or not 0 <= args.cooldown <= 30:
        raise ValueError("bounded phase durations required")
    if args.experiment == "bag" and (args.corpus is None or not args.corpus.exists()):
        raise ValueError("bag experiment requires an existing corpus")
    if not 0.5 <= args.target_mbps <= 100 or not 1 <= args.class_hz <= 100 or not 1000 <= args.class_payload_bytes <= 500000:
        raise ValueError("bounded workload required")
    rclpy.init(); report = server(args) if args.role == "server" else client(args); rclpy.try_shutdown()
    write_snapshot(args.output, report)
    print(json.dumps({"status": report["status"], "role": args.role, "experiment": args.experiment}))
    return int(report["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
