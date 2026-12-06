# wardmap

A local, offline map for wardriver log files. Nothing leaves your computer.

Each log file you import is treated as one **station**: a spot where you sat the
logger down and recorded. Every device heard at 3 or more stations gets an
estimated position and a confidence tier. Works with logs in the WiGLE CSV
format (MAC, SSID, AuthMode, FirstSeen, Channel, RSSI, lat, lon, altitude,
accuracy, Type), including the Marauder/wardriver_rev3 `.txt` files.

## Setup

```
sudo apt install python3-numpy
```

(or `pip install numpy` inside a virtual environment.) Python 3.8+.

## Use

```
python3 wardmap.py serve
```

Open http://127.0.0.1:8765, then drop your log files onto the page. The page
only listens on this computer. Or import from the command line:

```
python3 wardmap.py import run1.txt run2.txt run3.txt
python3 wardmap.py estimates > positions.csv
```

On Windows use `python` instead of `python3`, and `pip install numpy` for setup.
Data is kept in `wardmap.db` next to the script. Importing the same file twice
is ignored. Untick or remove a station on the page to see how the map changes
without it.

## How to read the map

| Tier | Meaning |
| --- | --- |
| good | Loud at the nearest station. Probably within about 8 m of the dot. |
| fair | Moderately loud. Rough, probably within about 45 m. |
| far | Too faint for a spot. Select it to see the direction it likely lies in. |
| seen | Heard at fewer than 3 stations, so drawn at its loudest station. |

Diamonds are Bluetooth devices, circles are WiFi, squares are your stations.

## How it estimates

- A device's position is a weighted average of your station positions, where
  louder readings pull harder. So a device can never land outside the area you
  actually walked. Something beyond your loop gets pulled back toward it.
- Confidence comes from the loudest reading (adjusted for radio type, since
  Bluetooth is quieter than WiFi). A loud reading means you were close.
- Each file becomes one station at the median of its GPS points, and the
  device's RSSI there is the average over that file.

## Please test it on your own data before trusting the numbers

The accuracy figures above (median error about 3 m and 80% within 8 m for
"good"; 80% within 45 m for "fair") were measured on **simulated** data, with
stations 6 to 30 m from the target and a simple signal model. Your antenna, your
walls and your GPS will differ. A quick check:

1. Pick a device whose position you know (your router, a Bluetooth tag you hide).
2. Record 6 or more stations spread around the house, 10 to 30 m apart, a minute
   each, restarting the logger at each spot so every spot is its own file.
3. Import them and see which tier your known device gets and how far off it is.
4. If good devices are too far off, raise the "Good at" threshold (for example
   from -75 to -70) so fewer devices qualify. Lower it if almost nothing does.

Tips: surround the area instead of lining stations up; more distance between
stations beats more time at each one; hold the logger the same way each time.

## Try it without real data

```
python3 make_test_data.py ./sample 7
python3 wardmap.py --db sample.db import sample/station_*.txt
```

This writes fake station logs with known device positions (`truth.json`) so you
can see the page working. Optional arguments: seed, number of stations, minimum
and maximum distance from the center in meters.

## Offline map (optional)

Tick **Show offline map** in the sidebar to draw your stations and devices over
a real basemap (roads, buildings, water). It uses a single `map.pmtiles` file
that sits next to `wardmap.py`. No internet is used while running: the map
libraries are in the `vendor/` folder and the tiles come from your file.

If there is no `map.pmtiles`, the checkbox is greyed out and you get the plain
meter grid instead.

### Making a map.pmtiles for your area

Don't use the OpenStreetMap tile servers for this. Their policy forbids bulk
downloading tiles for offline use. Protomaps publishes the whole planet as one
file, and the `pmtiles` tool can pull just a box out of it.

1. Get the `pmtiles` command-line tool from
   https://github.com/protomaps/go-pmtiles/releases (pick your OS; it is a
   single program, put it anywhere, e.g. the wardmap folder).
2. Get the current planet build link from
   https://docs.protomaps.com/basemaps/downloads
3. Extract your area. Find the corners at https://boundingbox.klokantech.com
   (choose the CSV format), in the order west,south,east,north:

   ```
   pmtiles extract PLANET_URL_FROM_STEP_2 map.pmtiles --bbox=MIN_LON,MIN_LAT,MAX_LON,MAX_LAT --maxzoom=15
   ```

4. Move `map.pmtiles` next to `wardmap.py` and reload the page. (Or point at a
   file elsewhere with `python wardmap.py serve --map D:\maps\home.pmtiles`.)

Size depends on the box and `--maxzoom`. Each extra zoom level roughly doubles
the file. Zoom 15 is fine for a neighborhood or a town; if you want to zoom in
on a single house and see every building, try `--maxzoom=16` or 17 on a small
box. `pmtiles show map.pmtiles` tells you what you ended up with.

Map data is © OpenStreetMap contributors (ODbL). The credit is shown on the
page; keep it if you share screenshots.

### Street names, house numbers and style

The map file already holds street names and house numbers. Tick **Street names
and house numbers** to draw them. Street names show from about the 15th zoom
level, house numbers only when you zoom in close (about 4 px per meter or more).
Pick **Light**, **Grayscale** or **Dark** under Style. Dark is easy to lose
devices in, so Light is the default.

Label fonts (Noto Sans, OFL license) are in `vendor/fonts` and cover Latin
letters, so names in other alphabets draw blank. Nothing is fetched online.

### Moving files

If a log's GPS points spread over more than about 12 m, the station list marks
it **moving**. A station is meant to be one spot, so a walk or a drive in one
file puts the station at the middle of the route and weakens the estimates.
Split those into one file per stop, or untick them.

## Cleaning up the view

The **Show on map** box has switches for stations, WiFi devices, Bluetooth and
the accuracy circles, plus **Only the selected device**, which hides everything
else so you can follow one thing. Your choices are remembered. (The checkbox next
to each station in the Stations list is different: it leaves that file out of the
position estimates entirely.)

## Fixing a map that is off: Align to map

GPS can be a few meters off, so a station you know was at the north-west corner
of the house may land in the middle of it. With the map on, click **Align to
map...**, click that station's blue square, then click where it really was.
Then choose:

- **Shift all stations**: for when the whole set is off by the same amount
  (the usual GPS bias). Do this first, using the station you know best.
- **Just this one**: for a single station that was off on its own. Devices are
  re-estimated from the corrected spot.

Corrections are saved with the database and are listed under the Stations. A
Reset button puts everything back to the raw GPS positions. Your original log
files are never changed. Estimated positions in the CSV export use the
corrected stations.

## Security type

For WiFi, the detail panel shows the security type from the log. Networks with
**no password** are tagged `open`, and WEP or old WPA-only networks are tagged
`weak`; both get a dashed red ring on the map. Use the "Any security" filter
(Open or weak) to list just those. The CSV export has Security and SecurityRisk
columns. This only reads what the logger recorded. It is a quick check for your
own devices, such as a hotspot with the password turned off, not an audit.

## Not done yet

- Your own floorplan or aerial image as a background.
- Live mode that follows the serial port. The page already supports a
  "walking path" mode for logs with repeated sightings of the same MAC, but
  your current logger only writes each MAC about once per file, so use the
  one-spot-per-file mode.
- Export of a merged file for WiGLE upload. Your original log files are already
  in WiGLE format and can be uploaded as they are.
