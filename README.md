# TransitPulse

An MCP server that lets Claude answer questions about live trains, with a dashboard that shows delays as they happen.

**[Open the live demo](https://mta-transit-mcp.onrender.com)** (free hosting: the first visit can take a minute or two to wake up)

![A tour of the five pages: train delays, my commute, planning a trip, predictions and metrics](docs/demo.gif)

Ask Claude:

> How do I get from Jamaica Center to Bedford Av?
>
> Which A trains are late right now?
>
> When's the next train at Park Street in Boston?
>
> Open a live dashboard for the E train.

## Highlights

- **Plans trips in chat.** Give two stops, and it finds the best trains, where to change and when you arrive, using live delays across the whole New York subway.
- **1.4 million train arrivals processed**, with 605 refreshes and none failed.
- **Machine learning, scored in the open.** A gradient boosting model predicts delays five stops ahead. On its first 1,372 live arrivals it was 32% closer than the historical average, and level with the MTA's own estimate.
- **Works in more than 150 US places** with free live feeds, or any agency's GTFS Realtime link.
- **Nine MCP tools and five live pages**, from one Python project with no database server or front-end framework.

## What it does

| Page | What it shows |
|---|---|
| Train delays | Every A, C, E and shuttle train, how late it is, and alerts to Discord or Slack when that changes |
| My commute | The next trains at your stop, in any supported city |
| Plan a trip | Routes between two stops with changes, updated every 30 seconds |
| Predictions | What the model expects for each train, and how accurate it has been |
| Metrics | Health, speed, data volume, MCP tool calls and prediction results |

## See every page

**Train delays.** Trains running late come first, with status changes on the right.

![Train delays page listing late trains and recent status changes](docs/delay-board.png)

**My commute.** Pick a city and a stop, and see what's coming next.

![My commute page with the next trains at 42 St](docs/my-commute.png)

**Plan a trip.** Type two stops and press Find trips.

![Typing two stops, pressing Find trips, and getting a live route with changes](docs/trip.gif)

**Predictions.** What the model expects for each train, next to the MTA's estimate.

![Predictions page with each train's current and expected delay](docs/predictions-live.png)

**Metrics.** Boxes light up when a number changes.

![Metrics page with speed and machine learning results](docs/metrics.png)

*Captured from the running server on December 29, 2026.*

## How it works

```mermaid
flowchart LR
    F[Live transit feeds] --> S
    T[Timetables] --> S
    S[TransitPulse<br>matches trains to the timetable] --> H[(Delay history)]
    H <--> B[(Postgres, when hosted)]
    H --> M[Predictions]
    M --> D
    S --> P[Trip planner]
    P --> C
    P --> D
    S -->|MCP| C[Claude and other MCP apps]
    S -->|live updates| D[Dashboard]
    S -->|webhooks| A[Discord and Slack]
```

A live feed says when a train will arrive, not whether that is late. The server matches each live trip to its scheduled trip, works out the delay, and sends the same result to the chat, the dashboard and the alerts.

## Measured so far

From about 5 hours of running on one Windows laptop, December 27 to 29, 2026:

| | |
|---|---|
| Train arrivals processed | 1,448,100 |
| Matched to the timetable | 92% |
| Refreshes completed | 605, with none failed |
| Trains tracked at once | up to 134 |
| Feed download | 409 ms (typical) |
| Matching and saving | 67 ms (typical) |

## How the trip planner works

It puts every departure in the next three hours in time order and scans them once, keeping the earliest arrival at each station for one, two and three rides. This is known as the connection scan method.

- Live delays, cancellations and skipped stops are applied before the scan, so a late train can change which route wins.
- An extra change has to save at least 4 minutes to be suggested.
- Once a route is found, earlier rides are swapped for later ones that still connect, so you wait less on the platform.

I checked it against a separate shortest-path search on 40 random station pairs, and every arrival time matched. A search takes about 0.25 seconds on the New York timetable.

## Can machine learning predict the delay?

I trained a gradient boosting model on 7,578 saved delays, then asked each method how late a train would be five stops later. The test used 447 newer arrivals on trains the model had never seen.

| Method | Average miss |
|---|---|
| Same delay as now | 0.96 min |
| Gradient boosting | 0.97 min |
| Usual delay at that stop and hour | 2.65 min |

In that test the model was 63% closer than the historical average, and tied with assuming the delay stays the same.

**Live results are harder.** These are the first 1,372 arrivals it predicted, during the evening rush on December 29:

| Method | Average miss, live |
|---|---|
| Same delay as now | 1.58 min |
| Gradient boosting | 1.73 min |
| The MTA's own estimate | 1.73 min |
| Usual delay at that stop and hour | 2.56 min |

![Live scores: the model against simpler methods, and what the model relies on](docs/predictions.png)

It is 32% closer than the average and level with the MTA's estimate, but behind the simplest guess. The picture is from earlier that evening, at 465 arrivals. Its right side shows why: the model leans almost entirely on how late the train already is, and has not yet learned much from the stop, line or hour. It retrains as history grows, and the Predictions page keeps score.

## Design decisions

- **GTFS instead of one agency's API.** Most US agencies publish this format, so one code path covers many cities.
- **A simple baseline before a model.** Without "same delay as now" in the comparison, the model would have looked like a clear win.
- **Keys stay with their owner.** On the hosted version, an agency key lives in the visitor's browser and is never written to the server's disk or logs.
- **One worker, and it rests.** Claude Desktop can start several copies of a server. One fetches trains and the others wait. When nobody is watching, it stops downloading.
- **The database is optional.** The server always works from local files. When hosted, it copies new rows to Postgres every five minutes and before it shuts down, then loads them back when it wakes. If the database is down, the site keeps running.
- **Pasted links are untrusted.** The server only opens public web addresses, checks each redirect, limits file sizes, and never passes a key on to another site.

## Run it

You need Python 3.10 or newer.

**With Claude Desktop on Windows:** download this repository, double-click `setup_windows.bat`, and follow the last lines it prints. On a Mac, run `python3 setup_claude.py`.

**Without Claude:**

    pip install -r requirements.txt
    python server.py --web

Then open http://localhost:8000. The timetable downloads by itself the first time.

## Host it

1. In [Render](https://render.com), choose New, then Blueprint, and pick this repository. `render.yaml` holds the settings.
2. The dashboard is at your Render address. The MCP server is at the same address with `/mcp` on the end.
3. Anyone can add that `/mcp` address to Claude as a custom connector, with nothing to install.

The free plan sleeps after 15 minutes without visitors and wipes its disk when it does. To keep the history, create a free Postgres database, for example on [Neon](https://neon.com), and set its connection link as `DATABASE_URL` in Render. To start with history you already have on your computer, run `upload_history.bat` (or `python remember.py`) and restart the service. The hosted version has no login and shows only public train data. Set `WEBHOOK_URLS` in Render to send alerts from it.

## Updates

People who use a hosted address always get the newest version. A copy on someone's own computer checks this repository twice a day, and shows a notice on its pages and in Claude's answers when a newer version is out.

To release an update, raise `VERSION` in `version.py` and push.

## Tools

| Tool | What it does |
|---|---|
| `live_arrivals` | Next trains at a New York A, C, E or shuttle station |
| `late_trains` | Trains running late now, worst first |
| `worst_stops` | Stops with the highest average delay in the saved history |
| `predict_delay` | Usual delay for a stop and hour |
| `plan_trip` | Best trains between two stops, with changes and live delays |
| `next_arrivals` | Next arrivals at a stop, for any agency |
| `add_feed` | Add an agency from a pasted link, with its key if needed |
| `open_commute` | Link to live arrivals for any city |
| `open_dashboard` | Link to the delay board, filtered to a station or line |

## Files

| File | Job |
|---|---|
| `server.py` | MCP tools and startup |
| `transit.py` | The delay board's feeds, timetable matching, saved history |
| `feeds.py` | Any other city: feeds, timetables, arrivals |
| `planner.py` | Trip planning |
| `forecast.py` | The model, its training and its live scores |
| `dashboard.py`, `commute.py`, `trip.py`, `predictions.py`, `metrics.py` | The five pages |
| `theme.py` | The shared look |
| `version.py` | Version number and update check |

## Known limits

- Trips stay within one agency, with up to two changes, leaving in the next 24 hours.
- Early and late labels for Boston's Green Line can be wrong, because some live trips don't line up with their scheduled ones.
- The hosted free plan forgets its history, so predictions there start over.

Train data comes from the MTA and other agencies' public feeds, and the city list from the [Mobility Database](https://mobilitydatabase.org). This project is not affiliated with any transit agency.
