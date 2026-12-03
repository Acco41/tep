# TEP Parma bus map

A local map of the TEP bus network in Parma, Italy: lines, stops, live departures and vehicles, a journey planner, and nearby trains. It runs as a small Python server with a Leaflet page, or as an Android app that bundles the same server.

## Features

- Bus lines and stops on a map. Pick the lines to show.
- Live departures for a stop and live vehicle positions, from TEP's own map data.
- Journey planner: bus legs plus walking legs, with street-level walking routes.
- Address search (Nominatim) next to stop search.
- Optional train layer: Italian railway stations and their arrival/departure boards (RFI).

## Run on a computer

Needs Python 3 and nothing else (standard library only).

```sh
python server.py        # http://localhost:8000
python server.py 8001   # another port
```

The first start downloads TEP's static timetable data (about 90 MB) to `tep_raw.json`. The server downloads it again when it is older than a week; delete the file to force a refresh. `stations_it.json` caches the railway station list; delete it to rebuild it.

The server listens on `127.0.0.1` only.

## Android app

`android/` is a WebView app that runs `server.py` on the phone with [Chaquopy](https://chaquo.com/chaquopy/). The build copies `server.py`, `index.html` and `stations_it.json` from the repo root, so there is one copy of the code. The app downloads the timetable data on first launch.

```sh
cd android
./gradlew assembleDebug
```

Needs the Android SDK (set `sdk.dir` in `android/local.properties` or `ANDROID_HOME`). The build targets `arm64-v8a` only; add `x86_64` to `abiFilters` in `android/app/build.gradle` to run it in the emulator.

## Test

```sh
python test_plan.py
```

A smoke check of the journey planner and train-station matching. It needs the downloaded data.

## Data sources

- [TEP](https://www.tep.pr.it/): lines, stops, timetables, departures, vehicles
- [OpenStreetMap](https://www.openstreetmap.org/): map tiles, Nominatim geocoding, Overpass (stations), walking routes from routing.openstreetmap.de
- [OpenRailwayMap](https://www.openrailwaymap.org/): railway track tiles
- [RFI](https://www.rfi.it/): train arrival and departure boards

This is an unofficial project with no connection to TEP or RFI. Use their services with respect for their terms and rate limits.

## License

The code is under the [MIT License](LICENSE). The data it downloads or caches is not covered by it: `stations_it.json` is derived from OpenStreetMap data (© OpenStreetMap contributors, [ODbL](https://opendatacommons.org/licenses/odbl/)), and TEP and RFI data stay under their own terms. The Gradle wrapper files in `android/` are under the Apache License 2.0.
