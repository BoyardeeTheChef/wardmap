#!/usr/bin/env python3
"""Make fake station logs with known device positions, to try wardmap before
you have real data. Writes station_1.txt ... station_6.txt and truth.json.

    python3 make_test_data.py [output_dir] [seed] [stations] [min_radius_m] [max_radius_m]

The fake world: a 12 x 9 m house at the origin with devices inside it, some
neighbors' devices outside, and six stations around the house.
"""
import json
import math
import os
import random
import sys

LAT0, LON0 = 39.0, -95.0
M_LAT = 111_320.0
M_LON = M_LAT * math.cos(math.radians(LAT0))


def to_ll(x, y):
    return LAT0 + y / M_LAT, LON0 + x / M_LON


def rand_mac(rng):
    return ":".join(f"{rng.randrange(256):02X}" for _ in range(6))


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    rng = random.Random(int(sys.argv[2]) if len(sys.argv) > 2 else 7)
    os.makedirs(out, exist_ok=True)
    names = ["HomeNet", "HomeNet_5G", "Printer-3F2A", "Bob's, Net", "SmartTV", "Guest",
             "Thermostat", "Doorbell", "NETGEAR42", "xfinitywifi", "CoffeeMaker", "Laptop-AP"]
    devs = []
    for i in range(12):  # inside the house
        five = i % 3 == 0
        devs.append({"mac": rand_mac(rng), "ssid": names[i], "type": "WIFI",
                     "band": "5" if five else "2.4", "channel": 36 if five else rng.choice([1, 6, 11]),
                     "x": rng.uniform(-6, 6), "y": rng.uniform(-4.5, 4.5), "inside": True})
    for i in range(6):
        devs.append({"mac": rand_mac(rng), "ssid": "", "type": "BLE", "band": "BLE",
                     "channel": 0, "x": rng.uniform(-6, 6), "y": rng.uniform(-4.5, 4.5),
                     "inside": True})
    for i in range(8):  # neighbors
        ang, dist = rng.uniform(0, 2 * math.pi), rng.uniform(30, 90)
        devs.append({"mac": rand_mac(rng), "ssid": f"Neighbor{i}", "type": "WIFI",
                     "band": "2.4", "channel": rng.choice([1, 6, 11]),
                     "x": dist * math.cos(ang), "y": dist * math.sin(ang), "inside": False})
    n_st = int(sys.argv[3]) if len(sys.argv) > 3 else 6
    r_lo = float(sys.argv[4]) if len(sys.argv) > 4 else 16.0
    r_hi = float(sys.argv[5]) if len(sys.argv) > 5 else 24.0
    stations = []
    for i in range(n_st):
        ang = math.radians(i * 360.0 / n_st + rng.uniform(-10, 10))
        r = rng.uniform(r_lo, r_hi)
        stations.append((r * math.cos(ang), r * math.sin(ang)))

    header = ("WigleWifi-1.4,appRelease=test,model=synthetic,release=1,device=sim,"
              "display=,board=,brand=\n"
              "MAC,SSID,AuthMode,FirstSeen,Channel,RSSI,CurrentLatitude,CurrentLongitude,"
              "AltitudeMeters,AccuracyMeters,Type\n")
    for si, (sx, sy) in enumerate(stations, 1):
        lines = []
        for k, d in enumerate(devs):
            dist = max(math.hypot(d["x"] - sx, d["y"] - sy), 2.0)
            p0 = {"2.4": -40, "5": -46, "BLE": -60}[d["band"]] + rng.gauss(0, 4)
            wall = 10.0 if d["inside"] else 0.0
            rssi = p0 - 10 * 3.0 * math.log10(dist) - wall + rng.gauss(0, 5)
            floor = -95 if d["type"] == "BLE" else -90
            if rssi < floor:
                continue
            lat, lon = to_ll(sx + rng.gauss(0, 2.5), sy + rng.gauss(0, 2.5))
            ssid = d["ssid"]
            auth = "[WPA2-PSK-CCMP][ESS]" if d["type"] == "WIFI" else ""
            t = f"2026-12-04 10:{12 + si:02d}:{k % 60:02d}"
            lines.append(f"{d['mac']},{ssid},{auth},{t},{d['channel']},{round(rssi)},"
                         f"{lat:.7f},{lon:.7f},200.0,3.5,{d['type']}\n")
        with open(os.path.join(out, f"station_{si}.txt"), "w") as f:
            f.write(header + "".join(lines))
    truth = [{"mac": d["mac"], "type": d["type"], "inside": d["inside"],
              "lat": to_ll(d["x"], d["y"])[0], "lon": to_ll(d["x"], d["y"])[1]} for d in devs]
    with open(os.path.join(out, "truth.json"), "w") as f:
        json.dump(truth, f, indent=1)
    print(f"wrote {len(stations)} station files and truth.json to {out}")


if __name__ == "__main__":
    main()
