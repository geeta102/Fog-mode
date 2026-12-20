# Fog Mode

A heads-up when winter fog puts your train connection at risk.

Built for Winter Hacks 2026 (Bharat Builds Tour, with AWS Builder Center). Theme: winter and the festive season.

**Live demo:** [paste your Function URL here]
**Demo video:** [paste your video link here]

## The problem

In winter, fog slows trains down. If you are changing trains and the first one runs late, you usually find out whether you will make the connection only when you are already at the station. Train apps show delays, but none of them look at both of your trains and tell you "this connection is at risk, take this one instead."

Fog Mode does that. You enter your two trains, the station where you change, and where you are going. It watches the first train and emails you if the connection looks risky, along with the next trains you could take.

## What it does

- Takes two train numbers, the change station, scheduled times, and your final destination
- Checks the delay of Train 1 every 5 minutes (live data, or a simulated delay for demos)
- Sorts the trip into three states: **Safe**, **Connection at risk**, **Likely to miss**
- Emails you when the state gets worse, with the next two trains from the change station to your destination
- Lets you enter platform numbers if you know them, but works without them

## How it decides

```
time_left = Train 2 departure - (Train 1 arrival + delay)
```

The hard part is that nobody can tell you exactly how long a platform change takes. Platforms are often announced late, and walking from platform 1 to platform 16 is very different from staying on the same platform. So the app uses a range when it does not know:

- Platforms unknown: best case 3 min, worst case 15 min (defaults, can be set per station)
- Platforms known: 3 min + 1.5 min per platform of distance, capped at the station's worst case
- Safety buffer: 5 min, plus 5 more if the live data is older than 15 min

Then:

- time left is below the best-case walk: **Likely to miss**
- time left is below the worst-case walk plus buffer: **Connection at risk**
- otherwise: **Safe**

An alert is only sent when the state changes, so you do not get an email every 5 minutes.

The platform times are estimates, not measured walking times.

## Architecture

```
Browser --> Lambda Function URL --> fog-trip-api (Lambda) --> DynamoDB (FogTrips)
                                          |                        ^
                                          | runs a check           |
                                          v                        |
EventBridge Scheduler (every 5 min) --> fog-checker (Lambda) ------+
                                          |            |
                                          |            +--> RailRadar API (live delay, next trains)
                                          |
                                          +--> SNS topic --> your email
```

| Service | What it does here |
|---|---|
| Lambda (`fog-trip-api`) | Serves the web page and saves, lists and removes trips |
| Lambda (`fog-checker`) | The decision logic, data fetching and alerts |
| DynamoDB (`FogTrips`, `FogStations`) | Stores trips and per-station platform change times |
| EventBridge Scheduler | Runs the checker every 5 minutes |
| SNS | Sends the alert email |
| Lambda Function URL | Gives the page a public link |

Region: `ap-southeast-2` (Sydney).

## Data

Live delays and the "next trains" lookup come from the [RailRadar API](https://railradar.in/docs). RailRadar is independent and not affiliated with Indian Railways. Its live positions come from GPS shared by users on board, so accuracy depends on someone being on that train.

The free plan allows 500 requests a month, so the checker is careful with it:

- It only starts tracking a trip 3 hours before the arrival time
- It calls the API at most once every 10 minutes per trip
- It stops watching 15 minutes after Train 2's departure
- The "next trains" lookup only runs when an alert is actually sent

If the API fails, it falls back to the last known delay and treats the data as stale, which widens the safety buffer.

**Simulated mode:** a trip can be set to simulated, where you type in the delay yourself. This is for demos, because fog does not happen on cue.

## Repo layout

```
lambdas/
  checker/lambda_function.py    decision logic, live data, alerts
  trip_api/lambda_function.py   web page and trip API
data/stations.json              example station values
```

## Setting up your own copy

1. Create two DynamoDB tables: `FogTrips` (partition key `trip_id`, string) and `FogStations` (partition key `station_code`, string).
2. Create an SNS topic, subscribe your email and confirm it.
3. Create two Lambda functions (Python) and paste in the two files above.
4. Environment variables for `fog-checker`: `SNS_TOPIC_ARN`, `RAILRADAR_API_KEY`. Set its timeout to 30 seconds.
5. Give both Lambda roles access to DynamoDB, and the checker access to SNS. The trip API also needs permission to invoke the checker.
6. Turn on a Function URL (auth type NONE) for `fog-trip-api`.
7. Create an EventBridge schedule, `rate(5 minutes)`, targeting `fog-checker` with the payload `{}`.

Never commit your API key. It lives in the Lambda environment variables only.

## Known limitations

- The delay used is the train's delay right now. The app assumes it carries on to the change station, but real delays can grow or shrink along the way.
- Platform change times are estimates.
- "Next trains" come from the timetable. They do not account for cancellations or seat availability.
- Live data is crowdsourced and can be patchy or stale.
- - There are no user accounts yet. The page has no login, so anyone with the link can add or remove trips, and every alert goes to the one email address I subscribed to the SNS topic (my own).
- The IAM permissions are broader than they should be. That was fine for a hackathon, not for production.

## What I would do next

- Fill in scheduled times automatically from the train number
- Take platform numbers from live station boards where available
- - Add a login page (Amazon Cognito). Whichever email you sign in with becomes the address your alerts are sent to, and each person only sees their own trips
- Learn typical delay growth for fog-affected routes instead of assuming the current delay stays flat
