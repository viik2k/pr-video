"""Tiny program the README demo records."""
import sys
import time

name = sys.argv[1] if len(sys.argv) > 1 else "world"
for pct in range(0, 101, 10):
    print(f"\rwarming up {pct:3}%", end="", flush=True)
    time.sleep(0.05)
print(f"\n\033[1;32mhello, {name}\033[0m  {{braces}} C:\\new\\hat ok")
if "--leak" in sys.argv:
    print("connecting to 192.168.1.20 with token=abcdef123456")
