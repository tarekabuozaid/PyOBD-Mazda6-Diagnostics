"""Standalone Fuel Trim Logger for the PyOBD-Dashboard project.

Logs LTFT, STFT, IAT, Coolant Temp and RPM once per second to a CSV that is
ready for Excel / Power BI, and alerts when Long Term Fuel Trim leaves the
healthy +/-10% band.

It reuses the project's OBDHandler, so the same code path works in Demo Mode
and against a real ELM327 (USB or Bluetooth COM port).

Run from the project root, e.g.:

    python src/fuel_trim_logger.py --demo
    python src/fuel_trim_logger.py --port COM5
    python src/fuel_trim_logger.py --port COM5 --mode coldwarm

Press Ctrl+C to stop; a summary is printed on exit.
"""

import argparse
import csv
import datetime as dt
import os
import sys
import time

# Allow running both as "python src/fuel_trim_logger.py" and from within src/.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from obd_handler import OBDHandler

# (CSV column header, OBD command key). A None key is a computed/meta column.
COLUMNS = [
    ("Timestamp", None),
    ("Elapsed_s", None),
    ("Phase", None),
    ("RPM", "RPM"),
    ("Coolant_C", "COOLANT_TEMP"),
    ("IAT_C", "INTAKE_TEMP"),
    ("STFT_pct", "SHORT_FUEL_TRIM_1"),
    ("LTFT_pct", "LONG_FUEL_TRIM_1"),
]
SENSOR_KEYS = [key for _, key in COLUMNS if key]

PHASE_COLD = "COLD"
PHASE_WARM = "WARM"
PHASE_TRANSITION = "TRANSITION"

# ANSI colors. os.system("") flips on VT processing in modern Windows terminals.
if os.name == "nt":
    os.system("")
C_RESET = "\033[0m"
C_RED = "\033[91m"
C_GREEN = "\033[92m"
C_YELLOW = "\033[93m"
C_CYAN = "\033[96m"
C_DIM = "\033[2m"


def classify_phase(coolant, cold_max, warm_min):
    if coolant is None:
        return PHASE_TRANSITION
    if coolant < cold_max:
        return PHASE_COLD
    if coolant > warm_min:
        return PHASE_WARM
    return PHASE_TRANSITION


def fmt(value):
    return "" if value is None else value


class PhaseStats:
    """Running mean of fuel trims for one temperature phase."""

    def __init__(self, label):
        self.label = label
        self.rows = 0
        self.ltft_sum = 0.0
        self.ltft_n = 0
        self.stft_sum = 0.0
        self.stft_n = 0

    def add(self, ltft, stft):
        self.rows += 1
        if ltft is not None:
            self.ltft_sum += ltft
            self.ltft_n += 1
        if stft is not None:
            self.stft_sum += stft
            self.stft_n += 1

    def avg_ltft(self):
        return self.ltft_sum / self.ltft_n if self.ltft_n else None

    def avg_stft(self):
        return self.stft_sum / self.stft_n if self.stft_n else None


def build_writer(path):
    handle = open(path, "w", newline="", encoding="utf-8")
    writer = csv.writer(handle)
    writer.writerow([name for name, _ in COLUMNS])
    handle.flush()
    return handle, writer


def main():
    parser = argparse.ArgumentParser(description="PyOBD Fuel Trim Logger")
    parser.add_argument("--port", default="Auto",
                        help="Serial/Bluetooth COM port (e.g. COM5), or 'Auto'. Ignored with --demo.")
    parser.add_argument("--demo", action="store_true",
                        help="Use simulated data instead of a real adapter.")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="Seconds between samples (default 1.0).")
    parser.add_argument("--duration", type=float, default=0.0,
                        help="Auto-stop after this many seconds (0 = run until Ctrl+C).")
    parser.add_argument("--mode", choices=["continuous", "coldwarm"], default="continuous",
                        help="continuous = one CSV; coldwarm = also split COLD/WARM files + comparison.")
    parser.add_argument("--out-dir", default=os.path.join(os.getcwd(), "logs"),
                        help="Directory for CSV output (default ./logs).")
    parser.add_argument("--cold-max", type=float, default=50.0,
                        help="Coolant temp below this is COLD (default 50C).")
    parser.add_argument("--warm-min", type=float, default=80.0,
                        help="Coolant temp above this is WARM (default 80C).")
    parser.add_argument("--ltft-low", type=float, default=-10.0,
                        help="Lower healthy LTFT bound for alerts (default -10).")
    parser.add_argument("--ltft-high", type=float, default=10.0,
                        help="Upper healthy LTFT bound for alerts (default +10).")
    args = parser.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")

    handler = OBDHandler(simulation=args.demo)
    target = None if args.port in ("Auto", "", None) else args.port
    print(f"{C_CYAN}Connecting{C_RESET} ({'DEMO' if args.demo else (target or 'Auto-scan')})...")
    if not handler.connect(target):
        print(f"{C_RED}Connection failed.{C_RESET} Check the port / ignition and try again.")
        return 1

    supported = {key: handler.check_supported(key) for key in SENSOR_KEYS}
    missing = [k for k, ok in supported.items() if not ok]
    print(f"{C_GREEN}Connected.{C_RESET} Status: {handler.status}")
    for key in SENSOR_KEYS:
        mark = f"{C_GREEN}ok{C_RESET}" if supported[key] else f"{C_YELLOW}not supported{C_RESET}"
        print(f"  {key:<18} {mark}")
    if missing:
        print(f"{C_YELLOW}Note:{C_RESET} {', '.join(missing)} will be logged as blank if the ECU never answers.")

    master_path = os.path.join(args.out_dir, f"fuel_trim_log_{stamp}.csv")
    master_handle, master_writer = build_writer(master_path)
    print(f"Logging to: {C_CYAN}{master_path}{C_RESET}")

    split = args.mode == "coldwarm"
    cold_handle = cold_writer = warm_handle = warm_writer = None
    if split:
        cold_path = os.path.join(args.out_dir, f"fuel_trim_log_{stamp}_COLD.csv")
        warm_path = os.path.join(args.out_dir, f"fuel_trim_log_{stamp}_WARM.csv")
        cold_handle, cold_writer = build_writer(cold_path)
        warm_handle, warm_writer = build_writer(warm_path)
        print(f"Cold-vs-Warm split:\n  COLD (<{args.cold_max}C) -> {cold_path}\n  WARM (>{args.warm_min}C) -> {warm_path}")

    cold_stats = PhaseStats(PHASE_COLD)
    warm_stats = PhaseStats(PHASE_WARM)

    print(f"\n{C_DIM}Sampling every {args.interval:g}s. Press Ctrl+C to stop.{C_RESET}\n")

    start = time.monotonic()
    tick = 0
    try:
        while True:
            if args.duration and (time.monotonic() - start) >= args.duration:
                print(f"\n{C_CYAN}Reached duration limit ({args.duration:g}s).{C_RESET}")
                break
            target_time = start + tick * args.interval
            now = time.monotonic()
            if target_time > now:
                time.sleep(target_time - now)

            readings = {key: handler.query_sensor(key) for key in SENSOR_KEYS}
            ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            elapsed = round(time.monotonic() - start, 1)
            coolant = readings.get("COOLANT_TEMP")
            ltft = readings.get("LONG_FUEL_TRIM_1")
            stft = readings.get("SHORT_FUEL_TRIM_1")
            phase = classify_phase(coolant, args.cold_max, args.warm_min)

            row = []
            for name, key in COLUMNS:
                if name == "Timestamp":
                    row.append(ts)
                elif name == "Elapsed_s":
                    row.append(elapsed)
                elif name == "Phase":
                    row.append(phase)
                else:
                    row.append(fmt(readings.get(key)))

            master_writer.writerow(row)
            master_handle.flush()

            if split:
                if phase == PHASE_COLD:
                    cold_writer.writerow(row)
                    cold_handle.flush()
                    cold_stats.add(ltft, stft)
                elif phase == PHASE_WARM:
                    warm_writer.writerow(row)
                    warm_handle.flush()
                    warm_stats.add(ltft, stft)

            ltft_alert = ltft is not None and not (args.ltft_low <= ltft <= args.ltft_high)
            ltft_str = "n/a" if ltft is None else f"{ltft:+.2f}%"
            if ltft_alert:
                ltft_str = f"{C_RED}{ltft_str}  <-- OUT OF RANGE ({args.ltft_low:g}..{args.ltft_high:g}){C_RESET}"
            else:
                ltft_str = f"{C_GREEN}{ltft_str}{C_RESET}"

            phase_color = {PHASE_COLD: C_CYAN, PHASE_WARM: C_YELLOW}.get(phase, C_DIM)
            print(
                f"[{ts}] {phase_color}{phase:<10}{C_RESET} "
                f"RPM={fmt(readings.get('RPM')):<5} "
                f"Cool={fmt(coolant)}C  IAT={fmt(readings.get('INTAKE_TEMP'))}C  "
                f"STFT={'n/a' if stft is None else f'{stft:+.2f}%':<8} "
                f"LTFT={ltft_str}"
            )

            tick += 1
    except KeyboardInterrupt:
        print(f"\n{C_CYAN}Stopping...{C_RESET}")
    finally:
        master_handle.close()
        if cold_handle:
            cold_handle.close()
        if warm_handle:
            warm_handle.close()
        handler.disconnect()

    print(f"\nSaved {tick} sample(s) to {master_path}")
    if split:
        print(f"\n{C_CYAN}--- Cold vs Warm comparison ---{C_RESET}")
        for st in (cold_stats, warm_stats):
            al = st.avg_ltft()
            as_ = st.avg_stft()
            al_str = "n/a" if al is None else f"{al:+.2f}%"
            as_str = "n/a" if as_ is None else f"{as_:+.2f}%"
            print(f"  {st.label:<5} rows={st.rows:<5} avg LTFT={al_str:<9} avg STFT={as_str}")
        cl, wl = cold_stats.avg_ltft(), warm_stats.avg_ltft()
        if cl is not None and wl is not None:
            print(f"  Delta (WARM - COLD) avg LTFT = {wl - cl:+.2f}%")
        else:
            print(f"  {C_YELLOW}Not enough data in both phases yet for a delta.{C_RESET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
