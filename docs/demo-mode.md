# Demo mode

Status: **experimental**

Demo mode shows the board, the rules page and the quota readings with invented data. It needs Git and Python 3.11, calls no model, and does not need an installed Avalon.

Everything you see is invented, also the load, the timers and the models. It reads nothing of yours and starts none of your AI tools.

```sh
git clone https://github.com/Arthur505024/avalon.git avalon && cd avalon
python3 orchestration/demo.py seed /tmp/avalon-demo --now now
AVALON_DEMO=/tmp/avalon-demo HUB_WEB_PORT=8799 python3 hub-web/server.py
```

Open `http://127.0.0.1:8799/`. Stop it with Ctrl+C and delete the folder `/tmp/avalon-demo`.

## What you see

Twelve cards: waiting, running, merged and parked, and one mothership with two child cards. Two vendors with quota readings, a few rules that hold cards back, and a short conversation. Every page has the mark `demo · sample data`.

You cannot change anything. Each attempt is answered with `demo is read-only`.

The start page leads to the board, because the maintainer's home page is not part of the public repository.

## Options

| Part | What it does |
|---|---|
| `seed <folder>` | Writes the data into a new or empty folder. A folder with files in it is refused |
| `--now now` | Uses the present time, so that times look recent. Without it a fixed time is used, and two runs write identical files |
| `HUB_WEB_PORT` | The port. Do not use 8790 if Avalon is installed on this machine |

## What it cannot reach

While `AVALON_DEMO` is set, every folder in which Avalon keeps its own data is inside the demo folder. Other `AVALON_…` variables and `~/.config/avalon/paths.json` are ignored. `AVALON_DEMO` is read only from the environment, never from a settings file.

What the site normally asks the machine, such as load, memory, services, scheduled jobs and sign-ins, has a fixed sample value. Folder names begin with `~/avalon` instead of the real path. As a second safeguard, starting a program, opening an outgoing connection and reading under `/proc` fail in this mode. The test
`tests/test_demo_mode.py` records each file that the site opens and fails if one lies outside, or if the site tries to start a program, open a connection or read under `/proc`. `tests/test_public_boot.py` does the same with the public files alone.

## For developers: record a video

`node hub-web/quality/record_demo.js --out <folder> --seconds 30` plays a fixed scene at two sizes and writes `.webm` files, and `.gif` files if `ffmpeg` is installed. It needs Node 20 and Playwright with Chromium, found through `NODE_PATH` and
`PLAYWRIGHT_BROWSERS_PATH`.
