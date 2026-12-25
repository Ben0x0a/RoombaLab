# RoombaLab

Local telemetry and digital-forensics teaching lab for an iRobot Roomba 960. RoombaLab keeps every
message the robot publishes exactly as received (with SHA-256 and a hash chain), then shows each step
RAW → PARSED → NORMALISED → INTERPRETED in a web interface that also controls the robot.

- Local only: talks to the robot over its local MQTT/TLS interface, no cloud.
- Phone-friendly control panel (clean, pause, resume, stop, dock) and weekly schedule.
- Raw data log with integrity verification, transformation view, diagnostics.
- Health check that fails when the lab stops recording, not only when the page is down, and an optional message.
- Trajectory: live view or any recorded cleaning run, with heading (θ), a θ = 0° compass, 30° display
  rotation, and a per-run CSV export.
- One-click download of a consistent copy of the database, plus a daily copy in `data/snapshots`.
- Data size view: database size over time, raw data per day, growth per day and days left before the clean-up limit.
- One Docker container: Python 3.12, [roombapy](https://github.com/pschmitt/roombapy) 2.0.2, FastAPI, SQLite.

Tested with a Roomba 960 on firmware 2.4.17. The iRobot local API is unofficial; a firmware update can
change or remove fields.

## Requirements

- A Mac (Intel or Apple silicon) with Docker Desktop, on the same network as the robot.
- The robot's IP address, BLID and local password.

## Installation

Full guide, from installing Docker to running 24/7: **[docs/installation.md](docs/installation.md)**.

Short version, once Docker and the network are ready:
```bash
git clone https://github.com/Ben0x0a/RoombaLab.git
cd RoombaLab
cp .env.example .env    # set ROOMBA_IP, ROOMBA_BLID, ROOMBA_PASSWORD
docker compose up -d --build
```
Then open <http://localhost:8080>.

| Setting (`.env`) | Meaning |
|---|---|
| `ROOMBA_IP` / `ROOMBA_BLID` / `ROOMBA_PASSWORD` | Robot address and local credentials (secrets) |
| `HOST_ADDRESS`, `HOST_PORT` | Where the web interface is published (default `127.0.0.1`, this computer only, port 8080) |
| `WEB_USER`, `WEB_PASSWORD` | Login of the web interface; an empty password means no login |
| `ALLOWED_HOSTS` | Host names of the interface, besides `localhost` and IP addresses |
| `CALL_TIMEOUT_SECONDS` | Max wait for one command or schedule write |
| `RECONNECT_SECONDS` | Wait between attempts while the robot cannot be reached at start-up |
| `SNAPSHOT_HOURS` | Interval between refreshes of the readable database copy |
| `REQUIRE_EXISTING_DATABASE` | `yes`: never start with a new, empty database |
| `MAX_DB_GB` | Database size above which old data is archived then deleted (default 10) |
| `RETENTION_MIN_DAYS` | Data younger than this is never deleted (default 90) |
| `RETENTION_CHECK_HOURS` | Interval between size checks (default 6) |
| `DISK_THRESHOLD_PCT` | Disk usage shown as a warning; deletes nothing (default 75) |
| `HEALTH_SILENCE_MINUTES`, `HEALTH_FAILURE_HOURS` | When the health check fails (defaults 30 and 6) |
| `RUN_NOTIFIER_MODE`, `NOTIFY_MINUTES` | Who tells when the lab stops recording: `own`, `shared` or `off` (default), and how often it looks (default 10) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALERTS_CHAT_ID` | `own` only: the bot (secret) and the chat it writes to |

## Data model

- `raw_messages` is append-only: the exact payload of each MQTT message (`mqtt:<topic>`), recorded
  before any decoding, with `raw_sha256` and a hash chain ([integrity](docs/integrity.md)).
  A payload that is not JSON (or not UTF-8) is kept and shown as a parse error.
- Derived tables (`parsed_messages`, `observations`, `positions`, `latest_observations`) reference
  `raw_message_id`, record the parser version, and can be rebuilt.
- `cache:*` rows (transport `roombapy-cache`) are roombapy's accumulated state, not new robot messages: their pose is
  not a position.
- Rows with source `roombalab` are the lab's own records: start and stop of the recording, deletions, holds.
- `commands` only records that a command was published; the robot's following state messages show
  whether it was carried out.
- Coordinates are stored as reported, without unit conversion. θ is in degrees, anticlockwise in the
  x/y frame (checked on a recorded run); the x/y unit is not confirmed yet (documented as mm, looks like cm).
  The 960 sends its pose about once per second during a run, on the MQTT topic named `wifistat`.
- Runs are derived on demand from `cleanMissionStatus.cycle` (start when it leaves `none`, end when it
  returns to it); a following `dock` cycle with the same run number is that run's return to the dock. The
  outcome comes from the `bbmssn` lifetime counters. A run during which the recording was interrupted says so, and a
  run whose end was missed is closed at the last message before the interruption. The rules are versioned in
  `src/roombalab/runs.py`.
  Observed on firmware 2.4.17: no pose is sent after Stop nor while the robot drives back to the dock.
- Retention: when the database exceeds `MAX_DB_GB`, raw rows older than `RETENTION_MIN_DAYS` are archived to
  `data/archive/*.jsonl.gz` (with SHA-256), then deleted with their derived rows — Wi-Fi signal messages first. A disk
  filled by other programs deletes nothing. **Keep this run**, in the Trajectory tab, protects a run. Each deletion is
  recorded in the log (`retention:prune`, with the exact seq ranges), so verification accepts those gaps and still
  reports any row missing without a record.

The live database stays in a Docker volume; read `data/snapshots/roombalab-latest.sqlite` instead
(see the installation guide, section 11).

Raw capture overrides a private roombapy method (`_handle_message`), so roombapy is pinned to an exact
version and `tests/test_capture.py` fails if capture stops working.

## Monitoring

`GET /api/health` answers 200 while the lab records and 503 otherwise, with the reasons: credentials missing or
rejected, no robot message for `HEALTH_SILENCE_MINUTES`, a message that could not be stored, a failed copy or clean-up.
It needs no login and contains no robot data. Docker reads it every minute (`docker ps` shows `healthy`).
RoombaLab can also send a message when one of these problems appears or is over: installation guide, section 12.

## Tests

```bash
uv sync
uv run pytest
```

## Limits

- Educational project; the integrity chain demonstrates tamper detection, it is not a complete chain of
  custody on its own.
- The robot accepts one local client at a time: close the iRobot app while the lab is connected.
- The login is sent unencrypted (HTTP): on a network you do not trust, reach the interface through a VPN or an SSH
  tunnel.
- Never publish `.env`: BLID and password are secrets.

## Development & AI use

Generative AI was used in this project mainly to assist during the coding phase. The original ideas and
the overall structure are the owner's, and all core logic has been reviewed. Even so, mistakes or bugs
may have slipped past proof-reading — please report anything unexpected.

## Licence

[MIT](LICENSE). Error texts shown for some fault codes come from iRobot via roombapy and remain
iRobot's.
