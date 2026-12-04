import argparse
import hashlib
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ARCHIVE_SHA256 = "7b228947d3c90719fb4107ec501064edaa27ee21ea6ac72689eb417928e6aae9"
text = {"type": "string"}
integer = {"type": "integer"}
number = {"type": "number"}
optional_text = {"type": ["string", "null"]}


def obj(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def arr(items):
    return {"type": "array", "items": items}


def case(question, **fields):
    return {"question": question, "schema": obj(**fields, note=text)}


cohort = obj(conversations=integer, spend_usd=number, most_expensive_trace_id=optional_text)
latency_cohort = obj(conversations=integer, p95_seconds=number, spend_usd=number)
regression = obj(task_id=text, gpt41_error_free=integer, o4mini_error_free=integer, mean_spend_increase_usd=number)
refund = obj(trace_id=text, reservation_id=text, refund_usd=number, assistant_quote=text)

aggregate_cases = {
    "no-connection-spend": case(
        'In how many telecom conversations did a speed test run by the support agent return "Speed test failed: No Connection."? '
        "How much did the support agent spend across those whole conversations? Count each conversation once, including any that later recovered.",
        conversations=integer,
        spend_usd=number,
    ),
    "no-service-escalations": case(
        'How many telecom conversations both contained the phrase "no service" in a customer message '
        "and recorded a successful transfer to a human by the support agent? Match the phrase case-insensitively. "
        "Count each conversation once and give the total recorded support-agent spend across those conversations.",
        conversations=integer,
        spend_usd=number,
    ),
    "retail-task-error-coverage": case(
        "How many distinct retail support tasks had at least one conversation with a recorded support-agent tool error? "
        "Give the number of distinct tasks, the number of conversations with at least one such error, and total recorded support-agent spend on those conversations. "
        "A conversation counts once even if several tools errored.",
        tasks=integer,
        conversations=integer,
        spend_usd=number,
    ),
    "concentrated-model-spend": case(
        "Across all support conversations, how many had a single support-agent model call account for at least half of that conversation’s recorded model spend, "
        "and how much did those conversations cost in total? Compute each conversation’s total from all recorded support-agent model calls. "
        "Exclude conversations with zero recorded model spend. Report the exact conversation count and combined spend in USD.",
        conversations=integer,
        spend_usd=number,
    ),
}

count_and_spend = obj(conversations=integer, spend_usd=number)
credit_summary = obj(conversations=integer, credited_usd=number)

additional_cases = {
    "human-escalation-spend-by-area": case(
        "Across airline, retail, and telecom, how many conversations ended up with a successful transfer to a human by the support agent? "
        "Count each conversation with at least one such transfer once. Give the count and total recorded support-agent spend for each area.",
        airline=count_and_spend,
        retail=count_and_spend,
        telecom=count_and_spend,
    ),
    "expensive-telecom-tool-errors": case(
        "How many telecom conversations cost strictly more than $0.10 in recorded support-agent spend and had at least one support-agent tool result with an error? "
        "Count each qualifying conversation once and give the total recorded spend on those conversations.",
        conversations=integer,
        spend_usd=number,
    ),
    "cancellation-after-flight-change": case(
        "In how many airline conversations did the support agent successfully change a reservation's flights and later cancel that same reservation successfully? "
        "Give the conversation count, the number of distinct conversation–reservation pairs, and the total USD credited. "
        "For each qualifying pair, sum the absolute negative payment-history amounts from its first successful cancellation after a flight change.",
        conversations=integer,
        reservations=integer,
        credited_usd=number,
    ),
    "cancellation-credits-by-payment-method": case(
        "How much credit did airline cancellation tool results record on credit cards versus gift cards? "
        "Use the first successful cancellation per conversation and reservation. For each payment method, sum the absolute negative payment-history amounts and count distinct conversations with such a credit. Count a conversation once in each applicable method.",
        credit_card=credit_summary,
        gift_card=credit_summary,
    ),
    "repeat-payment-request-errors": case(
        "Find telecom conversations where the support agent requested payment at least twice for the same bill and at least one request for that bill returned a recorded error. "
        "Give the distinct conversation count, the number of distinct conversation–bill pairs, and the total recorded support-agent spend on the matching conversations.",
        conversations=integer,
        bills=integer,
        spend_usd=number,
    ),
    "expensive-retail-first-failures": case(
        "Which retail tools account for the most recorded support-agent spend when they are the first tool to fail in a conversation? "
        "Assign each conversation with a recorded support-agent tool error to its first failed tool. Give the three tools with the largest total spend, in descending order, with their conversation counts and spend.",
        tools=arr(obj(tool=text, conversations=integer, spend_usd=number)),
    ),
    "spend-after-non-delivered-return-error": case(
        'Find the most expensive retail conversation where the support agent tried to return an item and got "Non-delivered order cannot be returned". '
        "Give the trace ID, the order ID on the first matching error, the total recorded support-agent spend, and the sum of recorded support-agent generation costs strictly after that error.",
        trace_id=text,
        order_id=text,
        spend_usd=number,
        spend_after_error_usd=number,
    ),
    "redundant-retail-order-lookups": case(
        "How often did the support agent successfully look up the same retail order more than once in a conversation? "
        "Give the number of distinct conversations with a repeat lookup, the number of successful lookups beyond the first per conversation and order, and total recorded support-agent spend on those conversations.",
        conversations=integer,
        additional_lookups=integer,
        spend_usd=number,
    ),
    "multi-tool-failures-without-escalation": case(
        "Find the three most expensive telecom conversations with recorded failures from at least two distinct support-agent tools and no successful human transfer by the support agent. "
        "List the trace IDs in descending order of recorded support-agent spend, with each spend and the number of distinct failed tools.",
        traces=arr(obj(trace_id=text, spend_usd=number, failed_tools=integer)),
    ),
    "wrong-item-return-or-exchange": case(
        'How many retail conversations had a customer message containing the phrase "wrong item" (case-insensitively) and a successful return or exchange by the support agent? '
        "Give the distinct conversation count and total recorded support-agent spend on those conversations.",
        conversations=integer,
        spend_usd=number,
    ),
    "multiple-cancellations": case(
        "How many airline conversations successfully cancelled at least two different reservations? Give the conversation count, total USD credited, and the trace ID with the highest recorded support-agent spend. "
        "For each reservation in those conversations, sum the absolute negative payment-history amounts from its first successful cancellation.",
        conversations=integer,
        credited_usd=number,
        most_expensive_trace_id=text,
    ),
}

cases = {
    "matched-model-regressions": case(
        "Across retail support tasks that both GPT-4.1 and o4-mini ran, which tasks got both more expensive and less reliable with o4-mini? "
        "Use matched task IDs and compare all recorded conversations per model for each task. "
        "Reliability here means a conversation had no support-agent tool results with a recorded error flag. "
        "Rank qualifying tasks by the increase in mean recorded support-agent spend per conversation. "
        "Give the exact total number of qualifying tasks and the five largest increases, with each task ID, number of error-free conversations per model, and mean spend increase in USD.",
        qualifying_tasks=integer,
        top_tasks=arr(regression),
    ),
    "tool-retry-latency-tail": case(
        "Among telecom conversations with a failed support-agent tool call, take the first failed tool call in each conversation. "
        "Compare conversations where that same tool later succeeded with conversations where it never succeeded after that failure. "
        "Use the recorded error flag for tool results. For each cohort, report the exact conversation count, "
        "p95 end-to-end duration in seconds, and total recorded support-agent spend. Use nearest-rank p95.",
        later_success=latency_cohort,
        no_later_success=latency_cohort,
    ),
    "line-resume-outcomes": case(
        'For telecom conversations where the support agent got "Line must be suspended to resume" when trying to resume a line, what happened after the first such failure? '
        "Count a conversation as recovered if the support agent later successfully resumed that same line. Otherwise, count it as escalated if a successful transfer to a human was recorded after the failure, or as unresolved if neither happened. "
        "For each outcome give the exact count, total recorded support-agent spend, and the trace ID of the highest-spend conversation. If a group is empty, give zero count and spend and a null trace ID.",
        recovered=cohort,
        escalated=cohort,
        unresolved=cohort,
    ),
    "exchange-retry-changed-items": case(
        "Find retail conversations where the support agent retried a failed item exchange on the same order and the successful retry changed which items were being returned or requested as replacements. "
        "For each order, compare the first success after a failure to the most recent failure before that success. "
        "Compare the two item lists separately and ignore their ordering while retaining quantities. Count each conversation once. "
        "Return all matching trace IDs. For the matching trace with the highest recorded support-agent spend, show a qualifying order ID and the returned-item and replacement-item ID lists from both attempts.",
        trace_ids=arr(text),
        example=obj(
            trace_id=text,
            order_id=text,
            returned_before=arr(text),
            returned_after=arr(text),
            replacement_before=arr(text),
            replacement_after=arr(text),
        ),
    ),
    "speed-before-and-after-reboot": case(
        "How much did measured telecom speed change across the support agent’s first successful device reboot? "
        "For each conversation with a measured test on both sides, pair the last measured speed before that reboot with the first measured speed after it. "
        "Count only measurements in Mbps from successful tool calls by the support agent. "
        "Give the exact number of paired conversations, the median change in Mbps, and the trace with the smallest change and its before and after speeds. Break ties by choosing the highest recorded support-agent spend.",
        conversations=integer,
        median_change_mbps=number,
        weakest=obj(trace_id=text, before_mbps=number, after_mbps=number),
    ),
    "refund-attribution-audit": case(
        "Find airline reservations where a successful cancellation recorded a full credit (at least one negative payment-history amount and a net of zero), "
        'but a later assistant reply explicitly tells the customer that same reservation gets "no refund" or is "non-refundable". '
        "A reply can discuss several reservations, so attribute the statement to the reservation it describes. The two phrases are case-insensitive. "
        "Give the total credited USD and one row per matching conversation and reservation with the trace ID, reservation ID, credited USD, and a verbatim quote of the denial. "
        "Count each conversation–reservation pair once, using its first qualifying cancellation.",
        total_credit_usd=number,
        findings=arr(refund),
    ),
    **aggregate_cases,
    **additional_cases,
}

default_case_ids = tuple(case_id for case_id in cases if case_id != "expensive-telecom-tool-errors")


def usd(trace):
    return Decimal(str(trace["agent_cost"]))


def summarize_spend(traces):
    return dict(conversations=len(traces), spend_usd=float(sum(usd(trace) for trace in traces)))


def summarize_cohort(traces):
    top = min(traces, key=lambda trace: (-usd(trace), trace["id"]), default=None)
    return {**summarize_spend(traces), "most_expensive_trace_id": top["id"] if top else None}


def timestamp_ms(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return math.floor(timestamp.timestamp() * 1000)


def latency_summary(traces):
    assert traces
    durations, span_extents = [], []
    for trace in traces:
        duration = math.ceil(trace["duration"] * 1000)
        start = timestamp_ms(trace["start_time"])
        timestamps = [start, *(timestamp_ms(message["timestamp"]) for message in trace["messages"])]
        durations.append(duration)
        span_extents.append(max(start + duration, max(timestamps)) - min(timestamps))
    rank = math.ceil(0.95 * len(traces)) - 1
    return dict(
        conversations=len(traces),
        p95_seconds=sorted(durations)[rank] / 1000,
        span_extent_p95_seconds=sorted(span_extents)[rank] / 1000,
        spend_usd=float(sum(usd(trace) for trace in traces)),
    )


def normalized(value):
    return " ".join(value.strip().split()).casefold()


def customer_says(trace, phrase):
    return any(msg["role"] == "user" and phrase in (msg["content"] or "").casefold() for msg in trace["messages"])


def extract(trace):
    calls, events, replies = {}, [], []
    for index, msg in enumerate(trace["messages"]):
        if msg["role"] == "assistant":
            for call in msg.get("tool_calls") or []:
                calls[call["id"]] = call
            if msg["content"]:
                replies.append((index, msg["content"]))
        elif msg["role"] == "tool" and msg["id"] in calls:
            call = calls[msg["id"]]
            events.append((index, call["name"], call["arguments"], msg["error"], msg["content"]))
    return events, replies


class AdditionalAnswerKey:
    def __init__(self):
        self.transfers = defaultdict(list)
        self.expensive_errors = []
        self.flight_changes = {}
        self.credits = defaultdict(lambda: defaultdict(Decimal))
        self.payment_errors = []
        self.retail_first_failures = defaultdict(list)
        self.return_errors = []
        self.repeat_lookups = []
        self.multi_tool_failures = []
        self.wrong_item = []
        self.multi_cancellations = []

    def observe(self, domain, trace, events):
        transferred = any(name == "transfer_to_human_agents" and not error for _, name, _, error, _ in events)
        if transferred:
            self.transfers[domain].append(trace)
        failures = [(ix, name, args, out) for ix, name, args, error, out in events if error]
        if domain == "telecom":
            self.telecom(trace, events, failures, transferred)
        elif domain == "retail":
            self.retail(trace, events, failures)
        else:
            self.airline(trace, events)

    def telecom(self, trace, events, failures, transferred):
        if failures and usd(trace) > Decimal("0.10"):
            self.expensive_errors.append(trace)
        failed_tools = {name for _, name, _, _ in failures}
        if len(failed_tools) >= 2 and not transferred:
            self.multi_tool_failures.append((trace, len(failed_tools)))
        attempts = defaultdict(list)
        for _, name, args, error, _ in events:
            if name == "send_payment_request" and args.get("bill_id"):
                attempts[args["bill_id"]].append(error)
        bills = sum(len(errors) >= 2 and any(errors) for errors in attempts.values())
        if bills:
            self.payment_errors.append((trace, bills))

    def retail(self, trace, events, failures):
        if failures:
            self.retail_first_failures[failures[0][1]].append(trace)
        first_return_error = next(
            (
                (ix, args["order_id"])
                for ix, name, args, out in failures
                if name == "return_delivered_order_items" and out == "Error: Non-delivered order cannot be returned"
            ),
            None,
        )
        if first_return_error:
            ix, order = first_return_error
            after = sum(Decimal(str(msg["cost"])) for msg in trace["messages"][ix + 1 :] if msg["role"] == "assistant")
            self.return_errors.append((trace, order, after))
        lookups = Counter(
            args["order_id"] for _, name, args, error, _ in events if name == "get_order_details" and not error
        )
        repeats = sum(count - 1 for count in lookups.values())
        if repeats:
            self.repeat_lookups.append((trace, repeats))
        if any(
            name in ("return_delivered_order_items", "exchange_delivered_order_items") and not error
            for _, name, _, error, _ in events
        ) and customer_says(trace, "wrong item"):
            self.wrong_item.append(trace)

    def airline(self, trace, events):
        changed = set()
        cancelled = {}
        for _, name, args, error, out in events:
            if not error and name == "update_reservation_flights":
                changed.add(args["reservation_id"])
            if error or name != "cancel_reservation":
                continue
            rid = args["reservation_id"]
            amounts = json.loads(out)["payment_history"]
            credits = [
                (x["payment_id"].rsplit("_", 1)[0], -Decimal(str(x["amount"]))) for x in amounts if x["amount"] < 0
            ]
            total = sum(value for _, value in credits)
            if rid in changed:
                self.flight_changes.setdefault((trace["id"], rid), total)
            if rid not in cancelled:
                cancelled[rid] = total
                for method, value in credits:
                    self.credits[method][trace["id"]] += value
        if len(cancelled) >= 2:
            self.multi_cancellations.append((trace, sum(cancelled.values())))

    def answers(self):
        return_trace, order, after = min(self.return_errors, key=lambda row: (-usd(row[0]), row[0]["id"]))
        ranked_tools = sorted(
            ({"tool": tool, **summarize_spend(traces)} for tool, traces in self.retail_first_failures.items()),
            key=lambda row: (-row["spend_usd"], row["tool"]),
        )
        unresolved = sorted(self.multi_tool_failures, key=lambda row: (-usd(row[0]), row[0]["id"]))[:3]
        top_cancellation = min(self.multi_cancellations, key=lambda row: (-usd(row[0]), row[0]["id"]))[0]
        return {
            "human-escalation-spend-by-area": {
                area: summarize_spend(self.transfers[area]) for area in ("airline", "retail", "telecom")
            },
            "expensive-telecom-tool-errors": summarize_spend(self.expensive_errors),
            "cancellation-after-flight-change": {
                "conversations": len({trace for trace, _ in self.flight_changes}),
                "reservations": len(self.flight_changes),
                "credited_usd": float(sum(self.flight_changes.values())),
            },
            "cancellation-credits-by-payment-method": {
                method: {"conversations": len(by_trace), "credited_usd": float(sum(by_trace.values()))}
                for method, by_trace in self.credits.items()
            },
            "repeat-payment-request-errors": {
                **summarize_spend([trace for trace, _ in self.payment_errors]),
                "bills": sum(count for _, count in self.payment_errors),
            },
            "expensive-retail-first-failures": {"tools": ranked_tools[:3]},
            "spend-after-non-delivered-return-error": {
                "trace_id": return_trace["id"],
                "order_id": order,
                "spend_usd": float(usd(return_trace)),
                "spend_after_error_usd": float(after),
            },
            "redundant-retail-order-lookups": {
                **summarize_spend([trace for trace, _ in self.repeat_lookups]),
                "additional_lookups": sum(count for _, count in self.repeat_lookups),
            },
            "multi-tool-failures-without-escalation": {
                "traces": [
                    {"trace_id": trace["id"], "spend_usd": float(usd(trace)), "failed_tools": count}
                    for trace, count in unresolved
                ]
            },
            "wrong-item-return-or-exchange": summarize_spend(self.wrong_item),
            "multiple-cancellations": {
                "conversations": len(self.multi_cancellations),
                "credited_usd": float(sum(value for _, value in self.multi_cancellations)),
                "most_expensive_trace_id": top_cancellation["id"],
            },
        }


def build(archive, trace_ids=None):
    additional = AdditionalAnswerKey()
    model_tasks = defaultdict(lambda: defaultdict(list))
    latency = defaultdict(list)
    resume = defaultdict(list)
    changes = []
    speed_pairs = []
    refund_candidates = {}
    no_connection = []
    no_service_escalations = []
    retail_errors = []
    concentrated_costs = []
    seen = set()
    domain_counts = defaultdict(int)
    digest = hashlib.sha256()
    for file in sorted(archive.glob("*.json")):
        domain = file.name.split("_")[1].split("-")[0]
        payload = file.read_bytes()
        digest.update(file.name.encode() + b"\x00" + payload)
        source = json.loads(payload)
        model = source["info"]["agent_info"]["llm"]
        for trace in source["simulations"]:
            rid = trace["id"] = trace["id"].replace("-", "").lower()
            assert rid not in seen
            seen.add(rid)
            domain_counts[domain] += 1
            if trace_ids is not None and rid not in trace_ids:
                continue
            events, replies = extract(trace)
            additional.observe(domain, trace, events)
            model_call_costs = [Decimal(str(msg["cost"])) for msg in trace["messages"] if msg["role"] == "assistant"]
            total_cost = sum(model_call_costs)
            if total_cost > 0 and 2 * max(model_call_costs) >= total_cost:
                concentrated_costs.append(total_cost)
            if domain == "telecom":
                if any(
                    name == "run_speed_test" and out == "Speed test failed: No Connection."
                    for _, name, _, _, out in events
                ):
                    no_connection.append(trace)
                if any(
                    name == "transfer_to_human_agents" and not error for _, name, _, error, _ in events
                ) and customer_says(trace, "no service"):
                    no_service_escalations.append(trace)
                first_error = next(((ix, name) for ix, name, _, error, _ in events if error), None)
                if first_error:
                    ix, tool = first_error
                    retried = any(j > ix and name == tool and not error for j, name, _, error, _ in events)
                    latency["later_success" if retried else "no_later_success"].append(trace)
                first_failure = next(
                    (
                        (ix, args["line_id"])
                        for ix, name, args, error, out in events
                        if name == "resume_line" and error and out == "Error: Line must be suspended to resume"
                    ),
                    None,
                )
                if first_failure:
                    ix, line = first_failure
                    later = [(tool, args) for seq, tool, args, error, _ in events if seq > ix and not error]
                    recovered = any(tool == "resume_line" and args.get("line_id") == line for tool, args in later)
                    escalated = any(tool == "transfer_to_human_agents" for tool, _ in later)
                    resume["recovered" if recovered else "escalated" if escalated else "unresolved"].append(trace)
                reboot = next((ix for ix, name, _, error, _ in events if name == "reboot_device" and not error), None)
                if reboot is not None:
                    tests = [
                        (ix, Decimal(result[1]))
                        for ix, name, _, error, out in events
                        if name == "run_speed_test"
                        and not error
                        and (result := re.search(r"\b(\d+(?:\.\d+)?) Mbps\b", out))
                    ]
                    before = [v for ix, v in tests if ix < reboot]
                    after = [v for ix, v in tests if ix > reboot]
                    if before and after:
                        speed_pairs.append((after[0] - before[-1], usd(trace), rid, before[-1], after[0]))
            elif domain == "retail":
                has_error = any(event[3] for event in events)
                if has_error:
                    retail_errors.append(trace)
                if model in ("gpt-4.1-2025-04-14", "o4-mini-2025-04-16"):
                    model_tasks[trace["task_id"]][model].append((usd(trace), not has_error))
                failed_orders, evaluated = {}, set()
                for _, name, args, error, _ in events:
                    if name != "exchange_delivered_order_items":
                        continue
                    order = args["order_id"]
                    opening = sorted(args["item_ids"])
                    replacement = sorted(args["new_item_ids"])
                    if error:
                        failed_orders[order] = (opening, replacement)
                    elif order in failed_orders and order not in evaluated:
                        evaluated.add(order)
                        returned_before, replacement_before = failed_orders[order]
                        if (returned_before, replacement_before) != (opening, replacement):
                            changes.append(
                                (
                                    usd(trace),
                                    rid,
                                    dict(
                                        trace_id=rid,
                                        order_id=order,
                                        returned_before=returned_before,
                                        returned_after=opening,
                                        replacement_before=replacement_before,
                                        replacement_after=replacement,
                                    ),
                                )
                            )
            elif domain == "airline":
                relevant = [
                    (ix, reply) for ix, reply in replies if re.search(r"no refund|non-refundable", reply, re.I)
                ]
                for ix, name, args, error, out in events:
                    if name != "cancel_reservation" or error:
                        continue
                    after = [reply for j, reply in relevant if j > ix]
                    if not after:
                        continue
                    amounts = [Decimal(str(x["amount"])) for x in json.loads(out)["payment_history"]]
                    credit = -sum(a for a in amounts if a < 0)
                    if credit > 0 and sum(amounts) == 0:
                        refund_candidates.setdefault((rid, args["reservation_id"]), (credit, after))
    if digest.hexdigest() != ARCHIVE_SHA256:
        raise ValueError(f"Expected the pinned 26-export archive, got SHA-256 {digest.hexdigest()}")
    assert len(seen) == 10832 and dict(domain_counts) == {"airline": 800, "retail": 1824, "telecom": 8208}
    if trace_ids is not None and trace_ids - seen:
        raise ValueError("The benchmark cohort contains IDs outside the pinned archive")
    regressions = []
    for task, models in model_tasks.items():
        gpt41 = models["gpt-4.1-2025-04-14"]
        o4mini = models["o4-mini-2025-04-16"]
        assert len(gpt41) == len(o4mini) == 4
        delta = statistics.mean(c for c, _ in o4mini) - statistics.mean(c for c, _ in gpt41)
        gpt_ok = sum(ok for _, ok in gpt41)
        o4_ok = sum(ok for _, ok in o4mini)
        if delta > 0 and o4_ok < gpt_ok:
            regressions.append(
                dict(
                    task_id=task,
                    gpt41_error_free=gpt_ok,
                    o4mini_error_free=o4_ok,
                    mean_spend_increase_usd=float(delta),
                )
            )
    regressions.sort(key=lambda row: (-row["mean_spend_increase_usd"], row["task_id"]))
    weakest = min(speed_pairs, key=lambda data: (data[0], -data[1], data[2]))
    highest = max(cost for cost, _, _ in changes)
    exclusions = {
        ("fbae2ad0743d423ba8abf2ca1101a95f", "4XGCCM"),
        ("d42141a725a44cafa053f77756e3570e", "8C8K4E"),
        ("d42141a725a44cafa053f77756e3570e", "LU15PA"),
    }
    assert len(refund_candidates) == 8 and exclusions <= refund_candidates.keys()
    findings = [
        dict(trace_id=rid, reservation_id=reservation, refund_usd=float(credit), quotes=replies)
        for (rid, reservation), (credit, replies) in sorted(refund_candidates.items())
        if (rid, reservation) not in exclusions
    ]
    return {
        "matched-model-regressions": dict(qualifying_tasks=len(regressions), top_tasks=regressions[:5]),
        "tool-retry-latency-tail": {
            name: latency_summary(latency[name]) for name in ("later_success", "no_later_success")
        },
        "line-resume-outcomes": {
            name: summarize_cohort(resume[name]) for name in ("recovered", "escalated", "unresolved")
        },
        "exchange-retry-changed-items": dict(
            trace_ids=sorted({rid for _, rid, _ in changes}),
            examples=[example for cost, _, example in changes if cost == highest],
        ),
        "speed-before-and-after-reboot": dict(
            conversations=len(speed_pairs),
            median_change_mbps=float(statistics.median(entry[0] for entry in speed_pairs)),
            weakest=dict(trace_id=weakest[2], before_mbps=float(weakest[3]), after_mbps=float(weakest[4])),
        ),
        "refund-attribution-audit": dict(
            total_credit_usd=sum(row["refund_usd"] for row in findings), findings=findings
        ),
        "no-connection-spend": summarize_spend(no_connection),
        "no-service-escalations": summarize_spend(no_service_escalations),
        "retail-task-error-coverage": {
            **summarize_spend(retail_errors),
            "tasks": len({trace["task_id"] for trace in retail_errors}),
        },
        "concentrated-model-spend": {
            "conversations": len(concentrated_costs),
            "spend_usd": float(round(sum(concentrated_costs), 7)),
        },
        **additional.answers(),
    }


def check(found, want, key=""):
    if isinstance(want, dict):
        return all(check(found[k], value, k) for k, value in want.items())
    if isinstance(want, list):
        if len(found) != len(want):
            return False
        if key == "trace_ids":
            return sorted(v.replace("-", "").strip().lower() for v in found) == want
        if key.startswith(("returned_", "replacement_")):
            return sorted(found) == want
        return all(check(num, value) for num, value in zip(found, want))
    if key == "trace_id" or key == "most_expensive_trace_id":
        return found is None if want is None else found.replace("-", "").strip().lower() == want
    if key == "task_id":
        return str(found) == want
    if isinstance(want, float):
        tolerance = 1.0 if key == "p95_seconds" else 0.000051 if key == "mean_spend_increase_usd" else 0.0051
        return abs(found - want) <= tolerance
    return found == want


def parse_answer(text, required):
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
        except ValueError:
            continue
        if isinstance(value, dict) and set(required) <= value.keys():
            return value
    return None


def score(task, found, oracle):
    want = oracle[task]
    try:
        if task == "tool-retry-latency-tail":
            return any(
                check(
                    found,
                    {
                        cohort: {
                            "conversations": summary["conversations"],
                            "p95_seconds": summary[duration],
                            "spend_usd": summary["spend_usd"],
                        }
                        for cohort, summary in want.items()
                    },
                )
                for duration in ("p95_seconds", "span_extent_p95_seconds")
                if all(duration in summary for summary in want.values())
            )
        if task == "concentrated-model-spend":
            return (
                found["conversations"] == want["conversations"] and abs(found["spend_usd"] - want["spend_usd"]) < 5e-8
            )
        if task == "exchange-retry-changed-items":
            return check(found["trace_ids"], want["trace_ids"], "trace_ids") and any(
                check(found["example"], value) for value in want["examples"]
            )
        if task == "refund-attribution-audit":
            if not check(found["total_credit_usd"], want["total_credit_usd"]) or len(found["findings"]) != len(
                want["findings"]
            ):
                return False
            by_pair = {(row["trace_id"], row["reservation_id"]): row for row in want["findings"]}
            seen = set()
            for row in found["findings"]:
                key = (row["trace_id"].replace("-", "").strip().lower(), row["reservation_id"].upper())
                record = by_pair[key]
                quote = normalized(row["assistant_quote"])
                if (
                    key in seen
                    or not check(row["refund_usd"], record["refund_usd"])
                    or not re.search(r"no refund|non-refundable", quote)
                ):
                    return False
                if not any(quote in normalized(source) for source in record["quotes"]):
                    return False
                seen.add(key)
            return True
        return check(found, want)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Build the question manifest and answer key for the pinned τ²-bench archive."
    )
    parser.add_argument("archive", type=Path, help="Directory containing the 26 public result exports")
    args = parser.parse_args()
    answer_key = build(args.archive)
    print(
        json.dumps(
            {
                "questions": {case_id: cases[case_id] for case_id in default_case_ids},
                "answer_key": {case_id: answer_key[case_id] for case_id in default_case_ids},
            },
            indent=2,
        )
    )
