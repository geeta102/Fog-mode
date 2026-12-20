import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3

BASE_BUFFER = 5
STALE_EXTRA_BUFFER = 5
STALE_AFTER = 15
IST = timezone(timedelta(hours=5, minutes=30))
LIVE_WINDOW_BEFORE_H = 3     # start tracking this many hours before arrival
LIVE_MIN_INTERVAL = 10       # minutes between API calls per trip

dynamodb = boto3.resource("dynamodb")
sns = boto3.client("sns")

TRIPS_TABLE = os.environ.get("TRIPS_TABLE", "FogTrips")
STATIONS_TABLE = os.environ.get("STATIONS_TABLE", "FogStations")
TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "")
API_KEY = os.environ.get("RAILRADAR_API_KEY", "")
DEFAULT_STATION = {"best": 3, "worst": 15}


def parse(t):
    return datetime.fromisoformat(t)


def clean(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def walk_times(trip, station):
    p1, p2 = trip.get("t1_platform"), trip.get("t2_platform")
    if p1 and p2:
        gap = abs(int(p1) - int(p2))
        walk = min(3 + 1.5 * gap, station["worst"])
        return walk, walk
    return station["best"], station["worst"]


def evaluate(trip, delay_min, data_age_min, station):
    new_arrival = parse(trip["t1_arrival"]) + timedelta(minutes=delay_min)
    time_left = (parse(trip["t2_departure"]) - new_arrival).total_seconds() / 60
    best, worst = walk_times(trip, station)
    buffer = BASE_BUFFER + (STALE_EXTRA_BUFFER if data_age_min > STALE_AFTER else 0)

    if time_left < best:
        level = "will_miss"
    elif time_left < worst + buffer:
        level = "at_risk"
    else:
        level = "safe"

    return {
        "level": level,
        "time_left_min": round(time_left, 1),
        "walk_best_min": best,
        "walk_worst_min": worst,
        "buffer_min": buffer,
        "platforms_known": bool(trip.get("t1_platform") and trip.get("t2_platform")),
    }


def http_get(url):
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {API_KEY}",
            "Accept": "application/json",
            "User-Agent": "fog-mode/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        payload = json.loads(resp.read().decode())
    if not payload.get("success"):
        raise RuntimeError("API returned an error")
    return payload["data"]


def fetch_live(train_no):
    return http_get(f"https://api.railradar.in/v1/trains/{train_no}/live")


def find_next_trains(trip, earliest, count=2):
    """Trains from the change station to the destination leaving after `earliest`."""
    if not API_KEY or not trip.get("destination"):
        return []
    found = []
    for offset in (0, 1):                      # today, then tomorrow
        day = (earliest + timedelta(days=offset)).date()
        url = (f"https://api.railradar.in/v1/trains/between/"
               f"{trip['change_station']}/{trip['destination']}?date={day.isoformat()}")
        try:
            data = http_get(url)
        except Exception as e:
            print("next train lookup failed:", e)
            break
        for item in data.get("trains", []):
            if item["train"]["number"] == str(trip["t2_train"]):
                continue                        # the train you are about to miss
            dep = item["from"].get("departure")
            if not dep:
                continue
            dep_dt = datetime.combine(day, datetime.strptime(dep, "%H:%M").time())
            if dep_dt >= earliest:
                found.append((dep_dt, item))
        if found:
            break
    found.sort(key=lambda x: x[0])
    return found[:count]


def next_train_lines(trip, result, delay):
    new_arrival = parse(trip["t1_arrival"]) + timedelta(minutes=delay)
    earliest = new_arrival + timedelta(minutes=result["walk_worst_min"])
    options = find_next_trains(trip, earliest)
    if not options:
        return ["Next trains: we could not find one automatically. "
                "Please check the railway app for the next service."]
    lines = [f"Next trains you could take from {trip['change_station']} "
             f"to {trip['destination']}:"]
    for dep_dt, item in options:
        when = "tomorrow " if dep_dt.date() > earliest.date() else ""
        arr = item["to"].get("arrival")
        extra = f", reaches {trip['destination']} at {arr}" if arr else ""
        lines.append(f"- {item['train']['number']} {item['train']['name']}, "
                     f"departs {when}{dep_dt:%H:%M}{extra}")
    return lines


def get_delay(trip, now):
    """Returns (delay_min or None, data_age_min, source, fields_to_save)."""
    if trip.get("mode", "sim") != "live" or not API_KEY:
        return float(trip.get("sim_delay_min", 0)), 0.0, "simulated", {}

    def age_of(ts):
        return max(0.0, (now - datetime.fromisoformat(ts)).total_seconds() / 60)

    arrival = parse(trip["t1_arrival"]).replace(tzinfo=IST)
    if now < arrival - timedelta(hours=LIVE_WINDOW_BEFORE_H):
        return None, 0.0, "waiting", {}          # too early to track

    last_fetch = trip.get("last_live_fetch")
    if last_fetch and trip.get("live_delay") is not None:
        if age_of(last_fetch) < LIVE_MIN_INTERVAL:   # reuse, save API quota
            return (float(trip["live_delay"]),
                    age_of(trip["live_updated_at"]), "live", {})
    try:
        data = fetch_live(trip["t1_train"])
        delay, updated = data.get("delayMinutes"), data.get("lastUpdatedAt")
        if delay is None or not updated:
            raise ValueError("no live data yet")
        fields = {
            "last_live_fetch": now.isoformat(),
            "live_delay": Decimal(str(delay)),
            "live_updated_at": updated,
        }
        return float(delay), age_of(updated), "live", fields
    except Exception as e:
        print("live fetch failed:", e)
        if trip.get("live_delay") is not None:
            return (float(trip["live_delay"]),
                    age_of(trip["live_updated_at"]), "last known", {})
        return 0.0, 999.0, "no data", {}


def build_message(trip, result, delay, source, data_age, next_lines):
    headline = ("You will likely MISS your connection"
                if result["level"] == "will_miss" else "Your connection is AT RISK")
    lines = [
        f"{headline} at {trip['change_station']}.",
        f"Train {trip['t1_train']} is running about {int(delay)} min late.",
        f"You have about {int(result['time_left_min'])} min before train {trip['t2_train']} departs.",
    ]
    if result["platforms_known"]:
        lines.append(f"Estimated platform change time: {int(result['walk_worst_min'])} min.")
    else:
        lines.append(
            f"Platforms not set, so platform change could take "
            f"{int(result['walk_best_min'])} to {int(result['walk_worst_min'])} min."
        )
    lines.append("")
    lines.extend(next_lines)
    if source != "simulated":
        lines.append("")
        lines.append(f"Data: {source}, last updated {int(data_age)} min ago.")
    return "\n".join(lines)


def check_all_trips():
    trips_table = dynamodb.Table(TRIPS_TABLE)
    stations_table = dynamodb.Table(STATIONS_TABLE)
    now = datetime.now(IST)
    summary = []

    for raw in trips_table.scan().get("Items", []):
        trip = clean(raw)
        key = {"trip_id": raw["trip_id"]}
        if trip.get("status") != "active":
            continue

        departure = parse(trip["t2_departure"]).replace(tzinfo=IST)
        if trip.get("mode") == "live" and now > departure + timedelta(minutes=15):
            trips_table.update_item(
                Key=key,
                UpdateExpression="SET #s = :d",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":d": "done"},
            )
            continue

        station = DEFAULT_STATION
        found = stations_table.get_item(
            Key={"station_code": trip["change_station"]}
        ).get("Item")
        if found:
            station = clean(found)

        delay, data_age, source, fields = get_delay(trip, now)
        result = None
        if delay is None:
            level = "waiting"
        else:
            result = evaluate(trip, delay, data_age, station)
            level = result["level"]

        alerted = False
        if (result and level != "safe" and level != trip.get("last_level")
                and TOPIC_ARN):
            sns.publish(
                next_lines = next_train_lines(trip, result, delay)
            sns.publish(
                TopicArn=TOPIC_ARN,
                Subject=f"Fog Mode: connection {level.replace('_', ' ')}",
                Message=build_message(trip, result, delay, source, data_age, next_lines),
            )
            alerted = True

        values = {
            ":l": level,
            ":t": datetime.now(timezone.utc).isoformat(),
            ":src": source,
        }
        expr = "SET last_level = :l, last_checked = :t, last_source = :src"
        if result:
            expr += ", last_time_left = :tl"
            values[":tl"] = Decimal(str(result["time_left_min"]))
        for i, (k, v) in enumerate(fields.items()):
            expr += f", {k} = :u{i}"
            values[f":u{i}"] = v

        trips_table.update_item(
            Key=key, UpdateExpression=expr, ExpressionAttributeValues=values
        )
        summary.append({"trip_id": raw["trip_id"], "level": level,
                        "source": source, "alerted": alerted})

    return {"statusCode": 200, "body": json.dumps(summary)}


def lambda_handler(event, context):
    if "trip" in event:                      # manual test mode from step 1
        result = evaluate(
            event["trip"], event["delay_min"], event["data_age_min"], event["station"]
        )
        return {"statusCode": 200, "body": json.dumps(result)}
    return check_all_trips()