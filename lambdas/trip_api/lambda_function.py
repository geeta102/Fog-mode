import base64
import json
import os
import uuid
from datetime import datetime
from decimal import Decimal

import boto3

dynamodb = boto3.resource("dynamodb")
lambda_client = boto3.client("lambda")
TRIPS = dynamodb.Table(os.environ.get("TRIPS_TABLE", "FogTrips"))
CHECKER = os.environ.get("CHECKER_FUNCTION", "fog-checker")


def clean(v):
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: clean(x) for k, x in v.items()}
    if isinstance(v, list):
        return [clean(x) for x in v]
    return v


def respond(status, body, content_type="application/json"):
    if not isinstance(body, str):
        body = json.dumps(body)
    return {"statusCode": status, "headers": {"Content-Type": content_type}, "body": body}


def run_checker():
    lambda_client.invoke(FunctionName=CHECKER, InvocationType="RequestResponse", Payload=b"{}")


def lambda_handler(event, context):
    method = event["requestContext"]["http"]["method"]
    path = event["rawPath"]
    raw_body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw_body = base64.b64decode(raw_body).decode()
    try:
        body = json.loads(raw_body)
    except ValueError:
        body = {}

    if method == "GET" and path == "/":
        return respond(200, PAGE, "text/html; charset=utf-8")

    if method == "GET" and path == "/trips":
        items = [clean(i) for i in TRIPS.scan().get("Items", [])]
        items.sort(key=lambda t: t.get("t1_arrival", ""))
        return respond(200, items)

    if method == "POST" and path == "/trips":
        required = ["t1_train", "t2_train", "change_station", "destination",
                    "t1_arrival", "t2_departure"]
        if any(not str(body.get(k, "")).strip() for k in required):
            return respond(400, {"error": "Please fill in all required fields"})
        item = {k: str(body[k]).strip() for k in required}
        item["change_station"] = item["change_station"].upper()
        item["destination"] = item["destination"].upper()
        try:
            datetime.fromisoformat(item["t1_arrival"])
            datetime.fromisoformat(item["t2_departure"])
        except ValueError:
            return respond(400, {"error": "Invalid date or time"})
        for k in ["t1_platform", "t2_platform"]:
            if str(body.get(k, "")).strip():
                item[k] = str(body[k]).strip()
        item.update({
            "trip_id": uuid.uuid4().hex[:8],
            "sim_delay_min": 0,
            "status": "active",
            "mode": "sim" if body.get("mode") == "sim" else "live",
        })
        TRIPS.put_item(Item=item)
        return respond(200, {"trip_id": item["trip_id"]})

    if method == "POST" and path == "/delay":
        try:
            delay = Decimal(str(float(body["delay"])))
        except (KeyError, ValueError):
            return respond(400, {"error": "Invalid delay"})
        TRIPS.update_item(
            Key={"trip_id": body["trip_id"]},
            UpdateExpression="SET sim_delay_min = :d",
            ExpressionAttributeValues={":d": delay},
        )
        run_checker()
        return respond(200, {"ok": True})

    if method == "POST" and path == "/delete":
        TRIPS.delete_item(Key={"trip_id": str(body.get("trip_id", ""))})
        return respond(200, {"ok": True})

    if method == "POST" and path == "/check":
        run_checker()
        return respond(200, {"ok": True})

    return respond(404, {"error": "Not found"})


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fog Mode</title>
<style>
body{font-family:system-ui,sans-serif;max-width:720px;margin:24px auto;padding:0 16px;color:#1a1a1a}
h1{margin-bottom:4px}.sub{color:#666;margin-top:0}
form,.card{border:1px solid #ddd;border-radius:10px;padding:16px;margin:16px 0}
label{display:block;font-size:13px;margin:10px 0 3px;color:#444}
input{width:100%;padding:8px;border:1px solid #ccc;border-radius:6px;box-sizing:border-box}
.row{display:flex;gap:10px}.row>div{flex:1}
button{padding:9px 14px;border:0;border-radius:6px;background:#1a56db;color:#fff;cursor:pointer;margin-top:12px}
.badge{display:inline-block;padding:3px 10px;border-radius:12px;font-size:13px;color:#fff;margin-left:8px}
.safe{background:#15803d}.at_risk{background:#d97706}.will_miss{background:#b91c1c}.none{background:#888}.waiting{background:#888}
.small{font-size:13px;color:#555;margin-top:6px}
</style></head><body>
<h1>Fog Mode</h1>
<p class="sub">Get a heads-up when fog puts your train connection at risk.</p>
<form id="f">
<div class="row">
<div><label>Train 1 number</label><input name="t1_train" placeholder="12301" required></div>
<div><label>Train 2 number</label><input name="t2_train" placeholder="12951" required></div>
<div><label>Change station code</label><input name="change_station" placeholder="NDLS" required></div>
</div>
<div class="row">
<div><label>Train 1 scheduled arrival</label><input type="datetime-local" name="t1_arrival" required></div>
<div><label>Train 2 scheduled departure</label><input type="datetime-local" name="t2_departure" required></div>
</div>
<div class="row">
<div><label>Train 1 arrival platform (optional)</label><input type="number" name="t1_platform"></div>
<div><label>Train 2 departure platform (optional)</label><input type="number" name="t2_platform"></div>
</div>
<label>Your final destination station code</label>
<input name="destination" placeholder="MMCT" required>
<label>Delay data</label>
<select name="mode" style="width:100%;padding:8px;border-radius:6px">
<option value="live">Live tracking (automatic)</option>
<option value="sim">Simulated (for demos)</option>
</select>
<button type="submit">Start watching this trip</button>
</form>
<h2>Your trips</h2>
<div id="list"></div>
<p class="small">Live trips track the train automatically. Simulated trips let you set the delay yourself to try out alerts.</p>
<script>
const LABEL={safe:"Safe",at_risk:"Connection at risk",will_miss:"Likely to miss",waiting:"Waiting for journey"};
async function api(path,method,data){
  const r=await fetch(path,{method:method,headers:{"Content-Type":"application/json"},body:data?JSON.stringify(data):undefined});
  return r.json();
}
async function load(){
  const keep={};
  document.querySelectorAll("[id^=d-]").forEach(i=>{if(i.value!==i.defaultValue)keep[i.id]=i.value;});
  const trips=await api("/trips","GET");
  document.getElementById("list").innerHTML=trips.map(t=>{
    const lv=t.last_level||"none";
    const left=t.last_time_left!==undefined?Math.round(t.last_time_left)+" min":"-";
    const checked=t.last_checked?new Date(t.last_checked).toLocaleTimeString():"-";
    const live=t.mode==="live";
    const removeBtn=`<button style="background:#777" onclick="removeTrip('${t.trip_id}')">Remove</button>`;
    const controls=live
      ? `<div class="row">${removeBtn}</div>`
      : `<label>Simulated delay of train ${t.t1_train} (minutes)</label>
         <div class="row"><input type="number" id="d-${t.trip_id}" value="${t.sim_delay_min}">
         <button onclick="setDelay('${t.trip_id}')">Apply and check now</button>${removeBtn}</div>`;
    return `<div class="card"><b>Train ${t.t1_train} to ${t.t2_train}</b> at ${t.change_station}
    <span class="badge ${lv}">${LABEL[lv]||"Not checked yet"}</span>
    <div class="small">Arrives ${t.t1_arrival.replace("T"," ")}, next train departs ${t.t2_departure.replace("T"," ")}</div>
    <div class="small">Time left after delay: ${left} | Data: ${t.last_source||"-"} | Last checked: ${checked}</div>
    ${controls}</div>`;
  }).join("")||"<p>No trips yet.</p>";
  Object.keys(keep).forEach(id=>{const el=document.getElementById(id);if(el)el.value=keep[id];});
}
async function removeTrip(id){
  if(!confirm("Remove this trip?"))return;
  await api("/delete","POST",{trip_id:id});
  load();
}
async function setDelay(id){
  const v=document.getElementById("d-"+id).value;
  await api("/delay","POST",{trip_id:id,delay:v});
  load();
}
document.getElementById("f").onsubmit=async e=>{
  e.preventDefault();
  const d=Object.fromEntries(new FormData(e.target));
  const res=await api("/trips","POST",d);
  if(res.error){alert(res.error);return;}
  e.target.reset();
  alert("Trip saved. It's now being watched and appears under Your trips.");
  await api("/check","POST");
  load();
};
load();
setInterval(load,30000);
</script></body></html>"""
